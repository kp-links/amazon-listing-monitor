# -*- coding: utf-8 -*-
"""Inventory Pulse — 最小UI（Phase3 先行版）。

GCS FUSE 上の在庫スナップショット Parquet を読み、
①今日の在庫アラート ②フォーマットv2ビュー（在庫管理シートのライブ表示・
シート同順・全列＋bot指標）③在庫推移（行=SKU × 列=日付、時間軸は横）を表示する。
②はライブ読み取りが使えない環境ではスナップショット表にフォールバックする。

設計方針:
  * 判断材料ファースト（policy_analysis_first_decision_tools）
    — データ陳列でなく、件数サマリ＋優先順に並べたアクションを先頭に置く
  * 時間軸は必ず横（policy_pulse_time_axis_horizontal）
  * 読み取り専用。書き戻し（対応済チェック等）は Phase4
  * 計算はしない。表示するのはスナップショットの生値と bot の算出値のみ
    （指標の一本化は Phase2。ここで独自計算を足すと並行計算の再生産になる）
    例外: ⑤FBA納品振り分け（担当者が納品数を決める計算。ロジックは
    fba_allocation.py に分離し、束ね方・構成数は inventory_alert と同じ正本を使う）

起動（Cloud Run サービス）:
  streamlit run inventory_ui.py --server.port=8080 --server.address=0.0.0.0
  env: SNAPSHOT_DATA_ROOT=/mnt/gcs/data / UI_TOKEN=<アクセストークン>
"""
from __future__ import annotations

import os
import re
from pathlib import Path

import pandas as pd
import streamlit as st

st.set_page_config(page_title="Inventory Pulse", page_icon="📦", layout="wide")

# ── ゲート（他Pulse同様、URLトークン方式。IAPはPhase4で検討）────────────────
# fail-closed: UI_TOKEN 未設定なら公開しない（--allow-unauthenticated 前提のため、
# 設定漏れ=全公開になる事故を構造的に防ぐ）。
_TOKEN = os.environ.get("UI_TOKEN", "")
if not _TOKEN:
    st.error("UI_TOKEN が未設定のため表示できません（サービスの env を確認）")
    st.stop()
if st.query_params.get("token", "") != _TOKEN:
    st.error("アクセストークンが必要です（URL 末尾に ?token=... を付けてください）")
    st.stop()

_ROOT = Path(os.environ.get("SNAPSHOT_DATA_ROOT", "data")) / "inventory_snapshot"
_SEV = {"🚨": 0, "🔴": 1, "🟡": 2, "🔺": 3, "🔻": 4}   # inventory_format と同順


# 識別子列はカンマ整形の対象外（JAN型の数字SKU等にカンマが付くと識別子が壊れる）
_ID_COLS = {"SKU", "ASIN", "商品名", "サイズ", "日付"}

# ── 配色（推奨事項タブ inventory_alert.SEV_BG と同じ視覚言語。色はステータスの
#    補助であり、優先度絵文字・数値が主情報＝色単独に依存しない）─────────────
_INK = "#1a1a1a"                       # 背景を塗るセルは文字色も固定（ダークテーマ対策）
_SEV_BG = {"🚨": "#ffe0e0", "🔴": "#fff1dc", "🟡": "#fffbd6",
           "🔺": "#e3efff", "🔻": "#f0f0f0"}
_TINT_STOCK = "#eef5ff"    # 在庫ブロック（薄青）
_TINT_SALES = "#edf7ed"    # 販売ブロック（薄緑）
_TINT_DAYS = "#fff5e6"     # 在庫日数/bot指標ブロック（薄橙）
_DAYS_URGENT = "#ffd2d2"   # 在庫日数<120日
_DAYS_WARN = "#ffe8c2"     # 在庫日数<180日


def _cellmap(sty, fn, subset):
    """pandas 2.1 で applymap→map に改名されたための互換ラッパ。"""
    mapper = getattr(sty, "map", None) or getattr(sty, "applymap")
    return mapper(fn, subset=subset)


def _isnum(v) -> bool:
    """numpy.int64/float64 を含む数値判定（bool除外・NaN除外）。"""
    import numbers
    return (isinstance(v, numbers.Number) and not isinstance(v, bool)
            and not pd.isna(v))


def _bg(color: str, extra: str = "") -> str:
    return f"background-color:{color};color:{_INK}" + (f";{extra}" if extra else "")


def _err(e: Exception) -> str:
    """画面に出す例外要約。HTTP系は inventory_snapshot._safe_err に丸める
    （requests の例外文には URL＝シートID が載るため素で出さない）。それ以外
    （自前の RuntimeError 等）は文言が切り分けに要るのでそのまま出す。"""
    import requests
    if isinstance(e, requests.exceptions.RequestException) \
            or getattr(e, "response", None) is not None:
        from inventory_snapshot import _safe_err
        return _safe_err(e)
    return f"{type(e).__name__}: {e}"


def _pin_cols(cols) -> dict:
    """指定列を左に固定する column_config（pinned 未対応の旧streamlitでは無効化）。"""
    try:
        return {c: st.column_config.Column(pinned=True) for c in cols}
    except TypeError:
        return {}


def _style_commas(frame: pd.DataFrame):
    """数値列をカンマ区切り（小数切捨て表示）で整形した Styler を返す。

    値そのものは変えない（表示のみ）。文字列で数値が入っている列（parquetの
    空欄""混在で object になった列）は to_numeric で寄せてから判定する。
    """
    out = frame.copy()
    fmt = {}
    for col in out.columns:
        if col in _ID_COLS:
            continue
        if out[col].dtype == object:
            conv = pd.to_numeric(out[col], errors="coerce")
            # 過半が数値なら数値列とみなす（SKU等の文字列列を巻き込まない）
            if conv.notna().sum() >= max(1, int(out[col].notna().sum() * 0.5)):
                out[col] = conv
        if pd.api.types.is_numeric_dtype(out[col]):
            fmt[col] = "{:,.0f}"
    return out.style.format(fmt, na_rep="")


def _apply_sev_rows(sty, sev_col: str):
    """優先度列の値に応じて行全体に薄い背景を敷く（推奨事項タブと同配色）。"""
    def _row(row):
        c = _SEV_BG.get(str(row.get(sev_col, "")).strip())
        return [_bg(c) if c else "" for _ in row]
    return sty.apply(_row, axis=1)


# 列ブロック色の明/暗2段（商品グループの偶奇で振る）。左=偶数グループ、右=奇数。
_BLOCK_SHADES = {}
for _c in ("総在庫", "FBA在庫", "ココ在庫", "マイクロアルジェAmazon在庫",
           "マイクロアルジェ楽天在庫", "自社在庫", "依頼済数量"):
    _BLOCK_SHADES[_c] = (_TINT_STOCK, "#dcebfd")          # 在庫=薄青
for _c in ("シート販売数(総)", "シート販売数(Amazon)", "シート販売数(ココ)",
           "NEココ30d", "botA日販30d", "botコ日販30d"):
    _BLOCK_SHADES[_c] = (_TINT_SALES, "#dbeedd")          # 販売=薄緑
for _c in ("シート在庫日数(総)", "シート在庫日数(Amazon)", "シート在庫日数(ココ)",
           "botFBA在庫日数", "bot総在庫日数", "bot発注点ROP",
           "シート在庫切れ(総)", "シート在庫切れ(Amazon)", "シート在庫切れ(ココ)",
           "bot在庫切れ予想(総)"):
    _BLOCK_SHADES[_c] = (_TINT_DAYS, "#fbe9cf")           # 日数/bot指標=薄橙
_BAND_ID = ("#ffffff", "#e8ecf1")                          # 識別子・その他の列


def _apply_product_bands(sty, frame: pd.DataFrame):
    """商品グループごとの行バンド配色。

    同一商品（連続行）は同トーン、次の商品で明/暗を切替え、商品の切れ目に
    上罫線を引く。列ブロック色（在庫=青/販売=緑/日数=橙）は保ったまま
    明暗2段で縞にするので、縦のブロック感と横の商品まとまりが両立する。
    """
    prod = frame["商品名"].astype(str)
    grp = (prod != prod.shift()).cumsum()
    odd = (grp % 2 == 1)
    first = (prod != prod.shift())

    def _row(row):
        is_odd = bool(odd.loc[row.name])
        border = "border-top:2px solid #9aa4b5;" if bool(first.loc[row.name]) else ""
        css = []
        for col in row.index:
            ev, od = _BLOCK_SHADES.get(col, _BAND_ID)
            css.append(f"{border}background-color:{od if is_odd else ev};color:{_INK}")
        return css
    return sty.apply(_row, axis=1)


# 在庫日数の警告閾値（列ごと）。総在庫=発注判定の既定（緊急120/警告180）、
# FBA/ココ=納品判定の既定（bot fba_low=30日、45日=納品在庫基準）に合わせる。
_DAYS_THRESH = {
    "シート在庫日数(総)": (120, 180), "bot総在庫日数": (120, 180),
    "シート在庫日数(Amazon)": (30, 45), "botFBA在庫日数": (30, 45),
    "シート在庫日数(ココ)": (30, 45),
}


def _apply_days_alert(sty, cols):
    """在庫日数セルの警告色（列別閾値: 赤=緊急未満/橙=警告未満）。"""
    for col, (urgent, warn) in _DAYS_THRESH.items():
        if col not in cols:
            continue

        def _cell(v, _u=urgent, _w=warn):
            if not _isnum(v):
                return ""
            if v < _u:
                return _bg(_DAYS_URGENT, "font-weight:600")
            if v < _w:
                return _bg(_DAYS_WARN)
            return ""
        sty = _cellmap(sty, _cell, [col])
    return sty


def _apply_heat(sty, frame: pd.DataFrame, cols):
    """推移ピボットの単色濃淡ヒートマップ（白→薄青、表全体でmin-max正規化）。

    文字は常に _INK＝濃色側でも可読な明度域（白〜#a9c9f5）に収める。
    """
    vals = frame[cols].apply(pd.to_numeric, errors="coerce")
    vmin, vmax = vals.min().min(), vals.max().max()
    span = (vmax - vmin) or 1.0

    def _cell(v):
        if not _isnum(v):
            return ""
        t = max(0.0, min(1.0, (v - vmin) / span))
        r = round(255 - (255 - 169) * t)   # 255→169 (#a9)
        g = round(255 - (255 - 201) * t)   # 255→201 (#c9)
        bl = round(255 - (255 - 245) * t)  # 255→245 (#f5)
        return _bg(f"rgb({r},{g},{bl})")
    return _cellmap(sty, _cell, [c for c in cols])


def _apply_delta(sty, col):
    """Δ期間: 減=薄赤/増=薄緑（ゼロ・欠損は無色）。"""
    def _cell(v):
        if not _isnum(v) or v == 0:
            return ""
        return _bg("#ffd9d9" if v < 0 else "#d9f0dd")
    return _cellmap(sty, _cell, [col])


@st.cache_data(ttl=600)
def load() -> pd.DataFrame:
    files = sorted(_ROOT.glob("inventory_*.parquet"))
    if not files:
        return pd.DataFrame()
    return pd.concat([pd.read_parquet(p) for p in files], ignore_index=True)


# ── ② フォーマットv2ビュー（在庫管理シートのライブ表示・読み取り専用）──────────
# 列位置の正本は brands.py の format_cols＋inventory_snapshot.EXTRA_STOCK_COLS。
# ここで列番号を再定義しない（二重管理は必ず片方が腐る）。
# 表示名はスナップショット表と同じ語彙に寄せ、列ブロック色・警告閾値の定義を流用する。
_SRC_SHEET = os.environ.get("SALES_SHEET_ID", "")

