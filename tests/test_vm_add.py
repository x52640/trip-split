"""VM-04 代加入的核心與打字入口（virtual-members §5.3 核心＋入口一、§5.5 名單變動表、§5.13「加成員」）。

名單（ready）：m1 Remus(Uuser1) m2 阿明(Uming) m3 小王(Uwang) m4 阿傑(Ujie)；m5＝管理員（沒登記，只是被看到）；
名單已確認、人數設定 4。新加的人從 m6 開始。

新增一律走真正的入口（Bot.add_family：打字 → 按新增卡），不用 setup_roster 驗「新增後自動調整人數」。
"""

from __future__ import annotations

import dataclasses
import json
import sys
from pathlib import Path

import pytest

from app import virtual
from app.commands import command_lines, family, llm_coverage as cov, router
from app.extractor.schemas import COMMAND_NAMES
from app.worker.events import postback_command
from app.extractor.base import blank_intent
from tests.conftest import ADMIN, GROUP

from .test_flex import postback_event, valid

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import regress_real as rr  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
FAMILY_BTN = ("👪 幫家人或朋友加入", "cmd=family_add")


@pytest.fixture
def settings(settings, request):
    if "flex_on" in request.node.name:                 # 測試名稱含 flex_on → 回覆用卡片
        settings = dataclasses.replace(settings, settle_flex=True)
    return settings


@pytest.fixture
def ready(bot):
    bot.setup_roster()
    bot.n = 100
    return bot


def cmd_intent(cmds: list[dict]) -> list[dict]:
    """模型回 intent=command（FakeExtractor.text_results）。"""
    return [{**blank_intent("command"), "commands": cmds}]


def sql(bot, statement: str, args=()) -> None:
    with bot.db() as conn:
        conn.execute(statement, args)
        conn.commit()


def acts(bot) -> list[tuple[str, str]]:
    """最後一次回覆裡所有 postback 按鈕（卡片按鈕＋quick reply），(字, data)。"""
    out = []

    def walk(node):
        if isinstance(node, dict):
            a = node.get("action")
            if isinstance(a, dict) and a.get("type") == "postback":
                out.append((a["label"], a["data"]))
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)
    walk(bot.line.replies[-1]["messages"])
    return out


def member(bot, name: str):
    rows = bot.rows("SELECT * FROM members WHERE group_id=? AND nickname=? AND kind<>'void'", (GROUP, name))
    return rows[0] if rows else None


def flag(bot) -> int:
    return bot.rows("SELECT roster_ready FROM groups WHERE group_id=?", (GROUP,))[0][0]


def expected(bot) -> int:
    return bot.rows("SELECT expected_members FROM group_settings WHERE group_id=?", (GROUP,))[0][0]


def audits(bot, action: str) -> list:
    return bot.rows("SELECT * FROM audit_log WHERE group_id=? AND action=? ORDER BY id", (GROUP, action))


def virtual_count(bot) -> int:
    return bot.rows("SELECT COUNT(*) FROM members WHERE kind='virtual'")[0][0]


def shares(bot, seq=1) -> dict[str, int]:
    return {r[0]: r[1] for r in bot.rows(
        "SELECT m.nickname, s.share_minor FROM expense_shares s JOIN expenses e USING (expense_id) "
        "JOIN members m ON m.member_id=s.member_id WHERE e.seq_no=?", (seq,))}


# ---- 新增卡（入口一）----

def test_add_card_has_three_buttons_and_stores_names(ready):
    out = ready.send("加成員 奶奶、小宇")
    assert "要加入：奶奶、小宇" in out and "不代表替他們付錢" in out
    token = ready.choice_token()
    assert [label for label, _ in acts(ready)] == ["加入（之後全部分也算）", "加入（只在指定時才算）", "取消"]
    assert [d for _, d in acts(ready)] == [f"cmd=choice&id={token}&opt={o}" for o in ("all", "named", "cancel")]
    payload = json.loads(ready.rows("SELECT payload FROM pending_choices WHERE choice_id=?", (token,))[0][0])
    assert payload["names"] == ["奶奶", "小宇"]
    assert virtual_count(ready) == 0                                 # 出卡不寫成員
    for word in ("虛擬", "無 LINE", "代加入"):                        # §5.0 用字
        assert word not in out


