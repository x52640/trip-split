"""VM-07 記帳當下加人——模型路徑（virtual-members §5.4 A–E、§8.2「記帳當下」模型路徑的每一項、三條一定要走得完的流程）。

名單（ready）：m1 Remus(Uuser1) m2 阿明(Uming) m3 小王(Uwang) m4 阿傑(Ujie)；m5＝管理員（沒登記，只是被看到）；
名單已確認、人數設定 4。新加的人從 m6 開始。模型輸出用 FakeExtractor.text_results 直接給。
"""

from __future__ import annotations

import dataclasses
import json
from datetime import UTC, date, datetime

import pytest

from app import inline_add, intent, learn
from app.entries import IntentPlan, Roster
from app.extractor import TextIntent
from app.extractor.base import blank_intent, parse_text_intent
from app.text_parser import parse_entry
from tests.conftest import ADMIN, GROUP, cmd_event, post_events

from .test_flex import postback_event, valid
from .test_vm_add import acts, member, shares, sql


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


def exp(**kw) -> dict:
    return {**blank_intent("expense"), **kw}


def person(key="n1", name="奶奶", label=None, maybe=()) -> dict:
    return {"key": key, "name": name, "label": label, "maybe": list(maybe)}


def say(bot, fake, text: str, out: dict, user="Uuser1", **kw) -> str:
    fake.text_results.append(out)
    return bot.send(text, user=user, **kw)


def token(bot, user="Uuser1", kind=inline_add.KIND) -> str | None:
    return bot.choice_token(user, kind=kind)


def press(bot, opt: str, user="Uuser1", tok: str | None = None) -> str:
    tok = tok or token(bot, user)
    assert tok is not None
    return bot.press(f"cmd=choice&id={tok}&opt={opt}", user=user)


def labels(bot) -> list[str]:
    return [label for label, _ in acts(bot)]


def entries(bot) -> list:
    return bot.rows("SELECT * FROM expenses WHERE group_id=? AND status='active' ORDER BY seq_no", (GROUP,))


def virtuals(bot) -> list:
    return bot.rows("SELECT * FROM members WHERE group_id=? AND kind='virtual' ORDER BY member_id", (GROUP,))


def choice_row(bot, tok: str):
    return bot.rows("SELECT * FROM pending_choices WHERE choice_id=?", (tok,))[0]


GRANDMA = exp(amount="2000", payer="n1", description="晚餐", new_people=[person()])


# ---- B：五列（第 4 列：沒寫誰分）＋第二段入帳 ----

def test_row4_card_and_join_together(ready, fake_extractor):
    out = say(ready, fake_extractor, "晚餐 2000 奶奶付", GRANDMA)
    assert out.splitlines()[:3] == ["名單上沒有「奶奶」", "你說：晚餐 2000 奶奶付", "這筆寫的是全部分。奶奶也一起分嗎？"]
    assert labels(ready) == ["一起分（之後全部分也算奶奶）", "只付錢（之後指定奶奶才算）", "取消"]
    for word in ("虛擬", "代加入", "無 LINE"):
        assert word not in out
    assert virtuals(ready) == [] and entries(ready) == []          # 出卡不建人、不記帳
    out = press(ready, "all")
    g = member(ready, "奶奶")
    assert g["kind"] == "virtual" and g["in_default"] == 1 and g["caretaker_id"] == ready.member_id("Remus")
    [e] = entries(ready)
    assert e["payer_member_id"] == g["member_id"] and e["occurred_on"]
    assert shares(ready) == {"奶奶": 40000, "Remus": 40000, "阿明": 40000, "小王": 40000, "阿傑": 40000}
    assert "👪 奶奶已加入，由你負責；之後全部分是 5 人" in out
    assert ("奶奶的設定", f"cmd=vm_card&m={g['member_id']}") in acts(ready)
    assert choice_row(ready, ready.rows("SELECT choice_id FROM pending_choices")[0][0])["state"] == "done"


def test_row4_pay_only(ready, fake_extractor):
    say(ready, fake_extractor, "晚餐 2000 奶奶付", GRANDMA)
    out = press(ready, "named")
    g = member(ready, "奶奶")
    assert g["in_default"] == 0
    assert shares(ready) == {"Remus": 50000, "阿明": 50000, "小王": 50000, "阿傑": 50000}
    assert entries(ready)[0]["payer_member_id"] == g["member_id"]
    assert "只在指定奶奶時才算" in out


def test_row2_named_share(ready, fake_extractor):
    out = say(ready, fake_extractor, "晚餐 1000 我跟奶奶分",
              exp(amount="1000", participants=["m1", "n1"], new_people=[person()]))
    assert "這筆奶奶有分（照你寫的）。" in out
    assert labels(ready)[:2] == ["加入奶奶（之後全部分也算）", "加入奶奶（只在指定時才算）"]
    press(ready, "named")
    assert shares(ready) == {"Remus": 50000, "奶奶": 50000}
    assert member(ready, "奶奶")["in_default"] == 0


def test_row3_excluded(ready, fake_extractor):
    out = say(ready, fake_extractor, "晚餐 1600 奶奶付，除了奶奶全部分",
              exp(amount="1600", payer="n1", exclude=["n1"], new_people=[person()]))
    assert "這筆奶奶不分（照你寫的）。" in out
    press(ready, "all")                                          # 之後全部分也算她，但這筆照寫的不分
    assert shares(ready) == {"Remus": 40000, "阿明": 40000, "小王": 40000, "阿傑": 40000}
    assert member(ready, "奶奶")["in_default"] == 1