_V2_LABEL = {
    "product": "商品名", "size": "サイズ", "asin": "ASIN", "sku": "SKU",
    "stock_total": "総在庫", "stock_fba": "FBA在庫", "stock_coco": "ココ在庫",
    "micro_amazon": "マイクロアルジェAmazon在庫",
    "micro_rakuten": "マイクロアルジェ楽天在庫",
    "stock_own": "自社在庫", "requested_qty": "依頼済数量",
    "sales_total": "シート販売数(総)", "sales_amazon": "シート販売数(Amazon)",
    "sales_coco": "シート販売数(ココ)",
    "days_total": "シート在庫日数(総)", "days_amazon": "シート在庫日数(Amazon)",
    "days_coco": "シート在庫日数(ココ)",
    "stockout_total": "シート在庫切れ(総)", "stockout_amazon": "シート在庫切れ(Amazon)",
    "stockout_coco": "シート在庫切れ(ココ)",
    "delivery_deadline": "在庫納品期限", "repeat_order_deadline": "リピート発注期限",
    "alert_order": "発注アラート", "alert_fba": "FBA納品アラート",
    "alert_coco": "ココ納品アラート", "alert_done": "対応済",
    "lot_current": "現ロット", "lot_ordered": "発注済ロット",
    "delivery_plan": "納品予定", "delivery_plan_qty": "納品予定数量",
    "order_lot": "発注ロット数", "sku_comment": "SKU全体コメント",
    # 出荷依頼のシート実ヘッダは「日付/…出荷依頼数/数量」の繰り返しで区別が
    # つかないため、表示名でチャネルを明示する
    "amazon_todo_date": "Amazon出荷依頼:日付", "amazon_todo": "Amazon出荷依頼:内容",
    "amazon_todo_qty": "Amazon出荷依頼:数量",
    "coco_todo_date": "ココ出荷依頼:日付", "coco_todo": "ココ出荷依頼:内容",
    "coco_todo_qty": "ココ出荷依頼:数量",
}
# 数値変換しない役割（識別子・日付・アラート・手入力テキスト）。SKUはJAN型の
# 数字列があるため数値化するとゼロ落ち・突合不能になる（識別子は文字列のまま）。
_V2_TEXT_ROLES = {
    "product", "size", "asin", "sku",
    "stockout_total", "stockout_amazon", "stockout_coco",
    "delivery_deadline", "repeat_order_deadline",
    "alert_order", "alert_fba", "alert_coco", "alert_done",
    "lot_current", "lot_ordered", "delivery_plan",
    "new_lot_assign", "aerologi", "set_assembly", "order_consider",
    "amazon_todo_date", "amazon_todo", "coco_todo_date", "coco_todo",
    "sku_comment",
}


@st.cache_data(ttl=600)
def _load_v2_live(brand_key: str) -> tuple[pd.DataFrame, list[str]]:
    """在庫管理シートのフォーマットタブを生値で読む（読み取り専用・書き込みなし）。

    戻り値 = (シート同順の全列DataFrame, ヘッダ検証の警告リスト)。
    表示名は _V2_LABEL を優先し、無い役割は実シートのヘッダ文字列を使う
    （エアロジ・ToDo列など、ラベルの正本はシート側）。
    """
    import brands as brands_mod
    from inventory_alert import resolve_title
    from inventory_snapshot import EXTRA_STOCK_COLS, _num, _token
    from sales30d import _a1, sheet_read

    brand = brands_mod.get_brand(brand_key)
    token = _token()
    title = resolve_title(token, _SRC_SHEET, brand.format_gid)
    start = brand.format_data_start_row
    hrow = start - 1
    head_rows = sheet_read(token, _SRC_SHEET, _a1(title, f"A{hrow}:AZ{hrow}"))
    head = [str(v).strip() for v in (head_rows[0] if head_rows else [])]
    issues = brands_mod.verify_format_headers(head, brand)

    cols = dict(brand.format_cols)
    for k, v in EXTRA_STOCK_COLS.get(brand_key, {}).items():
        cols.setdefault(k, v)
    ordered = sorted(cols.items(), key=lambda kv: kv[1])   # シートの列順
    names, used = [], set()
    for role, idx in ordered:
        nm = _V2_LABEL.get(role) or (head[idx] if idx < len(head) and head[idx]
                                     else role)
        if nm in used:   # 実ヘッダの重複（結合セル由来）は役割名で区別する
            nm = f"{nm}[{role}]"
        used.add(nm)
        names.append(nm)

    rows = sheet_read(token, _SRC_SHEET, _a1(title, f"A{start}:AZ"))
    p_at, s_at = cols["product"], cols["sku"]

    def cell(r, i):
        v = r[i] if i < len(r) else ""
        return v.strip() if isinstance(v, str) else v

    recs = []
    for r in rows:
        if not (cell(r, p_at) and cell(r, s_at)):
            continue
        rec = []
        for role, idx in ordered:
            v = cell(r, idx)
            rec.append(str(v) if role in _V2_TEXT_ROLES else _num(v))
        recs.append(rec)
    df = pd.DataFrame(recs, columns=names)
    if "SKU" in df.columns:
        df["SKU"] = df["SKU"].astype(str)
    return df, issues


def _apply_v2_alert_tint(sty, frame: pd.DataFrame):
    """アラート列: 値あり=薄赤（要対応）。対応済列: 値あり=薄緑。"""
    def _alert(v):
        return (_bg("#ffd2d2", "font-weight:600")
                if str(v).strip() not in ("", "nan") else "")
    for col in ("発注アラート", "FBA納品アラート", "ココ納品アラート"):
        if col in frame.columns:
            sty = _cellmap(sty, _alert, [col])
    if "対応済" in frame.columns:
        sty = _cellmap(sty, lambda v: _bg("#d9f0dd") if str(v).strip() else "",
                       ["対応済"])
    return sty


def _render_v2(today: pd.DataFrame, bkey: str) -> bool:
    """フォーマットv2ビューを描画する。描画できたら True（呼び出し側の

    フォールバック判定に使う）。ライブ読み取りは UI_BRAND 専用サービスのみ
    （SALES_SHEET_ID はそのブランドの在庫管理シートを指すため、開発用の
    全ブランド表示で他ブランドに使うと別シートを読んでしまう）。
    """
    if not (_SRC_SHEET and _UI_BRAND and bkey == _UI_BRAND):
        if bkey == _UI_BRAND or not _UI_BRAND:
            st.info("SALES_SHEET_ID / UI_BRAND が未設定のためライブ表示は無効です")
        return False
    try:
        v2, issues = _load_v2_live(bkey)
    except Exception as e:  # noqa: BLE001 — fail-loud: 理由を画面に出してから代替表示
        st.error("在庫管理シートのライブ読み込みに失敗しました"
                 f"（スナップショット表を表示します）: {_err(e)}")
        return False
    for issue in issues:
        st.warning(f"列ズレの可能性: {issue}")
    if v2.empty:
        st.warning("フォーマットタブから1行も読めませんでした（列マップ/gidを確認）")
        return False

    # bot指標（最新スナップショット）を右端に連結。ライブ値とbot判定を1枚で見る
    bot_cols = [c for c in ("bot優先度", "bot区分", "bot推奨アクション")
                if c in today.columns]
    if bot_cols and "SKU" in v2.columns:
        bot = today[["SKU", *bot_cols]].copy()
        bot["SKU"] = bot["SKU"].astype(str)
        v2 = v2.merge(bot, on="SKU", how="left")

    c1, c2 = st.columns([3, 1])
    q = c1.text_input("絞り込み（商品名/サイズ/SKU/ASIN 部分一致）", "",
                      key=f"v2q_{bkey}")
    todo_only = c2.checkbox("要対応のみ", key=f"v2todo_{bkey}",
                            help="発注/FBA納品/ココ納品アラートのいずれかが立っていて"
                                 "対応済が空の行だけを表示")
    view = v2
    if q.strip():
        mask = pd.Series(False, index=view.index)
        for c in ("商品名", "サイズ", "SKU", "ASIN"):
            if c in view.columns:
                mask |= view[c].astype(str).str.contains(
                    q.strip(), case=False, na=False, regex=False)
        view = view[mask]
    if todo_only:
        acols = [c for c in ("発注アラート", "FBA納品アラート", "ココ納品アラート")
                 if c in view.columns]
        if acols:
            flagged = pd.Series(False, index=view.index)
            for c in acols:
                flagged |= view[c].astype(str).str.strip().ne("")
            if "対応済" in view.columns:
                flagged &= view["対応済"].astype(str).str.strip().eq("")
            view = view[flagged]

    sty = _style_commas(view)
    sty = _apply_product_bands(sty, view)
    sty = _apply_days_alert(sty, view.columns)
    sty = _apply_v2_alert_tint(sty, view)
    if "bot優先度" in view.columns:
        sty = _cellmap(sty, lambda v: _bg(_SEV_BG[str(v).strip()])
                       if str(v).strip() in _SEV_BG else "", ["bot優先度"])
    st.dataframe(sty, use_container_width=True, hide_index=True,
                 column_config=_pin_cols(["商品名", "サイズ"]),
                 height=min(700, 60 + 36 * max(1, len(view))))
    st.caption(f"{len(view)} SKU 表示 ／ 在庫管理シートのライブ値（10分キャッシュ・"
               "サイドバーの更新ボタンで即時再読込）＋右端にbot指標。"
               "本画面からの書き込みはありません（手入力はシート側が正本）。"
               "色: 🟦在庫 🟩販売 🟧在庫日数 ／ 薄赤=アラートあり・薄緑=対応済")
    return True


# ブランドタブ（担当が自ブランドだけを見られるよう完全分離）
_BRAND_ORDER = ["labo", "nature", "qiera"]
_BRAND_LABEL = {"labo": "💊 悩み解決ラボ", "nature": "🧴 ナチュレ（LUBEE）", "qiera": "✨ Qiera"}

_ALL_COLS = ["商品名", "サイズ", "ASIN", "SKU",
             "総在庫", "FBA在庫", "ココ在庫",
             "マイクロアルジェAmazon在庫", "マイクロアルジェ楽天在庫",
             "自社在庫", "依頼済数量",
             "シート販売数(総)", "シート販売数(Amazon)", "シート販売数(ココ)",
             "シート在庫日数(総)", "シート在庫日数(Amazon)", "シート在庫日数(ココ)",
             "botFBA在庫日数", "bot総在庫日数", "bot発注点ROP",
             "シート在庫切れ(総)", "シート在庫切れ(Amazon)", "シート在庫切れ(ココ)",
             "発注アラート", "FBA納品アラート", "ココ納品アラート", "対応済",
             "現ロット", "発注済ロット",
             "bot優先度", "bot推奨アクション"]


def _render_brand(b: pd.DataFrame, bkey: str) -> None:
    """1ブランド分の画面（サマリ→①アラート→②v2ビュー→③推移→④賞味期限→⑤FBA納品振り分け）。widget keyはブランド別。"""
    dates = sorted(b["日付"].unique())
    latest = dates[-1]
    today = b[b["日付"] == latest]
    st.caption(f"最新スナップショット: {latest} ／ 蓄積 {len(dates)}日分 ／ {len(today)} SKU"
               "（正本は在庫管理シート。本画面は読み取り専用）")

    alerts = today[today["bot優先度"].astype(str).str.strip() != ""].copy()
    if not alerts.empty:
        alerts["_sev"] = alerts["bot優先度"].map(_SEV).fillna(9)
        alerts = alerts.sort_values(["_sev", "商品名"])
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("🚨/🔴 発注・至急", int((alerts["_sev"] <= 1).sum()) if not alerts.empty else 0)
    c2.metric("🟡 納品補充", int((alerts["_sev"] == 2).sum()) if not alerts.empty else 0)
    c3.metric("🔺 加速注意", int((alerts["_sev"] == 3).sum()) if not alerts.empty else 0)
    c4.metric("🔻 過剰在庫", int((alerts["_sev"] == 4).sum()) if not alerts.empty else 0)

    # ①今日の在庫アラート
    st.subheader("① 今日の在庫アラート（bot算出・優先度順）")
    if alerts.empty:
        st.success("フラグの立っているSKUはありません")
    else:
        _acols = ["bot優先度", "bot区分", "商品名", "サイズ", "FBA在庫", "ココ在庫",
                  "総在庫", "botFBA在庫日数", "シート在庫日数(ココ)", "bot総在庫日数",
                  "bot在庫切れ予想(総)", "bot推奨アクション"]
        st.dataframe(
            _apply_sev_rows(_style_commas(alerts[_acols]), "bot優先度"),
            use_container_width=True, hide_index=True,
            height=min(420, 60 + 36 * len(alerts)))

    # ②フォーマットv2ビュー（在庫管理シートのライブ表示）。ライブが使えない
    # 環境（SALES_SHEET_ID未設定・読み取り失敗・開発用全ブランド表示）では
    # 従来のスナップショット表を出す。ライブ成功時もexpanderで併置する
    # （snapshot列にしかないbot日販・在庫日数等の検証用）。
    st.subheader("② フォーマットv2ビュー（在庫管理シートのライブ表示・シートと同順）")
    live_ok = _render_v2(today, bkey)
    if live_ok:
        with st.expander("②b 全SKU一覧（最新スナップショット・bot指標の全列）"):
            _render_snapshot_table(today, bkey)
    else:
        _render_snapshot_table(today, bkey)

    _render_trend(b, bkey)
    _render_expiry(today, bkey)
    _render_fba_alloc(bkey)