def test_add_card_flex_on_valid(ready):
    ready.send("加成員 奶奶")
    msg = ready.line.replies[-1]["messages"][0]
    valid(msg)
    assert msg["type"] == "flex" and "之後「全部分」也要算奶奶嗎？" in msg["altText"]


def test_bare_add_member_is_still_guide_card(ready):
    out = ready.send("加成員")
    assert out.startswith("👥 加新朋友（3 步）") and ready.choice_token() is None
    assert FAMILY_BTN in acts(ready)


def test_cancel_writes_nothing(ready):
    ready.send("加成員 奶奶")
    out = ready.press(f"cmd=choice&id={ready.choice_token()}&opt=cancel")
    assert out == "好，已取消" and virtual_count(ready) == 0


def test_typed_cancel_answers_the_card(ready):
    ready.send("加成員 奶奶")
    assert ready.send("取消") == "好，已取消" and virtual_count(ready) == 0


# ---- 核心：效果、回覆、名單變動表 ----

def test_add_all_confirmed_roster_grows_and_stays_confirmed(ready):
    ready.send("晚餐 400 全部分")
    out = ready.add_family("奶奶")
    assert out.startswith("✅ 奶奶已加入，由你負責（幫奶奶處理帳款，不代表替奶奶付錢）")
    assert "之後「全部分」是這 5 人：Remus、阿明、小王、阿傑、奶奶" in out
    assert "之前的 1 筆帳不變" in out
    row = member(ready, "奶奶")
    remus = member(ready, "Remus")
    assert (row["kind"], row["registered"], row["active"], row["in_default"], row["caretaker_id"], row["display_name"]) \
        == ("virtual", 1, 1, 1, remus["member_id"], "")
    assert row["line_user_id"].startswith("virtual:")
    assert flag(ready) == 1 and expected(ready) == 5                 # 已確認變多：人數改、維持已確認
    setting = audits(ready, "setting")[-1]
    assert json.loads(setting["after_json"]) == {"expected_members": 5} and setting["by_user"] == "Uuser1"
    roster = audits(ready, "roster")[-1]
    assert json.loads(roster["after_json"])["members"] == [1, 2, 3, 4, row["member_id"]]
    created = [a for a in audits(ready, "member") if json.loads(a["after_json"] or "{}").get("kind") == "virtual"]
    assert len(created) == 1 and created[0]["by_user"] == "Uuser1"
    # 記帳上是獨立的一個人：全部分算她、可以當付款人
    ready.send("午餐 500 全部分")
    assert shares(ready, 2) == {"Remus": 10000, "阿明": 10000, "小王": 10000, "阿傑": 10000, "奶奶": 10000}
    assert ready.send("咖啡 200 奶奶付 奶奶 Remus 分").startswith("✅ #3")


def test_add_named_only_keeps_roster(ready):
    out = ready.add_family("小宇", in_all=False)
    assert out.startswith("✅ 小宇已加入，由你負責") and "只在指定小宇時才算" in out
    assert "之後「全部分」是這" not in out and "之前的" not in out    # 沒有帳 → 不說「之前的 0 筆」
    assert member(ready, "小宇")["in_default"] == 0
    assert flag(ready) == 1 and expected(ready) == 4 and audits(ready, "setting") == []
    ready.send("晚餐 400 全部分")
    assert "小宇" not in shares(ready)


def test_add_two_at_once(ready):
    out = ready.add_family("奶奶", "小宇")
    assert out.startswith("✅ 奶奶、小宇已加入，由你負責（幫他們處理帳款，不代表替他們付錢）")
    assert "之後「全部分」是這 6 人" in out and expected(ready) == 6 and flag(ready) == 1


def test_unconfirmed_count_matches_auto_confirms(bot):
    for uid, name in (("Uuser1", "Remus"), ("Uming", "阿明"), ("Uwang", "小王")):
        bot.send(f"我是 {name}", user=uid)
    assert flag(bot) == 0 and expected(bot) == 4
    out = bot.add_family("奶奶", user="Uming")
    assert "人到齊，名單已自動確認：Remus、阿明、小王、奶奶" in out
    assert flag(bot) == 1 and expected(bot) == 4
    assert member(bot, "奶奶")["caretaker_id"] == member(bot, "阿明")["member_id"]


