"""第一次設定自己帶路（2026-12-16）：精靈結束接加入卡、〔🙋 我要加入記帳〕按鈕登記、人到齊自動確認名單、
〔不等了，就這 N 人〕、確認那一刻的開始使用卡、設定中途接回、`@我 加入`（固定字＋LLM）、成員變動後的確認狀態。"""

from __future__ import annotations

import dataclasses
import json
from datetime import date, timedelta

import pytest

from app import commands, flex
from app.commands import llm_coverage as cov
from app.extractor.base import blank_intent
from app.extractor.schemas import COMMAND_NAMES
from app.worker.events import postback_command

from .conftest import ADMIN, GROUP, post_events
from .test_flex import buttons, postback_event, texts, valid
from .test_m4d import NEW, Tapper, conf


@pytest.fixture(autouse=True)
def _legacy_trip(monkeypatch):
    """這個檔測名單／匯率按鈕本身的邏輯：群組用 legacy 旅程記號（按鈕不帶 tr、格式同上線前）。
    roster_fix／fx_set 的旅程記號比對另在 test_trip_purge 測。"""
    from app import group_conf
    monkeypatch.setattr(group_conf, "new_trip_ref", lambda: group_conf.LEGACY_TRIP_REF)

JOIN = ("🙋 我要加入記帳", "cmd=join")
FAMILY = ("👪 幫家人或朋友加入", "cmd=family_add")   # VM-04：加入卡多〔👪 幫家人或朋友加入〕


@pytest.fixture
def settings(settings, request):
    return dataclasses.replace(settings, settle_flex="plain" not in request.node.name)


@pytest.fixture
def tap(bot):
    return Tapper(bot)


def replies_since(bot, before: int) -> list[dict]:
    return bot.line.replies[before:]


def last_msgs(bot) -> list[dict]:
    return bot.line.replies[-1]["messages"]


def actions(msg) -> list[tuple[str, str]]:
    return [(b["action"]["label"], b["action"].get("data", b["action"].get("uri"))) for b in buttons(msg)]


def quick_data(msg) -> list[str]:
    return [i["action"].get("data") for i in msg.get("quickReply", {}).get("items", [])]


def press(bot, data: str, user: str, group: str = GROUP) -> str:
    bot.n += 1
    post_events(bot.client, [postback_event(f"PJ{bot.n}", data, user=user, group=group)])
    bot.drain()
    return bot.line.texts()[-1]


def ready_flag(bot, group=GROUP) -> int:
    return bot.rows("SELECT roster_ready FROM groups WHERE group_id=?", (group,))[0][0]


def expected(bot, group=GROUP) -> int:
    return bot.rows("SELECT expected_members FROM group_settings WHERE group_id=?", (group,))[0][0]


def wizard_to_members(bot, tap) -> None:
    """新群組：啟用 → 國家 → 日期跳過；停在人數那一步。"""
    bot.send("嗨", user=ADMIN, group=NEW)
    tap("cmd=setup&step=enable")
    tap("cmd=setup&step=country&v=MY&w=1")
    tap("cmd=setup&step=dates_skip&w=1")


# ---- 精靈最後一步：摘要＋加入卡 ----

def test_wizard_end_posts_join_card(bot, tap):
    wizard_to_members(bot, tap)
    tap("cmd=setup&step=members&v=3&w=1")
    msgs = last_msgs(bot)
    assert len(msgs) == 2                                          # 設定摘要＋加入卡
    assert msgs[0]["altText"].startswith("⚙️ 群組設定") and "〔🙋 我要加入記帳〕" in json.dumps(msgs[0], ensure_ascii=False)
    card = msgs[1]
    valid(card)
    body = texts(card)
    assert body[0] == "🙋 誰要一起記帳？" and "還沒有人加入（0／3）" in body
    assert actions(card) == [JOIN, FAMILY]                          # 0 人：沒有「不等了」
    assert conf(bot)["setup_step"] == "done"


def test_wizard_end_plain_quick_reply(bot, tap):
    wizard_to_members(bot, tap)
    out = tap("cmd=setup&step=members&v=3&w=1")
    assert "⚙️ 群組設定" in out and "🙋 誰要一起記帳？" in out
    msgs = last_msgs(bot)
    assert len(msgs) <= 5 and quick_data(msgs[-1]) == ["cmd=join", "cmd=family_add"]