def _render_snapshot_table(today: pd.DataFrame, bkey: str) -> None:
    """全SKU一覧（最新スナップショット・シートと同順）。"""
    all_rows = today[[c for c in _ALL_COLS if c in today.columns]]
    q = st.text_input("絞り込み（商品名/サイズ/SKU/ASIN 部分一致）", "",
                      key=f"q_{bkey}")
    if q.strip():
        mask = pd.Series(False, index=all_rows.index)
        for c in ("商品名", "サイズ", "SKU", "ASIN"):
            if c in all_rows.columns:
                mask |= all_rows[c].astype(str).str.contains(
                    q.strip(), case=False, na=False, regex=False)
        all_rows = all_rows[mask]
    sty = _style_commas(all_rows)
    sty = _apply_product_bands(sty, all_rows)
    sty = _apply_days_alert(sty, all_rows.columns)
    if "bot優先度" in all_rows.columns:
        sty = _cellmap(sty, lambda v: _bg(_SEV_BG[str(v).strip()])
                       if str(v).strip() in _SEV_BG else "", ["bot優先度"])
    st.dataframe(sty, use_container_width=True, hide_index=True,
                 column_config=_pin_cols(["商品名", "サイズ"]),
                 height=min(700, 60 + 36 * max(1, len(all_rows))))
    st.caption(f"{len(all_rows)} SKU 表示（行順は在庫管理シートと同じ・商品ごとに明暗の縞＋境界線）。"
               "色: 🟦在庫 🟩販売 🟧在庫日数・bot指標 ／ 警告色: 総在庫日数 赤<120日・橙<180日、"
               "FBA/ココ在庫日数 赤<30日・橙<45日 ／ bot列は 2026-08-18 以降の"
               "スナップショットから全SKUに値が入ります（それ以前はフラグSKUのみ）")


def _render_trend(b: pd.DataFrame, bkey: str) -> None:
    """③在庫推移（行=SKU × 列=日付）。"""
    st.subheader("③ 在庫推移（列=日付・新しい日付が右）")
    metric = st.selectbox(
        "指標", ["FBA在庫", "総在庫", "ココ在庫", "シート在庫日数(総)",
                 "シート在庫日数(Amazon)", "シート販売数(Amazon)", "botFBA在庫日数"],
        index=0, key=f"metric_{bkey}")
    pv = b.pivot_table(index=["商品名", "サイズ"], columns="日付",
                       values=metric, aggfunc="first")
    pv = pv[sorted(pv.columns)]
    if len(pv.columns) >= 2:
        first, last = pv.columns[0], pv.columns[-1]
        pv["Δ期間"] = pv[last] - pv[first]
    pv = pv.sort_values(pv.columns[-2] if "Δ期間" in pv.columns else pv.columns[-1],
                        na_position="last")
    pv_flat = pv.reset_index()
    date_cols = [c for c in pv_flat.columns if c not in ("商品名", "サイズ", "Δ期間")]
    psty = _style_commas(pv_flat)
    psty = _apply_heat(psty, pv_flat, date_cols)
    if "Δ期間" in pv_flat.columns:
        psty = _apply_delta(psty, "Δ期間")
    st.dataframe(psty, use_container_width=True, hide_index=True,
                 column_config=_pin_cols(["商品名", "サイズ"]), height=560)
    st.caption("並び順は最新値の昇順（少ない・危ないものが上）。Δ期間 = 最新 − 蓄積初日"
               "（薄赤=減少・薄緑=増加）。濃淡=値の大小（表全体で正規化）。"
               "蓄積が貯まるほど推移の解像度が上がります。")


# ── ④ 賞味期限リスク（Step3・2系統）──────────────────────────────────────────
# ①OEM倉庫ロット表（在庫管理シート・読み取り専用）②FBA賞味/消費期限在庫レポート
# （Seller Central UI限定＝SP-API非対応が確定済みのため CSV/TSV 取込）。
# 純ロジックは inventory_expiry.py（I/Oなし・単体テスト可）。ここは読み書きと描画のみ。
# FBA取込の格納先は発注レコードと同じ蓄積先スプシ（SNAPSHOT_SHEET_ID）の専用タブ。
# 追記専用（clear しない）＝過去の取込も履歴として残り、表示は最新の取込IDだけ。
_EXP_FBA_TAB = "🧊FBA賞味期限(取込)"
_EXP_FBA_MARK = "🧊 Inventory Pulse FBA賞味期限取込"
_EXP_FBA_HEADERS = ["取込ID", "取込日時", "ブランド", "SKU", "FNSKU", "ASIN",
                    "商品名", "数量", "賞味期限", "元ファイル"]
_EXP_FBA_LAST_COL = "J"
# _MASTER_SHEET は後段（発注レコード）で定義されるが、本セクションは _render_brand
# から先に呼ばれるため同じ env をここで読む（値は同一）。
_EXP_MASTER_SHEET = os.environ.get("SNAPSHOT_SHEET_ID", "")
_EXP_TINT = {"⚫期限切れ": "#e6e6e6", "🔴90日以内": "#ffe0e0", "🟠180日以内": "#fff1dc",
             "🟡1年以内": "#fffbd6", "🟢1年超": "", "❔期限不明": "#e3efff"}


def _dstr(v) -> str:
    return "" if v is None or (isinstance(v, float) and pd.isna(v)) else str(v)


@st.cache_data(ttl=600)
def _load_lots_live(brand_key: str) -> tuple[pd.DataFrame, list[str], str]:
    """OEMロット表を生値で読む（読み取り専用）。戻り値=(ロットDF, 列ズレ警告, タブ名)。"""
    import brands as brands_mod
    import inventory_expiry as ie
    from inventory_alert import resolve_title
    from inventory_snapshot import _token
    from sales30d import _a1, sheet_read

    brand = brands_mod.get_brand(brand_key)
    if not brand.lot_gid:
        raise RuntimeError("このブランドのロット表（brands.py lot_gid）が未設定")
    token = _token()
    title = resolve_title(token, _SRC_SHEET, brand.lot_gid)
    start = brand.lot_data_start_row
    hrow = start - 1
    head_rows = sheet_read(token, _SRC_SHEET, _a1(title, f"A{hrow}:Z{hrow}"))
    head = [str(v).strip() for v in (head_rows[0] if head_rows else [])]
    issues = []
    for idx, expect in (brand.lot_header_expect or {}).items():
        got = head[idx] if idx < len(head) else ""
        if expect not in got:
            issues.append(f"ロット表 列{idx} のヘッダが想定外（期待'{expect}'/実際'{got}'）"
                          "→列の挿入/削除の可能性。brands.py の lot_cols を実シートで再検証")
    rows = sheet_read(token, _SRC_SHEET, _a1(title, f"A{start}:Z"))
    return ie.lot_rows_to_frame(rows, brand.lot_cols, start), issues, title


def _fba_tab_exists(token: str) -> bool:
    from sales30d import _sheets_call
    meta = _sheets_call("GET", token, _EXP_MASTER_SHEET, "",
                        params={"fields": "sheets.properties.title"})
    return any(sh.get("properties", {}).get("title") == _EXP_FBA_TAB
               for sh in meta.get("sheets", []))


def _ensure_fba_tab(token: str, *, create: bool) -> bool:
    """取込タブの所有印＋ヘッダを検証する（発注レコードと同型）。

    create=False（読み取り経路）ではタブを作らず、無ければ False を返す
    （画面表示のたびに書き込みが走らないようにする。作成は初回保存時のみ）。
    """
    from inventory_alert import get_or_create_tab
    from sales30d import _a1, sheet_read, sheet_update
    if not _fba_tab_exists(token):
        if not create:
            return False
        get_or_create_tab(token, _EXP_MASTER_SHEET, _EXP_FBA_TAB)
    head = sheet_read(token, _EXP_MASTER_SHEET, _a1(_EXP_FBA_TAB, f"A1:{_EXP_FBA_LAST_COL}2"))
    a1 = str(head[0][0]).strip() if head and head[0] else ""
    if not a1:
        if not create:
            return False
        sheet_update(
            token, _EXP_MASTER_SHEET, _a1(_EXP_FBA_TAB, f"A1:{_EXP_FBA_LAST_COL}2"),
            [[f"{_EXP_FBA_MARK}（UIから追記・手編集禁止）"]
             + [""] * (len(_EXP_FBA_HEADERS) - 1), _EXP_FBA_HEADERS])
        return True
    if not a1.startswith(_EXP_FBA_MARK):
        raise RuntimeError(f"タブ '{_EXP_FBA_TAB}' のA1が所有印で始まらない"
                           "（人手タブの可能性）→書き込み中止")
    hdr = [str(v).strip() for v in (head[1] if len(head) >= 2 else [])]
    if hdr[:len(_EXP_FBA_HEADERS)] != _EXP_FBA_HEADERS:
        raise RuntimeError(f"タブ '{_EXP_FBA_TAB}' のヘッダが想定と不一致→書き込み中止"
                           f"（実際: {hdr[:len(_EXP_FBA_HEADERS)]}）")
    return True


@st.cache_data(ttl=60)
def _load_fba_import(brand_key: str) -> tuple[pd.DataFrame, str]:
    """最新の取込IDの行だけ返す。戻り値=(DF, 取込日時)。取込が無ければ空。

    Sheets の読み取りタイムアウト（Cloud Run 初回アクセスで発生実績あり）は
    1回だけ再試行する。読み取り専用なので再試行に副作用はない。
    """
    import requests
    from inventory_snapshot import _token
    from sales30d import _a1, sheet_read
    token = _token()
    for attempt in (1, 2):
        try:
            if not _ensure_fba_tab(token, create=False):
                return pd.DataFrame(), ""
            rows = sheet_read(token, _EXP_MASTER_SHEET,
                              _a1(_EXP_FBA_TAB, f"A3:{_EXP_FBA_LAST_COL}"))
            break
        except requests.exceptions.Timeout:
            if attempt == 2:
                raise
    recs = []
    for r in rows:
        def cell(i):
            return str(r[i]).strip() if i < len(r) else ""
        if not cell(0).isdigit() or cell(2) != brand_key:
            continue
        recs.append({name: cell(j) for j, name in enumerate(_EXP_FBA_HEADERS)})
    if not recs:
        return pd.DataFrame(), ""
    df = pd.DataFrame(recs)
    df["取込ID"] = pd.to_numeric(df["取込ID"], errors="coerce")
    latest = df["取込ID"].max()
    df = df[df["取込ID"] == latest].copy()
    df["数量"] = pd.to_numeric(df["数量"], errors="coerce").fillna(0)
    parsed = pd.to_datetime(df["賞味期限"], errors="coerce", format="mixed")
    df["賞味期限"] = [d.date() if not pd.isna(d) else None for d in parsed]
    return df, str(df["取込日時"].iloc[0])


def _append_fba_import(brand_key: str, parsed: pd.DataFrame, filename: str) -> int:
    """正規化済みレポートを1取込=1ID で追記する。件数を読み戻して verify。"""
    import urllib.parse
    from inventory_snapshot import _token
    from sales30d import _a1, _sheets_call, sheet_read
    token = _token()
    _ensure_fba_tab(token, create=True)
    cur = sheet_read(token, _EXP_MASTER_SHEET, _a1(_EXP_FBA_TAB, "A3:A"))
    ids = [int(str(v[0]).strip()) for v in cur if v and str(v[0]).strip().isdigit()]
    new_id = (max(ids) + 1) if ids else 1
    # _order_now は後段（発注レコード）で定義され、本関数は先に呼ばれ得るため自前で作る
    from datetime import datetime
    from inventory_alert import JST
    now = datetime.now(JST).strftime("%Y/%m/%d %H:%M JST")
    body = [[new_id, now, brand_key, r["SKU"], r["FNSKU"], r["ASIN"], r["商品名"],
             int(r["数量"]) if not pd.isna(r["数量"]) else 0,
             _dstr(r["賞味期限"]) or r["賞味期限(原文)"], filename]
            for _, r in parsed.iterrows()]
    suffix = ("/values/"
              + urllib.parse.quote(_a1(_EXP_FBA_TAB, f"A2:{_EXP_FBA_LAST_COL}"), safe="")
              + ":append")
    res = _sheets_call("POST", token, _EXP_MASTER_SHEET, suffix,
                       params={"valueInputOption": "RAW",
                               "insertDataOption": "INSERT_ROWS"},
                       body={"values": body})
    upd = res.get("updates", {})
    got = int(upd.get("updatedRows", 0) or 0)
    if got != len(body):
        raise RuntimeError(f"append の updatedRows={got} が送信行数 {len(body)} と不一致"
                           "→タブを直接確認してください")
    m = re.search(r"!A(\d+):[A-Z]+(\d+)", upd.get("updatedRange", ""))
    if not m:
        raise RuntimeError("append結果のレンジが解釈できない→タブを直接確認してください")
    r0, r1 = int(m.group(1)), int(m.group(2))
    if r1 - r0 + 1 != len(body):
        raise RuntimeError(f"append範囲 {r0}-{r1} が送信行数 {len(body)} と不一致")
    # ID重複ガード（発注レコードと同型・Codex P2）: 同時保存で同じ max+1 を計算した
    # 場合、自行範囲（updatedRange）だけを再採番して verify する。
    all_ids = [int(str(v[0]).strip())
               for v in sheet_read(token, _EXP_MASTER_SHEET, _a1(_EXP_FBA_TAB, "A3:A"))
               if v and str(v[0]).strip().isdigit()]
    if all_ids.count(new_id) > len(body):
        fixed = max(all_ids) + 1
        _sheets_call("POST", token, _EXP_MASTER_SHEET, "/values:batchUpdate",
                     body={"valueInputOption": "RAW",
                           "data": [{"range": _a1(_EXP_FBA_TAB, f"A{r0}:A{r1}"),
                                     "values": [[fixed]] * len(body)}]})
        print(f"[fba-expiry-import] ID重複を検知し 行{r0}-{r1} を ID{new_id}→{fixed} に再採番")
        new_id = fixed
    back = sheet_read(token, _EXP_MASTER_SHEET, _a1(_EXP_FBA_TAB, f"A{r0}:A{r1}"))
    n_back = sum(1 for v in back if v and str(v[0]).strip() == str(new_id))
    if n_back != len(body):
        raise RuntimeError(f"verify失敗: 行{r0}-{r1} の取込ID{new_id} が {n_back}行"
                           f"（期待 {len(body)}）")
    print(f"[fba-expiry-import] ID{new_id} {brand_key} {len(body)}行 file='{filename}'")
    return new_id


