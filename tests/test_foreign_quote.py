"""不支援的幣別（USD、JPY…）不默默記成預設幣別；引用記帳卡沒 @ 的口語改帳（固定格式＋LLM 確認卡）。"""

from __future__ import annotations

import json

import dataclasses

import pytest

from app.commands import quote_form
from app.text_parser import foreign_currency

from .conftest import intent, receipt, result
from .test_choices_flex import choice_buttons, expenses, send_image, tap
from .test_entry_ux import last_id, plain, row
from .test_flex import texts
from .test_multi_items import item, multi


@pytest.fixture
def settings(settings):
    return dataclasses.replace(settings, settle_flex=True, default_currency="TWD")


@pytest.fixture
def ready(bot):
    bot.setup_roster()        # m1 Remus(Uuser1) m2 阿明(Uming) m3 小王 m4 阿傑
    bot.n = 100
    return bot


def command(*cmds) -> dict:
    return {**intent("command"), "commands": [{"name": n, "args": a} for n, a in cmds]}


# ---- Bug A：不支援的幣別（多幣別 C 批起：USD／JPY／THB／SGD… 直接記；不支援的用 MXN、OTHER 測；
# UB-01 起 ZAR、SEK 等也支援，規則已經沒有「已知不支援」的寫法 → 不支援一律由模型回報）----

@pytest.mark.parametrize("text,code,minor", [("早餐美金18 全部分", "USD", 1800), ("早餐 US$18 全部分", "USD", 1800),
                                             ("拉麵 1200日圓 全部分", "JPY", 120000), ("咖啡 5 新幣 全部分", "SGD", 500),
                                             ("按摩 300泰銖 全部分", "THB", 30000),
                                             ("晚餐 300 南非幣 全部分", "ZAR", 30000), ("晚餐 ZAR 300 全部分", "ZAR", 30000),
                                             ("咖啡 50 瑞典克朗 全部分", "SEK", 5000)])
def test_supported_foreign_currency_recorded_directly(ready, fake_line, text, code, minor):
    """以前「只支援 MYR、TWD」會問；現在是支援幣別 → 照寫的幣別直接記（規則備援路徑）。"""
    assert ready.send(text).startswith(f"記帳：#1 {code} ")
    assert [(e["amount_minor"], e["currency"]) for e in expenses(ready)] == [(minor, code)]


def test_foreign_myr_group_has_three_buttons(ready, fake_line, fake_extractor):
    from .test_multi_currency_b import set_group
    set_group(ready, currency="MYR")
    fake_extractor.text_results = [{**intent("expense", amount="300", description="晚餐"), "currency": "MXN"}]
    ready.send("晚餐 300 墨幣 全部分")
    assert list(choice_buttons(fake_line)) == ["記成 MYR 300", "記成 TWD 300", "取消"]


def test_foreign_llm_path_then_choose_twd(ready, fake_line, fake_extractor):
    fake_extractor.text_results = [{**intent("expense", amount="18", description="早餐"), "currency": "MXN"}]
    out = ready.send("早餐 墨幣18 全部分")
    assert "這筆 MXN 18 的幣別不在支援清單，要怎麼記？" in out
    assert expenses(ready) == []
    bs = choice_buttons(fake_line)
    assert list(bs) == ["記成 TWD 18", "取消"]
    assert tap(ready, bs["記成 TWD 18"]).startswith("記帳：#1 TWD 18.00")
    assert "原本寫的是 MXN 18" in " ".join(texts(fake_line.replies[-1]))
    assert [(e["amount_minor"], e["currency"]) for e in expenses(ready)] == [(1800, "TWD")]


def test_foreign_reported_only_by_llm(ready, fake_line, fake_extractor):
    """原文沒有規則認得的字（例「18 pesos」），LLM 回報不支援的 MXN 也要問。"""
    fake_extractor.text_results = [{**intent("expense", amount="18", description="早餐"), "currency": "MXN"}]
    assert "這筆 MXN 18" in ready.send("早餐 18 pesos 全部分")
    assert expenses(ready) == []
    assert "#1" in ready.send("TWD")                     # 打字回答也行
    assert [(e["amount_minor"], e["currency"]) for e in expenses(ready)] == [(1800, "TWD")]


def test_foreign_cancel_records_nothing(ready, fake_line, fake_extractor):
    fake_extractor.text_results = [{**intent("expense", amount="18", description="早餐"), "currency": "MXN"}]
    ready.send("早餐 墨幣18 全部分")
    assert tap(ready, choice_buttons(fake_line)["取消"]).startswith("好，已取消")
    assert expenses(ready) == []


