"""逐項分帳的算法（app/item_split.py）。案例在 tests/fixtures/item_split_cases.json，網頁的 JS 要用同一組。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app import ledger
from app.item_split import clean_items, filter_pool, int_weights, item_split, normalize_picks, pool_of

CASES = json.loads((Path(__file__).parent / "fixtures" / "item_split_cases.json").read_text(encoding="utf-8"))


def run(c: dict) -> tuple[list[int], dict | None]:
    return item_split(c["amount"], c["payer"], c["items"], c["pool"], c["unit"])


@pytest.mark.parametrize("c", CASES, ids=[c["name"] for c in CASES])
def test_cases(c):
    ids, split = run(c)
    currency = "JPY" if c["unit"] == 100 else "MYR"
    shares = dict(ledger.compute_shares(c["amount"], ids, c["payer"], split, currency))    # 含 check_split
    assert {str(m): v for m, v in shares.items()} == c["shares"]
    assert sum(shares.values()) == c["amount"] and all(shares.values())
    if split is None:
        assert ids == c["pool"] and not any(it["m"] for it in c["items"])
    else:
        assert split["items"] == c["items"] and split["pool"] == c["pool"] and split["rest"] == []


def test_mockup_numbers():
    """設計稿給擁有者看過的兩組數字。"""
    assert list(CASES[0]["shares"].values()) == [2030, 5510, 2610, 2610]
    assert list(CASES[1]["shares"].values()) == [2552, 4060, 2552, 3596]


def test_int_weights_are_exact_integers_without_zero():
    items = [{"n": "a", "a": 100, "m": [1, 2, 3]}, {"n": "b", "a": 50, "m": []}, {"n": "c", "a": 7, "m": [5]}]
    got = int_weights(items, [1, 2])                      # 100/3＋50/2、100/3、7：乘 6
    assert got == {1: 350, 2: 350, 3: 200, 5: 42} and all(type(v) is int for v in got.values())
    assert int_weights([{"n": "a", "a": 100, "m": [2]}], [1, 2, 3]) == {2: 100}


def test_filter_pool_and_pool_of():
    assert filter_pool([4, 1, 2, 2], {1, 2, 3}, [3]) == [1, 2]
    assert filter_pool([4, 5], {1, 2, 3}, [3, 1]) == [1, 3]            # 濾完是空的 → 現在的分攤者
    assert pool_of(None, {1, 2, 3}, [2, 1]) == [1, 2]
    assert pool_of({"portions": [{"amount": 1, "members": [1]}], "rest": []}, {1, 2, 3}, [1]) == [1]
    assert pool_of({"items": [{"n": "a", "a": 1, "m": [1]}], "pool": [1, 2, 9]}, {1, 2, 3}, [1]) == [1, 2]


def test_clean_items_drops_gone_people():
    items = [{"n": "a", "a": 1, "m": [1, 9]}, {"n": "b", "a": 2, "m": [9]}]
    assert clean_items(items, {1, 2}) == [{"n": "a", "a": 1, "m": [1]}, {"n": "b", "a": 2, "m": []}]
    assert items[0]["m"] == [1, 9]                                    # 不改到原本的


def test_normalize_picks_only_exact_pool():
    assert normalize_picks([2, 1], [1, 2]) == []
    assert normalize_picks([1, 2, 3], [1, 2]) == [1, 2, 3]            # 多選了大家以外的人：不能收掉
    assert normalize_picks([3, 4], [1, 2]) == [3, 4]                  # 人數一樣但不是同一群
    assert normalize_picks([2], [1, 2]) == [2] and normalize_picks([], [1, 2]) == []


def test_amount_must_fit_unit():
    items = [{"n": "a", "a": 1, "m": [1]}]
    for amount, unit in ((150, 100), (0, 1), (-5, 1)):
        with pytest.raises(ValueError):
            item_split(amount, 1, items, [1, 2], unit)


def test_smallest_amount():
    items = [{"n": "a", "a": 100, "m": [1]}, {"n": "b", "a": 300, "m": [2]}]
    ids, split = item_split(1, 1, items, [1, 2], 1)
    assert ids == [2] and [(p["amount"], p["members"]) for p in split["portions"]] == [(1, [2])]