def _style_tiers(frame: pd.DataFrame):
    """段階列の値で行全体に薄い背景（優先度絵文字が主情報・色は補助）。"""
    def _row(row):
        css = _bg(_EXP_TINT.get(str(row.get("段階", "")), "")) \
            if _EXP_TINT.get(str(row.get("段階", ""))) else ""
        return [css] * len(row)
    show = frame.copy()
    for c in show.columns:
        if show[c].dtype == object and show[c].map(lambda v: hasattr(v, "year")).any():
            show[c] = show[c].map(_dstr)
    return _style_commas(show).apply(_row, axis=1)


def _render_expiry(today: pd.DataFrame, bkey: str) -> None:
    """④賞味期限リスク（OEMロット表＋FBA取込）。"""
    import inventory_expiry as ie
    from datetime import datetime
    from inventory_alert import JST

    st.subheader("④ 賞味期限リスク（OEM倉庫ロット表 ＋ FBA賞味/消費期限レポート）")
    if not (_SRC_SHEET and _UI_BRAND and bkey == _UI_BRAND):
        if bkey == _UI_BRAND or not _UI_BRAND:
            st.info("SALES_SHEET_ID / UI_BRAND が未設定のため賞味期限タブは無効です")
        return
    now_d = datetime.now(JST).date()

    with st.expander("判定パラメータ", expanded=False):
        p1, p2, p3, p4 = st.columns(4)
        buffer_days = int(p1.number_input(
            "売り切りバッファ（期限の何日前までに消化するか＝FBA納品条件の目安）",
            min_value=0, max_value=365, value=90, step=15, key=f"exp_buf_{bkey}"))
        # 既定OFF: 実シートの製造完了日はロット順と矛盾する行が複数あり（2026-09-03
        # 実査）、推定を既定で混ぜると誤った「期限切れ」を主指標に出してしまう。
        use_est = p2.checkbox("製造完了日から期限を推定する（実験的・要確認）", value=False,
                              key=f"exp_est_{bkey}")
        default_months = int(p3.number_input(
            "推定用の賞味期間（月・商品別実績が無い時）", min_value=3, max_value=60,
            value=ie.DEFAULT_SHELF_MONTHS, step=1, key=f"exp_months_{bkey}"))
        only_stock = p4.checkbox("在庫ありロットのみ", value=True, key=f"exp_stock_{bkey}")

    # ── ①OEMロット表 ──
    try:
        lots, issues, lot_title = _load_lots_live(bkey)
    except Exception as e:  # noqa: BLE001 — fail-loud
        st.error(f"ロット表の読み込みに失敗: {_err(e)}")
        lots, issues, lot_title = pd.DataFrame(), [], ""
    for issue in issues:
        st.warning(f"列ズレの可能性: {issue}")

    # 日販＝シート販売数(総)÷30（v2の30日販売数。bot日販列が全SKU未記録のため）。
    # 先行消化＝FBA在庫＋ココ在庫（OEMロットより先に売れる在庫）。
    rate, ahead = {}, {}
    if not today.empty and "ASIN" in today.columns:
        s = pd.to_numeric(today.get("シート販売数(総)"), errors="coerce").fillna(0)
        fba = pd.to_numeric(today.get("FBA在庫"), errors="coerce").fillna(0)
        coco = pd.to_numeric(today.get("ココ在庫"), errors="coerce").fillna(0)
        for a, v, f, c in zip(today["ASIN"].astype(str), s, fba, coco):
            if a and a != "nan":
                rate[a] = float(v) / 30.0
                ahead[a] = float(f) + float(c)

    if not lots.empty:
        shelf = ie.shelf_life_by_product(lots)
        if use_est:   # 推定を使う時だけ、その根拠（製造完了日）の矛盾を警告
            in_stock = set(lots.loc[lots["在庫(個)"] > 0, "No"].astype(str))
            for w in ie.lot_order_warnings(lots, only_nos=in_stock):
                st.warning(w)
        if only_stock:
            lots = lots[lots["在庫(個)"] > 0]
        lots = ie.enrich_lots(lots, now_d, shelf_months=shelf,
                              default_months=default_months, use_estimate=use_est)
        lots = ie.fifo_excess(lots, now_d, daily_rate=rate, ahead_qty=ahead,
                              buffer_days=buffer_days)
        lots["_o"] = lots["段階"].map(ie.TIER_ORDER)
        lots = lots.sort_values(["_o", "残日数", "商品", "行"], na_position="last")

    # ── ②FBA取込（最新） ──
    fba_saved, fba_when = pd.DataFrame(), ""
    fba_persist = bool(_EXP_MASTER_SHEET) and _UI_BRAND in ("", "labo")
    if fba_persist:
        try:
            fba_saved, fba_when = _load_fba_import(bkey)
        except Exception as e:  # noqa: BLE001
            st.error(f"FBA取込タブの読み込みに失敗: {_err(e)}")
    if not fba_saved.empty:
        fba_saved = ie.enrich_fba(fba_saved, now_d)

    # ── サマリ（判断材料ファースト） ──
    def _qty_in(frame, tiers):
        if frame.empty or "段階" not in frame.columns:
            return 0
        col = "在庫(個)" if "在庫(個)" in frame.columns else "数量"
        return int(frame.loc[frame["段階"].isin(tiers), col].sum())
    urgent = (ie.TIER_EXPIRED, ie.TIER_90)
    m1, m2, m3, m4 = st.columns(4)
    m1.metric("⚫/🔴 期限切れ・90日以内（個）",
              f"{_qty_in(lots, urgent) + _qty_in(fba_saved, urgent):,}")
    m2.metric("🟠 180日以内（個）",
              f"{_qty_in(lots, (ie.TIER_180,)) + _qty_in(fba_saved, (ie.TIER_180,)):,}")
    excess = (pd.to_numeric(lots.get("消化不能見込み"), errors="coerce").fillna(0).sum()
              if not lots.empty else 0)
    m3.metric("消化不能見込み（OEM・個）", f"{int(excess):,}")
    m4.metric("❔ 期限不明（OEM在庫・個）", f"{_qty_in(lots, (ie.TIER_UNKNOWN,)):,}")

    t_oem, t_fba, t_sum = st.tabs(["🏭 OEM倉庫ロット", "📦 FBA（レポート取込）",
                                   "📋 商品別サマリ"])

    with t_oem:
        if lots.empty:
            st.info("ロット表から在庫ありロットを読めませんでした")
        else:
            st.caption(
                f"読み取り元: 在庫管理シート『{lot_title}』（読み取り専用・更新はOEM側）。"
                "賞味期限は月粒度のため月初扱い（安全側）。"
                "消化不能見込み＝ASIN単位のFIFO（FBA在庫＋ココ在庫を先に消化）で、"
                f"期限の{buffer_days}日前までに 日販（シート販売数(総)÷30）で売り切れない数。"
                "期限根拠『推定』は 製造完了日＋賞味期間 で、確定値ではありません。")
            cols = ["段階", "商品", "サイズ", "No", "ロット", "在庫(個)", "賞味期限(原文)",
                    "期限", "期限根拠", "残日数", "製造完了日", "消化期限", "売り切り予定日",
                    "消化不能見込み", "ASIN", "行"]
            view = lots[[c for c in cols if c in lots.columns]]
            st.dataframe(_style_tiers(view), use_container_width=True, hide_index=True,
                         column_config=_pin_cols(["段階", "商品", "サイズ"]),
                         height=min(600, 60 + 36 * len(view)))
            unk = lots[lots["段階"] == ie.TIER_UNKNOWN]
            if not unk.empty:
                with st.expander(f"❔ 期限不明ロット {len(unk)}件 "
                                 f"{int(unk['在庫(個)'].sum()):,}個 → OEMに賞味期限/製造完了日の"
                                 "入力を依頼する一覧"):
                    ask = unk.groupby(["商品", "No", "ロット"], as_index=False)["在庫(個)"].sum()
                    st.dataframe(_style_commas(ask), use_container_width=True,
                                 hide_index=True)
            bad_asin = lots[(lots["ASIN"] == "") & (lots["在庫(個)"] > 0)]
            if not bad_asin.empty:
                st.caption(f"ASINなし（楽天用など）{len(bad_asin)}行は日販が引けないため"
                           "消化見込みを出していません。")

    with t_fba:
        st.caption("Seller Central『賞味/消費期限在庫レポート』（フルフィルメント＞在庫）を"
                   "CSV/TSVでダウンロードして取り込む。SP-APIに対応レポート型が無いため"
                   "手動取込のみ。列名はヘッダの部分一致で自動判定。")
        up = st.file_uploader("レポートファイル（.csv / .tsv / .txt）",
                              type=["csv", "tsv", "txt"], key=f"exp_up_{bkey}")
        if up is not None:
            parsed, headers, perr = ie.parse_fba_report(up.getvalue(), up.name)
            for msg in perr:
                st.warning(msg)
            if headers and parsed.empty:
                st.caption("検出したヘッダ: " + " | ".join(headers))
            if not parsed.empty:
                prev = ie.enrich_fba(parsed, now_d)
                prev["_o"] = prev["段階"].map(ie.TIER_ORDER)
                prev = prev.sort_values(["_o", "残日数"], na_position="last")
                st.write(f"読み取り {len(prev)}行 ／ 数量計 {int(prev['数量'].sum()):,}")
                st.dataframe(_style_tiers(prev.drop(columns=["_o"])),
                             use_container_width=True, hide_index=True,
                             height=min(480, 60 + 36 * len(prev)))
                if fba_persist:
                    if st.button("この取込を保存（蓄積先スプシに追記）",
                                 key=f"exp_save_{bkey}"):
                        try:
                            iid = _append_fba_import(bkey, parsed, up.name)
                        except Exception as e:  # noqa: BLE001 — fail-closed
                            st.error("保存に失敗（部分的に追記された可能性あり。"
                                     "再保存の前にタブ『🧊FBA賞味期限(取込)』を直接"
                                     f"確認してください）: {_err(e)}")
                        else:
                            _load_fba_import.clear()
                            st.session_state["exp_saved_msg"] = \
                                f"取込ID {iid} として {len(parsed)} 行を保存しました"
                            st.rerun()
                else:
                    st.info("SNAPSHOT_SHEET_ID 未設定のため、この環境では保存せず表示のみ")
        if st.session_state.get("exp_saved_msg"):
            st.success(st.session_state.pop("exp_saved_msg"))
        if not fba_saved.empty:
            st.markdown(f"**保存済みの最新取込**（{fba_when}・{len(fba_saved)}行）")
            fs = fba_saved.copy()
            fs["_o"] = fs["段階"].map(ie.TIER_ORDER)
            fs = fs.sort_values(["_o", "残日数"], na_position="last")
            st.dataframe(_style_tiers(fs[["段階", "SKU", "商品名", "ASIN", "FNSKU", "数量",
                                          "賞味期限", "残日数"]]),
                         use_container_width=True, hide_index=True,
                         height=min(480, 60 + 36 * len(fs)))
        elif fba_persist:
            st.info("保存済みの取込はまだありません")

    with t_sum:
        if lots.empty and fba_saved.empty:
            st.info("表示できるデータがありません")
        else:
            parts = []
            if not lots.empty:
                g = lots.groupby(["商品", "サイズ", "ASIN"], as_index=False).agg(
                    OEM在庫=("在庫(個)", "sum"),
                    OEM最短期限=("期限", lambda s: min([e for e in s if e is not None],
                                                       default=None)),
                    OEM期限不明=("在庫(個)", lambda s: float(
                        s[lots.loc[s.index, "段階"] == ie.TIER_UNKNOWN].sum())),
                    消化不能見込み=("消化不能見込み",
                                lambda s: float(pd.to_numeric(s, errors="coerce").fillna(0).sum())),
                )
                parts.append(g)
            summ = parts[0] if parts else pd.DataFrame(columns=["商品", "サイズ", "ASIN"])
            if not fba_saved.empty:
                f = fba_saved.groupby("ASIN", as_index=False).agg(
                    FBA数量=("数量", "sum"),
                    FBA最短期限=("賞味期限", lambda s: min([e for e in s if e is not None],
                                                         default=None)))
                summ = summ.merge(f, on="ASIN", how="outer") if not summ.empty else f
                # FBAのみのASINは商品名/サイズをスナップショットから補う
                if not today.empty and "ASIN" in today.columns:
                    look = today.drop_duplicates("ASIN").set_index(today["ASIN"].astype(str))
                    for c in ("商品", "サイズ"):
                        src = "商品名" if c == "商品" else "サイズ"
                        if c not in summ.columns:
                            summ[c] = None
                        miss = summ[c].isna() | (summ[c].astype(str) == "")
                        summ.loc[miss, c] = summ.loc[miss, "ASIN"].map(
                            look[src] if src in look.columns else {})
            def _days(e):
                return (e - now_d).days if e is not None and not pd.isna(e) else None
            summ["最短残日数"] = [
                min([d for d in (_days(r.get("OEM最短期限")), _days(r.get("FBA最短期限")))
                     if d is not None], default=None)
                for _, r in summ.iterrows()]
            summ["段階"] = [ie.tier_of(d) for d in summ["最短残日数"]]

            def _action(r):
                d = r["最短残日数"]
                ex = float(r.get("消化不能見込み") or 0)
                unk = float(r.get("OEM期限不明") or 0)
                if d is not None and d < 0:
                    return "廃棄/販売停止の判断（期限切れ）"
                if ex > 0:
                    return f"消化不能 {int(ex):,}個 → 販促で消化 or 廃棄前提で発注抑制"
                if d is not None and d <= buffer_days:
                    return "FBA納品不可ライン → ココ/自社発送で消化"
                if d is not None and d <= 180:
                    return "早期にFBA納品・値引き施策で回転を上げる"
                if unk > 0 and d is None:
                    return f"期限不明 {int(unk):,}個 → OEMに期限入力を依頼"
                return ""
            summ["次のアクション"] = [_action(r) for _, r in summ.iterrows()]
            summ["_o"] = summ["段階"].map(ie.TIER_ORDER)
            summ = summ.sort_values(["_o", "最短残日数"], na_position="last")
            order = ["段階", "商品", "サイズ", "ASIN", "OEM在庫", "OEM最短期限",
                     "FBA数量", "FBA最短期限", "最短残日数", "消化不能見込み",
                     "OEM期限不明", "次のアクション"]
            view = summ[[c for c in order if c in summ.columns]]
            st.dataframe(_style_tiers(view), use_container_width=True, hide_index=True,
                         column_config=_pin_cols(["段階", "商品", "サイズ"]),
                         height=min(600, 60 + 36 * len(view)))
            st.caption("最短残日数＝OEM/FBAの最も早い期限までの日数。段階は最短残日数で判定。"
                       "『次のアクション』は閾値ベースの機械的提案で、最終判断は人が行う。")


