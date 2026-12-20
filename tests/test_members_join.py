"""新朋友入群（2026-12-10）：memberJoined 歡迎卡＋登記按鈕、登記後的名單按鈕、「人數改成 N 並確認名單」、
名單確認人數對不上、「全部分」被擋附按鈕、加人步驟卡（固定字＋LLM）。"""

from __future__ import annotations

import dataclasses
import json

import pytest

from app import commands, flex
from app.commands import llm_coverage as cov
from app.extractor.base import blank_intent
from app.extractor.schemas import COMMAND_NAMES
from app.worker.events import postback_command

from .conftest import ADMIN, GROUP, post_events
from .test_flex import buttons, postback_event, texts, valid


@pytest.fixture(autouse=True)
def _legacy_trip(monkeypatch):
    """這個檔測名單／匯率按鈕本身的邏輯：群組用 legacy 旅程記號（按鈕不帶 tr、格式同上線前）。
    roster_fix／fx_set 的旅程記號比對另在 test_trip_purge 測。"""
    from app import group_conf
    monkeypatch.setattr(group_conf, "new_trip_ref", lambda: group_conf.LEGACY_TRIP_REF)


@pytest.fixture
def settings(settings, request):
    return dataclasses.replace(settings, settle_flex="plain" not in request.node.name)


@pytest.fixture
def ready(bot):
    bot.setup_roster()        # m1 Remus(Uuser1) m2 阿明(Uming) m3 小王(Uwang) m4 阿傑(Ujie)；人數設定 4
    bot.n = 100
    return bot


def joined_event(eid: str, *uids: str, token: bool = True) -> dict:
    ev = {"type": "memberJoined", "mode": "active", "timestamp": 1_700_000_000_000, "webhookEventId": eid,
          "source": {"type": "group", "groupId": GROUP},
          "joined": {"members": [{"type": "user", "userId": u} for u in uids]}}
    if token:
        ev["replyToken"] = "rt-" + eid
    return ev


def join(bot, *uids, token=True):
    bot.n += 1
    before = len(bot.line.replies)
    post_events(bot.client, [joined_event(f"J{bot.n}", *uids, token=token)])
    bot.drain()
    return bot.line.replies[before:]


def press(bot, data, user) -> str:
    bot.n += 1
    post_events(bot.client, [postback_event(f"P{bot.n}", data, user=user)])
    bot.drain()
    return bot.line.texts()[-1]


def last_msg(bot) -> dict:
    return bot.line.replies[-1]["messages"][0]


def actions(msg) -> list[tuple[str, str]]:
    return [(b["action"]["label"], b["action"]["data"]) for b in buttons(msg)]


def expected(bot) -> int:
    return bot.rows("SELECT expected_members FROM group_settings WHERE group_id=?", (GROUP,))[0][0]


def ready_flag(bot) -> int:
    return bot.rows("SELECT roster_ready FROM groups WHERE group_id=?", (GROUP,))[0][0]


# ---- memberJoined 歡迎卡 ----

def test_welcome_card_one_person(ready, fake_line):
    fake_line.profiles["Unew"] = "Amy"
    out = join(ready, "Unew")
    assert len(out) == 1
    msg = out[0]["messages"][0]
    valid(msg)
    body = texts(msg)
    assert body[0] == "👋 歡迎 Amy！" and any("按下面登記" in t for t in body)
    assert commands.members.TYPE_NAME in body
    assert actions(msg) == [("用「Amy」登記", "cmd=welcome&u=Unew")]
    assert ready.rows("SELECT display_name FROM members WHERE line_user_id='Unew'")[0][0] == "Amy"


def test_welcome_many_one_card_button_each(ready, fake_line):
    fake_line.profiles.update({"Ua": "Amy", "Ub": "Bob", "Uc": "Cat"})
    out = join(ready, "Ua", "Ub", "Uc")
    assert len(out) == 1 and len(out[0]["messages"]) == 1
    assert [a[1] for a in actions(out[0]["messages"][0])] == ["cmd=welcome&u=Ua", "cmd=welcome&u=Ub",
                                                              "cmd=welcome&u=Uc"]


