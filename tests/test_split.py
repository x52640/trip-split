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
    ok = parse_result(result(receipt(idx=1), receipt(idx=0)), 2)
    assert [r.image_index for r in ok.receipts] == [0, 1]
    assert parse_result(result(receipt(merchant="")), 1).receipts[0].merchant is None  # 空字串＝null
    # 預設仍是一般平分（conftest.result）
    eq = parse_result(result(receipt()), 1)
    assert (eq.portions, eq.rest_keys, eq.total_override, eq.options) == ([], [], None, [])


def _portion(amount, members, per_member=False, weights=None, amount_text=None):
    return {"amount": amount, "amount_text": amount_text, "members": members, "per_member": per_member,
            "weights": weights or []}


def test_schema_accepts_custom_split():
    """IS-03：讀圖的分法跟文字意圖同形狀（portions／rest／weights／per_member／amount_text）＋ total_override。"""
    r = parse_result(result(receipt(), payer="m1", portions=[_portion("230", ["m1"]), _portion("160", ["m2"])],
                            rest={"members": [], "weights": []}), 1)
    assert r.payer_key == "m1"
    assert r.portions == [("230", ["m1"]), ("160", ["m2"])] and r.rest_keys == []
    assert r.portion_per_member == [False, False] and r.portion_weights == [{}, {}]
    r = parse_result(result(receipt(), portions=[_portion("100", ["m1"], amount_text="一百")],
                            rest={"members": ["m2", "m3"], "weights": [{"member": "m2", "weight": 2}]}), 1)
    assert r.rest_keys == ["m2", "m3"] and r.rest_weights == {"m2": 2} and r.portion_texts == ["一百"]
    r = parse_result(result(receipt(), rest={"members": ["m1", "m2"], "weights": [{"member": "m1", "weight": 2}]}), 1)
    assert r.portions == [] and r.rest_weights == {"m1": 2}                       # 只有份數
    r = parse_result(result(receipt(), portions=[_portion("50", ["m1", "m2"], per_member=True)],
                            rest={"members": [], "weights": []}), 1)
    assert r.portion_per_member == [True]
    r = parse_result(result(receipt(), total_override={"amount": "380", "amount_text": None}), 1)
    assert (r.total_override, r.total_override_text) == ("380", None)
    r = parse_result(result(receipt(), total_override={"amount": "1200", "amount_text": "1.2k"}), 1)
    assert (r.total_override, r.total_override_text) == ("1200", "1.2k")


@pytest.mark.parametrize("split", [
    {"portions": [{"amount": "-5", "amount_text": None, "members": ["m1"], "per_member": False, "weights": []}]},
    {"portions": [{"amount": "5", "amount_text": None, "members": [], "per_member": False, "weights": []}]},
    {"portions": [{"amount": "5", "amount_text": None, "members": ["m1"], "per_member": "yes", "weights": []}]},
    {"portions": [{"amount": "5", "amount_text": None, "members": ["m1"], "per_member": False,
                   "weights": [{"member": "m1", "weight": 1.5}]}]},
    {"rest": ["m1"]},
    {"rest": {"members": "m1", "weights": []}},
    {"total_override": "380"},
    {"total_override": {"amount": "3.805", "amount_text": None}},
    {"total_override": {"amount": None, "amount_text": "三百"}},
    {"payer": 1},
    {"participants": "m1"},
])
def test_schema_rejects_bad_split(split):
    with pytest.raises(ExtractorError):
        parse_result(result(receipt(), **split), 1)


def test_parse_result_options():
    """選項：每個是完整讀法（payer、participants、portions、rest、total_override）；不合格式的丟掉、重複按鈕字只留一個。"""
    good = {"label": "R 出 100、其他 M 分", "resolved": {
        "payer": None, "participants": None, "portions": [_portion("100", ["m1"])],
        "rest": {"members": ["m2"], "weights": []}, "total_override": None}}
    total = {"label": "實付 100", "resolved": {
        "payer": "m1", "participants": ["m1", "m2"], "portions": [], "rest": None,
        "total_override": {"amount": "100", "amount_text": None}}}
    bad = {"label": "壞的", "resolved": {"payer": None, "participants": None,
                                       "portions": [_portion("-1", ["m1"])], "rest": None, "total_override": None}}
    dup = {**total, "resolved": {**total["resolved"], "payer": None}}
    r = parse_result(result(receipt(), needs_clarification=True, reason="剩下的誰分？",
                            options=[good, bad, total, dup, {"label": 3}]), 1)
    assert [label for label, _ in r.options] == ["R 出 100、其他 M 分", "實付 100"]
    assert r.options[0][1]["portions"][0]["amount"] == "100"
    assert r.options[1][1]["total_override"] == {"amount": "100", "amount_text": None}
    assert set(r.options[1][1]) == {"payer", "participants", "portions", "rest", "total_override"}   # 不收 exclude
    no_opts = result(receipt())
    del no_opts["options"]
    assert parse_result(no_opts, 1).options == []                               # 舊輸出沒有 options


def test_result_schema_split_has_text_shape():
    """讀圖 schema 的分法跟文字意圖同形狀；custom 拿掉；選項是完整讀法、不收 exclude、按鈕字 ≤20。"""
    from app.extractor.schemas import PORTIONS_SCHEMA, REST_SCHEMA, RESULT_SCHEMA, TEXT_SCHEMA
    sp = RESULT_SCHEMA["properties"]["split"]
    assert set(sp["required"]) == set(sp["properties"]) == {
        "payer", "participants", "exclude", "portions", "rest", "total_override", "description"}
    assert sp["properties"]["portions"] is PORTIONS_SCHEMA is TEXT_SCHEMA["properties"]["portions"]
    assert sp["properties"]["rest"] is REST_SCHEMA is TEXT_SCHEMA["properties"]["rest"]
    tot = sp["properties"]["total_override"]["anyOf"][0]
    assert tot["required"] == ["amount", "amount_text"] and tot["properties"]["amount"]["pattern"].startswith("^\\d")
    assert "options" in RESULT_SCHEMA["required"]
    opt = RESULT_SCHEMA["properties"]["options"]
    assert opt["maxItems"] == 4 and opt["items"]["properties"]["label"]["maxLength"] == 20
    res = opt["items"]["properties"]["resolved"]
    assert set(res["required"]) == set(res["properties"]) == {"payer", "participants", "portions", "rest",
                                                              "total_override"}


def test_parse_result_rejects_incomplete_option_and_legacy_custom():
    """Codex IS-03 r1：選項缺欄位（resolved {}）不能當成「全部平分」；舊格式 custom 分攤不默默當平分。"""
    empty = {"label": "空的", "resolved": {}}
    part = {"label": "缺總額", "resolved": {"payer": None, "participants": None, "portions": [], "rest": None}}
    r = parse_result(result(receipt(), needs_clarification=True, reason="?", options=[empty, part]), 1)
    assert r.options == []
    legacy = result(receipt())
    legacy["split"]["custom"] = {"m1": "10"}
    with pytest.raises(ExtractorError):
        parse_result(legacy, 1)


def test_option_with_exclude_dropped():
    """Codex IS-03 r2：選項帶 exclude（schema 不允許）→ 整個丟掉，不默默把被排除的人加回來。"""
    o = {"label": "阿明不分", "resolved": {"payer": None, "participants": None, "exclude": ["m3"], "portions": [],
                                         "rest": None, "total_override": None}}
    assert parse_result(result(receipt(), needs_clarification=True, reason="?", options=[o]), 1).options == []