def test_wizard_first_card_says_steps_and_time(bot, tap):
    bot.send("嗨", user=ADMIN, group=NEW)
    tap("cmd=setup&step=enable")
    alt = last_msgs(bot)[0]["altText"]
    assert "共 3 步、約 1 分鐘" in alt and "① 國家 ② 旅程日期 ③ 人數" in alt


def test_wizard_members_already_registered_auto_confirms(bot, tap):
    wizard_to_members(bot, tap)
    for uid, name in ((ADMIN, "管理"), ("Uming", "阿明")):
        bot.send(f"我是 {name}", user=uid, group=NEW)
    tap("cmd=setup&step=members&v=2&w=1")
    msgs = last_msgs(bot)
    assert len(msgs) == 2 and msgs[1]["altText"] == flex.START_ALT  # 摘要（含自動確認）＋開始使用卡
    assert "名單已自動確認：管理、阿明" in msgs[0]["altText"]
    assert ready_flag(bot, NEW) == 1


# ---- 〔🙋 我要加入記帳〕 ----

def test_join_press_registers_with_line_name(bot, tap, fake_line):
    wizard_to_members(bot, tap)
    tap("cmd=setup&step=members&v=3&w=1")
    fake_line.profiles["Uamy"] = "Amy"
    out = press(bot, "cmd=join", "Uamy", NEW)
    assert "✅ Amy 加入了！" in out and "已加入 1／3 人，還差 2 人：Amy" in out
    assert tuple(bot.rows("SELECT nickname, registered, active FROM members WHERE line_user_id='Uamy'")[0]) == \
        ("Amy", 1, 1)
    msgs = last_msgs(bot)
    assert len(msgs) == 1 and actions(msgs[0]) == [JOIN, FAMILY]
    fake_line.profiles["Ubob"] = "Bob"
    out = press(bot, "cmd=join", "Ubob", NEW)
    assert "已加入 2／3 人，還差 1 人：Amy、Bob" in out
    assert actions(last_msgs(bot)[0]) == [JOIN, FAMILY]            # 有人剛加入：不給「不等了」（2026-12-11 決定）
    assert ready_flag(bot, NEW) == 0


def test_join_press_already_registered(bot, fake_line):
    bot.send("我是 Remus")
    out = press(bot, "cmd=join", "Uuser1")
    assert "你已經加入了（Remus）" in out
    assert bot.rows("SELECT COUNT(*) FROM members WHERE registered=1")[0][0] == 1


@pytest.mark.parametrize("name, why", [("Amy Chen", "不能直接當暱稱"), ("阿明", "已經有人用了"), (None, "取不到你的 LINE 名稱")])
def test_join_press_name_unusable_asks_typing(bot, fake_line, name, why):
    bot.send("我是 阿明", user="Uming")
    if name:
        fake_line.profiles["Unew"] = name
    out = press(bot, "cmd=join", "Unew")
    assert why in out and "@我 我是 暱稱" in out
    assert bot.rows("SELECT registered FROM members WHERE line_user_id='Unew'")[0][0] == 0


def test_join_press_last_one_auto_confirms_with_start_card(bot, fake_line):
    for uid, name in (("Uuser1", "Remus"), ("Uming", "阿明"), ("Uwang", "小王")):
        bot.send(f"我是 {name}", user=uid)
    fake_line.profiles["Ujie"] = "阿傑"
    out = press(bot, "cmd=join", "Ujie")
    assert "人到齊，名單已自動確認：Remus、阿明、小王、阿傑" in out
    msgs = last_msgs(bot)
    assert len(msgs) == 2 and msgs[1]["altText"] == flex.START_ALT
    start = msgs[1]
    valid(start)
    assert texts(start)[0] == flex.START_TITLE
    assert [a for a, _ in actions(start)] == ["⚡ 快捷選單", "📖 完整說明"]          # 沒 LIFF：不給填表
    assert ready_flag(bot) == 1
    audit = bot.rows("SELECT after_json FROM audit_log WHERE action='roster'")
    assert json.loads(audit[-1][0])["auto"] is True
    assert "MYR 120.00" in bot.send("晚餐 120 全部分")                # 可以「全部分」了