def test_welcome_at_most_twelve_buttons(ready, fake_line):
    uids = [f"Ux{i}" for i in range(14)]
    fake_line.profiles.update({u: f"人{chr(0x4e00 + i)}" for i, u in enumerate(uids)})
    msg = join(ready, *uids)[0]["messages"][0]
    valid(msg)
    assert len(actions(msg)) == commands.members.WELCOME_MAX == 12
    assert "等 12 位新朋友" in texts(msg)[0]


def test_welcome_profile_failure_typing_hint_only(ready, fake_line):
    msg = join(ready, "Unoname")[0]["messages"][0]                  # FakeLine 沒有這人 → 404
    assert texts(msg)[0] == "👋 歡迎 新朋友！"
    assert actions(msg) == [] and any("@我 我是 暱稱" in t for t in texts(msg))


def test_welcome_bad_or_taken_name_no_button(ready, fake_line):
    fake_line.profiles.update({"Ubad": "Amy Chen", "Udup": "阿明"})
    msg = join(ready, "Ubad", "Udup")[0]["messages"][0]
    assert actions(msg) == []
    body = "\n".join(texts(msg))
    assert "Amy Chen：LINE 名稱不能直接當暱稱" in body and "阿明：這個名字已經有人用了" in body


def test_welcome_not_enabled_group_no_reply(ready, fake_line):
    with ready.db() as conn:
        conn.execute("UPDATE group_settings SET enabled=0")
        conn.commit()
    fake_line.profiles["Unew"] = "Amy"
    assert join(ready, "Unew") == []


def test_welcome_without_reply_token_silent(ready, fake_line):
    fake_line.profiles["Unew"] = "Amy"
    assert join(ready, "Unew", token=False) == []
    assert ready.rows("SELECT COUNT(*) FROM members WHERE line_user_id='Unew'")[0][0] == 1


def test_welcome_returning_registered_member_skipped(ready, fake_line):
    assert join(ready, "Uming") == []                                # 已登記的人回來：不另外歡迎


def test_welcome_plain_text_quick_reply(ready, fake_line):
    fake_line.profiles["Unew"] = "Amy"
    msgs = join(ready, "Unew")[0]["messages"]
    assert msgs[0]["type"] == "text" and msgs[0]["text"].startswith("👋 歡迎 Amy！")
    assert [i["action"]["data"] for i in msgs[0]["quickReply"]["items"]] == ["cmd=welcome&u=Unew"]


# ---- 歡迎卡的登記按鈕 ----

def test_welcome_button_registers_self(ready, fake_line):
    fake_line.profiles["Unew"] = "Amy"
    join(ready, "Unew")
    out = press(ready, "cmd=welcome&u=Unew", "Unew")
    assert "已登記：Amy（目前 5／4 人）" in out
    assert tuple(ready.rows("SELECT nickname, registered, active FROM members WHERE line_user_id='Unew'")[0]) == \
        ("Amy", 1, 1)
    assert actions(last_msg(ready)) == [("人數改成 5 並確認名單", "cmd=roster_fix&n=5")]


def test_welcome_button_pressed_by_someone_else(ready, fake_line):
    fake_line.profiles["Unew"] = "Amy"
    join(ready, "Unew")
    assert "這顆按鈕是給 Amy 的" in press(ready, "cmd=welcome&u=Unew", "Uming")
    assert ready.rows("SELECT registered FROM members WHERE line_user_id='Unew'")[0][0] == 0
    assert ready.rows("SELECT nickname FROM members WHERE line_user_id='Uming'")[0][0] == "阿明"


def test_welcome_button_already_registered(ready, fake_line):
    fake_line.profiles["Unew"] = "Amy"
    join(ready, "Unew")
    press(ready, "cmd=welcome&u=Unew", "Unew")
    assert "你已經登記為 Amy 了" in press(ready, "cmd=welcome&u=Unew", "Unew")