def test_row5_others_share(ready, fake_extractor):
    out = say(ready, fake_extractor, "晚餐 1000 奶奶付，我跟阿明分",
              exp(amount="1000", payer="n1", participants=["m1", "m2"], new_people=[person()]))
    assert "這筆奶奶不分，分的人照你寫的：你、阿明。" in out
    press(ready, "all")
    assert shares(ready) == {"Remus": 50000, "阿明": 50000}


def test_row1_repay_then_repay_card(ready, fake_extractor):
    out = say(ready, fake_extractor, "奶奶還我 500",
              {**blank_intent("repay"), "amount": "500", "payer": "n1", "participants": ["m1"],
               "new_people": [person()]})
    lines = out.splitlines()
    assert lines[0] == "名單上沒有「奶奶」" and "要加入奶奶嗎？" in out and "這筆" not in out   # 第 1 列：沒有第三行
    assert labels(ready)[:2] == ["加入奶奶（之後全部分也算）", "加入奶奶（只在指定時才算）"]
    out = press(ready, "all")                                    # 有下一題：還款確認卡＋說明行的加入通知
    assert "登記還款" in out and "👪 奶奶已加入" in out
    g = member(ready, "奶奶")
    assert ready.choice_token(kind="repay") is not None
    press(ready, "ok", tok=ready.choice_token(kind="repay"))
    [r] = entries(ready)
    assert r["kind"] == "repayment" and r["payer_member_id"] == g["member_id"]


def test_row1_options_only_add_then_original_options(ready, fake_extractor):
    opts = [{"label": "奶奶只出 600", "resolved": {**exp(amount="1500", payer="m1",
                                                         portions=[{"amount": "600", "amount_text": None,
                                                                    "members": ["n1"], "per_member": False,
                                                                    "weights": []}],
                                                         rest={"members": ["m1", "m2"], "weights": []})}},
            {"label": "600 是奶奶點的", "resolved": {**exp(amount="1500", payer="m1",
                                                          portions=[{"amount": "600", "amount_text": None,
                                                                     "members": ["n1"], "per_member": False,
                                                                     "weights": []}],
                                                          rest={"members": ["m1", "m2", "n1"], "weights": []})}}]
    out = say(ready, fake_extractor, "午餐 1500 我付，奶奶 600",
              exp(amount="1500", payer="m1", needs_clarification=True, clarification_reason="600 是奶奶點的嗎？",
                  options=opts, new_people=[person()]))
    assert "要加入奶奶嗎？" in out and "全部分" not in out.splitlines()[2]
    out = press(ready, "all")
    g = member(ready, "奶奶")
    assert token(ready, kind="ask") is not None and "👪 奶奶已加入" in out
    assert "奶奶 600" in out                                     # 原本的選項卡：選項裡的代號已換成她
    press(ready, "o1", tok=token(ready, kind="ask"))
    assert shares(ready) == {"奶奶": 60000, "Remus": 45000, "阿明": 45000}
    assert g["in_default"] == 1


# ---- 三條一定要走得完的流程 ----

REST_ALL = exp(amount="2000", payer="n1",
               portions=[{"amount": "400", "amount_text": None, "members": ["m2"], "per_member": False, "weights": []}],
               rest={"members": ["m1", "m2", "m3", "m4"], "weights": []}, new_people=[person()])


def test_flow1_rest_all_together(ready, fake_extractor):
    out = say(ready, fake_extractor, "奶奶付 2000，酒 400 阿明出，剩下全部分", REST_ALL)
    assert "這筆寫的是全部分。奶奶也一起分嗎？" in out
    press(ready, "all")
    assert shares(ready) == {"奶奶": 32000, "Remus": 32000, "阿明": 72000, "小王": 32000, "阿傑": 32000}
    assert member(ready, "奶奶")["in_default"] == 1


def test_flow1_rest_all_pay_only(ready, fake_extractor):
    say(ready, fake_extractor, "奶奶付 2000，酒 400 阿明出，剩下全部分", REST_ALL)
    press(ready, "named")
    assert shares(ready) == {"Remus": 40000, "阿明": 80000, "小王": 40000, "阿傑": 40000}


WIFE_MULTI = exp(items=[{"description": "門票", "amount": "1500", "amount_text": None, "payer": "n1",
                         "participants": None, "exclude": []},
                        {"description": "午餐", "amount": "800", "amount_text": None, "payer": "m1",
                         "participants": None, "exclude": []}],
                 new_people=[person(name="老婆", label="Remus的老婆")])


def test_flow2_label_payer_in_multi_preview(ready, fake_extractor):
    out = say(ready, fake_extractor, "老婆付門票 1500，午餐 800 我付", WIFE_MULTI)
    assert out.splitlines()[0] == "名單上沒有「老婆」，會用「Remus的老婆」加入，之後可以改名"
    out = press(ready, "named")
    wife = member(ready, "Remus的老婆")
    assert wife is not None and member(ready, "老婆") is None
    assert "Remus的老婆 付" in out and "👪 Remus的老婆已加入" in out     # 預覽卡沒被通知擋住、門票是她付
    tok = token(ready, kind="multi")
    assert tok is not None
    press(ready, "confirm", tok=tok)
    rows = entries(ready)
    assert [r["payer_member_id"] for r in rows] == [wife["member_id"], ready.member_id("Remus")]


def test_flow2_together_marks_every_empty_item(ready, fake_extractor):
    say(ready, fake_extractor, "老婆付門票 1500，午餐 800 我付", WIFE_MULTI)
    press(ready, "all")
    press(ready, "confirm", tok=token(ready, kind="multi"))
    wife = member(ready, "Remus的老婆")["member_id"]
    for e in entries(ready):
        ids = {r[0] for r in ready.rows("SELECT member_id FROM expense_shares WHERE expense_id=?", (e["expense_id"],))}
        assert wife in ids and len(ids) == 5


