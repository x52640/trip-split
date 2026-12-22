"""「@我 選單」快捷選單：固定指令（不進 LLM）、按鈕都是唯讀 postback、LIFF 開關兩種、說明卡的入口。"""

from __future__ import annotations

import dataclasses

import pytest

from app import commands, flex
from app.worker import postback_command

from .conftest import ADMIN, intent
from .test_choices_flex import tap
from .test_flex import buttons, postback_event, texts, valid
from .test_fx_rates import board
from .test_liff import CHANNEL, LIFF_ID
from .test_quick_mentions import quick

WORDS = ["選單", "菜單", "選項", "menu", "功能", "功能表", "快捷", "按鈕"]
MENU_DATA = ["cmd=text_hint", "cmd=today", "cmd=settle", "cmd=spending", "cmd=pending", "cmd=settle_orig",
             "cmd=fx", "cmd=members", "cmd=help"]


@pytest.fixture
def settings(settings, request):
    s = dataclasses.replace(settings, settle_flex="plain" not in request.node.name)
    if "liff_on" in request.node.name:
        s = dataclasses.replace(s, liff_id=LIFF_ID, line_login_channel_id=CHANNEL)
    return s


@pytest.fixture
def ready(bot):
    bot.setup_roster()        # m1 Remus(Uuser1) m2 阿明(Uming) m3 小王(Uwang) m4 阿傑(Ujie)
    bot.n = 100
    return bot


def card(fake_line):
    msg = fake_line.replies[-1]["messages"][0]
    valid(msg)
    return msg


@pytest.mark.parametrize("text", [*WORDS, "MENU", "Menu!", "選單？", "功能表。", "  按鈕 ! ", "ＭＥＮＵ"])
def test_trigger_words(text):
    assert commands.is_menu(text)


@pytest.mark.parametrize("text", ["這家店的菜單好貴", "選單 晚餐 120", "有什麼功能", "menu 1200", "選單選單", "按鈕壞了"])
def test_longer_sentences_do_not_trigger(text):
    assert not commands.is_menu(text)


@pytest.mark.parametrize("text", ["選單", "Menu?", "按鈕！"])
def test_menu_card_no_llm(ready, fake_line, fake_extractor, text):
    ready.send(text)
    assert not fake_extractor.text_calls                               # 固定指令：不問 LLM
    msg = card(fake_line)
    assert texts(msg)[:2] == [flex.MENU_TITLE, flex.MENU_SUB] and msg["contents"]["size"] == "mega"
    acts = [b["action"] for b in buttons(msg)]
    assert [a["data"] for a in acts] == MENU_DATA                       # LIFF 沒開：第一顆是打字提示
    assert [a["label"] for a in acts] == ["📝 怎麼記帳", "📋 今天明細", "💰 結算", "📊 花了多少", "⏳ 待確認",
                                          "💰 原幣結算", "💵 匯率", "👥 成員", "❓ 完整說明"]
    assert all(a["type"] == "postback" and len(a["label"]) <= 20 and a["displayText"].startswith("（")
               for a in acts)
    rows = msg["contents"]["body"]["contents"]
    assert [len(r["contents"]) for r in rows] == [2, 2, 2, 2, 1]
    assert all(postback_command({"postback": {"data": a["data"]}}) for a in acts)   # worker 都認得
    assert flex._size(msg) <= flex.MAX_BUBBLE_BYTES


def test_sentence_with_menu_word_goes_to_llm(ready, fake_extractor):
    fake_extractor.text_results = [intent("chat")]
    ready.send("這家店的菜單好貴")
    assert len(fake_extractor.text_calls) == 1


def test_menu_card_liff_on(ready, fake_line):
    ready.send("選單")
    first = buttons(card(fake_line))[0]["action"]
    assert first["type"] == "uri" and first["label"] == "📝 填表記帳"
    assert first["uri"].startswith(f"https://liff.line.me/{LIFF_ID}?t=")
    assert [b["action"].get("data") for b in buttons(card(fake_line))][1:] == \
        [*MENU_DATA[1:-1], "cmd=remit", MENU_DATA[-1]]


def test_menu_plain_fallback(ready, fake_line):
    out = ready.send("選單")
    assert out.startswith("⚡ 快捷選單") and flex.TEXT_ENTRY_HINT in out and "@我 結算 原幣" in out
    assert "flex" not in [m["type"] for m in fake_line.replies[-1]["messages"]]
    assert [a["data"] for a in quick(fake_line)] == MENU_DATA            # 卡片關閉：按鈕改成 quick reply


def test_menu_unregistered_still_shows(bot, fake_line):
    bot.send("選單", user="Ustranger")
    assert texts(card(fake_line))[0] == flex.MENU_TITLE


def test_postback_routes(ready, fake_line, fake_fx):
    ready.send("晚餐 120 全部分")
    ready.send("宵夜 200 全部分")
    ready.send("匯率 8.5", user=ADMIN)
    assert "直接打：@我 晚餐 1200 全部分" == tap(ready, "cmd=text_hint")
    assert "明細" in tap(ready, "cmd=today")
    assert ready.line.replies[-1]["messages"][0]["type"] == "flex"
    assert "結算" in tap(ready, "cmd=settle")
    tap(ready, "cmd=spending")
    assert "320.00" in ready.line.texts()[-1]
    tap(ready, "cmd=pending")
    assert "待確認" in ready.line.texts()[-1]
    out = tap(ready, "cmd=settle_twd")
    assert "TWD" in out and "8.5" in out
    fake_fx.body = board()
    assert tap(ready, "cmd=fx").startswith("💱 兆豐銀行現鈔牌價")
    assert "Remus" in tap(ready, "cmd=members") and "阿明" in ready.line.texts()[-1]
    tap(ready, "cmd=menu")
    assert texts(card(fake_line))[0] == flex.MENU_TITLE
    tap(ready, "cmd=help")
    assert fake_line.replies[-1]["messages"][0]["altText"] == flex.HELP_ALT
    assert ready.rows("SELECT MAX(num) FROM fx_rates_set WHERE code='MYR' AND base='TWD'")[0][0] == "8.5"       # 都是唯讀：沒動到設定


