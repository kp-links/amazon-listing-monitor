# -*- coding: utf-8 -*-
"""Inventory Pulse — 賞味期限リスク抽出（Step3）。純ロジックのみ・I/Oなし。

2系統のデータを同じ語彙（期限・残日数・段階・消化不能見込み）に揃える:
  ① OEM倉庫ロット表（在庫管理シート「商品_在庫状況」= マイクロアルジェ在庫タブ）
     ロット×賞味期限×製造完了日。読み取り専用（更新主体はOEM側）。
  ② FBA 賞味/消費期限在庫レポート（Seller Central UI限定・SP-API非対応=
     reference_sp_api_fba_expiry_report_probe で確定）。CSV/TSV を取り込む。

前提（実データ 2026-09-03 実査）:
  * ロット表の賞味期限は「YYYY/MM」の月粒度。安全側に **月初** として扱う。
  * 製造完了日は「M/D/YYYY」。在庫ありロットの大半は期限も製造日も未入力
    （41行中 期限0件/製造日4件）→ 「期限不明在庫」を第一級のアラートとして出す。
  * 期限未入力でも製造完了日があれば 製造完了日＋賞味期間（月） で **推定** する。
    賞味期間は同じ商品の過去ロット（期限・製造日とも入力済み）から中央値を取り、
    無ければ既定値。推定値は必ず「推定」と明示し確定値と混ぜない。
"""
from __future__ import annotations

import re
from datetime import date, timedelta
from io import BytesIO

import pandas as pd

# 段階（残日数の閾値）。90日は FBA 納品時に求められる残存期間の目安として使う
# （実際の Amazon 規定値は運用側で確認し、UI の入力で上書き可能）。
TIER_EXPIRED = "⚫期限切れ"
TIER_90 = "🔴90日以内"
TIER_180 = "🟠180日以内"
TIER_365 = "🟡1年以内"
TIER_OK = "🟢1年超"
TIER_UNKNOWN = "❔期限不明"
TIER_ORDER = {TIER_EXPIRED: 0, TIER_90: 1, TIER_180: 2, TIER_365: 3,
              TIER_OK: 4, TIER_UNKNOWN: 5}
DEFAULT_SHELF_MONTHS = 24        # 商品別の実績が無い時の賞味期間（月）。推定専用

_YM_RE = re.compile(r"^(\d{4})[/.\-年](\d{1,2})(?:[/.\-月](\d{1,2}))?")
_MDY_RE = re.compile(r"^(\d{1,2})/(\d{1,2})/(\d{4})$")


def parse_expiry(s) -> tuple[date | None, bool]:
    """賞味期限セル → (日付, 月粒度か)。'2026/01'→(2026-01-01, True)。

    月粒度は月初扱い（安全側＝実際より早く警告する）。日付まである場合はそのまま。
    """
    t = str(s or "").strip()
    if not t or t in ("-", "#N/A"):
        return None, False
    m = _YM_RE.match(t)
    if m:
        y, mo = int(m.group(1)), int(m.group(2))
        d = int(m.group(3)) if m.group(3) else None
        if 1 <= mo <= 12:
            try:
                return date(y, mo, d or 1), d is None
            except ValueError:
                return None, False
    m = _MDY_RE.match(t)
    if m:
        try:
            return date(int(m.group(3)), int(m.group(1)), int(m.group(2))), False
        except ValueError:
            return None, False
    return None, False


def parse_mfg(s) -> date | None:
    """製造完了日セル → 日付。'1/3/2024'(M/D/YYYY) と 'YYYY/MM/DD' を受ける。"""
    t = str(s or "").strip()
    if not t or t in ("-", "#N/A"):
        return None
    m = _MDY_RE.match(t)
    if m:
        try:
            return date(int(m.group(3)), int(m.group(1)), int(m.group(2)))
        except ValueError:
            return None
    m = _YM_RE.match(t)
    if m and m.group(3):
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    return None


def _qty(s) -> float:
    t = str(s or "").strip().replace(",", "")
    try:
        return float(t)
    except ValueError:
        return 0.0


def _add_months(d: date, months: int) -> date:
    y, mo = d.year + (d.month - 1 + months) // 12, (d.month - 1 + months) % 12 + 1
    return date(y, mo, 1)


