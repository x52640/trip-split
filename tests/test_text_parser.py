"""規則式文字解析（SPEC §7.4、§12、§15.1）。"""

from __future__ import annotations

from datetime import date

import pytest

from app.text_parser import Who, norm_name, parse_entry

NAMES = [norm_name(n) for n in ("Remus", "阿明", "小王", "阿傑")]
TODAY = date(2027, 1, 10)


def parse(text):
    return parse_entry(text, NAMES, TODAY)


def test_dinner_payer_all():
    p = parse("晚餐 120 阿明付 全部分")
    assert (p.amount, p.currency, p.description) == ("120", None, "晚餐")
    assert p.payer == Who("name", "阿明")
    assert p.split.kind == "all"
    assert p.error is None and not p.needs_llm


@pytest.mark.parametrize("text, amount", [
    ("晚餐 120 4人分", "120"),
    ("晚餐 #12 120", "120"),
    ("2027-01-09 午餐 86.40", "86.40"),
    ("1/9 午餐 86.40", "86.40"),
    ("1月9日 午餐 86.40", "86.40"),
    ("19:30 晚餐 88", "88"),
    ("7-11 咖啡 5.5", "5.5"),
    ("晚餐120", "120"),
    ("住宿 1,200", "1200"),
])
def test_non_amount_numbers_ignored(text, amount):
    p = parse(text)
    assert p.error is None
    assert p.amount == amount
    assert p.candidates == [amount]


def test_dates_set_occurred_on():
    assert parse("2027-01-09 午餐 86.40").occurred_on == date(2027, 1, 9)
    assert parse("昨天 午餐 86.40").occurred_on == date(2027, 1, 9)
    assert parse("2027-02-30 午餐 1").error == "日期不正確"


def test_count_split_number_not_amount():
    p = parse("晚餐 120 4人分")
    assert p.split.kind == "count" and p.split.count == 4
    p = parse("晚餐 120 三人分")
    assert p.split.count == 3


@pytest.mark.parametrize("text, cur", [
    ("RM 12", "MYR"), ("RM12", "MYR"), ("12 MYR", "MYR"), ("馬幣 12", "MYR"),
    ("NT$500", "TWD"), ("500 台幣", "TWD"), ("TWD 500", "TWD"), ("12元", None),
])
def test_currencies(text, cur):
    p = parse("晚餐 " + text)
    assert p.currency == cur and p.amount in ("12", "500")


def test_currency_conflict():
    assert parse("住宿 TWD 300 馬幣").error == "一句話裡有 TWD、MYR 兩種幣別，請分開記"   # §5.5 混幣擋下


def test_three_decimals_kept_not_truncated():
    # 解析器不截斷；金額驗證才拒絕（見 test_split）
    assert parse("午餐 1.005").amount == "1.005"


def test_bad_thousands_grouping_asks():
    assert "金額格式不清楚" in parse("咖啡 1,2").error


def test_multiple_amounts_need_llm():
    p = parse("飲料 12 15")
    assert p.amount is None and p.candidates == ["12", "15"] and p.needs_llm


@pytest.mark.parametrize("text", ["明天9點集合", "我吃了2碗飯", "哈哈 3 個人都醉了", "10分鐘後到",
                                  "住 2 晚", "3點半 見", "9點10分 出發"])
def test_quantity_and_time_not_amount(text):
    p = parse(text)
    assert p.amount is None and p.candidates == [] and not p.has_entry_signal


def test_units_dont_break_amount_or_split():
    p = parse("早餐 2杯咖啡 15 4人分")
    assert (p.amount, p.split.kind, p.split.count) == ("15", "count", 4)
    assert parse("9點半 早餐 15 全部分").amount == "15"


@pytest.mark.parametrize("text", ["晚餐好好吃，我們分一分", "大家分享一下", "等10分鐘", "除了他以外都醉了"])
def test_casual_words_not_split_clause(text):
    p = parse(text)
    assert p.split is None and not p.has_split_semantics and p.error is None


@pytest.mark.parametrize("text, signal", [
    ("晚餐 120", False), ("晚餐 120 全部分", True), ("計程車 300 阿明付", True),
    ("午餐 台幣 450", True), ("晚餐 $50", True), ("門票 900 除了 小王", True), ("晚餐 50 ⟦0⟧", True),
])
def test_entry_signal(text, signal):
    assert parse(text).has_entry_signal is signal


def test_payer_alone_is_not_split_semantics():
    p = parse("阿明付")
    assert p.payer is not None and not p.has_split_semantics


def test_chinese_amount_needs_llm():
    assert parse("晚餐 一百二十元").needs_llm


@pytest.mark.parametrize("text, kind, people", [
    ("我跟阿明分", "list", [Who("me", ""), Who("name", "阿明")]),
    ("阿明 小王 分", "list", [Who("name", "阿明"), Who("name", "小王")]),
    ("阿明跟小王分", "list", [Who("name", "阿明"), Who("name", "小王")]),
    ("除了阿傑", "exclude", [Who("name", "阿傑")]),
    ("除了 阿傑 小王", "exclude", [Who("name", "阿傑"), Who("name", "小王")]),
    ("全部分", "all", []),
    ("平分", "default", []),
])
def test_split_clauses(text, kind, people):
    p = parse(text)
    assert p.error is None and p.amount is None
    assert p.split.kind == kind and p.split.people == people
    assert p.has_split_semantics and p.has_entry_signal


def test_unknown_name_kept_for_resolution():
    p = parse("晚餐 120 我跟小李分")
    assert p.split.people == [Who("me", ""), Who("name", "小李")]
    assert parse("晚餐 120 小李付").payer == Who("name", "小李")


