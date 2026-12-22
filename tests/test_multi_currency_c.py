"""多幣別 C 批（記帳辨識）：§5.5 文字／讀圖／按鈕／還款的幣別決定、放開 INPUT_CODES、§5.2 寫入驗證走到按鈕、
§5.8 LIFF 記帳表單幣別（表單本身的測試在 test_liff.py）。"""

from __future__ import annotations

import dataclasses

import pytest

from app import currency, ledger
from app.text_parser import parse_entry

from .conftest import intent, receipt, result
from .test_choices_flex import choice_buttons, expenses, send_image, tap
from .test_multi_currency_b import set_group
from .test_multi_items import item, multi
from .test_split_weights import custom


@pytest.fixture
def settings(settings):
    return dataclasses.replace(settings, settle_flex=True, default_currency="TWD")


@pytest.fixture
def ready(bot):
    bot.setup_roster()        # m1 Remus(Uuser1) m2 阿明(Uming) m3 小王(Uwang) m4 阿傑(Ujie)
    bot.n = 100
    return bot


def recorded(bot) -> list[tuple[int, str]]:
    return [(e["amount_minor"], e["currency"]) for e in expenses(bot)]


def shares_of(bot, seq: int = 1) -> dict[str, int]:
    rows = bot.rows("SELECT m.nickname, s.share_minor FROM expense_shares s JOIN members m USING (member_id) "
                    "JOIN expenses e USING (expense_id) WHERE e.seq_no=?", (seq,))
    return {r[0]: r[1] for r in rows}


def llm(amount: str, cur: str | None = None, desc: str = "晚餐", **kw) -> dict:
    return {**intent("expense", amount=amount, description=desc, **kw), "currency": cur}


# ---- 放開 INPUT_CODES ----

def test_input_codes_removed_and_unknown_cap_is_widest():
    assert not hasattr(currency, "INPUT_CODES")
    assert currency.max_minor(None) == 1_000_000_000 * 100


def test_big_idr_not_blocked_before_currency_known(ready, fake_line, fake_extractor):
    """§8 寫入驗證：大額 IDR 在幣別確定前不被舊上限（1,000,000.00）擋。"""
    set_group(ready, currency="IDR")
    out = send_image(ready, fake_extractor, result(receipt(currency=None, total="2500000")))
    assert "看不出幣別" in out and "超過" not in out
    assert "IDR 印尼盾" in choice_buttons(fake_line)
    tap(ready, choice_buttons(fake_line)["IDR 印尼盾"])
    assert recorded(ready) == [(250_000_000, "IDR")]


# ---- 文字：幣別怎麼決定（§5.5）----

def test_alias_word_written_records_directly(ready, fake_extractor):
    """「早餐 18 鎂」：別名表收了「鎂」→ 直接 USD（不管模型回什麼）。"""
    fake_extractor.text_results = [llm("18", "USD", "早餐")]
    assert ready.send("早餐 18 鎂 全部分").startswith("記帳：#1 USD 18.00")
    assert recorded(ready) == [(1800, "USD")]


def test_model_currency_not_in_text_asks(ready, fake_line, fake_extractor):
    """原文沒有規則認得的幣別寫法、模型回 USD（預設 TWD）→ 按鈕問 USD／TWD，不默默記。"""
    fake_extractor.text_results = [llm("18", "USD", "早餐")]
    out = ready.send("早餐 18 刀 全部分")
    assert "是哪個幣別" in out and recorded(ready) == []
    assert list(choice_buttons(fake_line)) == ["USD 美金", "TWD 台幣", "取消"]
    assert tap(ready, choice_buttons(fake_line)["USD 美金"]).startswith("記帳：#1 USD 18.00")
    assert recorded(ready) == [(1800, "USD")]


def test_bare_number_model_usd_asks(ready, fake_line, fake_extractor):
    """「晚餐 120」模型回 USD：一樣問、不默默記。"""
    fake_extractor.text_results = [llm("120", "USD")]
    ready.send("晚餐 120 全部分")
    assert recorded(ready) == [] and list(choice_buttons(fake_line)) == ["USD 美金", "TWD 台幣", "取消"]
    assert "#1" in ready.send("TWD")                        # 打字回答（卡上的選項）
    assert recorded(ready) == [(12000, "TWD")]


def test_model_equals_default_records(ready, fake_extractor):
    fake_extractor.text_results = [llm("120", "TWD")]
    assert ready.send("晚餐 120 全部分") == "記帳：#1 TWD 120.00"