def lot_rows_to_frame(rows: list[list], cols: dict, first_row: int) -> pd.DataFrame:
    """ロット表の生行 → 1ロット行=1レコードの DataFrame。

    小計・区切り行（セット列が'-' or No空）は除外する。数量は「在庫(個)」列。
    列位置の正本は brands.py（lot_cols）。ここで列番号を再定義しない。
    """
    def cell(r, key):
        i = cols.get(key)
        if i is None or i >= len(r):
            return ""
        v = r[i]
        return v.strip() if isinstance(v, str) else v

    recs = []
    for k, r in enumerate(rows):
        no, size = str(cell(r, "no")), str(cell(r, "size"))
        if not no or size == "-" or not str(cell(r, "product")):
            continue
        exp, month_only = parse_expiry(cell(r, "expiry"))
        asin = str(cell(r, "asin"))
        recs.append({
            "行": first_row + k,
            "No": no,
            "商品": str(cell(r, "product")),
            "ロット": str(cell(r, "lot")),
            "ASIN": "" if asin in ("#N/A", "-") else asin,
            "サイズ": size,
            "賞味期限(原文)": str(cell(r, "expiry")),
            "賞味期限": exp,
            "月粒度": month_only,
            "入数": str(cell(r, "per_box")),
            "在庫(箱)": str(cell(r, "boxes")),
            "在庫(個)": _qty(cell(r, "qty")),
            "製造完了日": parse_mfg(cell(r, "mfg_date")),
            "状況": str(cell(r, "status")),
        })
    return pd.DataFrame(recs)


def shelf_life_by_product(lots: pd.DataFrame) -> dict[str, int]:
    """商品ごとの賞味期間（月）を、期限・製造日とも入力済みの過去ロットから中央値で推定。"""
    out: dict[str, list[int]] = {}
    for _, r in lots.iterrows():
        e, m = r.get("賞味期限"), r.get("製造完了日")
        if e is None or m is None or pd.isna(e) or pd.isna(m):
            continue
        months = (e.year - m.year) * 12 + (e.month - m.month)
        if 3 <= months <= 60:
            out.setdefault(r["商品"], []).append(months)
    return {k: int(pd.Series(v).median()) for k, v in out.items()}


def tier_of(days: float | None) -> str:
    if days is None or pd.isna(days):
        return TIER_UNKNOWN
    if days < 0:
        return TIER_EXPIRED
    if days <= 90:
        return TIER_90
    if days <= 180:
        return TIER_180
    if days <= 365:
        return TIER_365
    return TIER_OK


def enrich_lots(lots: pd.DataFrame, today: date, *,
                shelf_months: dict[str, int] | None = None,
                default_months: int = DEFAULT_SHELF_MONTHS,
                use_estimate: bool = True) -> pd.DataFrame:
    """期限の確定/推定・残日数・段階を付与する。

    期限根拠: 「確定」=シートの賞味期限、「推定(実績Nヶ月)」/「推定(既定Nヶ月)」=
    製造完了日＋賞味期間、空=判定不能。推定は use_estimate=False で無効化できる。
    """
    df = lots.copy()
    if df.empty:
        return df
    shelf = shelf_months or {}
    exp_use, basis = [], []
    for _, r in df.iterrows():
        e = r["賞味期限"]
        if e is not None and not pd.isna(e):
            exp_use.append(e)
            basis.append("確定")
            continue
        m = r["製造完了日"]
        if use_estimate and m is not None and not pd.isna(m):
            if r["商品"] in shelf:
                mo, tag = shelf[r["商品"]], "実績"
            else:
                mo, tag = default_months, "既定"
            exp_use.append(_add_months(m, mo))
            basis.append(f"推定({tag}{mo}ヶ月)")
            continue
        exp_use.append(None)
        basis.append("")
    df["期限"] = exp_use
    df["期限根拠"] = basis
    df["残日数"] = [((e - today).days if e is not None else None) for e in exp_use]
    df["段階"] = [tier_of(d) for d in df["残日数"]]
    return df


