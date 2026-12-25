"""收據品項的格式與驗算（app/extractor/items.py）：對不上的收據不能拿來分帳。"""

from __future__ import annotations

import pytest

from app.extractor import ExtractorError
from app.extractor.items import MAX_ITEMS, MAX_NAME, item_rows, load_items, parse_items_result, verify_items
from tests.items_util import items_read


def ok(read: dict, first="127.60", amount=None, currency="MYR") -> bool:
    return verify_items(parse_items_result(read), first, amount, currency)


# 品項 110.00、服務費 11.00、稅 6.60 → 127.60
BASE = dict(total="127.60", service_charge="11.00", tax="6.60", tax_included=False)


def test_adds_up():
    assert ok(items_read(**BASE))


def test_missing_line_with_self_added_subtotal_is_refused():
    """漏了一列，小計是模型自己把剩下的加起來的：只比小計會過，要接到總額才擋得住。"""
    read = items_read(**BASE, subtotal="100.00")
    read["items"].pop()
    assert not ok(read)


@pytest.mark.parametrize("included,total,good", [
    (True, "121.00", True), (True, "127.60", False),
    (False, "127.60", True), (False, "121.00", False),
    (None, "121.00", True), (None, "127.60", True), (None, "124.00", False),
])
def test_tax_included_or_added(included, total, good):
    assert ok(items_read(total=total, service_charge="11.00", tax="6.60", tax_included=included), first=total) is good


def test_discount_and_rounding():
    assert ok(items_read(total="104.98", discount="5.00", rounding="-0.02"), first="104.98")
    assert not ok(items_read(total="115.00", discount="5.00"), first="115.00")
    assert not ok(items_read(total="110.20", rounding="-0.20"), first="110.20")


def test_tolerance_five_cents():
    assert ok(items_read(total="110.05"), first="110.05") and ok(items_read(total="109.95"), first="109.95")
    assert not ok(items_read(total="110.06"), first="110.06") and not ok(items_read(total="109.94"), first="109.94")


def test_no_decimal_currency_must_be_exact():
    assert ok(items_read(total="110"), first="110", currency="JPY")
    assert not ok(items_read(total="110.05"), first="110.05", currency="JPY")
    assert ok(items_read(total="110.05"), first="110.05", currency="MYR")


def test_total_must_match_first_read_or_expense():
    read = items_read(total="110.00")
    assert ok(read, first="110")                                   # 用數值比，不比字串
    assert ok(read, first="110.0", amount=99900)
    assert ok(read, first="86.40", amount=11000)                   # 第一次讀錯，使用者改成對的
    assert ok(read, first=None, amount=11000)
    assert not ok(read, first="86.40", amount=8640)
    assert not ok(read, first="110.01", amount=11001)              # 這裡沒有容許差
    assert not ok(read, first=None, amount=None)


def test_no_printed_total_compares_sum_with_known_totals():
    """收據沒印總額：加總要對得上第一次讀到的總額或這筆帳現在的總額。"""
    read = items_read(total=None, discount="10.00")                 # 110 − 10
    assert ok(read, first="100.00") and ok(read, first=None, amount=10000) and ok(read, first="1.00", amount=10000)
    assert ok(read, first=None, amount=10005) and not ok(read, first=None, amount=10006)      # 容許差一樣
    assert not ok(read, first=None, amount=10005, currency="JPY")
    assert not ok(read, first="110.00", amount=11000) and not ok(read, first=None, amount=None)
    taxed = dict(total=None, tax="6.00")
    assert ok(items_read(**taxed), first=None, amount=11600) and ok(items_read(**taxed), first=None, amount=11000)
    assert not ok(items_read(**taxed, tax_included=False), first=None, amount=11000)
    assert not ok(items_read(("合菜", "110.00"), total=None), first=None, amount=11000)


def test_refuses_unusable():
    good = items_read(total="110.00")
    assert ok(good, first="110.00")
    assert not ok({**good, "is_receipt": False}, first="110.00")
    assert not ok({**good, "total": None}, first=None, amount=None)
    one = items_read(("合菜", "110.00"), total="110.00")
    assert not ok(one, first="110.00")
    assert not ok(items_read(("a", "115.00"), ("b", "-5.00"), total="110.00"), first="110.00")
    assert not ok(items_read(("a", "110.00"), ("b", "0.00"), total="110.00"), first="110.00")
    assert not ok(items_read(("a", "100.005"), ("b", "9.995"), total="110.00"), first="110.00")   # 存不成 ×100 的整數


def test_parse_cleans_names():
    names = ["叻沙｜大：辣、加蛋\n外帶", "Nasi Goreng Kampung Special Ayam x4", "x" * 30, "", " ： "]
    read = parse_items_result(items_read(*((n, "1") for n in names)))
    got = [n for n, _ in read.items]
    assert got == ["叻沙 大 辣 加蛋 外帶", "Nasi Goreng Kampu x4", "x" * 20, "品項4", "品項5"]
    assert all(len(n) <= MAX_NAME for n in got)
    assert parse_items_result(read.as_dict()) == read              # 存起來再讀回來一樣
    assert item_rows(parse_items_result(items_read(("a", "1.5"), ("b", "20")))) == [("a", 150), ("b", 2000)]


@pytest.mark.parametrize("change", [
    {"is_receipt": "yes"}, {"tax_included": 1}, {"total": 12.5}, {"total": "1,200"}, {"tax": "abc"},
    {"items": None}, {"items": [{"name": 1, "amount": "1"}]}, {"items": [{"name": "a", "amount": None}]},
    {"items": [{"name": "a", "amount": "1e5"}]}, {"items": [{"name": "a", "amount": "1"}] * 61},
])
def test_parse_refuses_bad_shape(change):
    with pytest.raises(ExtractorError) as e:
        parse_items_result({**items_read(), **change})
    assert e.value.code == "schema"
    missing = items_read()
    missing.pop(next(iter(change)))
    with pytest.raises(ExtractorError):
        parse_items_result(missing)


def test_load_items_ok_then_or_now():
    """能不能分＝存檔當下驗過，或照現在的總額重驗成立。"""
    import json

    def row(ok, amount, first="110.00", total="110.00"):
        return {"raw_extraction": json.dumps({"receipt": {"total": first},
                                              "items_read": {**items_read(total=total), "ok": ok}}),
                "amount_minor": amount, "currency": "MYR"}
    assert load_items(row(True, 99900, first="1.00"))[1] is True          # 之後改了總額仍能分
    assert load_items(row(False, 11000, first="1.00"))[1] is True         # 改對總額後能分
    assert load_items(row(False, 99900, first="1.00"))[1] is False
    assert load_items({"raw_extraction": '{"receipt": {}}', "amount_minor": 1, "currency": "MYR"}) is None
    assert load_items({"raw_extraction": None, "amount_minor": 1, "currency": "MYR"}) is None


def test_boundaries():
    assert ok(items_read(("a", "50.00"), ("b", "60.00")), first="110")                     # 兩列就夠
    assert not ok(items_read(("a", "110.01"), ("b", "-0.01")), first="110")                # 負的一分錢也不行
    name = "字" * MAX_NAME
    assert parse_items_result(items_read((name, "1.00"), (name + "多", "1.00"))).items[0][0] == name
    rows = [(f"菜{k}", "1.00") for k in range(MAX_ITEMS)]
    assert len(parse_items_result(items_read(*rows)).items) == 60
    with pytest.raises(ExtractorError):
        parse_items_result(items_read(*rows, ("多的", "1.00")))