def test_join_press_last_one_plain(bot, fake_line):
    for uid, name in (("Uuser1", "Remus"), ("Uming", "阿明"), ("Uwang", "小王")):
        bot.send(f"我是 {name}", user=uid)
    fake_line.profiles["Ujie"] = "阿傑"
    out = press(bot, "cmd=join", "Ujie")
    assert "名單已自動確認" in out and flex.START_TITLE in out and "@我 晚餐 1200 全部分" in out
    assert len(last_msgs(bot)) <= 5


def test_join_postback_parsed():
    assert postback_command({"postback": {"data": "cmd=join"}}) == ("join", None, {})
    assert cov.POSTBACKS["join"] == "command:加入"


# ---- 〔不等了，就這 N 人〕 ----

def test_shrink_button_on_join_card_admin_only(bot):
    for uid, name in (("Uuser1", "Remus"), ("Uming", "阿明"), ("Uwang", "小王")):
        bot.send(f"我是 {name}", user=uid)
    bot.send("加入", user="Uming")
    card = last_msgs(bot)[0]
    assert actions(card) == [JOIN, FAMILY, ("不等了，就這 3 人", "cmd=roster_fix&n=3")]
    assert "只有管理員或共同管理員按才有效" in texts(card)[-1]
    assert press(bot, "cmd=roster_fix&n=3", "Uming") == commands.members.NOT_ADMIN_PRESS
    assert expected(bot) == 4 and ready_flag(bot) == 0
    out = press(bot, "cmd=roster_fix&n=3", ADMIN)
    assert "人數：3 人" in out and "名單已確認：Remus、阿明、小王" in out
    msgs = last_msgs(bot)
    assert len(msgs) == 2 and msgs[1]["altText"] == flex.START_ALT
    assert expected(bot) == 3 and ready_flag(bot) == 1


def test_typed_roster_confirm_adds_start_card(bot):
    bot.setup_roster(confirm=False)
    out = bot.send("名單確認", user=ADMIN)
    assert "名單已確認" in out and last_msgs(bot)[-1]["altText"] == flex.START_ALT
    bot.send("名單確認", user=ADMIN)                               # 早已確認：不再貼開始使用卡
    assert len(last_msgs(bot)) == 1


# ---- `@我 加入`（固定字＋LLM）----

@pytest.mark.parametrize("word", sorted(commands.JOIN_WORDS))
def test_join_words_show_card(bot, fake_extractor, word):
    bot.send(word, user="Ustranger")                               # 沒登記也能叫
    card = last_msgs(bot)[0]
    valid(card)
    assert texts(card)[0] == "🙋 誰要一起記帳？" and actions(card)[0] == JOIN
    assert fake_extractor.text_calls == []


def test_join_from_llm_unregistered(bot, fake_extractor):
    bot.setup_roster()
    fake_extractor.text_results = [{**blank_intent("command"), "commands": [{"name": "加入", "args": None}]}]
    bot.send("我也要一起記帳", user="Ustranger", eid="JL1")
    card = last_msgs(bot)[0]
    assert texts(card)[0] == "🙋 誰要一起記帳？" and "名單已確認" in " ".join(texts(card))
    assert json.loads(bot.rows("SELECT result_json FROM event_jobs WHERE webhook_event_id='JL1'")[0][0])["command"] \
        == "join_card"


def test_join_coverage():
    assert "加入" in COMMAND_NAMES
    assert (commands.JOIN_WORDS, "command:加入") in cov.WORD_SETS


def test_add_guide_has_join_button(bot):
    bot.setup_roster()
    bot.send("加人")
    card = last_msgs(bot)[0]
    assert actions(card) == [JOIN, FAMILY] and "〔🙋 我要加入記帳〕" in texts(card)[1]


# ---- 設定中途接回 ----

@pytest.mark.parametrize("step, left, data", [
    ("country", 3, "cmd=setup&step=country&v=MY&w=1"),
    ("dates", 2, "cmd=setup&step=start&w=1"),
    ("members", 1, "cmd=setup&step=members&v=2&w=1")])
def test_admin_bare_mention_resumes_wizard(bot, tap, step, left, data):
    bot.send("嗨", user=ADMIN, group=NEW)
    tap("cmd=setup&step=enable")
    if step in ("dates", "members"):
        tap("cmd=setup&step=country&v=MY&w=1")
    if step == "members":
        tap("cmd=setup&step=dates_skip&w=1")
    out = bot.send("", user=ADMIN, group=NEW)
    assert f"設定還差 {left} 步" in out
    assert data in [d for _, d in actions(last_msgs(bot)[0])]       # 精靈模式（做完接下一步）
    out = bot.send("設定", user=ADMIN, group=NEW)                   # 「設定」：摘要＋還差這一步
    assert "⚙️ 群組設定" in out and f"設定還差 {left} 步" in out and len(last_msgs(bot)) == 2