@pytest.mark.parametrize("text,llm_cur,want", [("晚餐 120 全部分", None, "TWD"), ("晚餐 120 RM 全部分", "MYR", "MYR"),
                                               ("晚餐 120 台幣 全部分", "TWD", "TWD")])
def test_supported_currencies_unchanged(ready, fake_extractor, text, llm_cur, want):
    fake_extractor.text_results = [{**intent("expense", amount="120", description="晚餐"), "currency": llm_cur}]
    assert ready.send(text) == f"記帳：#1 {want} 120.00"
    assert [(e["amount_minor"], e["currency"]) for e in expenses(ready)] == [(12000, want)]


def test_foreign_multi_items_asks_currency_first(ready, fake_line, fake_extractor):
    fake_extractor.text_results = [{**multi(item("午餐", "48"), item("咖啡", "12")), "currency": "MXN"}]
    out = ready.send("午餐48 咖啡12 墨幣 全部分")
    assert "這 2 筆是 MXN" in out and "1. 午餐：MXN 48.00" in out
    bs = choice_buttons(fake_line)
    assert list(bs) == ["全部記成 TWD", "取消"]
    out = tap(ready, bs["全部記成 TWD"])
    assert "1. 午餐：TWD 48.00" in out and expenses(ready) == []
    tap(ready, choice_buttons(fake_line)["全部記下（2 筆）"])
    assert [(e["amount_minor"], e["currency"]) for e in expenses(ready)] == [(4800, "TWD"), (1200, "TWD")]


def test_foreign_receipt_marked_for_review(ready, fake_line, fake_extractor):
    out = send_image(ready, fake_extractor, result(receipt(currency="OTHER")))
    assert "這張收據的幣別不在支援清單" in out
    tap(ready, choice_buttons(fake_line)["記成 TWD 86.40"])
    e = ready.rows("SELECT currency, amount_minor, needs_review FROM expenses")[0]
    assert tuple(e) == ("TWD", 8640, 1)


def test_former_unsupported_text_on_quoted_receipt(ready, fake_line, fake_extractor):
    """引用收據補「金額 南非幣 20」：UB-01 起支援 → 手動覆蓋金額與幣別，直接記（同美金）。"""
    send_image(ready, fake_extractor, result(receipt(currency="MYR"), total_override={"amount": "20", "amount_text": None}),
                     text="金額 南非幣 20 全部分")
    assert [(e["amount_minor"], e["currency"]) for e in expenses(ready)] == [(2000, "ZAR")]


def test_supported_text_on_quoted_receipt_overrides(ready, fake_line, fake_extractor):
    """引用收據補「金額 美金 20」：USD 是支援幣別 → 手動覆蓋金額與幣別，直接記。"""
    send_image(ready, fake_extractor, result(receipt(currency="MYR"), total_override={"amount": "20", "amount_text": None}),
               text="金額 美金 20 全部分")
    assert [(e["amount_minor"], e["currency"]) for e in expenses(ready)] == [(2000, "USD")]


def test_foreign_currency_words():
    assert foreign_currency("晚餐 南非幣18") is None and foreign_currency("咖啡 50 瑞典克朗") is None   # UB-01 起支援
    assert foreign_currency("早餐美金18") is None and foreign_currency("HK$ 50") is None   # 支援幣別不是 foreign
    assert foreign_currency("晚餐 120 RM") is None
    assert foreign_currency("NT$ 300") is None and foreign_currency("SUSHI 300") is None


# ---- Bug B：引用記帳卡、沒 @ ----

def entry(ready, fake_line, text="早餐 18 台幣 全部分"):
    ready.send(text)
    return last_id(fake_line)


@pytest.mark.parametrize("text,field,value", [
    ("幣別改成馬幣", "幣別", "MYR"), ("幣別 改 令吉", "幣別", "MYR"), ("改成 RM", "幣別", "MYR"),
    ("改成新台幣", "幣別", "TWD"), ("金額改成 350", "金額", "350"), ("改成 350", "金額", "350"),
    ("付款人改成 阿明", "付款人", "阿明"), ("改成 阿明 小王 分", "分", "阿明 小王"),
    ("分攤改成 阿明 小王", "分", "阿明 小王"), ("改成阿明付", "付款人", "阿明"), ("說明改成 早午餐", "說明", "早午餐")])