def test_rule_wins_over_model(ready, fake_extractor):
    """規則 JPY、模型 USD → JPY（原文明寫的為準）。"""
    fake_extractor.text_results = [llm("1200", "USD", "拉麵")]
    assert ready.send("拉麵 1200 日圓 全部分").startswith("記帳：#1 JPY ")
    assert recorded(ready) == [(120000, "JPY")]


def test_two_currencies_in_one_sentence_blocked(ready, fake_extractor):
    fake_extractor.text_results = [llm("300")]
    assert ready.send("住宿 JPY 300 韓元") == "一句話裡有 JPY、KRW 兩種幣別，請分開記"
    assert recorded(ready) == []


def test_mixed_alias_and_bare_dollar_blocked_in_multi(ready, fake_extractor):
    """泰國群組「午餐 JPY 1200，咖啡 $20」→ 擋（多筆整句只用一個幣別，不能讓咖啡跟著記成 JPY）。"""
    set_group(ready, currency="THB")
    fake_extractor.text_results = [{**multi(item("午餐", "1200"), item("咖啡", "20")), "currency": "JPY"}]
    out = ready.send("午餐 JPY 1200，咖啡 $20 全部分")
    assert out == "一句話裡有 JPY 跟單獨的「$」，可能是兩種幣別，請分開記" and recorded(ready) == []


def test_model_unsupported_goes_other(ready, fake_extractor):
    """不支援的幣別（規則沒有寫法、模型回報 MXN）→ OTHER 流程；原本的例子南非幣 UB-01 起直接記。"""
    fake_extractor.text_results = [llm("300", "MXN")]
    out = ready.send("晚餐 300 墨幣 全部分")
    assert "MXN" in out and "不在支援清單" in out and recorded(ready) == []


def test_rule_path_former_unsupported_recorded(ready):
    assert ready.send("晚餐 300 南非幣 全部分").startswith("記帳：#1 ZAR ")
    assert recorded(ready) == [(30000, "ZAR")]


@pytest.mark.parametrize("default,text,want", [("TWD", "晚餐 $100 全部分", "TWD"), ("USD", "晚餐 $100 全部分", "USD"),
                                               ("JPY", "拉麵 ¥1200 全部分", "JPY"), ("CNY", "麵 ¥12 全部分", "CNY"),
                                               ("THB", "晚餐 100元 全部分", "THB")])
def test_bare_symbol_uses_default_when_it_fits(ready, default, text, want):
    set_group(ready, currency=default)
    assert ready.send(text).startswith(f"記帳：#1 {want} ")


def test_bare_dollar_in_thai_group_asks_usd_or_thb(ready, fake_line, fake_extractor):
    set_group(ready, currency="THB")
    fake_extractor.text_results = [llm("20", "USD", "咖啡")]       # 單獨 $：不用 M
    ready.send("咖啡 $20 全部分")
    assert recorded(ready) == [] and list(choice_buttons(fake_line)) == ["USD 美金", "THB 泰銖", "取消"]
    tap(ready, choice_buttons(fake_line)["THB 泰銖"])
    assert recorded(ready) == [(2000, "THB")]


def test_bare_yen_in_twd_group_asks_jpy_or_cny_and_decimal_jpy_blocked(ready, fake_line):
    """¥ 在台灣群組 → 問 JPY／CNY；金額有小數時選 JPY → 寫入驗證擋（題目留著），改選 CNY 成功。"""
    ready.send("麵 ¥12.50 全部分")                               # 規則備援路徑
    bs = choice_buttons(fake_line)
    assert list(bs) == ["JPY 日圓", "CNY 人民幣", "取消"]
    out = tap(ready, bs["JPY 日圓"])
    assert "日圓沒有小數" in out and recorded(ready) == []
    tap(ready, bs["CNY 人民幣"])
    assert recorded(ready) == [(1250, "CNY")]


def test_weights_survive_currency_button(ready, fake_line, fake_extractor):
    """份數經過按鈕：「晚餐 $100 阿明兩份」在泰國群組 → 按 USD → 份數正確入帳（item_from 把份數 key 轉回整數）。"""
    set_group(ready, currency="THB")
    fake_extractor.text_results = [{**custom("100", rest=["m1", "m2", "m3", "m4"], rest_weights=[("m2", 2)],
                                             description="晚餐"), "currency": None}]
    ready.send("晚餐 $100 阿明兩份")
    tap(ready, choice_buttons(fake_line)["USD 美金"])
    assert recorded(ready) == [(10000, "USD")]
    assert shares_of(ready) == {"Remus": 2000, "阿明": 4000, "小王": 2000, "阿傑": 2000}