def test_member_during_wizard_gets_join_card(bot, tap):
    bot.send("嗨", user=ADMIN, group=NEW)
    tap("cmd=setup&step=enable")
    out = bot.send("", user="Uming", group=NEW)
    assert "管理員還在設定" in out and "還沒有人加入（0 人）" in out
    assert actions(last_msgs(bot)[0]) == [JOIN, FAMILY]


def test_after_wizard_unconfirmed_bare_mention_join_card(bot):
    bot.send("我是 Remus")
    out = bot.send("", user="Uming")                               # 一般成員（還沒加入）
    assert "還差一步" in out and "已加入 1／4 人，還差 3 人：Remus" in out
    out = bot.send("說明", user=ADMIN)                              # 說明：說明＋加入卡（加入卡在最後）
    msgs = last_msgs(bot)
    assert len(msgs) == 2 and msgs[0]["altText"] == flex.HELP_ALT and "還差一步" in msgs[1]["altText"]


def test_confirmed_group_bare_mention_is_help(bot):
    bot.setup_roster()
    assert "使用說明" in bot.send("") or bot.line.replies[-1]["messages"][0]["altText"] == flex.HELP_ALT
    assert len(last_msgs(bot)) == 1


def test_expense_not_intercepted_while_unconfirmed(bot):
    bot.send("我是 Remus")
    bot.send("我是 阿明", user="Uming")
    out = bot.send("晚餐 120 我跟阿明分")
    assert "MYR 120.00" in out and "誰要一起記帳" not in out


def test_admin_chat_mid_wizard_gets_resume(bot, tap, fake_extractor):
    bot.send("嗨", user=ADMIN, group=NEW)
    tap("cmd=setup&step=enable")
    fake_extractor.text_results = [blank_intent("chat")]
    out = bot.send("今天天氣真好", user=ADMIN, group=NEW)
    assert out.startswith("我只負責記帳，打「說明」看怎麼用") and "設定還差 3 步" in out and len(last_msgs(bot)) == 2


def test_registered_member_chat_no_nudge(bot, fake_extractor):
    bot.send("我是 阿明", user="Uming")
    fake_extractor.text_results = [blank_intent("chat")]
    out = bot.send("哈囉", user="Uming")
    assert out == "我只負責記帳，打「說明」看怎麼用"


def test_unregistered_chat_while_unconfirmed_gets_join_card(bot, fake_extractor):
    fake_extractor.text_results = [blank_intent("chat")]
    bot.send("哈囉", user="Ustranger")
    msgs = last_msgs(bot)
    assert len(msgs) == 2 and texts(msgs[1])[0] == "🙋 誰要一起記帳？"


def test_not_registered_gate_has_join_quick_reply(bot):
    bot.setup_roster()
    out = bot.send("明細", user="Ustranger")
    assert "請先登記" in out and "〔🙋 我要加入記帳〕" in out
    assert quick_data(last_msgs(bot)[-1]) == ["cmd=join"]


# ---- 成員變動後的確認狀態 ----

def test_new_member_after_confirm_revokes_then_admin_fix(bot):
    bot.setup_roster()
    bot.send("我是 Amy", user="Uamy")
    assert ready_flag(bot) == 0                                    # 5 人 ≠ 4：撤銷，不自動確認
    out = bot.send("成員停用 Amy", user=ADMIN)                      # 停用後剛好 4 人 → 自動確認
    assert "人到齊，名單已自動確認" in out and ready_flag(bot) == 1
    assert last_msgs(bot)[-1]["altText"] == flex.START_ALT


def test_deactivate_below_setting_offers_shrink(bot):
    bot.setup_roster()
    out = bot.send("成員停用 阿傑", user=ADMIN)
    assert "目前 3 人，人數設定 4 人" in out and ready_flag(bot) == 0
    assert actions(last_msgs(bot)[0]) == [("不等了，就這 3 人", "cmd=roster_fix&n=3")]
    out = bot.send("成員啟用 阿傑", user=ADMIN)                     # 又回到 4 人 → 自動確認
    assert "名單已自動確認" in out and ready_flag(bot) == 1


