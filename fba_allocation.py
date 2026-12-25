# -*- coding: utf-8 -*-
"""FBA納品振り分けの純ロジック（Streamlit・Sheets・SP-API に依存しない）。

サードナレッジ担当の要望（2026-12）:
  * 商品ごとに、SKU（バラ/2個セット/3個セット…）の
    在庫月数 = (FBA在庫 + 納品中) ÷ 直近30日販売数 を出し、
    1つでも判定しきい値（既定 1.5ヶ月）を切れば商品全体を「在庫納品必要」とする。
  * 納品予定数（バラ換算の総数）を、納品後の在庫月数がなるべく揃うように
    各SKUへ配る。FBA側の上限は目標幅（既定 4.8〜5.0ヶ月）で、超える分は倉庫保管。

用語:
  * バラ換算 = 基準単品の個数。2個セット1つはバラ2個。倍率は SKUマスタの構成数。
  * 納品中   = FBAへ送ったがまだ受領されていない数（シートのFBA在庫には含まれない）。

商品の束ね方は inventory_alert.analyze() と同じ規約に合わせる（専用品目は独立、
マスタがあれば基準単品SKU、無ければ商品名）。束ね規約を変えるときは両方直すこと。

⚠️ 既存の在庫アラートbotの FBA納品推奨（brands.Thresholds.fba_target_days=45日）とは
   目標が異なる。こちらは担当者が納品数を決めるための計算で、bot の判定は変えない。
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from functools import reduce

NEED_MONTHS = 1.5        # これ未満のSKUが1つでもあれば「在庫納品必要」
TARGET_LO = 4.8          # 納品後のFBA在庫月数の目標幅（下限）。担当指定 2026-12-25
TARGET_HI = 5.0          # 同（上限）
ROUND_UNIT = 10          # 納品数の丸め単位（SKUの個数）

NEED_LABEL = "🔴 在庫納品必要"
OK_LABEL = "✅ 納品不要"
UNKNOWN_LABEL = "⚪ 判定不可（販売実績なし）"


def _clean(v, none_ok: bool = False):
    """有限かつ0以上の float に正規化する。数値でない/NaN/負数は 0（none_ok なら None）。"""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None if none_ok else 0.0
    if not math.isfinite(f) or f < 0:
        return None if none_ok else 0.0
    return f


@dataclass
class Sku:
    sku: str
    product: str
    size: str
    asin: str = ""
    fba: float = 0            # FBA在庫（シート値・納品中を含まない）
    inbound: float = 0        # 納品中（SKUの個数）
    warehouse: float = 0      # 倉庫（ココドット）在庫（SKUの個数）
    sales30: float | None = None   # 直近30日のAmazon販売数（SKUの個数）
    mult: int = 1             # バラ換算倍率（group_skus が設定）
    mult_guessed: bool = False     # 構成数がマスタに無く、サイズ表記から推定した
    ship: int = 0             # 振り分け結果（SKUの個数）

    def __post_init__(self):
        # NaN・負数・None を入力境界で潰す（NaN は truthy なので `or 0` では消えない）
        self.fba, self.inbound, self.warehouse = (
            _clean(self.fba), _clean(self.inbound), _clean(self.warehouse))
        s30 = _clean(self.sales30, none_ok=True)
        self.sales30 = s30

    @property
    def have(self) -> float:
        return (self.fba or 0) + (self.inbound or 0)

    @property
    def sells(self) -> bool:
        return bool(self.sales30 and self.sales30 > 0)

    def months(self, extra: float = 0) -> float | None:
        """(FBA在庫 + 納品中 + extra) ÷ 30日販売数。販売なしは None。"""
        if not self.sells:
            return None
        return (self.have + extra) / self.sales30


@dataclass
class Product:
    key: str
    name: str
    skus: list[Sku] = field(default_factory=list)
    dedicated: bool = False
    blocked: str = ""        # 空でなければ振り分け不可（理由）。判定は可能

    # ── 判定 ──────────────────────────────────────────────────────────────
    def short_skus(self, need: float = NEED_MONTHS) -> list[Sku]:
        return [s for s in self.skus
                if s.months() is not None and s.months() < need]

    def status(self, need: float = NEED_MONTHS) -> str:
        if self.short_skus(need):
            return NEED_LABEL
        if not any(s.sells for s in self.skus):
            return UNKNOWN_LABEL
        return OK_LABEL

    def min_months(self) -> float | None:
        vals = [s.months() for s in self.skus if s.months() is not None]
        return min(vals) if vals else None

    # ── バラ換算の集計 ────────────────────────────────────────────────────
    def warehouse_units(self) -> float:
        return sum((s.warehouse or 0) * s.mult for s in self.skus)

    def total_months(self) -> float | None:
        """(FBA+納品中+倉庫) ÷ Amazon30日販売（いずれもバラ換算）。

        倉庫在庫は他モール出荷にも使われるが、FBA優先の方針（担当回答）に合わせ
        分母は Amazon 販売のみ。製造発注の判定は在庫アラートbot側が正本。
        """
        sales = sum(s.sales30 * s.mult for s in self.skus if s.sells)
        if sales <= 0:
            return None
        # 販売実績のないSKUの在庫は分子にも入れない（入れると過大に見える）
        stock = sum((s.have + (s.warehouse or 0)) * s.mult
                    for s in self.skus if s.sells)
        return stock / sales

    def need_units(self, target: float) -> int:
        """全SKUを target ヶ月まで埋めるのに要るバラ換算数（切り上げ）。"""
        raw = sum(s.mult * max(0.0, target * s.sales30 - s.have)
                  for s in self.skus if s.sells)
        return int(math.ceil(raw - 1e-9))


def parse_mult(size: str) -> int:
    """サイズ表記の数字（'2個'→2、'60日分'→60）。inventory_alert._parse_mult と同じ。"""
    m = re.search(r"\d+", size or "")
    return int(m.group()) if m else 1


def group_skus(skus: list[Sku], master: dict | None = None) -> list[Product]:
    """SKUを商品（振り分けの単位）に束ね、バラ換算倍率を設定する。

    master = inventory_alert.load_sku_master() の戻り値
             {sku: {"dedicated": bool, "base_sku": str, "unit_qty": int|None, ...}}
    """
    master = master or {}
    groups: dict[str, Product] = {}
    for s in skus:
        mm = master.get(s.sku)
        if mm and mm.get("dedicated"):
            key, ded = f"sku:{s.sku}", True      # 専用品目は必ず独立（バラから組めない）
        elif mm and mm.get("base_sku"):
            key, ded = f"base:{mm['base_sku']}", False
        else:
            key, ded = f"name:{s.product}", False
        p = groups.setdefault(key, Product(key=key, name=s.product, dedicated=ded))
        p.skus.append(s)

    for p in groups.values():
        if p.dedicated:
            for s in p.skus:
                s.mult, s.mult_guessed = 1, False   # 専用品目は自分の個数が単位
            continue
        guessed = False
        for s in p.skus:
            uq = (master.get(s.sku) or {}).get("unit_qty")
            if uq and uq > 0:
                s.mult = int(uq)
            else:
                s.mult, s.mult_guessed, guessed = parse_mult(s.size), True, True
        if guessed:
            # サイズ表記由来（30/60/90日分 等）は最大公約数で割って 1/2/3 に正規化する。
            # マスタ由来の構成数と混在する商品は倍率の尺度が揃わない（1 と 60 等）ので
            # 振り分けを止める。在庫月数の判定は倍率に依らないので続行できる。
            if all(s.mult_guessed for s in p.skus):
                g = reduce(math.gcd, [s.mult for s in p.skus])
                for s in p.skus:
                    s.mult = max(1, s.mult // max(1, g))
            elif len(p.skus) > 1:
                p.blocked = "SKUマスタに構成数が無いサイズがあり、振り分けできません"
        p.skus.sort(key=lambda s: s.mult)
        p.name = p.skus[0].product
    return list(groups.values())


def _water_level(skus: list[Sku], budget: float, cap: float) -> float:
    """納品後の在庫月数を揃える水位 T（≦cap）。

    used(T) = Σ 倍率×販売×max(0, T−現在月数) が budget に等しくなる T。
    cap まで埋めても余るなら cap を返す（余りは倉庫保管）。
    """
    def used(t: float) -> float:
        return sum(s.mult * max(0.0, t * s.sales30 - s.have) for s in skus)

    if used(cap) <= budget:
        return cap
    lo = min(s.months() for s in skus)
    if lo >= cap:
        return cap
    hi = cap
    for _ in range(80):
        mid = (lo + hi) / 2
        if used(mid) > budget:
            hi = mid
        else:
            lo = mid
    return lo


def _round_ship(s: Sku, ideal: float, unit: int, lo: float, hi: float) -> int:
    """理想値を丸める。丸め単位で目標幅から外れ、1個単位なら収まる時は1個単位にする。"""
    if ideal <= 0:
        return 0
    q = int(round(ideal / unit)) * unit if unit > 1 else int(round(ideal))
    if unit > 1:
        m_ideal, m_q = s.months(ideal), s.months(q)
        inside = lambda m: m is not None and lo - 1e-9 <= m <= hi + 1e-9  # noqa: E731
        if inside(m_ideal) and not inside(m_q):
            q = int(round(ideal))
    # 目標幅の上限はFBAに置く上限。四捨五入で超えるなら切り捨てる（少量販売SKUで起きる）。
    if q > 0 and s.months(q) > hi + 1e-9:
        q = int(math.floor(ideal + 1e-9))
    return max(0, q)


def allocate(p: Product, planned: int, *, lo: float = TARGET_LO,
             hi: float = TARGET_HI, unit: int = ROUND_UNIT) -> dict:
    """納品予定数（バラ換算）を商品内のSKUへ配る。各 Sku.ship を更新して要約を返す。

    戻り値: {"shipped_units": FBAへ送るバラ換算数, "warehouse_units": 倉庫保管に回る数,
             "level": 揃えた在庫月数, "reached": 目標幅に届いたか, "notes": [注記]}
    不変条件: shipped_units + warehouse_units == planned。
    """
    for s in p.skus:
        s.ship = 0
    planned = int(_clean(planned))
    notes: list[str] = []
    if p.blocked:
        return {"shipped_units": 0, "warehouse_units": planned, "level": None,
                "reached": False, "notes": [p.blocked]}
    targets = [s for s in p.skus if s.sells]
    if any(not s.sells for s in p.skus):
        notes.append("販売実績のないSKUには配っていません")
    if planned == 0 or not targets:
        return {"shipped_units": 0, "warehouse_units": planned, "level": None,
                "reached": False, "notes": notes}

    cap = (lo + hi) / 2
    level = _water_level(targets, planned, cap)
    for s in targets:
        s.ship = _round_ship(s, level * s.sales30 - s.have, unit, lo, hi)

    def spent() -> int:
        return sum(s.ship * s.mult for s in targets)

    # 丸めで予定数を超えたら、納品後の在庫月数が最も長いSKUから1段ずつ戻す。
    # 1周ごとに必ず納品数が1以上減るので有限回で止まる。
    while spent() > planned:
        cand = [s for s in targets if s.ship > 0]
        if not cand:
            break
        s = max(cand, key=lambda x: x.months(x.ship))
        step = unit if (unit > 1 and s.ship % unit == 0 and s.ship >= unit) else 1
        # 丸め単位で戻すと目標幅を割り込むSKUは1個ずつ戻す（幅内に留めるのを優先）
        if step > 1 and s.months(s.ship) >= lo - 1e-9 and s.months(s.ship - step) < lo - 1e-9:
            step = 1
        s.ship -= step

    shipped = spent()
    if not 0 <= shipped <= planned:   # 不変条件。破れたら誤った納品数を出さない
        raise RuntimeError(f"振り分けの不変条件違反: shipped={shipped} planned={planned}")
    reached = level >= lo - 1e-9
    if not reached:
        notes.append(f"納品予定数が足りず、目標幅（{lo}〜{hi}ヶ月）に届きません")
    return {"shipped_units": shipped, "warehouse_units": planned - shipped,
            "level": level, "reached": reached, "notes": notes}


def band_label(months: float | None, lo: float = TARGET_LO,
               hi: float = TARGET_HI) -> str:
    """納品後の在庫月数が目標幅のどこにあるか。"""
    if months is None:
        return "販売なし"
    if months > hi + 1e-9:
        return "幅より多い"
    if months < lo - 1e-9:
        return "幅に未達"
    return "幅内"