def test_zero_decimal_weights_via_button_use_yen_units(ready, fake_line, fake_extractor):
    """JPY 1000 份數 1:2:1 經過按鈕：以 1 日圓分配零頭（250／500／250），每份都是 100 的倍數。"""
    fake_extractor.text_results = [{**custom("1000", rest=["m1", "m2", "m3"], rest_weights=[("m2", 2)],
                                             description="壽司"), "currency": "JPY"}]
    ready.send("壽司 1000 円 阿明兩份")
    assert recorded(ready) == [(100000, "JPY")]
    assert shares_of(ready) == {"Remus": 25000, "阿明": 50000, "小王": 25000}


# ---- 還款（§5.5：同一套）----

def test_repay_model_currency_not_in_text_asks(ready, fake_line, fake_extractor):
    fake_extractor.text_results = [{**intent("repay", amount="50", payer="m1", participants=["m2"]),
                                    "currency": "USD"}]
    out = ready.send("我還阿明 50")
    assert "這筆還款是哪個幣別" in out and recorded(ready) == []
    bs = choice_buttons(fake_line)
    assert list(bs) == ["USD 美金", "TWD 台幣", "❌ 取消"]
    assert "已登記" in tap(ready, bs["USD 美金"])
    assert ready.rows("SELECT kind, amount_minor, currency FROM expenses")[0][:] == ("repayment", 5000, "USD")


def test_repay_written_currency_used(ready, fake_extractor):
    fake_extractor.text_results = [{**intent("repay", amount="1200", payer="m1", participants=["m2"]),
                                    "currency": "USD"}]
    out = ready.send("我還阿明 1200 日圓")
    assert "JPY 1,200" in out or "JPY 1200" in out
    assert "按「✅ 登記」才會記" in out


def test_repay_mixed_blocked(ready, fake_extractor):
    fake_extractor.text_results = [{**intent("repay", amount="50", payer="m1", participants=["m2"])}]
    assert ready.send("我還阿明 美金 50 台幣") == "一句話裡有 USD、TWD 兩種幣別，請分開記"


@pytest.mark.parametrize("text,want", [("還款 我 給 阿明 1200 日圓", (120000, "JPY")),
                                       ("還款 我 給 阿明 泰銖 300", (30000, "THB"))])
def test_fixed_repay_command_reads_alias_table(ready, text, want):
    assert "已登記" in ready.send(text)
    assert recorded(ready) == [want]


def test_fixed_repay_command_former_unsupported_and_decimal_yen(ready):
    assert "日圓沒有小數" in ready.send("還款 我 給 阿明 12.5 日圓")
    assert recorded(ready) == []
    assert "已登記" in ready.send("還款 我 給 阿明 300 南非幣")          # UB-01 起支援
    assert recorded(ready) == [(30000, "ZAR")]


# ---- 改帳（別名表）----

def test_edit_currency_any_supported_and_yen_decimals_blocked(ready):
    ready.send("晚餐 100.50 我跟阿明分")
    out = ready.send("改 #1 幣別 日圓")
    assert "沒有小數" in out and recorded(ready) == [(10050, "TWD")]       # §8 寫入驗證：TWD 100.50 改 JPY → 擋
    ready.send("改 #1 金額 1200 日圓")
    assert recorded(ready) == [(120000, "JPY")]
    assert "不支援的幣別" in ready.send("改 #1 幣別 MXN")
    ready.send("改 #1 幣別 南非幣")                                          # UB-01 起支援
    assert recorded(ready) == [(120000, "ZAR")]


# ---- 讀圖（§5.5）----

def test_receipt_supported_currency_recorded(ready, fake_extractor):
    send_image(ready, fake_extractor, result(receipt(currency="THB", total="350.00")))
    assert recorded(ready) == [(35000, "THB")]


def test_receipt_line_items_mixed_currency_blocked(ready, fake_line, fake_extractor):
    items = [{"date": None, "merchant": "A", "amount": "1200", "currency": "JPY"},
             {"date": None, "merchant": "B", "amount": "50", "currency": "KRW"}]
    out = send_image(ready, fake_extractor, result(receipt(total=None, currency=None, line_items=items)))
    assert "這張圖有不同幣別的消費" in out and recorded(ready) == []