def test_unconfirmed_count_short_keeps_hint(bot):
    bot.send("我是 Remus")
    bot.send("我是 阿明", user="Uming")
    out = bot.add_family("奶奶")
    assert "目前 3／4 人，還有 1 人沒加入" in out and flag(bot) == 0
    assert ("🙋 我要加入記帳", "cmd=join") in acts(bot)


def test_unconfirmed_count_over_gives_roster_button(bot):
    for uid, name in (("Uuser1", "Remus"), ("Uming", "阿明"), ("Uwang", "小王"), ("Ujie", "阿傑")):
        bot.send(f"我是 {name}", user=uid)
    sql(bot, "UPDATE groups SET roster_ready=0")
    out = bot.add_family("奶奶")
    assert "人數設定是 4 人；管理員按下面的按鈕改成 5 人並確認名單" in out and flag(bot) == 0
    assert ("人數改成 5 並確認名單", "cmd=roster_fix&n=5") in [(x, y.split("&tr=")[0]) for x, y in acts(bot)]


def test_one_real_person_plus_family_can_settle(bot):
    """一個人測試（§8.2）：一位真人＋一位代加入的人就能湊滿最低 2 人、確認名單、記帳、結算。"""
    bot.send("我是 Remus")
    sql(bot, "UPDATE group_settings SET expected_members=2 WHERE group_id=?", (GROUP,))
    assert flag(bot) == 0 and expected(bot) == 2
    out = bot.add_family("奶奶")
    assert "名單已自動確認：Remus、奶奶" in out and flag(bot) == 1
    assert bot.send("晚餐 1000 全部分").startswith("✅ #1")
    assert shares(bot) == {"Remus": 50000, "奶奶": 50000}
    out = bot.send("結算")
    assert "奶奶" in out and "500" in out


def test_one_person_named_only_shows_one_more_button(bot):
    """預設名單只剩 1 人：說明＋〔👪 再加一個人〕（按下去回打字說明）。"""
    bot.send("我是 Remus")
    out = bot.add_family("小宇", in_all=False)
    assert "現在只有Remus一個人算進全部分。其他人仍然可以付錢、分指定的帳。" in out
    assert ("👪 再加一個人", "cmd=family_add") in acts(bot)
    assert bot.press("cmd=family_add") == family.TYPE_HINT


# ---- 權限 ----

def test_admin_not_joined_cannot_add(ready):
    out = ready.send("加成員 奶奶", user=ADMIN)
    assert out.startswith("先加入記帳才能幫別人加入") and ready.choice_token(ADMIN) is None
    assert ("🙋 我要加入記帳", "cmd=join") in acts(ready)


def test_stranger_cannot_add(ready):
    assert ready.send("加成員 奶奶", user="Ustranger").startswith("先加入記帳才能幫別人加入")
    assert virtual_count(ready) == 0


def test_inactive_member_cannot_add(ready):
    ready.send("成員停用 阿傑", user=ADMIN)
    out = ready.send("加成員 奶奶", user="Ujie")
    assert "被管理員停用了，不能幫別人加入" in out and ready.choice_token("Ujie") is None


def test_only_sender_can_press_even_admin(ready):
    ready.send("加成員 奶奶")
    token = ready.choice_token()
    for user in ("Uming", ADMIN):
        out = ready.press(f"cmd=choice&id={token}&opt=all", user=user)
        assert out == family.ONLY_SENDER
    out = ready.press(f"cmd=choice&id={token}&opt=cancel", user="Uming")
    assert out == family.ONLY_SENDER and virtual_count(ready) == 0
    assert ready.press(f"cmd=choice&id={token}&opt=all").startswith("✅ 奶奶已加入")
    assert ready.press(f"cmd=choice&id={token}&opt=all") == "這題已經處理過了"
    assert virtual_count(ready) == 1


def test_press_rechecks_permission(ready):
    ready.send("加成員 奶奶", user="Ujie")
    token = ready.choice_token("Ujie")
    ready.send("成員停用 阿傑", user=ADMIN)
    out = ready.press(f"cmd=choice&id={token}&opt=all", user="Ujie")
    assert "被管理員停用了" in out and virtual_count(ready) == 0