def fifo_excess(lots: pd.DataFrame, today: date, *,
                daily_rate: dict[str, float],
                ahead_qty: dict[str, float] | None = None,
                buffer_days: int = 90) -> pd.DataFrame:
    """ASIN単位のFIFOで「期限−バッファ日までに売り切れない見込み数」を出す。

    * daily_rate: ASIN→日販（個/日）。無い ASIN（楽天用など）は判定不能。
    * ahead_qty: ASIN→OEMロットより先に消化される在庫（FBA在庫＋ココ在庫）。
      先に出荷済みの在庫が同じ日販を食うため、その分を待ち行列の先頭に置く。
    * buffer_days: 期限のこの日数前を「売り切り期限」とする（FBA納品条件の目安）。
    戻り値には 消化期限 / 売り切り予定日 / 消化不能見込み を追加。
    """
    df = lots.copy()
    if df.empty:
        return df
    df["消化期限"] = None
    df["売り切り予定日"] = None
    df["消化不能見込み"] = None
    ahead_qty = ahead_qty or {}
    for asin, g in df.groupby("ASIN", sort=False):
        if not asin:
            continue
        rate = daily_rate.get(asin)
        if rate is None or pd.isna(rate) or rate <= 0:
            continue
        # 期限の早い順（期限不明は最後）。同順位は行順。
        order = g.assign(
            _unk=[e is None for e in g["期限"]],
            _e=[(e if e is not None else date.max) for e in g["期限"]],
        ).sort_values(["_unk", "_e", "行"])
        cum = float(ahead_qty.get(asin, 0.0) or 0.0)
        prev_excess = 0.0
        for idx, r in order.iterrows():
            cum += float(r["在庫(個)"] or 0.0)
            e = r["期限"]
            df.at[idx, "売り切り予定日"] = today + timedelta(days=int(cum / rate))
            if e is None:
                continue
            deadline = e - timedelta(days=buffer_days)
            df.at[idx, "消化期限"] = deadline
            avail_days = max(0, (deadline - today).days)
            sellable = rate * avail_days
            excess_cum = max(0.0, cum - sellable)
            # このロット分の超過。先行在庫（FBA/ココ）の超過分はここに計上しない
            # （それらの期限は FBA 系統のレポートで別に判定する）ため、ロット数量で上限。
            lot_excess = min(float(r["在庫(個)"] or 0.0),
                             max(0.0, excess_cum - prev_excess))
            df.at[idx, "消化不能見込み"] = lot_excess
            prev_excess = max(prev_excess, excess_cum)
    return df


_LOT_NO_RE = re.compile(r"(\d+)")


def lot_order_warnings(lots: pd.DataFrame, only_nos: set[str] | None = None) -> list[str]:
    """製造完了日がロット順と矛盾する行を検出（入力ミスの疑い＝推定期限の信頼性に直結）。

    同じ商品で、ロット番号が大きいのに製造完了日が小さいロットより古い場合に警告。
    比較相手は過去ロット全体（在庫0でも使う）。only_nos を渡すと、警告対象の
    新しい側ロットNoがその集合に含まれるものだけ返す（在庫ありロットに絞る用）。
    """
    out = []
    if lots.empty:
        return out
    for product, g in lots.groupby("商品"):
        pts = []
        for _, r in g.iterrows():
            m = r.get("製造完了日")
            n = _LOT_NO_RE.search(str(r.get("ロット", "")))
            if m is None or pd.isna(m) or not n:
                continue
            pts.append((int(n.group(1)), m, str(r.get("No", ""))))
        seen = {}
        for lot_no, mfg, no in sorted(set(pts)):
            for prev_no, (prev_mfg, prev_id) in seen.items():
                if only_nos is not None and no not in only_nos:
                    break
                if lot_no > prev_no and mfg < prev_mfg:
                    out.append(f"{product}: 第{lot_no}Lot({no}) の製造完了日 {mfg} が "
                               f"第{prev_no}Lot({prev_id}) の {prev_mfg} より古い"
                               "→入力ミスの可能性。推定期限は要確認")
                    break
            seen[lot_no] = (mfg, no)
    return sorted(set(out))


# ── ② FBA 賞味/消費期限在庫レポート（CSV/TSV 取込）────────────────────────────
# (完全一致候補, 部分一致パターン)。完全一致を優先し、部分一致が複数ヒットしたら
# 誤判定を避けて取込不可にする（Seller Central は近い列名が並びやすい: reserved units 等）。
_FBA_COL_PATTERNS = {
    "expiry": ({"賞味期限", "消費期限", "賞味/消費期限", "expiration-date", "expiration date",
                "expiry-date", "expiry date", "expiration"}, r"期限|expir"),
    "sku": ({"sku", "出品者sku", "seller-sku", "seller sku", "msku"}, r"出品者sku|seller[-_ ]?sku"),
    "fnsku": ({"fnsku"}, r"fnsku"),
    "asin": ({"asin"}, r"asin"),
    "qty": ({"数量", "quantity", "qty", "units"}, r"数量|quantity"),
    "name": ({"商品名", "product-name", "product name", "title", "name"},
             r"商品名|product[-_ ]?name|title"),
}
_FBA_REQUIRED = ("expiry", "qty")