def _ms(y, mo, d, h, mi) -> int:
    return int(datetime(y, mo, d, h, mi, tzinfo=UTC).timestamp() * 1000)


@pytest.mark.parametrize("text,date_,want", [("昨天晚餐 2000 奶奶付", "2026-12-18", "2026-12-18"),
                                             ("晚餐 2000 奶奶付", None, "2026-12-19")])
def test_flow3_past_midnight(ready, fake_extractor, text, date_, want):
    # 吉隆坡 12/19 23:50 傳，12/20 00:10 才按加入 → 「昨天」是 12/18；沒寫日期是傳訊息那天 12/19（today＝原訊息時間）
    fake_extractor.text_results.append({**GRANDMA, "date": date_})
    post_events(ready.client, [cmd_event("late", text, ts=_ms(2026, 12, 19, 15, 50))])
    ready.drain()
    tok = token(ready)
    ev = postback_event("late-press", f"cmd=choice&id={tok}&opt=all")
    ev["timestamp"] = _ms(2026, 12, 19, 16, 10)
    post_events(ready.client, [ev])
    ready.drain()
    [e] = entries(ready)
    assert e["occurred_on"] == want


# ---- 順序與檢查（§5.4-A）----

def test_unregistered_sender_no_card(ready, fake_extractor):
    out = say(ready, fake_extractor, "晚餐 2000 奶奶付", GRANDMA, user="Ustranger")
    assert "請先登記" in out
    assert ready.rows("SELECT COUNT(*) FROM pending_choices WHERE kind=?", (inline_add.KIND,))[0][0] == 0


def test_model_question_without_options_asked_first(ready, fake_extractor):
    out = say(ready, fake_extractor, "晚餐 奶奶付",
              exp(payer="n1", needs_clarification=True, clarification_reason="這筆的金額是多少？",
                  new_people=[person()]))
    assert "❓ 這筆的金額是多少？" in out and token(ready) is None


@pytest.mark.parametrize("bad", [
    {"new_people": [person(key="n2")]},                                     # 用到的 n1 沒定義、定義的 n2 沒用到
    {"new_people": [person(), person(key="n2", name="小美")]},              # 定義的 n2 沒用到
    {"participants": ["m1", "n2"]},                                         # 用到的 n2 沒定義
    {"new_people": [person(name="外婆")]},                                  # name 不在原句
    {"new_people": [person(), person()]},                                   # 同一個代號定義兩次
    {"new_people": [person(key="m9")]},                                     # 代號格式不對
])
def test_bad_new_people_falls_back_to_question(ready, fake_extractor, bad):
    out = say(ready, fake_extractor, "晚餐 2000 奶奶付，我跟小美分", {**GRANDMA, **bad})
    assert "這筆是誰付的錢？" in out                               # 退回現有提問：代號是不認識的成員
    assert token(ready) is None and virtuals(ready) == [] and entries(ready) == []


def test_new_people_ignored_for_other_intents(ready, fake_extractor):
    out = say(ready, fake_extractor, "奶奶好可愛", {**blank_intent("chat"), "new_people": [person()]})
    assert token(ready) is None and virtuals(ready) == [] and entries(ready) == []
    assert parse_text_intent({**blank_intent("settle"), "new_people": [person()]}).new_people == []


def test_temp_code_never_member_one():
    ti = parse_text_intent(exp(payer="n1"))
    plan = IntentPlan(parse_entry("x", [], date(2026, 12, 20)), 1, "x", [], date(2026, 12, 20))
    assert intent._member_id(plan, "n1", {1, 2}) is None
    obj = exp(amount="1000", payer="n1", portions=[{"amount": "600", "amount_text": None, "members": ["n1"],
                                                    "per_member": False, "weights": []}],
              rest={"members": ["m1"], "weights": []})
    with pytest.raises(ValueError):
        intent._mid("n1")
    assert intent._option_detail(None, type("C", (), {"group_id": "g"})(), 1, "x", obj) is None
    assert ti.payer_key == "n1"


def test_maybe_keeps_only_active_members(ready, fake_extractor):
    plan = IntentPlan(parse_entry("晚餐 2000 奶奶付", [], date(2026, 12, 20)), 1, "晚餐 2000 奶奶付",
                      [type("M", (), {"key": k})() for k in ("m1", "m2")], date(2026, 12, 20))
    ti = parse_text_intent({**GRANDMA, "new_people": [person(maybe=["m2", "m9", "n1", "m2"])]})
    assert inline_add.people(ti, plan)[0]["maybe"] == ["m2"]


def test_learn_never_stores_codes(ready):
    from app.context import Ctx
    with ready.db() as conn:
        conn.row_factory = __import__("sqlite3").Row
        ctx = Ctx(group_id=GROUP, event_id="x", user_id="Uuser1", text="t")
        got = learn.learn(conn, ready.client.app_state.settings, ctx, "奶奶要付多少", "m1",
                          {**blank_intent("query"), "person": "m1", "payer": "n1"}, [])
        assert got is None
        assert learn.learn(conn, ready.client.app_state.settings, ctx, "看帳", "m1",
                           {"intent": "settle"}, [["看", {"intent": "repay", "payer": "n1"}]]) is None


# ---- label、maybe、同名（§5.4-A 最後兩點、B 的 label 與候選）----