# ---- 名字 ----

@pytest.mark.parametrize("names,why", [
    ("奶奶 小宇2", "「小宇2」不能用：名字不可含空白、數字"),
    ("奶奶 阿明", "名單上已經有「阿明」了"),
    ("奶奶 奶奶", "「奶奶」寫了兩次"),
    ("奶奶 小宇 小安 小美 小花", "一次最多加 4 個人（這次寫了 5 個）"),
])
def test_bad_batch_adds_nobody(ready, names, why):
    out = ready.send("加成員 " + names)
    assert why in out and "這次都沒有加入" in out
    assert ready.choice_token() is None and virtual_count(ready) == 0


def test_alias_conflict(ready):
    ready.send("別名 R")
    out = ready.send("加成員 奶奶 R")
    assert "「R」已經是 Remus 的別名" in out and virtual_count(ready) == 0


def test_name_taken_by_existing_family_member(ready):
    ready.add_family("奶奶")
    assert "名單上已經有「奶奶」了" in ready.send("加成員 奶奶", user="Uming")


def test_press_rechecks_names(ready):
    """卡發出後有人先把名字用掉 → 按下時照現況重驗，整批不做。"""
    ready.send("加成員 奶奶 小宇")
    token = ready.choice_token()
    ready.add_family("小宇", user="Uming")
    out = ready.press(f"cmd=choice&id={token}&opt=all")
    assert "名單上已經有「小宇」了" in out and "這次都沒有加入" in out
    assert member(ready, "奶奶") is None and virtual_count(ready) == 1


def test_unregistered_same_name_gives_up_name(ready):
    """同名的未登記真人（例：上一趟沒再加入的人）先讓出名字。"""
    ready.raw_member(line_user_id="Uold", nickname="奶奶", nickname_norm="奶奶", registered=0, active=1)
    assert ready.add_family("奶奶").startswith("✅ 奶奶已加入")
    old = ready.rows("SELECT * FROM members WHERE line_user_id='Uold'")[0]
    assert old["nickname_norm"] is None and old["nickname"] == "奶奶" and old["kind"] == "line"


# ---- 12 人上限 ----

def fill(bot, n_virtual: int, named: int = 0):
    for i in range(n_virtual):
        bot.add_virtual(f"人{chr(0x7532 + i)}", caretaker="Remus", in_default=i >= named)


def test_twelve_limit_blocks(ready):
    fill(ready, 8)                                                   # 4＋8＝12
    out = ready.send("加成員 奶奶")
    assert out.startswith("已有 12 人，不能再加。可以改用份數（例：阿明帶小孩算兩份），或請管理員停用沒同行的人")
    assert ("👥 看成員名單", "cmd=members") in acts(ready) and ready.choice_token() is None


def test_twelve_limit_counts_named_only(ready):
    fill(ready, 8, named=1)                                          # 預設名單 11、啟用 12
    assert ready.send("加成員 奶奶").startswith("已有 12 人，不能再加")


def test_twelve_limit_batch_over(ready):
    fill(ready, 7)                                                   # 11 人，加 2 位會變 13
    out = ready.send("加成員 奶奶 小宇")
    assert out.startswith("已有 11 人，再加 2 位會超過 12 人，不能加") and virtual_count(ready) == 7
    assert ready.add_family("奶奶").startswith("✅ 奶奶已加入")       # 剛好 12 可以


def test_twelve_limit_rechecked_on_press(ready):
    fill(ready, 7)
    ready.send("加成員 奶奶")
    token = ready.choice_token()
    ready.add_family("小宇", user="Uming")
    assert ready.press(f"cmd=choice&id={token}&opt=all").startswith("已有 12 人，不能再加")


# ---- 同名舊人（上一趟還沒加回）----

def stale(bot, name: str, aliases: list[str]) -> int:
    return bot.raw_member(line_user_id=f"virtual:old{name}", nickname=name, nickname_norm=name, registered=0,
                          active=0, kind="virtual", aliases=json.dumps(aliases, ensure_ascii=False))