def test_receipt_line_currency_differs_from_receipt_blocked(ready, fake_extractor):
    items = [{"date": "2023-11-14", "merchant": "A", "amount": "100", "currency": "THB"},
             {"date": "2023-11-13", "merchant": "B", "amount": "50", "currency": "THB"}]
    out = send_image(ready, fake_extractor, result(receipt(total=None, currency="USD", line_items=items)))
    assert "不同幣別" in out and recorded(ready) == []


def test_receipt_lines_currency_used_when_receipt_null(ready, fake_line, fake_extractor):
    items = [{"date": "2023-11-14", "merchant": "A", "amount": "100", "currency": "THB"},
             {"date": "2023-11-13", "merchant": "B", "amount": "50", "currency": "THB"}]
    send_image(ready, fake_extractor, result(receipt(total=None, currency=None, line_items=items)))
    tap(ready, choice_buttons(fake_line)["合併成一筆 THB 150.00"])
    assert recorded(ready) == [(15000, "THB")]


def test_unknown_receipt_currency_buttons_and_typed_any(ready, fake_line, fake_extractor):
    """看不出幣別：按鈕＝預設、結算（不同時）、用過的幣別（最多 4）＋取消；日本群組打「日圓」完成。"""
    set_group(ready, currency="JPY")
    ready.send("還款 我 給 阿明 300 泰銖")                         # 用過 THB
    out = send_image(ready, fake_extractor, result(receipt(currency=None, total="1200")))
    assert "看不出幣別" in out
    assert list(choice_buttons(fake_line)) == ["JPY 日圓", "TWD 台幣", "THB 泰銖", "取消"]
    ready.send("日圓")
    assert recorded(ready)[-1] == (120000, "JPY")


def test_unknown_receipt_currency_typed_currency_not_on_buttons(ready, fake_line, fake_extractor):
    send_image(ready, fake_extractor, result(receipt(currency=None, total="8000")))
    assert "KRW 韓元" not in choice_buttons(fake_line)
    ready.send("韓元")                                             # 打字回答接受任何支援幣別
    assert recorded(ready) == [(800000, "KRW")]


def test_dollar_ask_card_typed_answer_limited_to_options(ready, fake_line):
    """「$」歧義卡（不是看不出幣別）：打字只認卡上的幣別。"""
    set_group(ready, currency="THB")
    ready.send("咖啡 $20 全部分")
    ready.send("日圓")
    assert recorded(ready) == []


def test_other_receipt_buttons_default_and_twd(ready, fake_line, fake_extractor):
    set_group(ready, currency="JPY")
    out = send_image(ready, fake_extractor, result(receipt(currency="OTHER", total="86")))
    assert "不在支援清單" in out
    assert list(choice_buttons(fake_line)) == ["記成 JPY 86", "記成 TWD 86", "取消"]


# ---- 清單合併超過上限：關題前擋下（codex review A 第 3 次）----

def test_list_merge_over_cap_blocked_before_closing(ready, fake_line, fake_extractor):
    """讀不到幣別：打字可回答任何支援幣別 → 連最寬的 IDR 都放不下才擋（C 第 1 次 review #4）。"""
    set_group(ready, currency="IDR")
    items = [{"date": "2023-11-14", "merchant": "A", "amount": "600000000", "currency": None},
             {"date": "2023-11-13", "merchant": "B", "amount": "600000000", "currency": None}]
    send_image(ready, fake_extractor, result(receipt(total=None, currency=None, line_items=items)))
    bs = choice_buttons(fake_line)
    merge = next(v for k, v in bs.items() if k.startswith("合併"))
    out = tap(ready, merge)
    assert "超過每筆上限" in out and "分開記" in out
    tap(ready, bs["分開記 2 筆"])                                  # 題目還開著：還能選分開
    assert "看不出幣別" in ready.line.texts()[-1]
    tap(ready, choice_buttons(fake_line)["IDR 印尼盾"])
    assert recorded(ready) == [(60_000_000_000, "IDR"), (60_000_000_000, "IDR")]


def test_list_merge_over_twd_cap_allowed_when_any_currency_fits(ready, fake_line, fake_extractor):
    """台幣群組、讀不到幣別、合併後超過 TWD 上限：還能打字回答 KRW 等 → 不擋，出「看不出幣別」卡。"""
    items = [{"date": "2023-11-14", "merchant": "A", "amount": "600000", "currency": None},
             {"date": "2023-11-13", "merchant": "B", "amount": "600000", "currency": None}]
    send_image(ready, fake_extractor, result(receipt(total=None, currency=None, line_items=items)))
    out = tap(ready, next(v for k, v in choice_buttons(fake_line).items() if k.startswith("合併")))
    assert "看不出幣別" in out and "超過" not in out