def test_member_left_revokes_without_auto_confirm(bot):
    bot.setup_roster()
    bot.send("我是 Amy", user="Uamy")
    bot.n += 1
    post_events(bot.client, [{"type": "memberLeft", "mode": "active", "timestamp": 1_700_000_000_000,
                              "webhookEventId": "ML1", "source": {"type": "group", "groupId": GROUP},
                              "left": {"members": [{"type": "user", "userId": "Uamy"}]}}])
    bot.drain()
    assert ready_flag(bot) == 0                                    # 離群沒有回覆機會：只撤銷
    bot.send("加入", user=ADMIN)
    assert actions(last_msgs(bot)[0]) == [JOIN, FAMILY, ("✅ 確認名單", "cmd=roster_fix&n=4")]


def test_setup_edit_members_equal_to_active_auto_confirms(bot, tap):
    for uid, name in (("Uuser1", "Remus"), ("Uming", "阿明"), ("Uwang", "小王")):
        bot.send(f"我是 {name}", user=uid)
    out = tap("cmd=setup&step=members&v=3", group=GROUP)
    assert "名單已自動確認：Remus、阿明、小王" in out and ready_flag(bot) == 1
    assert last_msgs(bot)[-1]["altText"] == flex.START_ALT


def test_welcome_button_completes_roster(bot, fake_line):
    for uid, name in (("Uuser1", "Remus"), ("Uming", "阿明"), ("Uwang", "小王")):
        bot.send(f"我是 {name}", user=uid)
    fake_line.profiles["Unew"] = "Amy"
    post_events(bot.client, [{"type": "memberJoined", "mode": "active", "timestamp": 1_700_000_000_000,
                              "webhookEventId": "MJ1", "replyToken": "rt-MJ1",
                              "source": {"type": "group", "groupId": GROUP},
                              "joined": {"members": [{"type": "user", "userId": "Unew"}]}}])
    bot.drain()
    out = press(bot, "cmd=welcome&u=Unew", "Unew")
    assert "名單已自動確認" in out and ready_flag(bot) == 1
    assert len(last_msgs(bot)) == 2


# ---- 純函式卡片 ----

def test_join_view_variants_valid():
    big = ["Christopher Alexander", "超級長的暱稱二十個字以內的人", "阿明", "小王", "Christina Wong",
           "阿傑傑傑傑傑傑傑傑傑", "Maximilian", "帥哥馬克"]
    for names, exp, ready, shrink in ((big, 8, True, True), (big[:7], 8, False, True), (big, 7, False, True),
                                      ([], 4, False, True), (big[:3], None, False, True)):
        title, lines, pairs, note = commands.join_view(names, exp, ready, shrink)
        acts = [flex.postback_action(a, d, f"（{a}）") for a, d in pairs]
        valid(flex.action_card(title, lines, acts, note, primary=1))
        assert pairs[0] == JOIN and all(len(a) <= 20 for a, _ in pairs)
    assert commands.join_view(big[:3], 4, False, False)[2] == [JOIN, FAMILY]          # shrink=False：不給「不等了」
    assert commands.join_view(big[:3], 4, False, True)[2][2] == ("不等了，就這 3 人", "cmd=roster_fix&n=3")


def test_start_message_with_liff():
    msg = flex.start_message("TWD", "https://liff.line.me/x?t=y")
    valid(msg)
    assert [a for a, _ in actions(msg)] == ["📝 填表記帳", "⚡ 快捷選單", "📖 完整說明"]
    assert any("沒寫幣別當 TWD" in t for t in texts(msg)) and any("長按" in t for t in texts(msg))


def test_start_reply_plain_text(settings):
    r = commands.start_reply(dataclasses.replace(settings, settle_flex=False), GROUP)
    assert r.messages is None and r.texts[0].startswith(flex.START_TITLE) and "@我 結算" in r.texts[0]


def test_wizard_dates_resume_uses_today_window(bot, tap):
    bot.send("嗨", user=ADMIN, group=NEW)
    tap("cmd=setup&step=enable")
    tap("cmd=setup&step=country&v=MY&w=1")
    bot.send("", user=ADMIN, group=NEW)
    picker = buttons(last_msgs(bot)[0])[0]["action"]
    assert picker["type"] == "datetimepicker"
    assert date.fromisoformat(picker["min"]) <= date.today() + timedelta(days=1)