# ── ⑤ FBA納品振り分け（担当要望 2026-12・計算は fba_allocation.py に分離）────────
# 在庫・販売はフォーマットv2のライブ値（②と同じ読み取り）。束ね方とバラ換算は
# 🧩SKUマスタdraft（inventory_alert.load_sku_master が正本）。本セクションからの
# 書き込みは無い（納品予定数の入力は画面内のみ・保存しない）。
# 納品中の数量は SP-API のFBA在庫サマリ（monitor.get_fba_inventory）から取り、
# 受領されると自動で消える。SP-API の認証が無い環境では手入力に切り替える。
@st.cache_data(ttl=600)
def _load_alloc_master() -> dict:
    from inventory_alert import load_sku_master
    from inventory_snapshot import _token
    return load_sku_master(_token())


@st.cache_data(ttl=600)
def _load_fba_inbound(account: str) -> dict:
    """{ASIN: 納品中の数}。認証の有無は呼び出し側で見る（None をキャッシュしない）。

    account（認証の節名）はキャッシュキー用。別口座の結果を使い回さない。"""
    from monitor import get_fba_inventory
    from sales30d import lwa_token
    _, detail = get_fba_inventory(lwa_token())
    if not detail:   # get_fba_inventory は失敗を空で返す＝0扱いにせず失敗として扱う
        raise RuntimeError("FBA在庫サマリが0件（SP-API応答なし）")
    return {a: d.get("inbound", 0) for a, d in detail.items()}


_SPAPI_HOSTS = {"fe": "sellingpartnerapi-fe.amazon.com",
                "na": "sellingpartnerapi-na.amazon.com",
                "eu": "sellingpartnerapi-eu.amazon.com"}


def _spapi_env_from_toml() -> None:
    """SP-API 認証を共通シークレットファイルから環境変数へ載せる（未設定時のみ）。

    認証情報を別シークレットへ複製しない（LWA 秘密鍵は180日で失効＝更新箇所を
    増やさない）。会社の取り違え防止のため、節名は SPAPI_TOML_SECTION で必ず
    明示させる（既定値を持たない）。値はログ・画面に出さない。
    """
    path = os.environ.get("PULSE_SECRETS_TOML", "")
    section = os.environ.get("SPAPI_TOML_SECTION", "")
    if not (path and section):
        return   # ファイル指定なし＝環境変数の SPAPI_* をそのまま使う（GHA・ローカル）
    # 指定があれば必ず同じ節の5値で上書きする（環境に残った別口座の値と混ぜない）
    import tomllib
    raw = Path(path).read_bytes().decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
    sec = tomllib.loads(raw).get(section)
    if not isinstance(sec, dict):
        raise RuntimeError("SP-API 設定の節が見つかりません")
    host = _SPAPI_HOSTS.get(str(sec.get("region", "")).lower())
    need = {"SPAPI_REFRESH_TOKEN": sec.get("refresh_token"),
            "SPAPI_LWA_CLIENT_ID": sec.get("lwa_client_id"),
            "SPAPI_LWA_CLIENT_SECRET": sec.get("lwa_client_secret"),
            "SPAPI_MARKETPLACE_ID": sec.get("marketplace_id"),
            "SPAPI_HOST": host}
    if not all(need.values()):
        raise RuntimeError("SP-API 設定に不足があります")
    os.environ.update({k: str(v) for k, v in need.items()})


def _alloc_fmt(frame: pd.DataFrame, month_cols, int_cols):
    fmt = {c: "{:.2f}" for c in month_cols if c in frame.columns}
    fmt.update({c: "{:,.0f}" for c in int_cols if c in frame.columns})
    return frame.style.format(fmt, na_rep="")


def _render_fba_alloc(bkey: str) -> None:
    import fba_allocation as fa

    st.subheader("⑤ FBA納品振り分け（在庫月数の判定 → 納品予定数の振り分け）")
    if not (_SRC_SHEET and _UI_BRAND and bkey == _UI_BRAND):
        st.info("SALES_SHEET_ID / UI_BRAND が未設定のため、この環境では無効です")
        return
    try:
        v2, issues = _load_v2_live(bkey)
        master = _load_alloc_master() if bkey == "labo" else {}
    except Exception as e:  # noqa: BLE001 — fail-loud: 誤った在庫で計算しない
        st.error(f"在庫データの読み込みに失敗しました: {_err(e)}")
        return
    if issues:
        st.error("列ズレの可能性があるため計算を止めています: " + " ／ ".join(issues))
        return
    need_cols = ["商品名", "サイズ", "ASIN", "SKU", "FBA在庫", "ココ在庫",
                 "シート販売数(Amazon)"]
    missing = [c for c in need_cols if c not in v2.columns]
    if missing:
        st.error("必要な列が見つかりません: " + "・".join(missing))
        return

    src = v2.copy()
    if "SKU全体コメント" in src.columns:   # 在庫アラートbotと同じく終売SKUは対象外
        src = src[~src["SKU全体コメント"].astype(str).str.contains("終売", na=False)]
    for c in ("FBA在庫", "ココ在庫", "シート販売数(Amazon)"):
        src[c] = pd.to_numeric(src[c], errors="coerce")
    src = src.reset_index(drop=True)
    dup_sku = src["SKU"][src["SKU"].duplicated()].unique().tolist()
    if dup_sku:   # 重複行をそのまま配ると在庫・販売を二重に数える
        st.error("同じSKUが複数行あるため計算を止めています: " + "・".join(dup_sku[:10]))
        return

    # ── 設定 ──
    with st.expander("⚙️ 判定と目標の設定", expanded=False):
        s1, s2, s3, s4 = st.columns(4)
        need_m = s1.number_input("判定しきい値（ヶ月）", 0.5, 12.0, fa.NEED_MONTHS, 0.1,
                                 key=f"al_need_{bkey}")
        lo = s2.number_input("目標幅の下限（ヶ月）", 0.5, 24.0, fa.TARGET_LO, 0.1,
                             key=f"al_lo_{bkey}")
        hi = s3.number_input("目標幅の上限（ヶ月）", 0.5, 24.0, fa.TARGET_HI, 0.1,
                             key=f"al_hi_{bkey}")
        unit = s4.selectbox("納品数の丸め単位", [1, 5, 10], index=2, key=f"al_unit_{bkey}")
    if hi < lo:
        st.error("目標幅の上限が下限より小さくなっています")
        return

    # ── 納品中 ──
    inbound_auto: dict | None = None
    _manual_msg = ("下の表の『納品中』に手入力してください（未入力のままだと、"
                   "納品済みの商品にも『在庫納品必要』が出ます）。")
    try:
        _spapi_env_from_toml()
    except Exception as e:  # noqa: BLE001 — 設定不備は手入力に倒す（文面は固定＋型名）
        st.warning(f"SP-API 設定を読めませんでした（{type(e).__name__}）。" + _manual_msg)
    if not os.environ.get("SPAPI_REFRESH_TOKEN"):
        st.warning("納品中の数量を自動取得できない環境です。" + _manual_msg)
    else:
        try:
            inbound_auto = _load_fba_inbound(
                os.environ.get("SPAPI_TOML_SECTION", "env"))
            # 別会社の口座を読んでいないかの検査: シートのASINの過半がFBA在庫サマリに
            # 無ければ採用しない（多社化の取り違えは静かに他社の数字を見せる）。
            sheet_asins = {a.strip() for a in src["ASIN"].astype(str)
                           if a.strip() and a.strip().lower() != "nan"}
            hit = len(sheet_asins & set(inbound_auto))
            if sheet_asins and hit < len(sheet_asins) * 0.5:
                inbound_auto = None
                st.error("SP-API の出品者口座がこのシートと一致しません"
                         f"（ASIN一致 {hit}/{len(sheet_asins)}）。" + _manual_msg)
        except Exception as e:  # noqa: BLE001 — 認証系の例外文は画面に出さない（型名のみ）
            st.warning("納品中の数量の自動取得に失敗しました"
                       f"（{type(e).__name__}）。" + _manual_msg)
    src["納品中"] = 0.0
    if inbound_auto is not None:
        asins = src["ASIN"].astype(str)
        dup = asins[asins.duplicated(keep=False) & asins.ne("")]
        for i, a in enumerate(asins):
            if a and a not in set(dup):
                src.at[i, "納品中"] = float(inbound_auto.get(a, 0) or 0)
        st.caption("納品中 = Amazonの在庫サマリの『納品作業中＋輸送中＋受領中』の合計"
                   "（納品プランを作成した時点から数え、受領が済むと消えます）。")
        if not dup.empty:   # ASIN単位の値をどの行に付けるか決められない＝付けない
            st.warning("同じASINが複数行にあるため、納品中を反映していない行があります: "
                       + "・".join(sorted(set(dup))))
    else:
        with st.expander("✏️ 納品中の数量を入力（SKUの個数・保存されません）"):
            ed = st.data_editor(
                src[["SKU", "商品名", "サイズ", "FBA在庫", "納品中"]], hide_index=True,
                key=f"al_inb_{bkey}", num_rows="fixed",
                disabled=["SKU", "商品名", "サイズ", "FBA在庫"],
                column_config={"納品中": st.column_config.NumberColumn(
                    min_value=0, step=1, format="%d")})
            src["納品中"] = pd.to_numeric(ed["納品中"], errors="coerce").fillna(0).values

    def _n(v):
        return 0.0 if pd.isna(v) else float(v)

    skus = [fa.Sku(sku=str(r["SKU"]), product=str(r["商品名"]), size=str(r["サイズ"]),
                   asin=str(r["ASIN"]), fba=_n(r["FBA在庫"]), inbound=_n(r["納品中"]),
                   warehouse=_n(r["ココ在庫"]),
                   sales30=None if pd.isna(r["シート販売数(Amazon)"])
                   else float(r["シート販売数(Amazon)"]))
            for _, r in src.iterrows()]
    products = fa.group_skus(skus, master)
    for p in products:   # 専用製造品は同名の通常品と見分けられるようサイズを添える
        if p.dedicated:
            p.name = f"{p.name}（{p.skus[0].size}・専用）"
    cap = (lo + hi) / 2

    # ── 判定（全商品）──
    rows = []
    for p in products:
        short = p.short_skus(need_m)
        tm = p.total_months()
        memo = []
        if tm is not None and tm < need_m:
            memo.append("倉庫を含めても不足＝製造発注を確認")
        if any(s.sells and s.have <= 0 for s in p.skus):
            memo.append("欠品中のSKUあり（販売実績が少なく出ている可能性）")
        if any(s.mult_guessed for s in p.skus) and len(p.skus) > 1:
            memo.append("セットの入数をサイズ表記から推定（SKUマスタ未登録）")
        if p.dedicated:
            memo.append("専用製造品（他サイズと融通しない）")
        if p.blocked:
            memo.append(p.blocked)
        rows.append({
            "_key": p.key, "判定": p.status(need_m), "商品名": p.name,
            "SKU数": len(p.skus), "最小在庫月数": p.min_months(),
            f"{need_m:g}ヶ月未満のサイズ": "・".join(s.size for s in short),
            "全体在庫月数(FBA+倉庫)": tm,
            "倉庫在庫(バラ換算)": p.warehouse_units(),
            "推奨納品数(バラ換算)": p.need_units(cap) if short else None,
            "注記": " ／ ".join(memo)})
    judge = pd.DataFrame(rows)
    order = {fa.NEED_LABEL: 0, fa.UNKNOWN_LABEL: 1, fa.OK_LABEL: 2}
    judge = judge.sort_values(["判定", "最小在庫月数"], key=lambda s: (
        s.map(order) if s.name == "判定" else s), na_position="last")
    n_need = int((judge["判定"] == fa.NEED_LABEL).sum())
    c1, c2, c3 = st.columns(3)
    c1.metric("🔴 在庫納品必要", n_need)
    c2.metric("✅ 納品不要", int((judge["判定"] == fa.OK_LABEL).sum()))
    c3.metric("⚪ 判定不可", int((judge["判定"] == fa.UNKNOWN_LABEL).sum()))
    jview = judge.drop(columns=["_key"])
    jsty = _alloc_fmt(jview, ["最小在庫月数", "全体在庫月数(FBA+倉庫)"],
                      ["SKU数", "倉庫在庫(バラ換算)", "推奨納品数(バラ換算)"])
    jsty = _cellmap(jsty, lambda v: _bg("#ffe0e0", "font-weight:600")
                    if v == fa.NEED_LABEL else "", ["判定"])
    st.dataframe(jsty, use_container_width=True, hide_index=True,
                 column_config=_pin_cols(["判定", "商品名"]),
                 height=min(600, 60 + 36 * max(1, len(jview))))
    st.caption(
        f"在庫月数 =（FBA在庫＋納品中）÷ 直近30日のAmazon販売数。いずれかのサイズが"
        f" {need_m:g}ヶ月未満なら商品全体を『在庫納品必要』とします。"
        f"推奨納品数 = 全サイズを {cap:.1f}ヶ月まで埋めるのに要る数（バラ換算）。"
        "FBA在庫・販売数は在庫管理シートのライブ値（10分キャッシュ）。"
        "在庫アラートbotのFBA納品推奨（目標45日）とは別の計算です。")

    if n_need == 0:
        st.success("在庫納品が必要な商品はありません")
    else:
        _alloc_need_section(fa, judge, products, bkey, need_m, lo, hi, unit)
    st.divider()
    _alloc_pick_section(fa, products, bkey, lo, hi, unit)