def test_same_name_active_member_card_and_is_listed(ready, fake_extractor):
    wife = ready.add_virtual("老婆", caretaker="阿明", in_default=False)
    out = say(ready, fake_extractor, "我老婆付了 800",
              exp(amount="800", payer="n1", new_people=[person(name="老婆", label="小王的老婆", maybe=[f"m{wife}"])]),
              user="Uwang")
    assert out.splitlines()[0] == "名單上的「老婆」是阿明負責的那位，你說的是同一位嗎？"
    assert "要加新的人，會用「小王的老婆」加入" in out
    got = labels(ready)
    assert got[:2] == ["一起分（之後全部分也算小王的老婆）", "只付錢（之後指定小王的老婆才算）"]
    assert got[2] == "是名單上的「老婆」"                                  # 那位排候選第一顆
    press(ready, f"is{wife}", user="Uwang")                          # E：換成那位、不建人、走第二段
    [e] = entries(ready)
    assert e["payer_member_id"] == wife and len(virtuals(ready)) == 1


def test_same_name_without_usable_label_cannot_add(ready, fake_extractor):
    wife = ready.add_virtual("老婆", caretaker="阿明", in_default=False)
    out = say(ready, fake_extractor, "我老婆付了 800",
              exp(amount="800", payer="n1", new_people=[person(name="老婆", label="阿明的老婆")]), user="Uwang")
    assert "不能再用「老婆」加入新的人" in out
    got = labels(ready)
    assert "是名單上的「老婆」" in got and not any(x.startswith(("一起分", "只付錢", "加入")) for x in got)
    assert wife


def test_label_not_starting_with_sender_uses_name(ready, fake_extractor):
    out = say(ready, fake_extractor, "老婆付了 1500",
              exp(amount="1500", payer="n1", new_people=[person(name="老婆", label="阿明的老婆")]))
    assert out.splitlines()[0] == "名單上沒有「老婆」"
    press(ready, "all")
    assert member(ready, "老婆") is not None and member(ready, "阿明的老婆") is None


def test_alias_not_set_from_relation_word(ready, fake_extractor):
    say(ready, fake_extractor, "老婆付了 1500",
        exp(amount="1500", payer="n1", new_people=[person(name="老婆", label="Remus的老婆")]))
    press(ready, "all")
    assert json.loads(member(ready, "Remus的老婆")["aliases"] or "[]") == []      # 稱謂不自動設成別名


# ---- C：一句兩三個新的人 ----

TWO = exp(amount="2000", payer="n1", participants=["m1", "n2"],
          new_people=[person(), person(key="n2", name="小美")])


def test_two_new_people_join_all(ready, fake_extractor):
    out = say(ready, fake_extractor, "奶奶付 2000，我跟小美分", TWO)
    assert out.splitlines()[0] == "名單上沒有「奶奶」、「小美」"
    assert "這筆奶奶不分，分的人照你寫的：你、小美。" in out and "這筆小美有分（照你寫的）。" in out
    assert labels(ready)[:2] == ["全部加入（之後全部分也算）", "全部加入（只在指定時才算）"]
    press(ready, "named")
    assert {v["nickname"]: v["in_default"] for v in virtuals(ready)} == {"奶奶": 0, "小美": 0}
    assert shares(ready) == {"Remus": 100000, "小美": 100000}


def test_one_candidate_among_two(ready, fake_extractor):
    out = say(ready, fake_extractor, "小王子付 2000，我跟美美分",
              exp(amount="2000", payer="n1", participants=["m1", "n2"],
                  new_people=[person(name="小王子"), person(key="n2", name="美美")]))
    wang = ready.member_id("小王")
    assert "「小王子」就是小王，只加美美" in labels(ready)
    out = press(ready, f"is{wang}")                                  # 換成小王，再出只剩美美的卡
    assert out.splitlines()[0] == "名單上沒有「美美」" and token(ready) is not None
    press(ready, "all")
    assert [v["nickname"] for v in virtuals(ready)] == ["美美"]
    assert entries(ready)[0]["payer_member_id"] == wang


def test_two_candidates_asked_one_by_one(ready, fake_extractor):
    out = say(ready, fake_extractor, "小王子付 2000，我跟阿明哥分",
              exp(amount="2000", payer="n1", participants=["m1", "n2"],
                  new_people=[person(name="小王子"), person(key="n2", name="阿明哥")]))
    assert "「小王子」是名單上的人嗎？" in out
    assert labels(ready) == ["是名單上的「小王」", "不是，是新的人", "取消"]
    out = press(ready, "new")
    assert "「阿明哥」是名單上的人嗎？" in out
    out = press(ready, f"is{ready.member_id('阿明')}")
    assert out.splitlines()[0] == "名單上沒有「小王子」" and not any(x.startswith("是名單上") for x in labels(ready))
    press(ready, "all")
    assert [v["nickname"] for v in virtuals(ready)] == ["小王子"]
    assert shares(ready) == {"Remus": 100000, "阿明": 100000}


# ---- 不能加 ----

def test_cannot_add_bad_name(ready, fake_extractor):
    out = say(ready, fake_extractor, "晚餐 2000 奶奶付", {**GRANDMA, "new_people": [person(name="奶奶付")]})
    assert "「奶奶付」不能當名字" in out and token(ready) is None
    assert "👪 幫家人或朋友加入" in labels(ready)


def test_cannot_add_roster_full(ready, fake_extractor):
    for name in ("甲", "乙", "丙", "丁", "戊", "己", "庚", "辛"):
        ready.add_virtual(name, caretaker="Remus")
    out = say(ready, fake_extractor, "晚餐 2000 奶奶付", GRANDMA)
    assert "已有 12 人，不能再加。可以改用份數" in out and token(ready) is None
    assert "👥 看成員名單" in labels(ready)


# ---- 只有發問的人能按 ----