def test_same_name_as_stale_creates_new_row_and_voids_old(ready):
    old = stale(ready, "奶奶", ["阿嬤", "玉蘭"])
    out = ready.add_family("奶奶")
    new = member(ready, "奶奶")
    assert new["member_id"] != old and new["aliases"] in (None, "[]")   # 舊別名不會自己跟過來
    o = ready.rows("SELECT * FROM members WHERE member_id=?", (old,))[0]
    assert (o["kind"], o["registered"], o["active"], o["nickname_norm"]) == ("void", 0, 0, None)
    assert o["line_user_id"].startswith("void:")
    btn = ("就是上次那位，帶回別名：阿嬤、玉蘭", f"cmd=vm_alias&m={new['member_id']}&o={old}&tr={ready.tr}")
    assert btn in acts(ready) and "✅ 奶奶已加入" in out


def test_same_name_without_aliases_no_button(ready):
    stale(ready, "奶奶", [])
    ready.add_family("奶奶")
    assert not any(d.startswith("cmd=vm_alias") for _, d in acts(ready))


def test_reclaim_moves_aliases_skipping_taken(ready):
    old = stale(ready, "奶奶", ["阿嬤", "R", "玉蘭"])
    ready.send("別名 R")                                             # R 已被 Remus 用掉 → 不搬
    ready.add_family("奶奶", user="Uming")
    new = member(ready, "奶奶")["member_id"]
    data = f"cmd=vm_alias&m={new}&o={old}&tr={ready.tr}"
    assert ready.press(data, user="Uuser1") == "只有負責 奶奶 的人可以按"    # 不是負責人
    assert ready.press(data, user=ADMIN) == "只有負責 奶奶 的人可以按"       # 管理員也不行
    out = ready.press(data, user="Uming")
    assert out.startswith("✅ 奶奶 的別名：阿嬤、玉蘭") and "R（已經是 Remus 的名字或別名）" in out
    assert json.loads(member(ready, "奶奶")["aliases"]) == ["阿嬤", "玉蘭"]
    assert json.loads(ready.rows("SELECT aliases FROM members WHERE member_id=?", (old,))[0][0]) == ["R"]   # 搬走的拿掉
    assert "沒有帶回任何別名" in ready.press(data, user="Uming")            # 再按不會重複
    assert json.loads(member(ready, "奶奶")["aliases"]) == ["阿嬤", "玉蘭"]
    assert ready.send("午餐 300 阿嬤付 阿嬤 Remus 阿明 分", user="Uming").startswith("✅ #1")


def test_reclaim_postback_parsing():
    ok = postback_command(postback_event("x", "cmd=vm_alias&m=12&o=3"))
    assert ok == ("vm_alias", None, {"m": 12, "o": 3})
    assert postback_command(postback_event("x", "cmd=vm_alias&m=12&o=3&tr=ab12cd")) == \
        ("vm_alias", None, {"m": 12, "o": 3, "tr": "ab12cd"})
    assert postback_command(postback_event("x", "cmd=vm_alias&m=abc&o=3")) is None
    assert postback_command(postback_event("x", "cmd=family_add")) == ("family_add", None, {})


# ---- 〔👪 幫家人或朋友加入〕四處＋設定精靈 ----

def test_family_button_on_member_list_and_guide(ready):
    ready.send("成員")
    assert FAMILY_BTN in acts(ready)
    ready.send("加人", user="Ustranger")
    assert FAMILY_BTN in acts(ready)
    ready.send("加入", user="Ustranger")
    assert FAMILY_BTN in acts(ready)
    assert ready.press("cmd=family_add", user="Ustranger") == "請打：@我 加成員 名字（可以一次寫多個）"


def test_family_button_on_member_list_flex_on(ready):
    ready.send("成員")
    msg = ready.line.replies[-1]["messages"][0]
    valid(msg)
    assert msg["type"] == "flex" and FAMILY_BTN in acts(ready)


def test_family_button_on_register_waiting(bot):
    bot.send("我是 Remus")
    assert "還有 3 人沒加入" in bot.line.texts()[-1] and FAMILY_BTN in acts(bot)


def test_setup_wizard_members_question():
    from app import setup
    assert setup.members_view(True, 4, 0)[1][0] == "幾個人一起分帳？沒進群組的家人朋友如果也算一份，也算進來。"


# ---- 指令登記（§5.13）與模型路徑 ----

