"""收據逐項分帳的算法（純函式）：誰吃了哪些品項 → 每人幾元。

- 「大家」＝ pool（這筆原本分攤的人）。一個品項的 m 是空的＝大家平分；有寫人＝那幾個人平分。
- 每人權重＝他分到的品項金額，全程整數（乘上各組人數的最小公倍數，不先四捨五入）。
- 每人金額＝帳的總額 × 權重 ÷ 全部權重，最大餘數法，用幣別最小單位；平手付款人先、member_id 遞增
  （同 ledger.split_weighted；不直接呼叫它：權重遠超過份數上限 20）。
- 服務費、稅、折扣、尾數調整就這樣照比例攤進去，不用另外設定。

這裡不 import ledger（ledger 要用這個檔）。網頁的預覽要算得一樣：tests/fixtures/item_split_cases.json 共用同一組案例。
"""

from __future__ import annotations

from collections.abc import Iterable
from math import lcm


def filter_pool(pool: Iterable[int], allowed: set[int], current: Iterable[int]) -> list[int]:
    """「大家」裡還能分攤的人（allowed＝啟用成員 ∪ 這筆現在的分攤者）；濾完是空的 → 這筆現在的分攤者。"""
    kept = sorted({m for m in pool if m in allowed})
    return kept or sorted(set(current))


def pool_of(split: dict | None, allowed: set[int], current: Iterable[int]) -> list[int]:
    """這筆的「大家」：逐項分過 → 存著的 pool 過濾後的人；沒有 → 這筆現在的分攤者。頁面資料、寫入、重算共用。"""
    current = list(current)
    return filter_pool(split["pool"], allowed, current) if has_items(split) else sorted(set(current))


def has_items(split: dict | None) -> bool:
    return bool(split and split.get("items"))


def clean_items(items: list[dict], allowed: set[int]) -> list[dict]:
    """上次點的人照同一條過濾；濾完沒人＝大家平分。"""
    return [{"n": it["n"], "a": it["a"], "m": [m for m in it["m"] if m in allowed]} for it in items]


def normalize_picks(picks: Iterable[int], pool: Iterable[int]) -> list[int]:
    """選到的人剛好等於「大家」才收成 []；多選了「大家」以外的人就照選的人記。"""
    chosen = set(picks)
    return [] if chosen == set(pool) else sorted(chosen)


def int_weights(items: list[dict], pool: list[int]) -> dict[int, int]:
    """每人的整數權重 {member_id: n}；權重 0 的人不列。"""
    groups = [(it["a"], it["m"] or pool) for it in items]
    base = lcm(*(len(who) for _, who in groups))
    out: dict[int, int] = {}
    for a, who in groups:
        for m in who:
            out[m] = out.get(m, 0) + a * (base // len(who))
    return {m: w for m, w in sorted(out.items()) if w}


def item_split(amount: int, payer: int, items: list[dict], pool: list[int],
               unit: int) -> tuple[list[int], dict | None]:
    """→（分攤者, 分攤規格）。items：[{"n": 品名, "a": ×100 的整數, "m": [member_id]}]。
    一項都沒點 →（pool, None）＝一般平分。金額 0 的人不是分攤者；規格每人一個 portion、rest 空，另帶 items、pool。"""
    if amount <= 0 or amount % unit:
        raise ValueError("amount 要大於 0 而且是 unit 的倍數")
    if not any(it["m"] for it in items):
        return list(pool), None
    weights = int_weights(items, pool)
    total = sum(weights.values())
    units = amount // unit
    order = sorted(weights, key=lambda m: (m != payer, m))
    got = {m: units * weights[m] // total for m in order}
    left = units - sum(got.values())
    for m in sorted(order, key=lambda m: -(units * weights[m] % total))[:left]:    # 穩定排序：平手照 order
        got[m] += 1
    portions = [{"amount": got[m] * unit, "members": [m]} for m in order if got[m]]
    return ([p["members"][0] for p in portions],
            {"portions": portions, "rest": [], "items": [dict(it) for it in items], "pool": list(pool)})