def _alloc_pick_section(fa, products, bkey: str, lo: float, hi: float, unit) -> None:
    """判定に関係なく、選んだ1商品へ納品予定数を振り分ける（新商品の製造元直送など）。

    倉庫在庫とは照合しない（直送は倉庫を通らない）。30日販売は上書きできる
    （発売前・発売直後は実績が無い／少ないため想定数を入れる）。元の Sku は書き換えない。
    """
    import dataclasses

    st.markdown("**商品を選んで振り分け（新商品の直送など・判定に関係なく計算）**")
    st.caption("『納品不要』の商品や新商品でも、納品予定数を入れて振り分けを計算できます。"
               "倉庫在庫とは照合しません。入力は保存されません。")
    labels: dict[str, object] = {}
    for q in products:   # 同名の商品（束ね方が違う等）は先頭SKUを添えて区別する
        lab = q.name if q.name not in labels else f"{q.name}（{q.skus[0].sku}）"
        while lab in labels:
            lab += "′"
        labels[lab] = q
    pick = st.selectbox("商品", sorted(labels), index=None, placeholder="商品を選択",
                        key=f"al_pick_{bkey}")
    if pick is None or pick not in labels:
        return
    p0 = labels[pick]
    if p0.blocked:
        st.error(p0.blocked)
        return
    n = st.number_input("納品予定数（バラ換算の総数）", 0, 10_000_000, 0, 10,
                        key=f"al_pickn_{bkey}_{p0.key}")
    base = pd.DataFrame([{
        "サイズ": s.size, "SKU": s.sku, "バラ換算(1個あたり)": s.mult,
        "FBA在庫": s.fba, "納品中": s.inbound, "30日販売": float(s.sales30 or 0)}
        for s in p0.skus])
    ed = st.data_editor(
        base, hide_index=True, num_rows="fixed", key=f"al_picks_{bkey}_{p0.key}",
        disabled=[c for c in base.columns if c != "30日販売"],
        column_config={
            "FBA在庫": st.column_config.NumberColumn(format="%d"),
            "納品中": st.column_config.NumberColumn(format="%d"),
            "30日販売": st.column_config.NumberColumn(min_value=0, step=1, format="%d")})
    st.caption("『30日販売』は書き換えできます。販売実績がまだ無い新商品は、"
               "見込みの月間販売数を入れてください（0のサイズには配りません）。")
    sales = dict(zip(ed["SKU"].astype(str),   # 行順に頼らずSKUで対応付ける
                     pd.to_numeric(ed["30日販売"], errors="coerce").fillna(0)))
    p = fa.Product(key=p0.key, name=p0.name, dedicated=p0.dedicated,
                   skus=[dataclasses.replace(s, sales30=float(sales.get(s.sku, 0)), ship=0)
                         for s in p0.skus])
    if not any(s.sells for s in p.skus):
        st.info("30日販売がすべて0です。見込みの販売数を入力してください。")
        return
    if n <= 0:
        st.info("納品予定数を入力すると、振り分け結果が出ます。")
        return
    _alloc_result_table(fa, [(p, int(n))], lo, hi, unit, check_wh=False)


def _alloc_need_section(fa, judge, products, bkey: str, need_m, lo, hi, unit) -> None:
    # ── 納品予定数の入力（在庫納品必要の商品のみ）──
    st.markdown("**納品予定数を入力（バラ換算の総数・保存されません）**")
    inp = judge[judge["判定"] == fa.NEED_LABEL][
        ["_key", "商品名", "最小在庫月数", "倉庫在庫(バラ換算)", "推奨納品数(バラ換算)"]].copy()
    # 初期値 = 推奨納品数と倉庫在庫の小さい方（今すぐ出せる範囲の推奨）
    inp["納品予定数"] = inp[["推奨納品数(バラ換算)", "倉庫在庫(バラ換算)"]].min(
        axis=1).fillna(0).clip(lower=0).astype(int)
    edited = st.data_editor(
        inp, hide_index=True, num_rows="fixed",
        key=f"al_plan_{bkey}_{need_m}_{lo}_{hi}",
        disabled=[c for c in inp.columns if c != "納品予定数"],
        column_config={
            "_key": None,
            "最小在庫月数": st.column_config.NumberColumn(format="%.2f"),
            "納品予定数": st.column_config.NumberColumn(min_value=0, step=1, format="%d"),
        },
        height=min(480, 60 + 36 * max(1, len(inp))))
    st.caption("初期値は、推奨納品数と倉庫在庫のうち少ない方です。"
               "2個セットを1つ送るとバラ2個分を使う数え方です。")
    plan = {k: int(v) if not pd.isna(v) else 0
            for k, v in zip(edited["_key"], edited["納品予定数"])}

    by_key = {p.key: p for p in products}
    _alloc_result_table(fa, [(by_key[k], plan.get(k, 0)) for k in inp["_key"]],
                        lo, hi, unit, check_wh=True)


def _alloc_result_table(fa, items, lo: float, hi: float, unit, *, check_wh: bool) -> None:
    """振り分け結果の表。items = [(Product, 納品予定数)]。check_wh=倉庫在庫超過を警告。"""
    out, warns = [], []
    for p, n in items:
        res = fa.allocate(p, n, lo=lo, hi=hi, unit=int(unit))
        if check_wh and n > p.warehouse_units():
            warns.append(f"{p.name}: 納品予定数 {n:,} が倉庫在庫 "
                         f"{p.warehouse_units():,.0f}（バラ換算）を超えています")
        for s in p.skus:
            after = s.months(s.ship)
            out.append({
                "商品名": p.name, "振り分け先": s.size, "SKU": s.sku,
                "FBA在庫": s.fba, "納品中": s.inbound, "30日販売": s.sales30,
                "現在の在庫月数": s.months(), "納品数": s.ship,
                "バラ換算": s.ship * s.mult, "納品後の在庫月数": after,
                "目標幅": fa.band_label(after, lo, hi) if s.sells else "販売なし",
                "注記": ""})
        out.append({"商品名": p.name, "振り分け先": "倉庫保管", "SKU": "",
                    "バラ換算": res["warehouse_units"],
                    "注記": " ／ ".join(res["notes"])})
    for w in warns:
        st.warning(w)
    res_df = pd.DataFrame(out)
    rsty = _alloc_fmt(res_df, ["現在の在庫月数", "納品後の在庫月数"],
                      ["FBA在庫", "納品中", "30日販売", "納品数", "バラ換算"])
    rsty = _apply_product_bands(rsty, res_df)

    def _band(v):
        return (_bg("#d9f0dd") if v == "幅内"
                else _bg("#fff1dc") if v in ("幅に未達", "幅より多い") else "")
    rsty = _cellmap(rsty, _band, ["目標幅"])
    st.dataframe(rsty, use_container_width=True, hide_index=True,
                 column_config=_pin_cols(["商品名", "振り分け先"]),
                 height=min(700, 60 + 36 * max(1, len(res_df))))
    st.caption(
        f"納品後の在庫月数が {lo:g}〜{hi:g}ヶ月に揃うよう、在庫月数の少ないサイズから"
        "配ります。すでに目標より多いサイズには配りません（『幅より多い』）。"
        f"納品数は {unit} 個単位に丸め、目標幅から外れる場合だけ1個単位にします。"
        "配り切れない分と端数は『倉庫保管』の行に出ます。"
        "セットの納品数は、倉庫でのセット組みが必要な数を含みます"
        "（サイズ別の倉庫在庫とは照合していません）。")

df = load()
if df.empty:
    st.warning(f"スナップショットがまだ無い（{_ROOT}）")
    st.stop()

# 日付は書き込み側（inventory_snapshot.py）が常に %Y-%m-%d で出すため辞書順=時系列。
if st.sidebar.button("🔄 最新データに更新"):
    load.clear()
    _load_v2_live.clear()
    _load_alloc_master.clear()
    _load_fba_inbound.clear()
    st.rerun()

# 会社別アプリ分離（2026-08-17 滝谷さん指示）: サードナレッジ/ナチュレ/ディアスリーは
# 別法人のため、1つのUIにブランドタブで同居させない。UI_BRAND を設定した
# サービスはそのブランド専用アプリになる（横展開時はサービスを会社ごとに分けて
# それぞれ別の UI_TOKEN を発行する）。未設定はローカル開発用の全ブランド表示。
_UI_BRAND = os.environ.get("UI_BRAND", "").strip()
present = set(df["ブランド"].unique())
if _UI_BRAND:
    st.title(f"📦 Inventory Pulse — {_BRAND_LABEL.get(_UI_BRAND, _UI_BRAND)}")
    if _UI_BRAND not in present:
        st.warning("このブランドのスナップショット蓄積はまだありません")
        st.stop()
    _render_brand(df[df["ブランド"] == _UI_BRAND], _UI_BRAND)