def test_welcome_button_name_taken_asks_typing(ready, fake_line):
    fake_line.profiles["Unew"] = "Amy"
    join(ready, "Unew")
    ready.send("我是 Amy", user="Uother")                            # 按之前被別人用走了
    out = press(ready, "cmd=welcome&u=Unew", "Unew")
    assert "已被使用" in out and "請改打：@我 我是 暱稱" in out
    assert ready.rows("SELECT registered FROM members WHERE line_user_id='Unew'")[0][0] == 0


def test_welcome_postback_validated():
    assert postback_command({"postback": {"data": "cmd=welcome&u=U1234abcd"}}) == ("welcome", None, {"u": "U1234abcd"})
    assert postback_command({"postback": {"data": "cmd=welcome&u=x'; drop"}}) is None
    assert postback_command({"postback": {"data": "cmd=roster_fix&n=5"}}) == ("roster_fix", None, {"n": 5})
    assert postback_command({"postback": {"data": "cmd=roster_fix&n=12"}}) == ("roster_fix", None, {"n": 12})
    for bad in ("1", "13", "", "55", "09", "x"):
        assert postback_command({"postback": {"data": f"cmd=roster_fix&n={bad}"}}) is None


# ---- 登記後的名單按鈕 ----

def test_register_equal_count_auto_confirms(bot):
    for uid, name in (("Uuser1", "Remus"), ("Uming", "阿明"), ("Uwang", "小王")):
        bot.send(f"我是 {name}", user=uid)
    out = bot.send("我是 阿傑", user="Ujie")
    assert "人到齊，名單已自動確認：Remus、阿明、小王、阿傑" in out and ready_flag(bot) == 1
    msgs = bot.line.replies[-1]["messages"]
    assert len(msgs) == 2 and msgs[1]["altText"] == flex.START_ALT              # 登記結果＋開始使用卡


def test_register_fewer_no_shrink_button(bot):
    bot.send("我是 Remus", user="Uuser1")
    join = [("🙋 我要加入記帳", "cmd=join"), ("👪 幫家人或朋友加入", "cmd=family_add")]   # 只給加入按鈕（＋VM-04 的〔👪 幫家人或朋友加入〕）
    assert actions(last_msg(bot)) == join
    out = bot.send("我是 阿明", user="Uming")
    assert "目前 2／4 人" in out and "還有 2 人沒加入" in out
    assert actions(last_msg(bot)) == join                            # 還有人沒登記：不主動推縮小人數
    out = bot.send("我是 小王", user="Uwang")
    assert "目前 3／4 人" in out and "還有 1 人沒加入" in out and "不等了" not in out
    assert actions(last_msg(bot)) == join
    assert expected(bot) == 4


def test_roster_action_labels():
    ra = commands.roster_action
    assert ra(4, 4) == ("✅ 確認名單", "cmd=roster_fix&n=4")
    assert ra(5, 4) == ra(5, 4, allow_shrink=True) == ("人數改成 5 並確認名單", "cmd=roster_fix&n=5")
    assert ra(3, 4) is None                                          # 預設不給縮小
    assert ra(3, 4, allow_shrink=True) == ("不等了，就這 3 人", "cmd=roster_fix&n=3")
    assert ra(1, 4, allow_shrink=True) is None and ra(13, 4) is None
    for n in range(2, 13):                                           # LINE 按鈕 label 上限 20 字
        for e in range(2, 13):
            if a := ra(n, e, allow_shrink=True):
                assert len(a[0]) <= 20


def test_rename_has_no_button(ready):
    assert "暱稱已改為" in ready.send("我是 阿明哥", user="Uming")
    assert actions(last_msg(ready)) == []


def test_roster_fix_admin_updates_count_confirms_and_audits(ready):
    ready.send("我是 Amy", user="Unew")
    assert ready_flag(ready) == 0
    out = press(ready, "cmd=roster_fix&n=5", ADMIN)
    assert "人數：5 人" in out and "名單已確認：Remus、阿明、小王、阿傑、Amy" in out
    assert expected(ready) == 5 and ready_flag(ready) == 1
    row = ready.rows("SELECT action, by_user, before_json, after_json FROM audit_log WHERE action='setting'")
    assert [(a, u, json.loads(b), json.loads(c)) for a, u, b, c in row] == \
        [("setting", ADMIN, {"expected_members": 4}, {"expected_members": 5})]
    assert "名單早已確認" in press(ready, "cmd=roster_fix&n=5", ADMIN)   # 再按一次：不重複


