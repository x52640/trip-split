"""原文金額的寬鬆候選、換算核對（amount_text）、名字裡的 RM、1.2k 不走回找圖片（SPEC §7.5，2026-12-10）。

起因：stress_8p 真模型測試——「M120R100阿傑300」「，2000」「2400／」「3000：」的數字被當成原文沒寫；
「1.2k 全部分」沒呼叫模型就去找圖片；「台RM阿明」的 RM 被當成馬幣；「1千2」「兩百五」模型讀懂了也只能提問。
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from app import intent as intent_mod
from app.extractor.base import parse_text_intent
from app.text_parser import amount_value, currencies_in, normalize, parse_entry, written_value

from .conftest import image_at, intent, post_events
from .test_multi_items import item, multi

TODAY = date(2026, 12, 10)


def parsed(text):
    return parse_entry(normalize(text), [], TODAY)


@pytest.fixture
def ready(bot):
    bot.setup_roster()        # m1 Remus(Uuser1) m2 阿明(Uming) m3 小王(Uwang) m4 阿傑(Ujie)
    bot.n = 100
    return bot


def expenses(bot):
    return bot.rows("SELECT * FROM expenses ORDER BY seq_no")


def shares(bot, seq=1) -> dict[str, int]:
    return {r[0]: r[1] for r in bot.rows(
        "SELECT m.nickname, s.share_minor FROM expense_shares s JOIN expenses e USING (expense_id) "
        "JOIN members m ON m.member_id=s.member_id WHERE e.seq_no=?", (seq,))}


def with_text(r: dict, amount_text=None, portions=(), rest=None) -> dict:
    """portions：[(金額, 原文寫法, [key…])]。"""
    r = {**r, "amount_text": amount_text}
    r["portions"] = [{"amount": a, "amount_text": t, "members": list(ms)} for a, t, ms in portions]
    r["rest"] = {"members": list(rest)} if rest is not None else None
    return r


# ---- 1. 寬鬆的原文數字候選（規則備援的嚴格版不變）----

@pytest.mark.parametrize("text, numbers", [
    ("M120R100阿傑300", ["120", "100", "300"]),
    ("晚餐，2000，酒，1000 全部分", ["2000", "1000"]),
    ("2400／3 全部分", ["2400", "3"]),
    ("酒錢3000：阿明出1000", ["3000", "1000"]),
    ("午餐 RM1,200 全部分", ["1200"]),
])
def test_loose_numbers_catch_glued_digits(text, numbers):
    assert parsed(text).numbers == numbers


@pytest.mark.parametrize("text, numbers", [
    ("12/3 晚餐 300", ["300"]),               # 日期
    ("3點 晚餐 2碗 300", ["300"]),            # 時間、數量
    ("2026-12-01 #5 午餐 80", ["80"]),        # ISO 日期、帳號
    ("10分鐘 計程車 25", ["25"]),
])
def test_loose_numbers_still_skip_dates_times_units(text, numbers):
    assert parsed(text).numbers == numbers


def test_strict_rule_parse_unchanged():
    p = parsed("M120R100阿傑300")
    assert p.candidates == ["300"] and p.amount == "300"
    assert parsed("晚餐，2000，酒，1000 全部分").candidates == []
    assert parsed("1,2000 午餐").error.startswith("金額格式")          # 千分位錯誤照擋


def test_glued_amounts_pass_fact_check(ready, fake_extractor):
    """「M120R100阿傑300」：模型讀成三份、沒寫總額 → 每份都是原文數字 → 記成 520。"""
    fake_extractor.text_results = [with_text(intent(amount="520", description="宵夜"),
                                             portions=[("120", None, ["m1"]), ("100", None, ["m2"]),
                                                       ("300", None, ["m4"])], rest=[])]
    assert ready.send("宵夜 M120R100阿傑300").startswith("✅ #1")
    assert shares(ready) == {"Remus": 12000, "阿明": 10000, "阿傑": 30000}


def test_fullwidth_comma_amount_passes(ready, fake_extractor):
    fake_extractor.text_results = [intent(amount="2000", description="晚餐")]
    assert ready.send("晚餐，2000，全部分").startswith("✅ #1")
    assert expenses(ready)[0]["amount_minor"] == 200000


def test_date_digits_still_rejected(ready, fake_extractor):
    fake_extractor.text_results = [intent(amount="12", description="晚餐")]
    assert intent_mod.ASK_AMOUNT in ready.send("12/3 晚餐 兩百五 全部分")
    assert expenses(ready) == []


# ---- 2. 像金額的寫法交給模型，不走回找圖片 ----

@pytest.mark.parametrize("text", ["1.2k 全部分", "兩百五 全部分", "一萬二 大家分", "90*3 全部分", "五十 全部分"])
def test_amount_like_goes_to_model(ready, fake_extractor, text):
    post_events(ready.client, [image_at("I1", "500", ts=1_700_000_000_000 - 1000)])
    ready.drain()
    fake_extractor.text_results = [intent(amount=None, clarify="這筆的金額是多少？")]
    ready.send(text)
    assert len(fake_extractor.text_calls) == 1 and fake_extractor.calls == []


def test_plain_split_still_looks_back(ready, fake_extractor):
    post_events(ready.client, [image_at("I1", "500", ts=1_700_000_000_000 - 1000)])
    ready.drain()
    assert ready.send("全部分").startswith("✅ #1")
    assert fake_extractor.text_calls == [] and len(fake_extractor.calls) == 1
    assert not parsed("全部分").amount_hint and not parsed("記 3 個人分").amount_hint


# ---- 3. 幣別要跟金額連在一起 ----

@pytest.mark.parametrize("text", ["RM 50", "RM50", "50RM", "50 RM", "50 馬幣", "rm50", "午餐 50 RM 全部分"])
def test_rm_next_to_amount_is_myr(text):
    assert currencies_in(normalize(text)) == {"MYR"}
    assert parsed(text).currency == "MYR"


@pytest.mark.parametrize("text", ["RM阿明小明1000", "台RM阿明 1000", "晚餐 1000 給RM阿明"])
def test_rm_inside_name_is_not_currency(text):
    assert currencies_in(normalize(text)) == set()
    assert parsed(text).currency is None


def test_rm_in_name_no_currency_conflict(ready, fake_extractor):
    """以前「RM阿明 … 1000 台幣」的 RM 被當馬幣 → 幣別互相矛盾。"""
    fake_extractor.text_results = [intent(amount="1000", payer="m2", description="晚餐")]
    out = ready.send("RM阿明 晚餐 1000 台幣")
    assert out.startswith("✅ #1") and expenses(ready)[0]["currency"] == "TWD"
    assert currencies_in("NT$300") == {"TWD"} and currencies_in("晚餐 TWD 300") == {"TWD"}


# ---- 4. 中文數字、k、算式：模型換算＋抄原文寫法，程式再算一次 ----

@pytest.mark.parametrize("text, value", [
    ("1千2", "1200"), ("兩百五", "250"), ("一萬二", "12000"), ("三千五", "3500"), ("1.2k", "1200"),
    ("90*3", "270"), ("90 x 3", "270"), ("90×3", "270"), ("3000-500", "2500"), ("100+50*2", "200"),
    ("1,200", "1200"), ("十五", "15"), ("二十", "20"), ("兩百五十元", "250"), ("一千零五", "1005"),
    ("1萬2000", "12000"), ("1.5萬", "15000"), ("2K", "2000"), ("RM50", "50"),
])
def test_amount_value(text, value):
    assert amount_value(text) == Decimal(value)


@pytest.mark.parametrize("text", ["百五", "一二", "3/2", "abc", "0", "1-2", "兩百五阿明", "90**3", "", None])
def test_amount_value_rejects(text):
    assert amount_value(text) is None


def test_written_value_needs_text_in_message_and_special_form():
    pool = parsed("晚餐 1千2 12/3 全部分").amount_pool
    assert written_value(pool, "1千2") == Decimal(1200)
    assert written_value(pool, "1 千 2") == Decimal(1200)      # 空白不影響
    assert written_value(pool, "1千3") is None                  # 不是原文
    assert written_value(pool, "12") is None                    # 純數字走一般候選（日期已排除）


def test_chinese_amount_recorded(ready, fake_extractor):
    fake_extractor.text_results = [with_text(intent(amount="1200", description="晚餐"), "1千2")]
    assert ready.send("晚餐 1千2 全部分").startswith("✅ #1")
    assert expenses(ready)[0]["amount_minor"] == 120000


@pytest.mark.parametrize("amount, text", [
    ("1200", None),          # 沒抄原文寫法
    ("1300", "1千2"),        # 換算不符
    ("1300", "1千3"),        # 原文沒有
])
def test_chinese_amount_unverified_asks(ready, fake_extractor, amount, text):
    fake_extractor.text_results = [with_text(intent(amount=amount, description="晚餐"), text)]
    assert intent_mod.ASK_AMOUNT in ready.send("晚餐 1千2 全部分")
    assert expenses(ready) == []


def test_k_and_formula_amounts(ready, fake_extractor):
    fake_extractor.text_results = [with_text(intent(amount="1200", description="酒"), "1.2k"),
                                   with_text(intent(amount="270", description="門票"), "90*3")]
    assert ready.send("酒 1.2k 全部分").startswith("✅ #1")
    assert ready.send("門票 90*3 全部分").startswith("✅ #2")
    assert [e["amount_minor"] for e in expenses(ready)] == [120000, 27000]


def test_portion_amount_text(ready, fake_extractor):
    """「酒錢一萬二 阿明出兩百五 其他平分」：portion 的金額也可以換算。"""
    fake_extractor.text_results = [with_text(intent(amount="12000", description="酒錢"), "一萬二",
                                             portions=[("250", "兩百五", ["m2"])],
                                             rest=["m1", "m3", "m4"])]
    assert ready.send("酒錢一萬二 阿明出兩百五 其他平分").startswith("✅ #1")
    got = shares(ready)
    assert got["阿明"] == 25000 and sum(got.values()) == 1200000


def test_portion_amount_text_wrong_asks(ready, fake_extractor):
    fake_extractor.text_results = [with_text(intent(amount="12000"), "一萬二",
                                             portions=[("300", "兩百五", ["m2"])], rest=["m1", "m3"])]
    assert intent_mod.ASK_SHARES in ready.send("酒錢一萬二 阿明出兩百五 其他平分")


def test_multi_items_accept_converted_amounts(ready, fake_extractor):
    it1 = {**item("午餐", "250"), "amount_text": "兩百五"}
    it2 = {**item("酒", "1200", ["m1"]), "amount_text": "1千2"}
    fake_extractor.text_results = [multi(it1, it2, item("飲料", "30"))]
    out = ready.send("午餐兩百五 酒1千2 飲料30 酒算 @Uuser1 其他全部分", user="Uming")
    assert out.startswith("🧾 一次記 3 筆")


def test_multi_items_still_need_every_written_amount(ready, fake_extractor):
    it1 = {**item("午餐", "250"), "amount_text": "兩百五"}
    fake_extractor.text_results = [multi(it1, {**item("酒", "1200"), "amount_text": "1千2"})]
    out = ready.send("午餐兩百五 酒1千2 飲料30 全部分", user="Uming")      # 漏了 30
    assert "金額跟你寫的數字對不上" in out
    fake_extractor.text_results = [multi(item("午餐", "250"), item("飲料", "30"))]
    out = ready.send("午餐兩百五 飲料30 全部分", user="Uming")              # 250 沒抄寫法
    assert "金額跟你寫的數字對不上" in out
    assert expenses(ready) == []


def test_multi_glued_numbers(ready, fake_extractor):
    fake_extractor.text_results = [multi(item("午餐", "2000"), item("酒", "1000"))]
    assert ready.send("午餐，2000，酒，1000 全部分", user="Uming").startswith("🧾 一次記 2 筆")


# ---- schema：舊輸出沒有 amount_text 照樣解析 ----

def test_parse_amount_text_fields_optional():
    old = parse_text_intent({**intent(amount="100"), "portions": [{"amount": "50", "members": ["m1"]}],
                             "rest": {"members": ["m2"]}, "items": []})
    assert old.amount_text is None and old.portions == [("50", ["m1"])] and old.portion_texts == [None]
    new = parse_text_intent(with_text(intent(amount="1200"), " 1千2 ", portions=[("250", "兩百五", ["m1"])],
                                      rest=["m2"]))
    assert new.amount_text == "1千2" and new.portion_texts == ["兩百五"]
    m = parse_text_intent({**multi({**item("a", "250"), "amount_text": "兩百五"}, item("b", "30"))})
    assert [i.amount_text for i in m.items] == ["兩百五", None]
    assert parse_text_intent({**intent(amount="5"), "amount_text": 5}).amount_text is None


def test_schema_and_prompt_mention_amount_text():
    from pathlib import Path

    from app.extractor.schemas import RESOLVED_KEYS, TEXT_SCHEMA
    assert "amount_text" in TEXT_SCHEMA["required"] and "amount_text" in RESOLVED_KEYS
    assert "amount_text" in TEXT_SCHEMA["properties"]["items"]["items"]["required"]
    assert "amount_text" in TEXT_SCHEMA["properties"]["portions"]["items"]["required"]
    prompt = Path("app/extractor/prompt_text.md").read_text()
    assert "amount_text" in prompt and "written as digits" not in prompt