else:
    st.title("📦 Inventory Pulse（全ブランド・開発用）")
    tab_keys = _BRAND_ORDER + sorted(present - set(_BRAND_ORDER))
    tabs = st.tabs([_BRAND_LABEL.get(k, k) for k in tab_keys])
    for tab, bkey in zip(tabs, tab_keys):
        with tab:
            if bkey not in present:
                st.info("このブランドのスナップショット蓄積は未開始です"
                        "（Cloud Run Job 有効化で自動的に表示されます）")
                continue
            _render_brand(df[df["ブランド"] == bkey], bkey)


# ── Phase4a: SKU別 発注LT の手入力（🧩SKUマスタdraft へ書き戻し）─────────────
# 本画面で唯一の書き込み経路。対象は LT(日) 列（G列）1列のみ。
# 書き込みは fail-closed（例外は画面に出して止める・握りつぶさない）。
# 手順は load → 楽観ロック（SKU列再読で行ズレ検知）→ 変更セルのみ update → 読み戻し verify。
# 変更前後の値は stdout（Cloud Run ログ）に残す＝復元用の記録。
_MASTER_SHEET = os.environ.get("SNAPSHOT_SHEET_ID", "")
_MASTER_TAB = "🧩SKUマスタdraft"
_MASTER_START_ROW = 4          # データ開始行（inventory_alert.load_sku_master と同じ）
_LT_COL_LETTER = "G"           # LT(日)
_LT_MIN, _LT_MAX = 30, 365


@st.cache_data(ttl=60)
def _load_master() -> pd.DataFrame:
    from sales30d import _a1, sheet_read
    from inventory_snapshot import _token
    rows = sheet_read(_token(), _MASTER_SHEET, _a1(_MASTER_TAB, "A4:K"))
    recs = []
    for i, r in enumerate(rows):
        def cell(idx):
            return str(r[idx]).strip() if idx < len(r) else ""
        if not cell(3):
            continue
        lt = pd.to_numeric(cell(6), errors="coerce")
        recs.append({"行": _MASTER_START_ROW + i, "商品名": cell(0), "サイズ": cell(1),
                     "SKU": cell(3), "発注先": cell(4),
                     "LT(日)": None if pd.isna(lt) else int(lt), "LT根拠": cell(10)})
    return pd.DataFrame(recs)


def _save_lt(edited: pd.DataFrame, original: pd.DataFrame) -> tuple[int, list[str]]:
    """変更された LT(日) セルだけを書き戻す。(保存件数, エラーリスト) を返す。"""
    from sales30d import _a1, _sheets_call, sheet_read
    from inventory_snapshot import _token

    changes = []   # (行番号, SKU, 旧値, 新値)
    for idx in original.index:
        old_v, new_v = original.at[idx, "LT(日)"], edited.at[idx, "LT(日)"]
        old_n = None if pd.isna(old_v) else int(old_v)
        new_n = None if pd.isna(new_v) else int(new_v)
        if old_n == new_n:
            continue
        if new_n is not None and not (_LT_MIN <= new_n <= _LT_MAX):
            return 0, [f"{original.at[idx, 'SKU']}: LT {new_n} は範囲外"
                       f"（{_LT_MIN}〜{_LT_MAX}日。空欄=既定LTに戻す）"]
        changes.append((int(original.at[idx, "行"]), str(original.at[idx, "SKU"]),
                        old_n, new_n))
    if not changes:
        return 0, []

    token = _token()
    # 楽観ロック: SKU列（D列）を再読し、書込先の行に想定どおりのSKUがいるか確認。
    # タブ側で行の挿入/削除/並べ替えがあった場合に、隣のSKUのLTを壊すのを防ぐ。
    cur = sheet_read(token, _MASTER_SHEET, _a1(_MASTER_TAB, "D1:D"))
    for rownum, sku, _, _ in changes:
        got = (str(cur[rownum - 1][0]).strip()
               if rownum - 1 < len(cur) and cur[rownum - 1] else "")
        if got != sku:
            return 0, [f"行{rownum} のSKUが '{sku}' でなく '{got}'。"
                       "マスタタブ側で行が動いた可能性→画面を再読込してやり直してください"]

    data = [{"range": _a1(_MASTER_TAB, f"{_LT_COL_LETTER}{rownum}"),
             "values": [["" if new_n is None else new_n]]}
            for rownum, _, _, new_n in changes]
    res = _sheets_call("POST", token, _MASTER_SHEET, "/values:batchUpdate",
                       body={"valueInputOption": "RAW", "data": data})
    if res.get("totalUpdatedCells") != len(changes):
        raise RuntimeError(f"更新セル数が不一致（期待{len(changes)}/"
                           f"実際{res.get('totalUpdatedCells')}）。タブを直接確認してください")

    # 読み戻し verify ＋ 変更ログ（Cloud Run ログに復元用の旧値を残す）
    for rownum, sku, old_n, new_n in changes:
        back = sheet_read(token, _MASTER_SHEET,
                          _a1(_MASTER_TAB, f"{_LT_COL_LETTER}{rownum}"))
        got = str(back[0][0]).strip() if back and back[0] else ""
        want = "" if new_n is None else str(new_n)
        if got != want:
            raise RuntimeError(f"verify失敗: 行{rownum} {sku} のLTが '{got}'（期待 '{want}'）")
        print(f"[lt-edit] 行{rownum} {sku}: {old_n} → {new_n}")
    return len(changes), []


# ── Phase4b(Step2): 📦発注レコード（1ロット=1レコードの発注イベント台帳）────────
# 格納先は蓄積先スプシ（SNAPSHOT_SHEET_ID）の専用タブ。正本v2タブへは一切書かない
# （botの読み取り元と正本が二重化する事故を構造的に避ける＝Step2の確定方針）。
# ステータス語彙は v2 手入力列と同語彙の5段階（移行時に転記変換が要らない）。
# 書き込みは LT編集と同型: fail-closed／楽観ロック（ID列再読）／変更セルのみ
# batchUpdate／読み戻し verify／旧値は stdout（Cloud Run ログ）に記録。
_ORDER_TAB = "📦発注レコード"
_ORDER_MARK = "📦 Inventory Pulse 発注レコード"
_ORDER_HEADERS = ["ID", "記録日時", "ブランド", "SKU", "商品名", "サイズ",
                  "ロットNo", "数量", "発注日", "納品予定日", "ステータス",
                  "コメント", "更新日時"]
_ORDER_LAST_COL = "M"
_ORDER_STATUS = ["発注済", "新ロット振り分け済", "エアロジ入荷登録済",
                 "納品依頼済", "対応済"]
_ORDER_DONE = "対応済"
# UI から編集できる列（それ以外は入力時に確定）。列挿入したら要再採番。
_ORDER_EDITABLE = {"数量": "H", "納品予定日": "J", "ステータス": "K", "コメント": "L"}
_ORDER_TS_COL = "M"            # 更新日時（編集保存時に自動更新）
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _order_now() -> str:
    from datetime import datetime
    from inventory_alert import JST
    return datetime.now(JST).strftime("%Y/%m/%d %H:%M JST")


def _ensure_order_tab(token: str) -> None:
    """タブが無ければ作成し、A1所有印＋ヘッダを検証する（人手タブ誤上書きガード）。"""
    from inventory_alert import get_or_create_tab
    from sales30d import _a1, sheet_read, sheet_update
    get_or_create_tab(token, _MASTER_SHEET, _ORDER_TAB)
    head = sheet_read(token, _MASTER_SHEET, _a1(_ORDER_TAB, f"A1:{_ORDER_LAST_COL}2"))
    a1 = str(head[0][0]).strip() if head and head[0] else ""
    if not a1:
        sheet_update(
            token, _MASTER_SHEET, _a1(_ORDER_TAB, f"A1:{_ORDER_LAST_COL}2"),
            [[f"{_ORDER_MARK}（UIから入力・行の挿入/並べ替え/削除は禁止）"]
             + [""] * (len(_ORDER_HEADERS) - 1), _ORDER_HEADERS])
        return
    if not a1.startswith(_ORDER_MARK):
        raise RuntimeError(f"タブ '{_ORDER_TAB}' のA1が所有印で始まらない"
                           "（人手タブの可能性）→書き込み中止")
    hdr = [str(v).strip() for v in (head[1] if len(head) >= 2 else [])]
    if hdr[:len(_ORDER_HEADERS)] != _ORDER_HEADERS:
        raise RuntimeError(f"タブ '{_ORDER_TAB}' のヘッダが想定と不一致→書き込み中止"
                           f"（実際: {hdr[:len(_ORDER_HEADERS)]}）")


@st.cache_data(ttl=60)
def _load_orders() -> pd.DataFrame:
    from sales30d import _a1, sheet_read
    from inventory_snapshot import _token
    token = _token()
    _ensure_order_tab(token)
    rows = sheet_read(token, _MASTER_SHEET, _a1(_ORDER_TAB, f"A3:{_ORDER_LAST_COL}"))
    recs = []
    for i, r in enumerate(rows):
        def cell(idx):
            return str(r[idx]).strip() if idx < len(r) else ""
        if not cell(0):
            continue
        rec = {"行": 3 + i}
        rec.update({name: cell(j) for j, name in enumerate(_ORDER_HEADERS)})
        recs.append(rec)
    df = pd.DataFrame(recs)
    if not df.empty:
        df["数量"] = pd.to_numeric(df["数量"], errors="coerce")
    return df


def _append_order(brand: str, sku: str, product: str, size: str, lot: str,
                  qty: int, order_date: str, eta: str, comment: str) -> int:
    """新規発注を1行 append する。IDは既存最大+1。書込後に読み戻しverify。"""
    import urllib.parse
    from sales30d import _a1, _sheets_call, sheet_read
    from inventory_snapshot import _token
    token = _token()
    _ensure_order_tab(token)
    cur = sheet_read(token, _MASTER_SHEET, _a1(_ORDER_TAB, "A3:A"))
    ids = [int(str(v[0]).strip()) for v in cur
           if v and str(v[0]).strip().isdigit()]
    new_id = (max(ids) + 1) if ids else 1
    now = _order_now()
    row = [new_id, now, brand, sku, product, size, lot, qty,
           order_date, eta, _ORDER_STATUS[0], comment, now]
    suffix = ("/values/"
              + urllib.parse.quote(_a1(_ORDER_TAB, f"A2:{_ORDER_LAST_COL}"), safe="")
              + ":append")
    res = _sheets_call("POST", token, _MASTER_SHEET, suffix,
                       params={"valueInputOption": "RAW",
                               "insertDataOption": "INSERT_ROWS"},
                       body={"values": [row]})
    rng = res.get("updates", {}).get("updatedRange", "")
    m = re.search(r"!A(\d+)", rng)
    if not m:
        raise RuntimeError(f"append結果のレンジが解釈できない: '{rng}'"
                           "→タブを直接確認してください")
    rownum = int(m.group(1))
    back = sheet_read(token, _MASTER_SHEET,
                      _a1(_ORDER_TAB, f"A{rownum}:D{rownum}"))
    got_id = str(back[0][0]).strip() if back and back[0] else ""
    got_sku = str(back[0][3]).strip() if back and back[0] and len(back[0]) > 3 else ""
    if got_id != str(new_id) or got_sku != sku:
        raise RuntimeError(f"verify失敗: 行{rownum} が ID'{got_id}'/SKU'{got_sku}'"
                           f"（期待 '{new_id}'/'{sku}'）")
    # ID重複ガード（Codex P2）: 同時送信で同じ max+1 を計算した場合、append自体は
    # 両方成功してIDが重複する。全ID再読で重複を検知したら自行だけ再採番する。
    all_ids = [int(str(v[0]).strip())
               for v in sheet_read(token, _MASTER_SHEET, _a1(_ORDER_TAB, "A3:A"))
               if v and str(v[0]).strip().isdigit()]
    if all_ids.count(new_id) > 1:
        fixed = max(all_ids) + 1
        _sheets_call("POST", token, _MASTER_SHEET, "/values:batchUpdate",
                     body={"valueInputOption": "RAW",
                           "data": [{"range": _a1(_ORDER_TAB, f"A{rownum}"),
                                     "values": [[fixed]]}]})
        back2 = sheet_read(token, _MASTER_SHEET, _a1(_ORDER_TAB, f"A{rownum}"))
        got2 = str(back2[0][0]).strip() if back2 and back2[0] else ""
        if got2 != str(fixed):
            raise RuntimeError(f"ID再採番のverify失敗: 行{rownum} が '{got2}'"
                               f"（期待 '{fixed}'）")
        print(f"[order-add] ID重複を検知し 行{rownum} を ID{new_id}→{fixed} に再採番")
        new_id = fixed
    print(f"[order-add] 行{rownum} ID{new_id} {sku} ロット'{lot}' {qty}個 "
          f"発注{order_date} 納品予定{eta}")
    return new_id