def test_roster_fix_co_admin_ok(ready):
    with ready.db() as conn:
        conn.execute("UPDATE group_settings SET co_admin_user_ids=?", (json.dumps(["Uming"]),))
        conn.commit()
    ready.send("我是 Amy", user="Unew")
    assert "名單已確認" in press(ready, "cmd=roster_fix&n=5", "Uming")


@pytest.mark.parametrize("user", ["Uwang", "Unew", "Ustranger"])
def test_roster_fix_non_admin_rejected(ready, user):
    ready.send("我是 Amy", user="Unew")
    assert press(ready, "cmd=roster_fix&n=5", user) == commands.members.NOT_ADMIN_PRESS
    assert expected(ready) == 4 and ready_flag(ready) == 0


def test_roster_fix_stale_button(ready):
    ready.send("我是 Amy", user="Unew")
    ready.send("我是 Ben", user="Uben")                              # 按鈕之後又多一人
    out = press(ready, "cmd=roster_fix&n=5", ADMIN)
    assert "名單剛剛變了（現在 6 人）" in out
    assert expected(ready) == 4 and ready_flag(ready) == 0
    assert actions(last_msg(ready)) == [("人數改成 6 並確認名單", "cmd=roster_fix&n=6")]


# ---- 名單確認：人數對不上 ----

def test_confirm_roster_more_than_setting(ready):
    ready.send("我是 Amy", user="Unew")
    out = ready.send("名單確認", user=ADMIN)
    assert out.startswith("目前 5 人，人數設定是 4 人")
    assert actions(last_msg(ready)) == [("人數改成 5 並確認名單", "cmd=roster_fix&n=5")]


def test_confirm_roster_fewer_than_setting(bot):
    for uid, name in (("Uuser1", "Remus"), ("Uming", "阿明"), ("Uwang", "小王")):
        bot.send(f"我是 {name}", user=uid)
    out = bot.send("名單確認", user=ADMIN)
    assert out.startswith("還有 1 人沒加入：請他們按〔🙋 我要加入記帳〕")
    assert actions(last_msg(bot)) == [("🙋 我要加入記帳", "cmd=join"), ("不等了，就這 3 人", "cmd=roster_fix&n=3")]
    assert "名單已確認" in press(bot, "cmd=roster_fix&n=3", ADMIN)
    assert expected(bot) == 3


def test_confirm_roster_mismatch_plain_quick_reply(ready):
    ready.send("我是 Amy", user="Unew")
    ready.send("名單確認", user=ADMIN)
    msg = last_msg(ready)
    assert msg["type"] == "text"
    assert [i["action"]["data"] for i in msg["quickReply"]["items"]] == ["cmd=roster_fix&n=5"]


# ---- 「全部分」被擋 ----

def test_split_all_blocked_has_roster_button(bot):
    bot.setup_roster(confirm=False)
    out = bot.send("晚餐 120 全部分")
    assert out.startswith(commands.ROSTER_GATE) and "確認名單後，再重記這筆" in out
    assert actions(last_msg(bot)) == [("✅ 確認名單", "cmd=roster_fix&n=4")]
    assert "名單已確認" in press(bot, "cmd=roster_fix&n=4", ADMIN)


def test_split_all_blocked_count_differs(bot):
    bot.setup_roster(confirm=False)
    bot.send("我是 Amy", user="Unew")
    bot.send("晚餐 120 全部分")
    assert actions(last_msg(bot)) == [("人數改成 5 並確認名單", "cmd=roster_fix&n=5")]


def test_split_all_blocked_fewer_offers_shrink(bot):
    for uid, name in (("Uuser1", "Remus"), ("Uming", "阿明"), ("Uwang", "小王")):
        bot.send(f"我是 {name}", user=uid)
    out = bot.send("晚餐 120 全部分")
    assert out.startswith(commands.ROSTER_GATE)
    assert actions(last_msg(bot)) == [("不等了，就這 3 人", "cmd=roster_fix&n=3")]