def test_command_registered_everywhere():
    assert "加成員" in COMMAND_NAMES
    assert command_lines.COMMAND_FORMATS["加成員"] == "加成員 奶奶 小宇"
    assert cov.TYPED["加成員 奶奶"] == "command:加成員"
    assert "加成員" not in command_lines.READ_ONLY
    assert router.POSTBACK_COMMANDS["family_add"] == "加成員"
    prompt = (ROOT / "app" / "extractor" / "prompt_text.md").read_text(encoding="utf-8")
    assert "加成員 X Y" in prompt


def test_low_risk_never_runs_add(ready):
    from app.context import Ctx
    ctx = Ctx(group_id=GROUP, event_id="E", user_id="Uuser1", text="奶奶沒有LINE")
    assert command_lines._low_risk(ready.client.app_state.db, ctx, "加成員 奶奶") is False


def test_llm_single_add_goes_straight_to_card(ready, fake_extractor):
    fake_extractor.text_results = cmd_intent([{"name": "加成員", "args": "奶奶"}])
    out = ready.send("奶奶沒有LINE，幫她加進來")
    assert "要加入：奶奶" in out and ready.choice_token() is not None
    assert ready.rows("SELECT COUNT(*) FROM pending_choices WHERE kind='command'")[0][0] == 0


def test_llm_add_unregistered_gets_join_first(ready, fake_extractor):
    fake_extractor.text_results = cmd_intent([{"name": "加成員", "args": "奶奶"}])
    assert ready.send("奶奶沒有LINE，幫她加進來", user="Ustranger").startswith("先加入記帳才能幫別人加入")


def test_llm_add_without_names_is_guide(ready, fake_extractor):
    fake_extractor.text_results = cmd_intent([{"name": "加成員", "args": None}])
    assert ready.send("要怎麼加人").startswith("👥 加新朋友（3 步）")


def test_llm_add_truncated_args_gives_format(ready, fake_extractor):
    long = "、".join(["超級長的名字十五個字一二三四五"] * 4)          # 63 字 > 60
    assert len(long) > 60
    fake_extractor.text_results = cmd_intent([{"name": "加成員", "args": long}])
    out = ready.send("幫這四個人加進來")
    assert out.startswith("名字太長了，請分次打：@我 加成員 奶奶 小宇") and ready.choice_token() is None


def test_llm_guide_word_still_guide(ready, fake_extractor):
    fake_extractor.text_results = cmd_intent([{"name": "加人", "args": "奶奶"}])
    assert ready.send("我們要加人").startswith("👥 加新朋友（3 步）")     # 加人的參數照舊清掉
    assert virtual_count(ready) == 0 and ready.choice_token() is None


def test_batch_stops_at_add_card(ready, fake_extractor):
    fake_extractor.text_results = cmd_intent([
        {"name": "別名", "args": "R"}, {"name": "加成員", "args": "奶奶"}, {"name": "別名", "args": "Re"}])
    ready.send("我的別名是 R，然後奶奶沒有LINE幫她加進來，我另一個別名是 Re")
    token = ready.rows("SELECT choice_id FROM pending_choices WHERE kind='command' AND state='open'")[0][0]
    out = ready.press(f"cmd=choice&id={token}&opt=run")
    assert "✅ 別名 R" in out and "⏸ 加成員 奶奶" in out and "⏳ 還沒做：別名 Re" in out
    assert "✅ 別名 Re" not in out and "要加入：奶奶" in out                 # 卡原樣接在後面
    assert json.loads(member(ready, "Remus")["aliases"]) == ["R"]         # 後面那行沒做
    card = ready.choice_token()
    assert card is not None and virtual_count(ready) == 0
    assert ready.press(f"cmd=choice&id={card}&opt=all").startswith("✅ 奶奶已加入")


def test_typed_natural_args_defer_to_llm(ready, fake_extractor):
    fake_extractor.text_results = cmd_intent([{"name": "加成員", "args": "奶奶"}])
    out = ready.send("加成員 奶奶，她沒有LINE")
    assert fake_extractor.text_calls and "要加入：奶奶" in out


# ---- 回歸腳本與卡片樣本 ----