def test_only_asker_can_press_even_admin(ready, fake_extractor):
    say(ready, fake_extractor, "晚餐 2000 奶奶付", GRANDMA)
    tok = token(ready)
    assert press(ready, "all", user="Uming", tok=tok) == inline_add.ONLY_ASKER
    assert press(ready, "all", user=ADMIN, tok=tok) == inline_add.ONLY_ASKER
    assert virtuals(ready) == [] and choice_row(ready, tok)["state"] == "open"
    press(ready, "all", tok=tok)
    assert len(entries(ready)) == 1


# ---- 停用的人（§5.4-A）----

def test_inactive_name_expense_asks_admin(ready, fake_extractor):
    ready.add_virtual("奶奶", caretaker="Remus", active=False)
    out = say(ready, fake_extractor, "晚餐 2000 奶奶付", GRANDMA)
    assert out == "奶奶已停用，新的帳不能算奶奶，請管理員啟用" and token(ready) is None
    ready.send("我是 老闆", user=ADMIN)
    out = say(ready, fake_extractor, "晚餐 2000 奶奶付", GRANDMA, user=ADMIN)
    assert "成員啟用 奶奶" in out and ready.choice_token(ADMIN, kind="command") is not None


def test_inactive_name_repay_uses_that_member(ready, fake_extractor):
    g = ready.add_virtual("奶奶", caretaker="Remus", active=False)
    say(ready, fake_extractor, "奶奶還我 500",
        {**blank_intent("repay"), "amount": "500", "payer": "n1", "participants": ["m1"], "new_people": [person()]})
    assert token(ready) is None
    press(ready, "ok", tok=ready.choice_token(kind="repay"))
    [r] = entries(ready)
    assert r["kind"] == "repayment" and r["payer_member_id"] == g and len(virtuals(ready)) == 1


# ---- 兩個人先後處理同一個名字（§5.4-D 1）----

def test_second_presser_pay_only_keeps_her_setting(ready, fake_extractor):
    say(ready, fake_extractor, "晚餐 2000 奶奶付", GRANDMA)
    say(ready, fake_extractor, "午餐 1000 奶奶付", {**GRANDMA, "amount": "1000", "description": "午餐"}, user="Uming")
    press(ready, "all")                                              # Remus 先加（之後全部分算她）
    out = press(ready, "named", user="Uming")                        # 阿明後按〔只付錢〕
    assert len(virtuals(ready)) == 1 and member(ready, "奶奶")["in_default"] == 1
    assert "奶奶剛剛已經由Remus加入，之後全部分算奶奶；這筆照你選的：奶奶只付錢" in out
    assert shares(ready, seq=2) == {"Remus": 25000, "阿明": 25000, "小王": 25000, "阿傑": 25000}


def test_second_presser_together_includes_her(ready, fake_extractor):
    say(ready, fake_extractor, "晚餐 2000 奶奶付", GRANDMA)
    say(ready, fake_extractor, "午餐 1000 奶奶付", {**GRANDMA, "amount": "1000", "description": "午餐"}, user="Uming")
    press(ready, "named")                                            # Remus 先加（只在指定時才算）
    press(ready, "all", user="Uming")                                # 阿明後按〔一起分〕→ 這筆包含她
    assert member(ready, "奶奶")["in_default"] == 0
    assert set(shares(ready, seq=2)) == {"奶奶", "Remus", "阿明", "小王", "阿傑"}


def test_name_taken_by_real_person_meanwhile(ready, fake_extractor):
    say(ready, fake_extractor, "晚餐 2000 奶奶付", GRANDMA)
    ready.send("我是 奶奶", user="Unew")
    out = press(ready, "all")
    assert "這個名字剛剛有人用了" in out and virtuals(ready) == [] and entries(ready) == []


# ---- 第二段：記不成 →〔接著記這筆〕；重按、重送、重啟 ----

def test_roster_not_ready_then_continue_once(bot, fake_extractor):
    bot.setup_roster(confirm=False)
    bot.n = 100
    say(bot, fake_extractor, "晚餐 2000 奶奶付", GRANDMA)
    out = press(bot, "all")
    assert out.startswith("奶奶已加入；這筆還沒記：名單尚未確認")
    assert labels(bot) == ["接著記這筆", "取消這筆"] and entries(bot) == []
    go = token(bot, kind=inline_add.GO_KIND)
    assert go is not None
    assert press(bot, "go", user="Uming", tok=go) == inline_add.ONLY_ASKER
    out = press(bot, "go", tok=go)                                   # 還沒確認 → 照樣擋（不繞過確認）
    assert "這筆還沒記" in out and entries(bot) == []
    sql(bot, "UPDATE groups SET roster_ready=1")
    sql(bot, "UPDATE group_settings SET expected_members=5")
    press(bot, "go", tok=go)
    assert set(shares(bot)) == {"奶奶", "Remus", "阿明", "小王", "阿傑"}
    assert press(bot, "go", tok=go) == inline_add.DONE               # 重按不會記兩筆
    assert len(entries(bot)) == 1


def test_continue_cancel_keeps_person(bot, fake_extractor):
    bot.setup_roster(confirm=False)
    bot.n = 100
    say(bot, fake_extractor, "晚餐 2000 奶奶付", GRANDMA)
    press(bot, "all")
    out = press(bot, "cancel", tok=token(bot, kind=inline_add.GO_KIND))
    assert out.startswith("好，這筆不記了") and member(bot, "奶奶") is not None and entries(bot) == []


def test_repress_and_double_events_one_person_one_entry(ready, fake_extractor):
    say(ready, fake_extractor, "晚餐 2000 奶奶付", GRANDMA)
    tok = token(ready)
    data = f"cmd=choice&id={tok}&opt=all"
    post_events(ready.client, [postback_event("dbl-1", data), postback_event("dbl-2", data)])
    ready.drain()
    assert ready.press(data) == inline_add.DONE
    assert len(virtuals(ready)) == 1 and len(entries(ready)) == 1