def test_list_merge_known_currency_over_cap_uses_ledger_message(ready, fake_line, fake_extractor):
    items = [{"date": "2023-11-14", "merchant": "A", "amount": "600000", "currency": "TWD"},
             {"date": "2023-11-13", "merchant": "B", "amount": "600000", "currency": "TWD"}]
    send_image(ready, fake_extractor, result(receipt(total=None, currency="TWD", line_items=items)))
    bs = choice_buttons(fake_line)
    out = tap(ready, next(v for k, v in bs.items() if k.startswith("合併")))
    assert out.startswith("合併成一筆不行：金額超過上限（TWD 每筆最多 TWD 1,000,000.00）") and "分開記" in out


def test_list_merge_foreign_jpy_default_decimal_total_allowed_via_twd(ready, fake_line, fake_extractor):
    """不支援幣別、預設 JPY：合併後 12.50 記不成 JPY（零小數），但還能記成 TWD → 不擋。"""
    set_group(ready, currency="JPY")
    items = [{"date": "2023-11-14", "merchant": "A", "amount": "6.25", "currency": "OTHER"},
             {"date": "2023-11-13", "merchant": "B", "amount": "6.25", "currency": "OTHER"}]
    send_image(ready, fake_extractor, result(receipt(total=None, currency="OTHER", line_items=items)))
    out = tap(ready, next(v for k, v in choice_buttons(fake_line).items() if k.startswith("合併")))
    assert "不在支援清單" in out and "超過" not in out and "不行" not in out
    tap(ready, choice_buttons(fake_line)["記成 TWD 12.50"])
    assert recorded(ready) == [(1250, "TWD")]


def test_list_merge_within_some_button_currency_allowed(ready, fake_line, fake_extractor):
    """合併後超過 TWD 上限，但用過的 IDR 放得下 → 照樣可以合併，選 IDR 記。"""
    set_group(ready, currency="IDR")
    items = [{"date": "2023-11-14", "merchant": "A", "amount": "900000", "currency": None},
             {"date": "2023-11-13", "merchant": "B", "amount": "900000", "currency": None}]
    send_image(ready, fake_extractor, result(receipt(total=None, currency=None, line_items=items)))
    tap(ready, next(v for k, v in choice_buttons(fake_line).items() if k.startswith("合併")))
    tap(ready, choice_buttons(fake_line)["IDR 印尼盾"])
    assert recorded(ready) == [(180_000_000, "IDR")]


# ---- 跨入口一致：預覽與入帳的分攤同一個函式（零小數） ----

def test_multi_preview_matches_recorded_yen_shares(ready, fake_line, fake_extractor):
    fake_extractor.text_results = [{**multi(item("午餐", "1000"), item("咖啡", "500"),
                                            participants=["m1", "m2", "m3"]), "currency": "JPY"}]
    out = ready.send("午餐 1000 咖啡 500 日圓 我 阿明 小王分")
    assert "1. 午餐：JPY 1,000" in out and "334／333／333" in out and "167／167／166" in out
    tap(ready, choice_buttons(fake_line)["全部記下（2 筆）"])
    assert sorted(shares_of(ready, 1).values()) == [33300, 33300, 33400]


def test_multi_ask_currency_then_preview(ready, fake_line, fake_extractor):
    set_group(ready, currency="THB")
    fake_extractor.text_results = [multi(item("午餐", "48"), item("咖啡", "12"))]
    out = ready.send("午餐 $48 咖啡 $12 全部分")
    assert "這 2 筆是哪個幣別" in out and recorded(ready) == []
    bs = choice_buttons(fake_line)
    assert list(bs) == ["全部是 USD 美金", "全部是 THB 泰銖", "取消"]
    out = tap(ready, bs["全部是 USD 美金"])
    assert "1. 午餐：USD 48.00" in out and "原本寫的是" not in out
    tap(ready, choice_buttons(fake_line)["全部記下（2 筆）"])
    assert recorded(ready) == [(4800, "USD"), (1200, "USD")]


def test_option_detail_uses_currency_units():
    from app.intent import _option_detail

    class R:
        def label(self, m):
            return {1: "A", 2: "B", 3: "C"}[m]
    import app.intent as im
    orig = im.Roster
    im.Roster = lambda conn, gid: R()
    try:
        obj = {"amount": "1000", "portions": [], "rest": {"members": ["m1", "m2", "m3"],
                                                         "weights": [{"member": "m2", "weight": 2}]}}
        ctx = dataclasses.make_dataclass("C", ["group_id"])("g")
        assert _option_detail(None, ctx, 1, "x", obj, "JPY") == "x：A 250、B 500、C 250"
        obj["amount"] = "100"
        assert _option_detail(None, ctx, 1, "x", obj, "JPY") == "x：A 25、B 50、C 25"
    finally:
        im.Roster = orig