# ---- 加人步驟卡 ----

@pytest.mark.parametrize("word", sorted(commands.ADD_MEMBER_WORDS))
def test_add_guide_fixed_words(ready, fake_extractor, word):
    ready.send(word)
    msg = last_msg(ready)
    valid(msg)
    body = "\n".join(texts(msg))
    assert texts(msg)[0] == "👥 加新朋友（3 步）"
    assert "〔🙋 我要加入記帳〕" in body and "人數改成 N 並確認名單" in body and "改 #N 分 全部 平分" in body
    assert "@我 我是 暱稱" in body                                   # 打字退路只在小字
    assert actions(msg) == [("🙋 我要加入記帳", "cmd=join"), ("👪 幫家人或朋友加入", "cmd=family_add")]   # 已確認、人數相符：加入＋幫家人朋友加入
    assert fake_extractor.text_calls == []


def test_add_guide_has_button_when_needed(ready):
    ready.send("我是 Amy", user="Unew")
    ready.send("加人", user="Ustranger")                             # 沒登記也能看
    assert actions(last_msg(ready)) == [("🙋 我要加入記帳", "cmd=join"), ("👪 幫家人或朋友加入", "cmd=family_add"),
                                       ("人數改成 5 並確認名單", "cmd=roster_fix&n=5")]


def test_add_guide_fewer_offers_shrink(bot):
    for uid, name in (("Uuser1", "Remus"), ("Uming", "阿明"), ("Uwang", "小王")):
        bot.send(f"我是 {name}", user=uid)
    bot.send("加人", user="Uuser1")
    assert actions(last_msg(bot)) == [("🙋 我要加入記帳", "cmd=join"), ("👪 幫家人或朋友加入", "cmd=family_add"),
                                     ("不等了，就這 3 人", "cmd=roster_fix&n=3")]


def test_add_guide_from_llm(ready, fake_extractor):
    fake_extractor.text_results = [{**blank_intent("command"), "commands": [{"name": "加人", "args": None}]}]
    ready.send("我們要加人，新朋友怎麼加入？", eid="ADD1")
    assert texts(last_msg(ready))[0] == "👥 加新朋友（3 步）"
    result = json.loads(ready.rows("SELECT result_json FROM event_jobs WHERE webhook_event_id='ADD1'")[0][0])
    assert result["command"] == "add_member_guide"


def test_add_guide_from_llm_unregistered(ready, fake_extractor):
    fake_extractor.text_results = [{**blank_intent("command"), "commands": [{"name": "加人", "args": None}]}]
    ready.send("多一個人怎麼辦", user="Ustranger")
    assert texts(last_msg(ready))[0] == "👥 加新朋友（3 步）"


def test_add_guide_plain(ready):
    out = ready.send("加人")
    assert out.startswith("👥 加新朋友（3 步）") and "改 #N 分 全部 平分" in out


def test_coverage():
    assert "加人" in COMMAND_NAMES
    assert "command:加人" in {t for _, t in cov.WORD_SETS}
    assert cov.POSTBACKS["roster_fix"] == "command:名單確認" and cov.POSTBACKS["welcome"] == "command:我是"


def test_help_mentions_add():
    msg = flex.help_message("MYR", 10)
    assert any("加人" in t for t in texts(msg["contents"]["contents"][0]))
    from app.format import HELP
    assert "加人" in HELP


# ---- 純函式卡片（flex_preview 也用）----

def test_views_valid():
    people = [{"uid": "Ua", "name": "Christopher Alexander", "state": "ok", "reason": None},
              {"uid": "Ub", "name": None, "state": "unknown", "reason": None},
              {"uid": "Uc", "name": "A B", "state": "bad", "reason": "暱稱不可含空白"}]
    title, lines, acts, note = commands.welcome_view("記帳小幫手", people)
    msg = flex.action_card(title, lines, acts, note, primary=len(acts))
    valid(msg)
    assert len(acts) == 1 and len(acts[0]["label"]) <= 20
    valid(flex.action_card(*commands.add_guide_view(5, 4, False)))