def _detect_cols(headers: list[str]) -> tuple[dict[str, str], list[str]]:
    found, issues = {}, []
    low = [(h, str(h).strip().lower()) for h in headers]
    for key, (exact, pat) in _FBA_COL_PATTERNS.items():
        hit = [h for h, l in low if l in exact]
        if not hit:
            rx = re.compile(pat)
            hit = [h for h, l in low if rx.search(l) and "fnsku" not in l]
            if len(hit) > 1:
                if key in _FBA_REQUIRED:
                    issues.append(f"{key} に相当する列の候補が複数あり判定不能: {hit}"
                                  "（列名を1つに絞るか、既知の列名に合わせてください）")
                continue
        if hit:
            found[key] = hit[0]
    if "expiry" not in found and not any(i.startswith("expiry") for i in issues):
        issues.append("賞味期限に相当する列が見つからない（ヘッダに『期限』/『expir』が必要）")
    if "sku" not in found and "asin" not in found and "fnsku" not in found:
        issues.append("SKU/ASIN/FNSKU のいずれの列も見つからない")
    if "qty" not in found and not any(i.startswith("qty") for i in issues):
        issues.append("数量に相当する列が見つからない（『数量』/『quantity』）")
    return found, issues


def parse_fba_report(data: bytes, filename: str = "") -> tuple[pd.DataFrame, list[str], list[str]]:
    """Seller Central の賞味/消費期限在庫レポート（CSV/TSV）を正規化する。

    列名は環境・言語で変わるため、ヘッダの部分一致で役割を検出する。
    戻り値 = (正規化DataFrame[SKU/FNSKU/ASIN/商品名/数量/賞味期限], 元ヘッダ, 問題リスト)。
    """
    text = None
    for enc in ("utf-8-sig", "utf-8", "cp932"):
        try:
            text = data.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        return pd.DataFrame(), [], ["文字コードを判定できない（UTF-8 / Shift_JIS 以外）"]
    first = text.splitlines()[0] if text.splitlines() else ""
    sep = "\t" if first.count("\t") >= first.count(",") and "\t" in first else ","
    try:
        raw = pd.read_csv(BytesIO(text.encode("utf-8")), sep=sep, dtype=str,
                          keep_default_na=False)
    except Exception as e:  # noqa: BLE001 — 取込失敗は理由を返して呼び出し側で表示
        return pd.DataFrame(), [], [f"CSV解析に失敗: {type(e).__name__}: {e}"]
    headers = [str(c) for c in raw.columns]
    found, issues = _detect_cols(headers)
    if issues:
        return pd.DataFrame(), headers, issues

    def col(key):
        return raw[found[key]].astype(str).str.strip() if key in found else ""

    out = pd.DataFrame({
        "SKU": col("sku") if "sku" in found else "",
        "FNSKU": col("fnsku") if "fnsku" in found else "",
        "ASIN": col("asin") if "asin" in found else "",
        "商品名": col("name") if "name" in found else "",
        "数量": pd.to_numeric(col("qty").str.replace(",", ""), errors="coerce").fillna(0),
        "賞味期限(原文)": col("expiry"),
    })
    parsed = pd.to_datetime(out["賞味期限(原文)"], errors="coerce", format="mixed")
    out["賞味期限"] = [d.date() if not pd.isna(d) else None for d in parsed]
    bad = int(out["賞味期限"].isna().sum()) if "賞味期限" in out else 0
    if bad:
        issues.append(f"賞味期限を日付として読めない行が {bad} 件（原文列で確認）")
    return out, headers, issues


def enrich_fba(fba: pd.DataFrame, today: date) -> pd.DataFrame:
    df = fba.copy()
    if df.empty:
        return df
    df["残日数"] = [((e - today).days if e is not None else None) for e in df["賞味期限"]]
    df["段階"] = [tier_of(d) for d in df["残日数"]]
    return df