# ---- 規則辨識 ----

@pytest.mark.parametrize("text,code", [("晚餐 Rp 50000", "IDR"), ("₩5000 烤肉", "KRW"), ("€20 咖啡", "EUR"),
                                       ("USD18 早餐", "USD"), ("拉麵 1200円", "JPY"), ("午餐 300 披索", "PHP")])
def test_parser_reads_alias_table(text, code):
    from datetime import date
    p = parse_entry(text, [], date(2026, 12, 17))
    assert p.currency == code and p.amount is not None and p.error is None


def test_parser_latin_alias_inside_name_not_currency():
    from datetime import date
    p = parse_entry("台RM阿明 1000 台幣 全部分", [], date(2026, 12, 17))
    assert p.currency == "TWD" and p.error is None


def test_choices_item_from_restores_int_weight_keys():
    from app import choices
    it = ledger.NewExpense(1, [1, 2], 10000, "USD", "2026-12-17", "text", 0,
                           split={"portions": [], "rest": [1, 2], "rest_weights": {2: 2}})
    import json
    back, _ = choices.item_from(json.loads(json.dumps(choices.item_dict(it, []))))
    assert back.split["rest_weights"] == {2: 2}


def test_mixed_blocked_even_when_model_asks_or_other_parse_error(ready, fake_extractor):
    from datetime import date
    fake_extractor.text_results = [{**llm("300"), "needs_clarification": True, "clarification_reason": "誰付的？"}]
    assert ready.send("住宿 JPY 300 韓元") == "一句話裡有 JPY、KRW 兩種幣別，請分開記"
    p = parse_entry("住宿 JPY 300 韓元 13/45", [], date(2026, 12, 17))
    assert p.error == "日期不正確" and p.mixed == "一句話裡有 JPY、KRW 兩種幣別，請分開記"
    fake_extractor.text_results = [llm("300")]
    assert ready.send("住宿 JPY 300 韓元 13/45") == "一句話裡有 JPY、KRW 兩種幣別，請分開記"
    assert recorded(ready) == []


# ---- 顯示：format_money 統一（§5.2）----

def test_jpy_entry_card_shows_no_decimals(ready, fake_line, fake_extractor):
    from .test_custom_split import texts_of
    fake_extractor.text_results = [llm("1200", "JPY", "拉麵")]
    assert ready.send("拉麵 1200 日圓 全部分") == "記帳：#1 JPY 1,200"
    body = texts_of(fake_line)
    assert '"text": "JPY 1,200"' in body and "1,200.00" not in body and "每人 300）" in body


def test_krw_shares_show_integers(ready, fake_line, fake_extractor):
    from .test_custom_split import texts_of
    fake_extractor.text_results = [llm("10000", "KRW", "烤肉")]
    assert ready.send("烤肉 10000 韓元 全部分") == "記帳：#1 KRW 10,000"
    body = texts_of(fake_line)
    assert "每人 2,500）" in body and "2,500.00" not in body


def test_text_reply_and_card_use_format_money():
    from app import flex
    from app import format as fmt
    assert fmt.money("TWD", 123450) == "TWD 1,234.50"
    text = fmt.expense_created(3, "晚餐", None, "KRW", 1_000_000, "Remus", [("Remus", 333_400), ("阿明", 333_300),
                               ("小王", 333_300)], False, [])
    assert "KRW 10,000｜Remus 付" in text and "Remus 3,334、阿明 3,333、小王 3,333" in text
    card = {"seq_no": 3, "description": "晚餐", "merchant": None, "currency": "TWD", "amount_minor": 123450,
            "payer": "Remus", "shares": [("Remus", 61725), ("阿明", 61725)], "needs_review": False, "notes": []}
    body = str(flex.entry_bubble(card))
    assert "'TWD 1,234.50'" in body and "每人 617.25）" in body
    assert ledger.split_note({"portions": [{"amount": 50_000_000, "members": [2]}], "rest": [1, 3]}, 100_000_000,
                             {1: "Remus", 2: "阿明", 3: "小王"}.get, "JPY") == "阿明 500,000；其餘 500,000 由 Remus、小王 平分"


# ---- codex review C 第 1 次 ----

