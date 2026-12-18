"""金額、平分、驗算、抽取 schema（SPEC §8.2–§8.4、§15.1、§15.3a）。"""

from __future__ import annotations

import pytest

from app.extractor import ExtractorError, parse_result
from app.extractor.base import Receipt, arithmetic_check
from app.ledger import AmountError, LedgerError, parse_amount_minor, split_equal

from .conftest import receipt, result

MAX = 100_000_000


@pytest.mark.parametrize("text, minor", [("120", 12000), ("86.40", 8640), ("0.01", 1), ("1.5", 150)])
def test_amount_ok(text, minor):
    assert parse_amount_minor(text, "TWD", max_minor=MAX) == minor


@pytest.mark.parametrize("text, code", [
    ("1.005", "too_many_decimals"), ("0", "not_positive"), ("0.00", "not_positive"),
    ("-5", "not_positive"), ("NaN", "format"), ("Infinity", "format"), ("1e3", "format"),
    ("", "format"), ("1000000.01", "too_large"),
])
def test_amount_rejected(text, code):
    with pytest.raises(AmountError) as exc:
        parse_amount_minor(text, "TWD", max_minor=MAX)
    assert exc.value.code == code


def test_split_remainder_payer_first():
    assert split_equal(10000, [3, 1, 2], payer_id=2) == [(2, 3334), (1, 3333), (3, 3333)]


def test_split_payer_not_participant():
    assert split_equal(10000, [3, 1, 2], payer_id=9) == [(1, 3334), (2, 3333), (3, 3333)]


def test_split_zero_shares_allowed():
    shares = split_equal(2, [1, 2, 3, 4], payer_id=1)
    assert shares == [(1, 1), (2, 1), (3, 0), (4, 0)]
    assert sum(s for _, s in shares) == 2


@pytest.mark.parametrize("n", [1, 2, 3, 4])
def test_split_sums(n):
    for amount in (1, 99, 8640, 12345, 100):
        assert sum(s for _, s in split_equal(amount, list(range(1, n + 1)), 1)) == amount


def test_split_empty_or_duplicate():
    with pytest.raises(LedgerError):
        split_equal(100, [], 1)
    with pytest.raises(LedgerError):
        split_equal(100, [1, 1], 1)


def R(**kw) -> Receipt:
    return parse_result(result(receipt(**kw)), 1).receipts[0]


def test_arith_primary_ok():
    # SPEC 範例：73.85 + 7.39 + 5.17 − 0.01 = 86.40
    r = R(total="86.40", subtotal="73.85", service_charge="7.39", tax="5.17", rounding="-0.01",
          tax_included=False)
    assert arithmetic_check(r) == ("ok", None)


def test_arith_gst_included_ok():
    # 類 sroie/050：GST 含在價內
    r = R(total="593.10", subtotal="593.10", tax="33.57", tax_included=True)
    assert arithmetic_check(r) == ("ok", None)


def test_arith_alternatives():
    # 小計已是折扣後金額
    assert arithmetic_check(R(total="30.00", subtotal="30.00", discount="3.00")) == ("ok_alt", "no_discount")
    # 模型把 tax_included 判反
    assert arithmetic_check(R(total="100.00", subtotal="100.00", tax="6.00", tax_included=False)) == \
        ("ok_alt", "flip_tax")


def test_arith_edited_total_mismatch():
    r = R(total="600.00", subtotal="593.10", tax="33.57", tax_included=True)
    assert arithmetic_check(r) == ("mismatch", None)


def test_arith_no_subtotal_unchecked():
    assert arithmetic_check(R(total="12.00")) == (None, None)


def test_schema_validation():
    with pytest.raises(ExtractorError):
        parse_result(result(receipt(idx=0), receipt(idx=0)), 2)  # 重複 image_index
    with pytest.raises(ExtractorError):
        parse_result(result(receipt(idx=0)), 2)                  # 少圖
    with pytest.raises(ExtractorError):
        parse_result(result(receipt(total="1.005")), 1)          # 超過兩位小數
    with pytest.raises(ExtractorError):
        parse_result(result(receipt(idx=0)), 0)                  # 純文字需 image_index=null
    with pytest.raises(ExtractorError):
        parse_result(result(receipt(), custom=None) | {"split": {"custom": {"a": 1}}}, 1)
    ok = parse_result(result(receipt(idx=1), receipt(idx=0)), 2)
    assert [r.image_index for r in ok.receipts] == [0, 1]
    assert parse_result(result(receipt(merchant="")), 1).receipts[0].merchant is None  # 空字串＝null