def test_regress_classifies_add_card():
    obs = {"state": "completed", "result": {"command": "add_virtual", "choice": "vm_add", "choice_id": "t"},
           "entries": [], "choice": {"kind": "vm_add", "payload": {"names": ["小宇", "小安"]}}, "replies": ["x"]}
    act = rr.classify(obs)
    assert (act["kind"], act["command"], act["lines"]) == ("command", "add_virtual", ["小宇", "小安"])
    assert rr.compare({"kind": "command", "command": "add_virtual", "args": "^小安$"}, act) == []
    assert rr.compare({"kind": "command", "command": "add_virtual", "args": "^奶奶$"}, act)


def test_vm_sentences_cover_add_command():
    cases = json.loads((ROOT / "tests" / "fixtures" / "vm_sentences.json").read_text(encoding="utf-8"))
    add = [c for c in cases if c["expect"].get("command") == "add_virtual"]
    guide = [c for c in cases if c["expect"].get("command") == "add_member_guide"]
    assert len(add) >= 2 and len(guide) >= 1
    for c in add + guide:
        assert rr.validate_case(c) == [], c["id"]


def test_card_samples_include_family_cards():
    from app import card_samples
    for big in (False, True):
        for kind in ("family_ask", "family_done"):
            valid(card_samples.member_preview(kind, big))


def test_virtual_member_is_not_by_user(ready):
    ready.add_family("奶奶")
    row = member(ready, "奶奶")
    assert virtual.is_virtual(row) and not row["line_user_id"].startswith("U")


# ---- 第 1 輪審查補的 ----

@pytest.mark.parametrize("text", ["加成員 奶奶 和 小宇", "加成員 奶奶，她沒有LINE", "加成員 奶奶 我"])
def test_rule_fallback_natural_args_no_card(ready, text):
    """模型不可用（FakeExtractor 沒預設結果 → 退回規則）：參數像一句話 → 不猜名字、不出卡、不加人。"""
    out = ready.send(text)
    assert out.startswith("看不懂要加誰，請只寫名字：@我 加成員 奶奶 小宇")
    assert ready.choice_token() is None and virtual_count(ready) == 0


def test_rule_only_run_natural_args_no_card(ready, monkeypatch):
    """router.run(llm=False) 直接走規則（不經模型）也一樣。"""
    from app.context import Ctx
    ctx = Ctx(group_id=GROUP, event_id="E-rule", user_id="Uuser1", text="加成員 奶奶 和 小宇")
    with ready.db() as conn:
        monkeypatch.setattr(router, "write", lambda db, settings, c, fn: fn(conn))
        reply = router.run(ready.client.app_state.db, ready.client.app_state.settings, ctx, llm=False)
        conn.rollback()
    assert reply.texts[0].startswith("看不懂要加誰") and "choice_id" not in reply.result
    assert virtual_count(ready) == 0


def auto_confirm_with_stale(bot):
    """3 位真人（人數設定 4、未確認）＋上一趟同名、有別名的奶奶 → 加奶奶剛好自動確認。"""
    for uid, name in (("Uuser1", "Remus"), ("Uming", "阿明"), ("Uwang", "小王")):
        bot.send(f"我是 {name}", user=uid)
    old = stale(bot, "奶奶", ["阿嬤"])
    out = bot.add_family("奶奶")
    assert "名單已自動確認" in out
    return old


def test_auto_confirm_keeps_own_buttons_plain(bot):
    old = auto_confirm_with_stale(bot)
    quick = bot.line.replies[-1]["messages"][-1].get("quickReply", {}).get("items", [])
    data = [i["action"].get("data", "") for i in quick]
    assert any(d.startswith(f"cmd=vm_alias&m={member(bot, '奶奶')['member_id']}&o={old}") for d in data), data


def test_auto_confirm_keeps_own_buttons_flex_on(bot):
    old = auto_confirm_with_stale(bot)
    assert any(d.startswith(f"cmd=vm_alias&m={member(bot, '奶奶')['member_id']}&o={old}") for _, d in acts(bot))
    assert len(bot.line.replies[-1]["messages"]) >= 2                 # 新增回覆＋開始使用卡