def _save_orders(edited: pd.DataFrame, original: pd.DataFrame) -> tuple[int, list[str]]:
    """変更された編集可能セルだけを書き戻す。(保存件数, エラーリスト) を返す。"""
    from sales30d import _a1, _sheets_call, sheet_read
    from inventory_snapshot import _token

    def norm(col: str, v) -> str:
        if col == "数量":
            n = pd.to_numeric(v, errors="coerce")
            return "" if pd.isna(n) else str(int(n))
        return "" if v is None or (isinstance(v, float) and pd.isna(v)) else str(v).strip()

    changes = []   # (行, ID, 列レター, 列名, 旧, 新)
    for idx in original.index:
        for colname, letter in _ORDER_EDITABLE.items():
            old_s = norm(colname, original.at[idx, colname])
            new_s = norm(colname, edited.at[idx, colname])
            if old_s == new_s:
                continue
            rid = str(original.at[idx, "ID"]).strip()
            if colname == "数量" and (not new_s or int(new_s) <= 0):
                return 0, [f"ID{rid}: 数量 '{new_s}' が不正（1以上の整数）"]
            if colname == "納品予定日" and new_s and not _DATE_RE.match(new_s):
                return 0, [f"ID{rid}: 納品予定日 '{new_s}' はYYYY-MM-DD形式で"]
            if colname == "ステータス" and new_s not in _ORDER_STATUS:
                return 0, [f"ID{rid}: ステータス '{new_s}' は不正"]
            changes.append((int(original.at[idx, "行"]), rid, letter,
                            colname, old_s, new_s))
    if not changes:
        return 0, []

    token = _token()
    # 楽観ロック: ID列（A列）を再読し、書込先の行に想定どおりのIDがいるか確認。
    cur = sheet_read(token, _MASTER_SHEET, _a1(_ORDER_TAB, "A1:A"))
    for rownum, rid, _, _, _, _ in changes:
        got = (str(cur[rownum - 1][0]).strip()
               if rownum - 1 < len(cur) and cur[rownum - 1] else "")
        if got != rid:
            return 0, [f"行{rownum} のIDが '{rid}' でなく '{got}'。"
                       "タブ側で行が動いた可能性→画面を再読込してやり直してください"]

    now = _order_now()
    data = [{"range": _a1(_ORDER_TAB, f"{letter}{rownum}"), "values": [[new_s]]}
            for rownum, _, letter, _, _, new_s in changes]
    for rownum in sorted({c[0] for c in changes}):   # 変更行の更新日時
        data.append({"range": _a1(_ORDER_TAB, f"{_ORDER_TS_COL}{rownum}"),
                     "values": [[now]]})
    res = _sheets_call("POST", token, _MASTER_SHEET, "/values:batchUpdate",
                       body={"valueInputOption": "RAW", "data": data})
    if res.get("totalUpdatedCells") != len(data):
        raise RuntimeError(f"更新セル数が不一致（期待{len(data)}/"
                           f"実際{res.get('totalUpdatedCells')}）。タブを直接確認してください")

    for rownum, rid, letter, colname, old_s, new_s in changes:
        back = sheet_read(token, _MASTER_SHEET, _a1(_ORDER_TAB, f"{letter}{rownum}"))
        got = str(back[0][0]).strip() if back and back[0] else ""
        if got != new_s:
            raise RuntimeError(f"verify失敗: 行{rownum} ID{rid} {colname} が "
                               f"'{got}'（期待 '{new_s}'）")
        print(f"[order-edit] 行{rownum} ID{rid} {colname}: '{old_s}' → '{new_s}'")
    return len(changes), []


st.divider()
st.subheader("📦 発注レコード（1ロット=1レコード・格納先は蓄積先スプシの専用タブ）")
if _UI_BRAND not in ("", "labo"):
    st.info("発注レコードはこの会社のSKUマスタ整備後に開放します")
elif not _MASTER_SHEET:
    st.info("SNAPSHOT_SHEET_ID が未設定のため、発注レコードはこの環境では無効です")
else:
    if st.session_state.get("order_saved_msg"):
        st.success(st.session_state.pop("order_saved_msg"))
    try:
        orders_df = _load_orders()
        order_master = _load_master()
    except Exception as e:  # noqa: BLE001 — fail-closed: 読めないなら入力させない
        st.error(f"発注レコードの読み込みに失敗: {type(e).__name__}: {e}")
        st.stop()

    # サマリ（未納=対応済以外。納品予定日超過=遅延）
    today_str = pd.Timestamp.now(tz="Asia/Tokyo").strftime("%Y-%m-%d")
    if orders_df.empty:
        open_df = orders_df
        n_late = 0
    else:
        open_df = orders_df[orders_df["ステータス"] != _ORDER_DONE]
        _eta = open_df["納品予定日"].astype(str)
        n_late = int((_eta.str.match(_DATE_RE.pattern) & (_eta < today_str)).sum())
    c1, c2, c3 = st.columns(3)
    c1.metric("未納レコード", len(open_df))
    c2.metric("🔴 納品予定日超過（遅延）", n_late)
    c3.metric("未納合計数量", 0 if open_df.empty
              else int(open_df["数量"].fillna(0).sum()))

    with st.expander("➕ 新規発注を記録", expanded=orders_df.empty):
        opts = {f"{r['SKU']} ― {r['商品名']} {r['サイズ']}": r
                for _, r in order_master.iterrows()}
        if not opts:
            st.info("SKUマスタが空のため入力できません（🧩SKUマスタdraft を確認）")
        else:
            with st.form("order_add", clear_on_submit=True):
                sel = st.selectbox("SKU（🧩SKUマスタdraft から選択）", list(opts))
                f1, f2, f3, f4 = st.columns(4)
                lot = f1.text_input("ロットNo（何ロット目）")
                qty = f2.number_input("数量", min_value=1, step=1, value=1)
                odate = f3.date_input("発注日", format="YYYY-MM-DD")
                eta = f4.date_input("納品予定日", format="YYYY-MM-DD")
                comment = st.text_input("コメント（任意）")
                if st.form_submit_button("📦 発注を記録"):
                    if eta < odate:
                        st.error("納品予定日が発注日より前です")
                    else:
                        row = opts[sel]
                        try:
                            rid = _append_order(
                                _UI_BRAND or "labo", str(row["SKU"]),
                                str(row["商品名"]), str(row["サイズ"]), lot.strip(),
                                int(qty), odate.strftime("%Y-%m-%d"),
                                eta.strftime("%Y-%m-%d"), comment.strip())
                        except Exception as e:  # noqa: BLE001 — 失敗を画面に明示
                            st.error(f"記録に失敗: {type(e).__name__}: {e}")
                            st.stop()
                        st.session_state["order_saved_msg"] = \
                            f"ID{rid} を記録しました（ステータス=発注済）"
                        _load_orders.clear()
                        st.rerun()

    if orders_df.empty:
        st.info("発注レコードはまだありません（上のフォームから記録できます）")
    else:
        # 未納→納品予定日昇順で表示（危ないものが上）。編集は4列のみ。
        view = orders_df.copy()
        view["遅延"] = ""
        late_mask = ((view["ステータス"] != _ORDER_DONE)
                     & view["納品予定日"].astype(str).str.match(_DATE_RE.pattern)
                     & (view["納品予定日"].astype(str) < today_str))
        view.loc[late_mask, "遅延"] = "🔴 遅延"
        view = view.sort_values(
            by=["ステータス", "納品予定日"],
            key=lambda s: (s.map(lambda v: 1 if v == _ORDER_DONE else 0)
                           if s.name == "ステータス" else s))
        show_cols = ["遅延", "ID", "SKU", "商品名", "サイズ", "ロットNo", "数量",
                     "発注日", "納品予定日", "ステータス", "コメント",
                     "記録日時", "更新日時", "行"]
        view = view[[c for c in show_cols if c in view.columns]]
        _orev = st.session_state.get("order_rev", 0)
        edited_orders = st.data_editor(
            view, hide_index=True, key=f"order_editor_{_orev}", num_rows="fixed",
            disabled=[c for c in view.columns if c not in _ORDER_EDITABLE],
            column_config={
                "行": None,
                "数量": st.column_config.NumberColumn(min_value=1, step=1,
                                                      format="%d"),
                "ステータス": st.column_config.SelectboxColumn(
                    options=_ORDER_STATUS, required=True),
            },
            height=min(560, 60 + 36 * max(1, len(view))))
        st.caption(f"全{len(view)}件（未納→納品予定日順）。編集できるのは "
                   "**数量・納品予定日(YYYY-MM-DD)・ステータス・コメント** の4列。"
                   f"ステータスは {' → '.join(_ORDER_STATUS)} の5段階"
                   "（対応済=完納で未納集計から外れる）。")
        if st.button("💾 変更を保存", key="order_save"):
            try:
                n, errs = _save_orders(edited_orders, view)
            except Exception as e:  # noqa: BLE001 — 部分書込の可能性も画面に明示
                st.error(f"保存に失敗（部分的に書き込まれた可能性あり。"
                         f"タブを直接確認してください）: {_err(e)}")
                st.stop()
            if errs:
                st.error("保存を中止しました: " + " ／ ".join(errs))
            elif n == 0:
                st.info("変更はありません")
            else:
                st.session_state["order_saved_msg"] = f"{n} セルを保存しました"
                _load_orders.clear()
                st.session_state["order_rev"] = _orev + 1
                st.rerun()

        with st.expander("📊 SKU別 未納合計（依頼済数量の自動算出）"):
            if open_df.empty:
                st.info("未納レコードはありません")
            else:
                agg = (open_df.assign(数量=open_df["数量"].fillna(0))
                       .groupby(["SKU", "商品名", "サイズ"], as_index=False)
                       .agg(未納レコード=("ID", "count"), 未納合計数量=("数量", "sum")))
                st.dataframe(_style_commas(agg), use_container_width=True,
                             hide_index=True)
                st.caption("未納 = ステータスが「対応済」以外のレコード。"
                           "v2の手入力『依頼済数量』の代替となる自動算出値です"
                           "（両者の突合はStep2運用開始後に実施）。")


st.divider()
with st.expander("⚙️ SKU別 発注LT設定（🧩SKUマスタdraft を直接編集・翌朝のbotから反映）"):
    # 🧩SKUマスタdraft は現状 labo 147SKU の単一タブ（ブランド列なし）。
    # nature/qiera 横展時はマスタを会社別に分けてから開放する。
    if _UI_BRAND not in ("", "labo"):
        st.info("LT編集はこの会社のSKUマスタ整備後に開放します")
    elif not _MASTER_SHEET:
        st.info("SNAPSHOT_SHEET_ID が未設定のため、LT編集はこの環境では無効です")
    else:
        if st.session_state.get("lt_saved_msg"):
            st.success(st.session_state.pop("lt_saved_msg"))
        try:
            master_df = _load_master()
        except Exception as e:  # noqa: BLE001 — fail-closed: 読めないなら編集させない
            st.error(f"SKUマスタの読み込みに失敗: {type(e).__name__}: {e}")
            st.stop()
        st.caption(f"{len(master_df)} SKU ／ 編集できるのは **LT(日)** 列のみ"
                   f"（{_LT_MIN}〜{_LT_MAX}日・空欄=既定LT 135日）。"
                   "保存すると翌朝の在庫アラートbotから新LTで判定されます。"
                   "LT(ヶ月)・LT根拠列は書き換えません（根拠の正本はマスタタブ側）。")
        # 保存成功のたびに key を回し、data_editor の編集差分を確実にリセットする
        _rev = st.session_state.get("lt_rev", 0)
        edited_df = st.data_editor(
            master_df, hide_index=True, key=f"lt_editor_{_rev}", num_rows="fixed",
            disabled=[c for c in master_df.columns if c != "LT(日)"],
            column_config={
                "行": None,   # シート行番号は内部管理用（非表示）
                "LT(日)": st.column_config.NumberColumn(
                    min_value=_LT_MIN, max_value=_LT_MAX, step=1, format="%d"),
            },
            height=min(560, 60 + 36 * max(1, len(master_df))))
        if st.button("💾 変更したLTを保存", key="lt_save"):
            try:
                n, errs = _save_lt(edited_df, master_df)
            except Exception as e:  # noqa: BLE001 — 部分書込の可能性も画面に明示する
                st.error(f"保存に失敗（部分的に書き込まれた可能性あり。"
                         f"マスタタブを直接確認してください）: {_err(e)}")
                st.stop()
            if errs:
                st.error("保存を中止しました: " + " ／ ".join(errs))
            elif n == 0:
                st.info("変更はありません")
            else:
                # rerun で画面が消えるため、成功メッセージは次回描画で出す
                st.session_state["lt_saved_msg"] = f"{n} 件のLTを保存しました（翌朝のbotから反映）"
                _load_master.clear()
                st.session_state["lt_rev"] = _rev + 1
                st.rerun()