@pytest.mark.parametrize("data", MENU_DATA[:-1] + ["cmd=menu"])
def test_postbacks_need_registration(bot, data):
    bot.setup_roster()
    assert "請先 @我 我是" in tap(bot, data, user="Ustranger")


def test_postback_other_group_ignored(ready, fake_line):
    from .conftest import post_events
    n = len(fake_line.replies)
    post_events(ready.client, [postback_event("PX", "cmd=menu", group="Cother")])
    ready.drain()
    assert len(fake_line.replies) == n


def test_help_has_menu_chip_and_quick(ready, fake_line):
    ready.send("說明")
    msg = fake_line.replies[-1]["messages"][0]
    first = msg["contents"]["contents"][0]
    assert "@我 選單 → 快捷按鈕" in texts(first)
    assert len([b for b in first["body"]["contents"] if b.get("backgroundColor") == flex.CHIP_BG]) <= 6
    q = quick(fake_line)
    assert q[-1] == {"type": "postback", "label": "⚡ 選單", "data": "cmd=menu", "displayText": "（打開快捷選單）"}


def test_llm_menu_command_runs_directly(ready, fake_line, fake_extractor):
    fake_extractor.text_results = [{**intent("command"), "commands": [{"name": "選單", "args": None}]}]
    ready.send("有什麼功能可以按")
    assert len(fake_extractor.text_calls) == 1
    assert texts(card(fake_line))[0] == flex.MENU_TITLE                 # 唯讀：不出確認卡，直接給選單


# ---- 結算回覆下方的 quick reply：填表／另一種結算／今天明細，不重複目前畫面 ----

SETTLE_TWD_QR = {"type": "postback", "label": "💱 結算 台幣", "data": "cmd=settle_twd", "displayText": "（查看結算 台幣）"}
SETTLE_QR = {"type": "postback", "label": "💰 原幣結算", "data": "cmd=settle_orig", "displayText": "（查看原幣結算）"}
TODAY_QR = {"type": "postback", "label": "📋 今天明細", "data": "cmd=today", "displayText": "（查看今天明細）"}
JOINT_QR = {"type": "postback", "label": "👫 一起結算", "data": "cmd=joint_open", "displayText": "（一起結算）"}


def test_settle_quick_liff_on(ready, fake_line, settings):
    ready.send("晚餐 120 全部分")
    for send in (lambda: ready.send("結算"), lambda: tap(ready, "cmd=settle")):
        send()
        q = quick(fake_line)
        assert q[0]["type"] == "uri" and q[0]["label"] == "📝 填表記帳"
        assert q[0]["uri"].startswith(f"https://liff.line.me/{LIFF_ID}?t=")
        assert q[1:] == [SETTLE_TWD_QR, TODAY_QR, JOINT_QR]
        assert all(len(a["label"]) <= 20 for a in q)


def test_settle_quick_liff_off(ready, fake_line):
    ready.send("晚餐 120 全部分")
    ready.send("結算")
    assert quick(fake_line) == [SETTLE_TWD_QR, TODAY_QR, JOINT_QR]                 # 沒開 LIFF → 沒有填表
    tap(ready, "cmd=settle")
    assert quick(fake_line) == [SETTLE_TWD_QR, TODAY_QR, JOINT_QR]


def test_settle_quick_plain_text_too(ready, fake_line):
    ready.send("晚餐 120 全部分")
    ready.send("結算")
    assert quick(fake_line) == [SETTLE_TWD_QR, TODAY_QR, JOINT_QR]                 # 純文字結算一樣掛


def test_settle_twd_quick_swaps_to_settle_liff_on(ready, fake_line):
    ready.send("晚餐 120 全部分")
    ready.send("匯率 8.5", user=ADMIN)
    for send in (lambda: ready.send("結算 台幣"), lambda: tap(ready, "cmd=settle_twd")):
        send()
        q = quick(fake_line)
        assert q[0]["type"] == "uri" and q[1:] == [SETTLE_QR, TODAY_QR, JOINT_QR]   # 合併台幣後改給「原幣結算」


def test_settle_twd_quick_liff_off(ready, fake_line):
    ready.send("晚餐 120 全部分")
    ready.send("匯率 8.5", user=ADMIN)
    tap(ready, "cmd=settle_twd")
    assert quick(fake_line) == [SETTLE_QR, TODAY_QR, JOINT_QR]


@pytest.mark.parametrize("liff", ["liff_on", "liff_off"])
def test_help_and_detail_quick_unchanged(ready, fake_line, liff):
    nav = ["cmd=settle", "cmd=settle_detail", "cmd=today"]
    ready.send("說明")
    assert [a["data"] for a in quick(fake_line)] == nav + ["cmd=menu"]
    ready.send("晚餐 120 全部分")
    ready.send("結算 明細")
    assert [a["data"] for a in quick(fake_line)] == nav