def test_mention_payer_not_participant():
    p = parse("⟦0⟧付 晚餐 50 ⟦1⟧ ⟦2⟧ 分")
    assert p.payer == Who("mention", "0")
    assert p.split.people == [Who("mention", "1"), Who("mention", "2")]
    p = parse("⟦0⟧ 付 晚餐 50")
    assert p.payer == Who("mention", "0") and p.split is None


def test_loose_mentions_are_participants():
    p = parse("晚餐 50 ⟦0⟧ ⟦1⟧")
    assert p.split.kind == "list" and len(p.split.people) == 2
    assert p.description == "晚餐"


def test_contradictory_splits_rejected():
    assert "不只一種" in parse("晚餐 120 全部分 我跟阿明分").error
    assert "不只一次" in parse("晚餐 120 阿明付 小王付").error


def test_no_amount_no_split_is_plain():
    p = parse("說說看")
    assert p.amount is None and not p.has_split_semantics and not p.needs_llm


def test_name_casefold_nfkc():
    p = parse("ＲＥＭＵＳ付 晚餐 10")
    assert p.payer == Who("name", "REMUS")


@pytest.mark.parametrize("text, payer", [
    ("水果299 是 ⟦0⟧ 付款, 全部分", Who("mention", "0")),
    ("水果299 阿明 付款 全部分", Who("name", "阿明")),
    ("水果299 阿明 付錢 全部分", Who("name", "阿明")),
    ("水果299 ⟦0⟧ 付錢 全部分", Who("mention", "0")),
    ("水果299 阿明 先付 全部分", Who("name", "阿明")),
    ("水果299 ⟦0⟧ 先付款 全部分", Who("mention", "0")),
    ("水果299 阿明 付的 全部分", Who("name", "阿明")),
    ("水果299 ⟦0⟧ 付的 全部分", Who("mention", "0")),
    ("水果299 我 先付錢 全部分", Who("me", "")),
    ("水果299 是 阿明 付的 全部分", Who("name", "阿明")),
    ("水果299 由 阿明 付款 全部分", Who("name", "阿明")),
    ("水果299 由 ⟦0⟧ 付 全部分", Who("mention", "0")),
    ("水果299 阿明付款, 全部分", Who("name", "阿明")),
    ("水果299 是阿明付 全部分", Who("name", "阿明")),
])
def test_spaced_payer_verb(text, payer):
    """人跟「付款／付錢／先付／付的」之間有空格、前面有「是／由」也要認得付款人，不留在描述裡。"""
    p = parse(text)
    assert p.payer == payer
    assert p.split.kind == "all" and not p.split.people
    assert (p.amount, p.description, p.error) == ("299", "水果", None)


def test_payer_filler_kept_elsewhere():
    """「是」沒有緊接付款人 → 照舊留在描述。"""
    p = parse("這是 晚餐 300 全部分")
    assert (p.payer, p.split.kind, p.description, p.error) == (None, "all", "這是 晚餐", None)
    p = parse("是 晚餐 300 全部分")
    assert (p.payer, p.description) == (None, "是 晚餐")


def test_spaced_payer_verb_any_word_is_candidate():
    """長動詞前不含數字的詞都當付款人候選（跟單獨「付」一樣）；未登記名字之後報找不到成員，不默默記成發訊息的人。"""
    p = parse("小李 付款 300 全部分")
    assert (p.payer, p.error) == (Who("name", "小李"), None)
    assert parse("小李 付 300 全部分").payer == Who("name", "小李")
    p = parse("水果 付款 300")
    assert (p.payer, p.description) == (Who("name", "水果"), None)
    assert "不只一次" in parse("晚餐 120 阿明 付款 小王付").error


@pytest.mark.parametrize("text, desc", [
    ("付 300", "付"),
    ("已 付款 晚餐 300", "已 付款 晚餐"),
    ("晚餐 300 還沒 付錢", "晚餐 還沒 付錢"),
    ("水果299 付款", "水果 付款"),
    ("水果299 先付款", "水果 先付款"),
    ("晚餐 300 已付款", "晚餐 已付款"),
])
def test_spaced_payer_verb_not_payer(text, desc):
    """前一個詞是副詞、含數字或根本沒有 → 不是付款人，照舊留在描述。"""
    p = parse(text)
    assert (p.payer, p.description, p.error) == (None, desc, None)


@pytest.mark.parametrize("text, payer", [
    ("水果300 阿明 幫忙付的。", Who("name", "阿明")),
    ("水果300 阿明幫忙付", Who("name", "阿明")),
    ("水果300 阿明 幫我付", Who("name", "阿明")),
    ("水果300 阿明幫大家付了", Who("name", "阿明")),
    ("水果300 阿明 代付", Who("name", "阿明")),
    ("水果300 阿明 先幫忙付", Who("name", "阿明")),
    ("水果300 阿明幫忙先付", Who("name", "阿明")),
    ("水果300 阿明付了", Who("name", "阿明")),
    ("水果300 阿明 付了", Who("name", "阿明")),
    ("水果300 ⟦0⟧ 幫忙付的", Who("mention", "0")),
    ("水果300 由 阿明 幫忙付", Who("name", "阿明")),
])
def test_payer_helper_words(text, payer):
    """「M 幫忙付的」：幫忙／幫我／幫大家／代／先幫忙 不是名字的一部分；「付了」也認得。"""
    p = parse(text)
    assert (p.payer, p.amount, p.description, p.error) == (payer, "300", "水果", None)


def test_payer_helper_without_person_is_not_payer():
    """前面沒有可當付款人的詞（金額、副詞）→ 「幫忙付」不是付款人片語，也不會變成找不到成員「幫忙」。"""
    p = parse("水果300 幫忙付")
    assert p.payer is None and p.error is None
    p = parse("水果300 已 幫忙付")
    assert p.payer is None and p.error is None