@pytest.mark.parametrize("text,want", [("我還阿明 JPY 1200", "還款 我 給 阿明 JPY 1200"),
                                       ("我還阿明 1200 日圓", "還款 我 給 阿明 1200 日圓"),
                                       ("我已經還給阿明 RM 50 了", "還款 我 給 阿明 RM 50"),
                                       ("我還阿明 50", "還款 我 給 阿明 50")])
def test_repay_rule_fallback_reads_alias_table(text, want):
    """#1：模型不可用時的還款備援，幣別讀別名表（不只 RM／MYR／TWD／NT$）。"""
    from app.commands import canonical
    from app.text_parser import normalize
    assert canonical(normalize(text)) == (want, True)


def test_repay_rule_fallback_jpy_not_recorded_as_expense(ready, fake_line):
    out = ready.send("我還阿明 JPY 1200")                      # fake 沒預設結果 → 模型不可用 → 規則備援
    assert "還款 我 給 阿明 JPY 1200" in out and expenses(ready) == []


def test_llm_options_keep_model_currency(ready, fake_line, fake_extractor):
    """#2：模型讀到 USD（原文沒寫）又要問付款人：按了選項重跑仍照 §5.5 問幣別，不默默記成預設 TWD。"""
    r = llm("120", "USD", clarify="誰付的？")
    r["options"] = [{"label": "Remus 付", "resolved": {"intent": "expense", "amount": "120", "payer": "m1"}},
                    {"label": "阿明 付", "resolved": {"intent": "expense", "amount": "120", "payer": "m2"}}]
    fake_extractor.text_results = [r]
    ready.send("晚餐 120 全部分")
    out = tap(ready, choice_buttons(fake_line)["阿明 付"])
    assert "幣別" in out and expenses(ready) == []
    tap(ready, choice_buttons(fake_line)["USD 美金"])
    assert recorded(ready) == [(12000, "USD")]


def test_fact_options_keep_model_currency(ready, fake_line, fake_extractor):
    fake_extractor.text_results = [llm("120", "USD", payer="m9")]
    ready.send("晚餐 120 小李付")
    out = tap(ready, choice_buttons(fake_line)["阿明 付"])
    assert "幣別" in out and expenses(ready) == []


def test_quote_override_without_written_currency_not_checked_by_default(ready, fake_extractor):
    """#3：引用收據補金額沒寫幣別 → 不用預設幣別先驗（台幣群組補印尼盾 2,500,000 不被台幣上限擋）。"""
    send_image(ready, fake_extractor, result(receipt(total="2500000", currency="IDR")), text="金額 2500000 全部分")
    assert recorded(ready) == [(250_000_000, "IDR")]


def test_quote_override_decimal_in_jpy_group_usd_receipt(ready, fake_extractor):
    set_group(ready, currency="JPY")
    send_image(ready, fake_extractor, result(receipt(total="12.50", currency="USD")), text="金額 12.50 全部分")
    assert recorded(ready) == [(1250, "USD")]


def test_quote_override_written_currency_checked_and_write_error_readable(ready, fake_extractor):
    out = send_image(ready, fake_extractor, result(receipt(total="12", currency="USD"),
                                                   total_override={"amount": "12.5", "amount_text": None}),
                     text="金額 JPY 12.5 全部分")
    assert "日圓" in out and "小數" in out and expenses(ready) == []        # 原文明寫 JPY → 照它先驗
    out = send_image(ready, fake_extractor, result(receipt(total="12.50", currency="JPY"),
                                                   total_override={"amount": "12.50", "amount_text": None}), mid="501",
                     text="金額 12.50 全部分")
    assert "小數" in out and "JPY" in out and expenses(ready) == []         # 讀圖定 JPY → 寫入驗證擋、訊息看得懂


# ---- 審查 C 第 2 次：幣別寫法要貼著金額才算強證據、RM$、引用收據＋單獨符號 ----

@pytest.mark.parametrize("text,strong,weak", [
    ("小美元旦請客 100 全部分", [], ["USD"]), ("買 mop 200 全部分", [], ["MOP"]),
    ("咖啡加元氣飲 100", [], ["CAD"]), ("PHP 書 500", [], ["PHP"]),
    ("早餐 18 鎂 全部分", ["USD"], []), ("午餐 JPY 1200", ["JPY"], []), ("拉麵 100 日圓", ["JPY"], []),
    ("晚餐 RM50", ["MYR"], []), ("晚餐 JPY1200", ["JPY"], []), ("美元 100 晚餐", ["USD"], []),
    ("晚餐 100美元", ["USD"], []), ("晚餐 RM$50", ["MYR"], []), ("三百泰銖 晚餐", ["THB"], [])])