def test_quote_forms_extended(text, field, value):
    assert quote_form(text) == (field, value)


@pytest.mark.parametrize("text", ["哈", "好貴喔", "改成 阿明", "這筆算我的嗎"])
def test_quote_forms_not_fixed(text):
    assert quote_form(text) is None


def test_quote_fixed_currency_edit_no_llm(ready, fake_line, fake_extractor):
    target = entry(ready, fake_line)
    n = len(fake_extractor.text_calls)
    plain(ready, "幣別改成馬幣", quoted=target)
    assert "✏️ 已修改" in fake_line.texts()[-1]
    assert row(ready)["currency"] == "MYR" and len(fake_extractor.text_calls) == n
    plain(ready, "改成 350", quoted=last_id(fake_line))
    assert row(ready)["amount_minor"] == 35000


def test_quote_natural_edit_goes_through_confirm_card(ready, fake_line, fake_extractor):
    target = entry(ready, fake_line)
    fake_extractor.text_results = [command(("改", "#1 幣別 MYR"))]
    before = plain(ready, "這筆其實是馬幣啦", quoted=target)
    assert len(fake_line.replies) == before + 1
    call = fake_extractor.text_calls[-1]
    assert call["quoted_entry"]["seq"] == 1 and call["quoted_entry"]["currency"] == "TWD"
    assert call["quoted_entry"]["amount"] == "18.00" and call["quoted_entry"]["payer"] == "m1"
    out = fake_line.texts()[-1]
    assert "要這樣改 #1 嗎" in out and "改 #1 幣別 MYR" in out
    assert row(ready)["currency"] == "TWD"                         # 還沒改
    tap(ready, choice_buttons(fake_line)["✅ 執行"])
    assert row(ready)["currency"] == "MYR"


def test_quote_natural_edit_forces_quoted_seq(ready, fake_line, fake_extractor):
    target = entry(ready, fake_line)
    fake_extractor.text_results = [command(("改", "金額 350"), ("改", "付款人 阿明"))]
    plain(ready, "應該是350，阿明付的", quoted=target)
    out = fake_line.texts()[-1]
    assert "改 #1 金額 350" in out and "改 #1 付款人 阿明" in out


def test_quote_chitchat_with_llm_stays_silent(ready, fake_line, fake_extractor):
    target = entry(ready, fake_line)
    fake_extractor.text_results = [intent("chat")]
    n = len(fake_extractor.text_calls)
    before = plain(ready, "這筆算很便宜了吧", quoted=target)
    assert len(fake_line.replies) == before
    assert len(fake_extractor.text_calls) == n + 1
    assert row(ready)["currency"] == "TWD"
    status = ready.rows("SELECT state, reply_status, payload_json FROM event_jobs ORDER BY rowid DESC LIMIT 1")[0]
    assert tuple(status)[:2] == ("completed", "skipped")
    assert "便宜" not in status["payload_json"]                     # 沒理的訊息不留原文（§9.3）
    assert json.loads(status["payload_json"])["message"]["quotedMessageId"] == target


def test_quote_natural_edit_other_command_ignored(ready, fake_line, fake_extractor):
    target = entry(ready, fake_line)
    fake_extractor.text_results = [command(("別名", "R"))]       # 不是改這筆 → 不理
    before = plain(ready, "我叫 R 啦算了", quoted=target)
    assert len(fake_line.replies) == before


def test_quote_natural_edit_permission(ready, fake_line, fake_extractor):
    target = entry(ready, fake_line)
    fake_extractor.text_results = [command(("改", "#1 幣別 MYR"))]
    plain(ready, "這筆其實是馬幣", quoted=target, user="Uming")
    assert fake_line.texts()[-1] == "只有建立者或管理員可以修改 #1"
    plain(ready, "幣別改成馬幣", quoted=target, user="Uming")     # 固定格式：同樣的權限訊息
    assert fake_line.texts()[-1] == "只有建立者或管理員可以修改 #1"
    assert row(ready)["currency"] == "TWD"


def test_quote_natural_edit_llm_unavailable_silent(ready, fake_line, fake_extractor):
    target = entry(ready, fake_line)
    before = plain(ready, "這筆其實是馬幣", quoted=target)        # fake 沒預設結果 → ExtractorError
    assert len(fake_line.replies) == before
    assert row(ready)["currency"] == "TWD"