def test_restart_after_stage_one_resumes_same_event(ready, fake_extractor):
    say(ready, fake_extractor, "晚餐 2000 奶奶付", GRANDMA)
    tok = token(ready)
    worker = ready.client.app_state.worker

    async def crash(*a, **k):                                        # 第一段提交後、第二段之前停掉
        return None
    worker._run_resume = crash
    post_events(ready.client, [postback_event("rs-1", f"cmd=choice&id={tok}&opt=all")])
    ready.drain()
    assert member(ready, "奶奶") is not None and entries(ready) == []
    row = choice_row(ready, tok)
    assert row["kind"] == inline_add.GO_KIND and json.loads(row["payload"])["by_event"] == "rs-1"
    del worker._run_resume
    assert worker.recover()["requeued"] == 1
    n = len(ready.line.replies)
    ready.drain()
    assert len(entries(ready)) == 1 and len(virtuals(ready)) == 1
    assert len(ready.line.replies) == n + 1 and "已經處理過了" not in ready.line.texts()[-1]


def test_stage_two_write_and_close_same_transaction(ready, fake_extractor):
    """寫帳的交易裡題目已經不是開著的（別的事件剛記好）→ 這次不記（Ctx.resume 的檢查）。"""
    from app.context import Ctx, ResumeGone, ensure_open
    say(ready, fake_extractor, "晚餐 2000 奶奶付", GRANDMA)
    tok = token(ready)
    sql(ready, "UPDATE pending_choices SET state='done' WHERE choice_id=?", (tok,))
    ctx = Ctx(group_id=GROUP, event_id="C101", user_id="Uuser1", text="x", resume=tok)
    sql(ready, "UPDATE event_jobs SET state='processing' WHERE webhook_event_id='C101'")
    with ready.client.app_state.worker.db.write() as conn:
        with pytest.raises(ResumeGone):
            ensure_open(conn, ctx, ready.client.app_state.settings, check_budget=False)


# ---- 卡片：第一則是記帳卡、長按它回覆找得到帳；預設名單少於 2 人 ----

def test_entry_card_first_and_quote_finds_it_flex_on(ready, fake_extractor):
    say(ready, fake_extractor, "晚餐 2000 奶奶付", GRANDMA)
    for m in ready.line.replies[-1]["messages"]:
        valid(m)
    press(ready, "all")
    msgs = ready.line.replies[-1]["messages"]
    for m in msgs:
        valid(m)
    assert msgs[0]["altText"].startswith("記帳：#1") and "👪 奶奶已加入" in json.dumps(msgs[0], ensure_ascii=False)
    assert "奶奶的設定" in json.dumps(msgs[-1], ensure_ascii=False) and len(msgs) == 2
    from app import ledger
    with ready.db() as conn:
        conn.row_factory = __import__("sqlite3").Row
        assert ledger.quoted_seqs(conn, GROUP, ready.line.sent_ids[-1][0]) == [1]


def test_default_roster_one_person_named_list_not_all(bot, fake_extractor):
    bot.setup_roster(names=(("Uuser1", "Remus"), ("Uming", "阿明")), confirm=False)
    sql(bot, "UPDATE members SET in_default=0 WHERE nickname='阿明'")
    bot.n = 100
    out = say(bot, fake_extractor, "晚餐 500 奶奶付，我分",
              exp(amount="500", payer="n1", participants=["m1"], new_people=[person()]))
    assert "這筆奶奶不分，分的人照你寫的：你。" in out                 # 預設名單只有 1 人：明列的名單不當成「全部」
    bot.press(f"cmd=choice&id={token(bot)}&opt=cancel")
    out = say(bot, fake_extractor, "晚餐 500 奶奶付", exp(amount="500", payer="n1", new_people=[person()]))
    assert "這筆寫的是全部分" in out                                  # 「誰分」是空的仍是第 4 列


# ---- 「這筆也算她」跟排除成對（_llm_ids、_multi、_fact_options）----

def test_include_paired_in_fact_options(ready):
    g = ready.add_virtual("奶奶", caretaker="Remus", in_default=False)
    settings = ready.client.app_state.settings
    with ready.db() as conn:
        conn.row_factory = __import__("sqlite3").Row
        roster = Roster(conn, GROUP)
    plan = IntentPlan(parse_entry("晚餐 1000", roster.names(), date(2026, 12, 20)), 1, "晚餐 1000",
                      [], date(2026, 12, 20))
    ti = TextIntent(intent="expense", amount="1000", include_keys=[f"m{g}"], exclude_keys=["m4"])
    opts = intent._fact_options(settings, plan, ti, roster, "payer")
    assert opts and all(o["participants"] == ["m1", "m2", "m3", f"m{g}"] for _, o in opts)


def test_include_only_needs_ready_roster_in_fact_options(bot):
    bot.setup_roster(confirm=False)
    g = bot.add_virtual("奶奶", caretaker="Remus", in_default=False)
    with bot.db() as conn:
        conn.row_factory = __import__("sqlite3").Row
        roster = Roster(conn, GROUP)
    plan = IntentPlan(parse_entry("晚餐 1000", roster.names(), date(2026, 12, 20)), 1, "晚餐 1000",
                      [], date(2026, 12, 20))
    ti = TextIntent(intent="expense", amount="1000", include_keys=[f"m{g}"])
    assert intent._fact_options(bot.client.app_state.settings, plan, ti, roster, "payer") == []