def test_currency_evidence_strength(text, strong, weak):
    p = parse_entry(text, [], __import__("datetime").date(2026, 12, 17))
    assert (p.currencies, p.weak, p.mixed) == (strong, weak, None)


def test_weak_currency_keeps_description():
    from datetime import date
    assert parse_entry("小美元旦請客 100 全部分", [], date(2026, 12, 17)).description == "小美元旦請客"
    assert parse_entry("買 mop 200 全部分", [], date(2026, 12, 17)).description == "買 mop"
    p = parse_entry("ZAR 書 50", [], date(2026, 12, 17))
    assert p.foreign is None and p.weak == ["ZAR"]            # UB-01 起支援：沒貼著金額＝弱證據（跟其他幣別一樣）
    p = parse_entry("晚餐 50 ZAR", [], date(2026, 12, 17))
    assert p.foreign is None and p.currency == "ZAR"


def test_weak_does_not_trigger_mixed_strong_wins(ready, fake_extractor):
    fake_extractor.text_results = [llm("300", "TWD")]
    assert ready.send("住宿 300 TWD 馬幣 全部分").startswith("記帳：#1 TWD 300.00")


@pytest.mark.parametrize("text", ["小美元旦請客 100 全部分", "咖啡加元氣飲 100 全部分", "PHP 書 500 全部分",
                                  "買 mop 200 全部分"])
def test_weak_currency_rule_path_asks(ready, fake_line, text):
    """規則路徑（模型不可用，沒有 M）：弱證據一律按鈕問「那個幣別／預設幣別／取消」，不默默記成那個幣別。"""
    ready.send(text)
    bs = choice_buttons(fake_line)
    assert "TWD 台幣" in bs and "取消" in bs and len(bs) == 3 and expenses(ready) == []


def test_weak_currency_llm_path(ready, fake_line, fake_extractor):
    fake_extractor.text_results = [llm("100", "USD", "請客")]          # M＝弱證據的幣別 → 用它
    assert ready.send("小美元旦請客 100 全部分").startswith("記帳：#1 USD 100.00")
    fake_extractor.text_results = [llm("100", "TWD", "請客")]          # M 不同 → 問
    ready.send("小美元旦請客 100 全部分")
    assert set(choice_buttons(fake_line)) == {"USD 美金", "TWD 台幣", "取消"}
    assert len(expenses(ready)) == 1


def test_rm_dollar_records_myr(ready, fake_extractor):
    set_group(ready, currency="MYR")
    fake_extractor.text_results = [llm("50", "MYR")]
    assert ready.send("晚餐 RM$50 全部分").startswith("記帳：#1 MYR 50.00")


def test_quote_bare_yen_receipt_currency_mismatch_asks(ready, fake_line, fake_extractor):
    """TWD 群組、收據讀成 THB、引用打「金額 ¥1200」→ 不記 THB，按鈕問 JPY／CNY。"""
    send_image(ready, fake_extractor, result(receipt(total="1200", currency="THB")), text="金額 ¥1200 全部分")
    assert expenses(ready) == []
    assert {"JPY 日圓", "CNY 人民幣"} <= set(choice_buttons(fake_line))
    tap(ready, choice_buttons(fake_line)["JPY 日圓"])
    assert recorded(ready) == [(120000, "JPY")]


def test_quote_bare_symbol_receipt_currency_matches(ready, fake_extractor):
    send_image(ready, fake_extractor, result(receipt(total="1200", currency="JPY")), text="金額 ¥1200 全部分")
    send_image(ready, fake_extractor, result(receipt(total="20", currency="USD")), mid="501", text="金額 $20 全部分")
    assert recorded(ready) == [(120000, "JPY"), (2000, "USD")]


def test_quote_bare_dollar_mismatch_follows_text_rule(ready, fake_line, fake_extractor):
    send_image(ready, fake_extractor, result(receipt(total="20", currency="THB")), text="金額 $20 全部分")
    assert recorded(ready) == [(2000, "TWD")]                        # TWD 本身用 $ → 預設（同文字路徑）
    set_group(ready, currency="JPY")
    send_image(ready, fake_extractor, result(receipt(total="20", currency="THB")), mid="501", text="金額 $20 全部分")
    assert {"USD 美金", "JPY 日圓"} <= set(choice_buttons(fake_line)) and len(expenses(ready)) == 1