def test_reclaim_old_trip_button_is_stale(ready):
    old = stale(ready, "奶奶", ["阿嬤"])
    ready.add_family("奶奶")
    new = member(ready, "奶奶")["member_id"]
    stale_tr = ready.tr
    sql(ready, "UPDATE groups SET trip_ref='ffffff' WHERE group_id=?", (GROUP,))   # 換了一趟（結束這趟／整群刪除重來）
    from app.group_conf import STALE_BUTTON
    assert ready.press(f"cmd=vm_alias&m={new}&o={old}&tr={stale_tr}") == STALE_BUTTON
    assert ready.press(f"cmd=vm_alias&m={new}&o={old}") == STALE_BUTTON          # 沒帶記號也不行（不是 legacy 群組）
    assert member(ready, "奶奶")["aliases"] in (None, "[]")
    assert ready.press(f"cmd=vm_alias&m={new}&o={old}&tr=ffffff").startswith("✅ 奶奶 的別名：阿嬤")


# ---- 第 2 輪審查補的 ----

def test_alias_line_with_add_command_is_not_aliases(ready, fake_extractor):
    """「別名 R 加成員 奶奶」是兩件事：不能把 R、加成員、奶奶 全設成別名 → 交給模型、走多指令確認卡。"""
    from app.commands import natural
    assert natural.defers_to_llm("別名 R 加成員 奶奶") and natural.defers_to_llm("我是 阿明 加成員 奶奶")
    assert not natural.defers_to_llm("別名 R Re") and not natural.defers_to_llm("我是 阿明")
    fake_extractor.text_results = cmd_intent([{"name": "別名", "args": "R"}, {"name": "加成員", "args": "奶奶"}])
    out = ready.send("別名 R 加成員 奶奶")
    assert fake_extractor.text_calls and "指令：別名 R" in out and "指令：加成員 奶奶" in out
    assert member(ready, "Remus")["aliases"] in (None, "[]") and virtual_count(ready) == 0


def test_llm_parsed_name_skips_sentence_check(ready, fake_extractor):
    """模型已抽好的名字只照名字規則驗：「和」是合法名字 → 出卡；打字原文「奶奶 和 小宇」在規則路徑仍不出卡。"""
    fake_extractor.text_results = cmd_intent([{"name": "加成員", "args": "和"}])
    out = ready.send("幫一個叫和的朋友加進來")
    assert "要加入：和" in out and ready.choice_token() is not None
    assert ready.send("加成員 奶奶 和 小宇", user="Uming").startswith("看不懂要加誰")
    assert ready.choice_token("Uming") is None


def test_regress_lines_exact():
    act = {"kind": "command", "command": "add_virtual", "lines": ["小安", "小宇"]}
    want = {"kind": "command", "command": "add_virtual", "lines": ["小宇", "小安"]}
    assert rr.compare(want, act) == []
    assert rr.compare(want, {**act, "lines": ["小安"]})                     # 少一個
    assert rr.compare(want, {**act, "lines": ["小安", "小宇", "和"]})        # 多一個
    case = {"id": "x", "text": "t", "sender": "Remus", "expect": {"kind": "command", "lines": "小宇"}}
    assert any("expect.lines" in e for e in rr.validate_case(case))


# ---- Codex 第 3 輪（補審）----

def test_batch_model_name_he_still_gets_add_card(ready, fake_extractor):
    """模型在一句多個指令裡抽出名字「和」：按〔全部執行〕時照名字規則驗（不再當成一句話猜成連接詞）→ 停在新增卡。"""
    fake_extractor.text_results = cmd_intent([{"name": "別名", "args": "R"}, {"name": "加成員", "args": "和"}])
    ready.send("我的別名是 R，再幫一位叫和的朋友加進來")
    token = ready.rows("SELECT choice_id FROM pending_choices WHERE kind='command' AND state='open'")[0][0]
    out = ready.press(f"cmd=choice&id={token}&opt=run")
    assert "⏸ 加成員 和" in out and "要加入：和" in out


def test_model_name_with_at_not_split(ready, fake_extractor):
    """模型給的名字含 @（「A@B」）：整個交給名字規則擋，不拆成 A、B 兩個人。"""
    fake_extractor.text_results = cmd_intent([{"name": "加成員", "args": "小宇@小安"}])
    out = ready.send("幫小宇@小安加進來")
    assert "要加入：小宇、小安" not in out and virtual_count(ready) == 0
    assert ready.choice_token() is None