def test_multi_together_includes_reused_person(ready, fake_extractor):
    """一句多筆：別人先加了（只在指定時才算），這次選〔一起分〕→ 每筆沒寫誰分的都算她（_multi 的 include）。"""
    say(ready, fake_extractor, "晚餐 2000 奶奶付", GRANDMA, user="Uming")
    multi = {**WIFE_MULTI, "new_people": [person(name="奶奶")]}
    multi["items"] = [{**multi["items"][0], "description": "奶奶門票"}, multi["items"][1]]
    say(ready, fake_extractor, "奶奶付門票 1500，午餐 800 我付", multi)
    press(ready, "named", user="Uming")
    assert member(ready, "奶奶")["in_default"] == 0
    out = press(ready, "all")
    assert "這筆照你選的：奶奶一起分" in out
    press(ready, "confirm", tok=token(ready, kind="multi"))
    g = member(ready, "奶奶")["member_id"]
    rows = [e for e in entries(ready) if e["amount_minor"] in (150000, 80000)]
    assert len(rows) == 2
    for e in rows:
        ids = {r[0] for r in ready.rows("SELECT member_id FROM expense_shares WHERE expense_id=?", (e["expense_id"],))}
        assert g in ids and len(ids) == 5


def test_include_paired_in_llm_ids(ready):
    g = ready.add_virtual("奶奶", caretaker="Remus", in_default=False)
    with ready.db() as conn:
        conn.row_factory = __import__("sqlite3").Row
        roster = Roster(conn, GROUP)
    ti = TextIntent(intent="expense", include_keys=[f"m{g}"], exclude_keys=["m2"])
    ids = intent._llm_ids(ti, lambda k: int(k[1:]), [1, 2, 3, 4], roster)
    assert ids == [1, 3, 4, g]
    ti = TextIntent(intent="expense", include_keys=[f"m{g}"], exclude_keys=[f"m{g}"])
    assert intent._llm_ids(ti, lambda k: int(k[1:]), [1, 2, 3, 4], roster) == [1, 2, 3, 4]


def test_model_cannot_inject_also():
    from app.extractor.base import drop_internal
    raw = {**exp(amount="1", items=[{"description": "a", "amount": "1", "payer": None, "participants": None,
                                      "exclude": [], "_also": ["m1"]}]), "_also": ["m2"]}
    ti = parse_text_intent(drop_internal(raw))
    assert ti.include_keys == [] and all(it.include_keys == [] for it in ti.items)


# ---- Codex 審查補修（VM-07）----

def _go_rows(bot) -> list:
    return bot.rows("SELECT * FROM pending_choices WHERE kind=?", (inline_add.GO_KIND,))


def test_stage_two_next_question_currency_card_shown(ready, fake_extractor):
    """第二段遇到幣別題目（在自己的交易建題、事件稍後才結束）：要出幣別卡（帶加入通知），不能回「已經處理過了」；
    「接著記這筆」照規格關掉（done）。按幣別後入帳。"""
    say(ready, fake_extractor, "晚餐 $2000 奶奶付", GRANDMA)
    out = press(ready, "all")
    assert inline_add.DONE not in out
    assert "幣別" in out and "👪 奶奶已加入" in out
    [go] = _go_rows(ready)
    assert go["state"] == "done"
    tok = token(ready, kind="currency")
    assert tok is not None and entries(ready) == []
    opts = json.loads(choice_row(ready, tok)["payload"])["options"]
    press(ready, opts[0][0], tok=tok)
    [e] = entries(ready)
    assert e["payer_member_id"] == member(ready, "奶奶")["member_id"]


def test_stage_two_next_question_name_mismatch_card_shown(ready, fake_extractor):
    """第二段遇到名字對不上（原文「阿花付」對不到人、模型沒給付款人）→ 出〔誰付〕的提問卡。"""
    say(ready, fake_extractor, "晚餐 2000 阿花付 我和奶奶分",
        exp(amount="2000", participants=["m1", "n1"], description="晚餐", new_people=[person()]))
    out = press(ready, "named")
    assert inline_add.DONE not in out and "👪 奶奶已加入" in out
    assert token(ready, kind="ask") is not None and entries(ready) == []
    assert _go_rows(ready)[0]["state"] == "done"


def test_member_choice_under_resume_can_still_close(ready, fake_extractor):
    """通用機制：在「接著記這筆」底下另一個交易建下一題（member_choice），之後同一事件 respond 不丟 ResumeGone；
    別的事件再碰這題才算已經處理過。"""
    from app.context import Ctx, ResumeGone, ensure_open, respond
    from app.entries import UnknownMember, member_choice
    sql(ready, "UPDATE groups SET roster_ready=0")
    say(ready, fake_extractor, "晚餐 2000 奶奶付", GRANDMA)
    press(ready, "all")                                              # 名單沒確認 → 記不成，「接著記這筆」開著
    go = token(ready, kind=inline_add.GO_KIND)
    assert go is not None
    app = ready.client.app_state
    sql(ready, "UPDATE event_jobs SET state='processing' WHERE webhook_event_id='C101'")
    ctx = Ctx(group_id=GROUP, event_id="C101", user_id="Uuser1", text="晚餐 2000 阿民付", resume=go)
    cands = ready.rows("SELECT * FROM members WHERE nickname='阿明'")
    reply = member_choice(app.worker.db, app.settings, ctx, UnknownMember("找不到成員「阿民」", "阿民", cands))
    assert reply.result.get("choice") == "member"
    respond(app.worker.db, app.settings, ctx, reply)                 # 不丟 ResumeGone
    assert choice_row(ready, go)["state"] == "done"
    eid = ready.rows("SELECT webhook_event_id FROM event_jobs WHERE webhook_event_id<>'C101' LIMIT 1")[0][0]
    other = Ctx(group_id=GROUP, event_id=eid, user_id="Uuser1", text="x", resume=go)
    sql(ready, "UPDATE event_jobs SET state='processing' WHERE webhook_event_id=?", (eid,))
    with app.worker.db.write() as conn:
        with pytest.raises(ResumeGone):
            ensure_open(conn, other, app.settings, check_budget=False)


def _multi_excl(together: bool) -> dict:
    return exp(items=[{"description": "門票", "amount": "1500", "amount_text": None, "payer": "n1",
                       "participants": None, "exclude": []},
                      {"description": "午餐", "amount": "800", "amount_text": None, "payer": "m1",
                       "participants": None, "exclude": []}],
               exclude=["m2"], new_people=[person(name="老婆", label="Remus的老婆")])


@pytest.mark.parametrize("opt", ["all", "named"])
def test_multi_top_exclude_kept_after_choice(ready, fake_extractor, opt):
    """多筆共用頂層「除了阿明」、各筆沒寫分攤者：選任一種加入方式，阿明都不能被分到。"""
    say(ready, fake_extractor, "老婆付門票 1500，午餐 800 我付，兩筆都除了阿明全部分", _multi_excl(opt == "all"))
    press(ready, opt)
    press(ready, "confirm", tok=token(ready, kind="multi"))
    wife = member(ready, "Remus的老婆")["member_id"]
    ming = ready.member_id("阿明")
    rows = entries(ready)
    assert len(rows) == 2
    for e in rows:
        ids = {r[0] for r in ready.rows("SELECT member_id FROM expense_shares WHERE expense_id=?", (e["expense_id"],))}
        assert ming not in ids
        assert (wife in ids) == (opt == "all")
        assert len(ids) == (4 if opt == "all" else 3)


def test_stage_two_budget_exceeded_keeps_continue_buttons(ready, fake_extractor, monkeypatch):
    """第二段逾時：人已加入、「接著記這筆」還開著 → 回「奶奶已加入；這筆還沒記：…」＋〔接著記這筆〕〔取消這筆〕。"""
    from app.context import BudgetExceeded
    say(ready, fake_extractor, "晚餐 2000 奶奶付", GRANDMA)

    def boom(*a, **k):
        raise BudgetExceeded("x")
    monkeypatch.setattr(intent, "commit", boom)
    out = press(ready, "all")
    assert out.startswith("奶奶已加入；這筆還沒記：處理逾時")
    assert labels(ready) == ["接著記這筆", "取消這筆"] and entries(ready) == []
    assert token(ready, kind=inline_add.GO_KIND) is not None
    monkeypatch.undo()
    press(ready, "go", tok=token(ready, kind=inline_add.GO_KIND))
    assert len(entries(ready)) == 1


def test_stage_two_error_keeps_continue_buttons(ready, fake_extractor, monkeypatch):
    """第二段其他例外：照樣要有回覆和接續按鈕（按鈕事件不能沒回覆）。"""
    say(ready, fake_extractor, "晚餐 2000 奶奶付", GRANDMA)

    def boom(*a, **k):
        raise RuntimeError("x")
    monkeypatch.setattr(intent, "commit", boom)
    out = press(ready, "all")
    assert out.startswith("奶奶已加入；這筆還沒記：處理失敗")
    assert labels(ready) == ["接著記這筆", "取消這筆"]
    assert ready.rows("SELECT state FROM event_jobs ORDER BY rowid DESC LIMIT 1")[0][0] == "failed"


def test_stage_two_next_question_keeps_said_time(ready, fake_extractor):
    """12/19 深夜「昨天晚餐 2000 阿花付 我和奶奶分」→ 12/20 凌晨加入、出〔誰付〕→ 再按付款人：照原句算昨天＝12/18。"""
    fake_extractor.text_results.append(exp(amount="2000", participants=["m1", "n1"], description="晚餐",
                                           new_people=[person()]))
    post_events(ready.client, [cmd_event("late2", "昨天晚餐 2000 阿花付 我和奶奶分", ts=_ms(2026, 12, 19, 15, 50))])
    ready.drain()
    ev = postback_event("late2-press", f"cmd=choice&id={token(ready)}&opt=named")
    ev["timestamp"] = _ms(2026, 12, 19, 16, 10)
    post_events(ready.client, [ev])
    ready.drain()
    tok = token(ready, kind="ask")
    assert tok is not None
    assert json.loads(choice_row(ready, tok)["payload"])["said_at"].startswith("2026-12-19T15:50")
    ev = postback_event("late2-pay", f"cmd=choice&id={tok}&opt=o1")
    ev["timestamp"] = _ms(2026, 12, 19, 16, 12)
    post_events(ready.client, [ev])
    ready.drain()
    [e] = entries(ready)
    assert e["occurred_on"] == "2026-12-18"


def test_stage_two_timeout_after_go_cancelled_gives_no_dead_buttons(ready, fake_extractor, monkeypatch):
    """第二段逾時時「接著記這筆」已被別的題目作廢 → 不給按了沒用的〔接著記這筆〕，請他重新記一次。"""
    from app.context import BudgetExceeded
    say(ready, fake_extractor, "晚餐 2000 奶奶付", GRANDMA)

    def boom(db, settings, ctx, *a, **k):
        with db.write() as conn:
            conn.execute("UPDATE pending_choices SET state='cancelled' WHERE choice_id=?", (ctx.resume,))
        raise BudgetExceeded("x")
    monkeypatch.setattr(intent, "commit", boom)
    out = press(ready, "all")
    assert out.startswith("奶奶已加入；這筆還沒記：處理逾時，請重新記一次")
    assert "接著記這筆" not in labels(ready)
