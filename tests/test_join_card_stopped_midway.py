"""RD-06（ISS-0037）：按〔加入〕後停太久、或同一個人另一句話又出了題，人加了、這筆也要記得到，而且只記一次、人只加一次。

兩條路徑都試：model＝模型給了暫時代號（題目 vm_new）；rule＝模型不能用、規則備援（題目 member）。
名單（ready）：Remus(Uuser1) 阿明(Uming) 小王(Uwang) 阿傑(Ujie)，已確認。
"""

from __future__ import annotations

import sys
import threading

import pytest

from app import inline_add
from app.context import BudgetExceeded, JobClosed
from tests.conftest import ADMIN, cmd_event, intent, post_events

from .test_flex import postback_event
from .test_rule_card_press_restart import job_state, post, restart
from .test_vm_add import member, shares, sql
from .test_vm_inline_add import (GRANDMA, choice_row, entries, exp, labels, person, ready, settings,  # noqa: F401
                                 virtuals)

PATHS = ["model", "rule"]
KIND = {"model": inline_add.KIND, "rule": inline_add.RULE_KIND}
ALL5 = {n: 40000 for n in ("奶奶", "Remus", "阿明", "小王", "阿傑")}
NOTICE = "👪 奶奶已加入，由你負責；之後全部分是 5 人"
BUTTONS = ["接著記這筆", "取消這筆"]


def ask(bot, fx, path: str, amount="2000") -> str:
    if path == "model":
        fx.text_results = [GRANDMA]
    bot.send(f"晚餐 {amount} 奶奶付")
    tok = bot.choice_token(kind=KIND[path])
    assert tok is not None
    return tok


def stop(bot):
    """人加好了、記帳之前停掉 → 回傳「恢復」。"""
    worker = bot.client.app_state.worker

    async def crash(*a, **k):
        return None
    worker._run_resume = worker._run_rule_rerun = crash

    def restore():
        del worker._run_resume, worker._run_rule_rerun
    return restore


def stopped(bot, tok, opt="all", eid="rs"):
    """按下後停太久：事件過期、沒有回覆、帳沒記。"""
    n, had = len(bot.line.replies), len(entries(bot))
    restore = stop(bot)
    post(bot, eid, tok, opt)
    restore()
    sql(bot, "UPDATE event_jobs SET deadline_at='2020-01-01T00:00:00Z' WHERE webhook_event_id=?", (eid,))
    assert restart(bot)["expired"] == 1
    assert len(bot.line.replies) == n and len(entries(bot)) == had


def tap(bot, tok, opt, user="Uuser1") -> str:
    return bot.press(f"cmd=choice&id={tok}&opt={opt}", user=user)


def check_one(bot, want=ALL5):
    assert len(entries(bot)) == 1 and shares(bot) == want and len(virtuals(bot)) == 1
    assert bot.rows("SELECT 1 FROM pending_choices WHERE state='open'") == []


# ---- 停太久，再按原本那張卡 ----

@pytest.mark.parametrize("path", PATHS)
def test_press_card_again_records(ready, fake_extractor, path):
    tok = ask(ready, fake_extractor, path)
    stopped(ready, tok)
    assert len(virtuals(ready)) == 1
    out = tap(ready, tok, "all")
    assert out.startswith("✅ #1") and out.endswith(NOTICE) and "奶奶的設定" in labels(ready)
    check_one(ready)
    for o in ("all", "named", "go", "cancel"):
        assert tap(ready, tok, o) == inline_add.DONE
    check_one(ready)


@pytest.mark.parametrize("path", PATHS)
def test_same_reply_as_without_stopping(ready, fake_extractor, path):
    tok = ask(ready, fake_extractor, path)
    plain = tap(ready, tok, "all")
    ready.send("刪 #1")
    ready.void_member(member(ready, "奶奶")["member_id"])
    tok = ask(ready, fake_extractor, path)
    stopped(ready, tok)
    assert tap(ready, tok, "all") == plain.replace("#1", "#2")


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("first,then", [("all", "named"), ("named", "all")])
def test_other_join_button_keeps_first_choice(ready, fake_extractor, path, first, then):
    """加入的兩顆按哪一顆都照第一次按的記，並寫出來是照哪一顆。"""
    tok = ask(ready, fake_extractor, path)
    stopped(ready, tok, first)
    out = tap(ready, tok, then)
    label = {"all": "一起分（之後全部分也算奶奶）", "named": "只付錢（之後指定奶奶才算）"}[first]
    assert out.endswith(f"\n這筆照你第一次按的「{label}」記")
    check_one(ready, ALL5 if first == "all" else {n: 50000 for n in ("Remus", "阿明", "小王", "阿傑")})
    assert member(ready, "奶奶")["in_default"] == (first == "all")


@pytest.mark.parametrize("path", PATHS)
def test_first_choice_line_once(ready, fake_extractor, path):
    """按另一顆加入又停一次、再按：「照你第一次按的」只寫一行。"""
    tok = ask(ready, fake_extractor, path)
    stopped(ready, tok)
    stopped(ready, tok, "named", eid="rs2")
    assert tap(ready, tok, "named").count("第一次按的") == 1
    check_one(ready)


def _pick_card(bot, fx, path) -> tuple[str, str]:
    """有相近名字的卡 →（題目編號, 〔是名單上的「阿明」〕的選項）。"""
    if path == "model":
        fx.text_results = [exp(amount="120", payer="n1", description="晚餐", new_people=[person(name="阿名", maybe=["m2"])])]
    bot.send("晚餐 120 阿名付 全部分")
    tok = bot.choice_token(kind=KIND[path])
    return tok, f"is{bot.member_id('阿明')}" if path == "model" else f"m{bot.member_id('阿明')}"


@pytest.mark.parametrize("path", PATHS)
def test_different_meaning_button_not_guessed(ready, fake_extractor, path):
    """第一次按加入、這次按〔是名單上的「阿明」〕：不照字面以外的意思記，講清楚；按〔接著記這筆〕才照第一次的記。"""
    tok, pick = _pick_card(ready, fake_extractor, path)
    stopped(ready, tok)
    out = tap(ready, tok, pick)
    assert out.startswith("阿名已加入；這筆還沒記：剛才按的是「") and labels(ready) == BUTTONS and entries(ready) == []
    out = tap(ready, tok, "go")
    assert out.startswith("✅ #1") and "第一次按的" not in out
    assert len(entries(ready)) == 1 and len(virtuals(ready)) == 1
    assert entries(ready)[0]["payer_member_id"] == member(ready, "阿名")["member_id"]


def test_pick_first_then_join_button(ready, fake_extractor):
    """反過來：第一次按〔是名單上的「阿明」〕（沒加人）→ 再按加入不加人也不記；再按同一顆就記在阿明。"""
    tok, pick = _pick_card(ready, fake_extractor, "model")
    stopped(ready, tok, pick)
    out = tap(ready, tok, "all")
    assert out == "這筆還沒記：剛才按的是「是名單上的「阿明」」，要照那樣記請按〔接著記這筆〕；不是就取消，再重新打一次"
    assert virtuals(ready) == [] and entries(ready) == []
    out = tap(ready, tok, pick)
    assert out.startswith("✅ #1") and "已加入" not in out
    assert [e["payer_member_id"] for e in entries(ready)] == [ready.member_id("阿明")] and virtuals(ready) == []


@pytest.mark.parametrize("path", PATHS)
def test_cancel_after_stopped(ready, fake_extractor, path):
    tok = ask(ready, fake_extractor, path)
    stopped(ready, tok)
    assert tap(ready, tok, "cancel") == "好，這筆不記了（奶奶已加入，名單上照樣有）"
    assert tap(ready, tok, "all") == "這題已經取消了"
    assert entries(ready) == [] and len(virtuals(ready)) == 1


@pytest.mark.parametrize("path", PATHS)
def test_typed_cancel_after_stopped(ready, fake_extractor, path):
    tok = ask(ready, fake_extractor, path)
    stopped(ready, tok)
    assert ready.send("取消") == "好，這筆不記了（奶奶已加入，名單上照樣有）"
    assert tap(ready, tok, "all") == "這題已經取消了" and entries(ready) == []


@pytest.mark.parametrize("path", PATHS)
def test_others_and_expired(ready, fake_extractor, path):
    tok = ask(ready, fake_extractor, path)
    stopped(ready, tok)
    for user in ("Uming", ADMIN):
        for o in ("all", "go", "cancel"):
            assert tap(ready, tok, o, user=user) == inline_add.ONLY_ASKER
    sql(ready, "UPDATE pending_choices SET expires_at='2020-01-01T00:00:00Z' WHERE choice_id=?", (tok,))
    for o in ("all", "go", "cancel"):
        assert "過期" in tap(ready, tok, o)
    assert entries(ready) == [] and len(virtuals(ready)) == 1


@pytest.mark.parametrize("path", PATHS)
def test_double_press_and_redelivery(ready, fake_extractor, path):
    tok = ask(ready, fake_extractor, path)
    stopped(ready, tok)
    data = f"cmd=choice&id={tok}&opt=all"
    post_events(ready.client, [postback_event("d1", data), postback_event("d2", data)])
    ready.drain()
    assert sorted(t == inline_add.DONE for t in ready.line.texts()[-2:]) == [False, True]
    n = len(ready.line.replies)
    for eid in ("rs", "d1"):
        post(ready, eid, tok, "all")
    assert len(ready.line.replies) == n
    check_one(ready)


@pytest.mark.parametrize("second", ["all", "go"])
@pytest.mark.parametrize("path", PATHS)
def test_stops_again(ready, fake_extractor, path, second):
    """第二次也停：短暫 → 同一個事件接著記；太久 → 再按一次還是能記。都只有一筆。"""
    tok = ask(ready, fake_extractor, path)
    stopped(ready, tok)
    stopped(ready, tok, second, eid="rs2")
    restore = stop(ready)
    post(ready, "rs3", tok, second)
    restore()
    assert tap(ready, tok, "all") == inline_add.DONE               # 還在記：不會同時記兩次
    assert restart(ready)["requeued"] == 1
    out = ready.line.texts()[-1]
    assert out.startswith("✅ #1") and (NOTICE in out) == (second == "all")
    check_one(ready)


@pytest.mark.parametrize("path", PATHS)
def test_card_after_not_recorded_reply(ready, fake_extractor, path):
    """回過「奶奶已加入；這筆還沒記」之後按原本那張卡，跟按〔接著記這筆〕一樣記好。"""
    tok = ask(ready, fake_extractor, path)
    sql(ready, "UPDATE groups SET roster_ready=0")
    assert tap(ready, tok, "all").startswith("奶奶已加入；這筆還沒記：名單尚未確認") and labels(ready) == BUTTONS
    sql(ready, "UPDATE groups SET roster_ready=1")
    sql(ready, "UPDATE group_settings SET expected_members=5")
    assert tap(ready, tok, "all").startswith("✅ #1")
    check_one(ready)


@pytest.mark.parametrize("how", ["timeout", "error"])
@pytest.mark.parametrize("path", PATHS)
def test_second_try_fails(ready, fake_extractor, monkeypatch, path, how):
    tok = ask(ready, fake_extractor, path)
    stopped(ready, tok)

    def boom(*a, **k):
        raise BudgetExceeded("x") if how == "timeout" else RuntimeError("x")
    with monkeypatch.context() as m:
        m.setattr(sys.modules["app.intent"], "commit", boom)
        m.setattr(sys.modules["app.intent"], "fallback", boom)
        assert tap(ready, tok, "all").startswith("奶奶已加入；這筆還沒記：處理")
    assert labels(ready) == BUTTONS and entries(ready) == []
    tap(ready, tok, "go")
    check_one(ready)


# ---- 再按之前，名單變了 ----

@pytest.mark.parametrize("opt", ["all", "go"])
@pytest.mark.parametrize("path", PATHS)
def test_person_deactivated(ready, fake_extractor, path, opt):
    """停用了：不記、不加回來；管理員啟用後再按就記。"""
    tok = ask(ready, fake_extractor, path)
    stopped(ready, tok)
    ready.send("成員停用 奶奶", user=ADMIN)
    assert tap(ready, tok, opt) == "奶奶已加入；這筆還沒記：「奶奶」已停用，請管理員啟用後再按〔接著記這筆〕"
    assert entries(ready) == [] and [v["active"] for v in virtuals(ready)] == [0]
    ready.send("成員啟用 奶奶", user=ADMIN)
    sql(ready, "UPDATE groups SET roster_ready=1")
    tap(ready, tok, opt)
    check_one(ready)


@pytest.mark.parametrize("path", PATHS)
def test_person_voided(ready, fake_extractor, path):
    tok = ask(ready, fake_extractor, path)
    stopped(ready, tok)
    ready.void_member(member(ready, "奶奶")["member_id"])
    assert "剛才選的人已經不在名單上" in tap(ready, tok, "all")
    assert entries(ready) == [] and virtuals(ready) == []


@pytest.mark.parametrize("path", PATHS)
def test_person_renamed_and_name_reused(ready, fake_extractor, path):
    """改名後又有另一位奶奶：模型路徑記在原本那位；規則路徑重跑會對到新的那位 → 不記，請他重打。"""
    tok = ask(ready, fake_extractor, path)
    stopped(ready, tok)
    ready.send("成員改名 奶奶 外婆")
    first = member(ready, "外婆")["member_id"]
    ready.add_family("奶奶", user="Uming")
    out = tap(ready, tok, "all")
    assert len(virtuals(ready)) == 2
    if path == "model":
        assert [e["payer_member_id"] for e in entries(ready)] == [first]
    else:
        assert "「奶奶」已經改名，請取消後重新打一次" in out and entries(ready) == []


def test_renamed_but_alias_kept(ready, fake_extractor):
    """規則路徑：改名但舊名字留作別名 → 還認得同一位，照記。"""
    tok = ask(ready, fake_extractor, "rule")
    stopped(ready, tok)
    ready.send("成員改名 奶奶 外婆")
    assert "已經改名" in tap(ready, tok, "all") and len(virtuals(ready)) == 1      # 不會又問一次要不要加奶奶
    ready.send("別名 外婆 奶奶")
    tap(ready, tok, "all")
    assert [e["payer_member_id"] for e in entries(ready)] == [member(ready, "外婆")["member_id"]]


# ---- 同時另一句話又出題 ----

@pytest.mark.parametrize("path", PATHS)
def test_other_question_while_recording(ready, fake_extractor, path):
    """按下後還沒記好，同一個人另一句話出了題：這筆照樣記好，那題也還能答。"""
    tok = ask(ready, fake_extractor, path)
    restore = stop(ready)
    post(ready, "rs", tok, "all")
    restore()
    fake_extractor.text_results = [intent(amount="80", description="午餐")]
    ready.send("午餐 $80 全部分")
    assert ready.choice_token(kind="currency") is not None
    restart(ready)
    out = ready.line.texts()[-1]
    assert out.startswith("✅ #1") and out.endswith(NOTICE) and shares(ready) == ALL5
    ready.send("MYR")
    assert len(entries(ready)) == 2 and len(virtuals(ready)) == 1


@pytest.mark.parametrize("second", [False, True])
def test_other_question_while_waiting_for_model(ready, fake_extractor, second):
    """沒有重啟：規則路徑重跑原句正在等模型，另一句話出了題（second＝停太久後再按的那一次）。"""
    tok = ask(ready, fake_extractor, "rule")
    if second:
        stopped(ready, tok)
    fake_extractor.text_gate = threading.Event()
    n = len(fake_extractor.text_calls)
    worker = ready.client.app_state.worker

    async def both():
        import asyncio
        await worker.process_available()
        for _ in range(300):
            if len(fake_extractor.text_calls) > n:
                break
            await asyncio.sleep(0.01)
        else:
            fake_extractor.text_gate.set()
            pytest.fail("沒有重跑原句")
        with worker.db.write() as conn:                            # 等模型的時候，另一句話的題目建好了
            from app import choices
            from app.context import Ctx
            choices.create(conn, Ctx(group_id="Cgroup-allowed", event_id="other", user_id="Uuser1", text="x"),
                           "currency", {"items": [], "choices": ["MYR"]}, [("MYR", "MYR"), ("cancel", "取消")])
        fake_extractor.text_gate.set()
        await worker.drain()
    post_events(ready.client, [postback_event("p1", f"cmd=choice&id={tok}&opt=all")])
    ready.client.portal.call(both)
    assert ready.line.texts()[-1].startswith("✅ #1")
    assert len(entries(ready)) == 1 and shares(ready) == ALL5 and len(virtuals(ready)) == 1
    assert ready.choice_token(kind="currency") is not None


@pytest.mark.parametrize("path", PATHS)
def test_other_question_after_not_recorded(ready, fake_extractor, path):
    """事件已經結束、還沒記到的，照舊被同一個人的新題取代；按哪一顆都說取消了，不說已經處理過。"""
    tok = ask(ready, fake_extractor, path)
    stopped(ready, tok)
    fake_extractor.text_results = [intent(amount="80", description="午餐")]
    ready.send("午餐 $80 全部分")
    assert choice_row(ready, tok)["state"] == "cancelled"
    for o in ("all", "go", "cancel"):
        assert tap(ready, tok, o) == "這題已經取消了"
    assert entries(ready) == []


@pytest.mark.parametrize("path", PATHS)
def test_cancel_while_recording(ready, fake_extractor, path):
    """還在記的時候按〔取消〕：照舊取消，重啟後也不會又記進去。"""
    tok = ask(ready, fake_extractor, path)
    restore = stop(ready)
    post(ready, "rs", tok, "all")
    restore()
    assert tap(ready, tok, "named") == inline_add.DONE
    assert tap(ready, tok, "cancel").startswith("好，這筆不記了")
    restart(ready)
    assert entries(ready) == [] and len(virtuals(ready)) == 1


# ---- 接著又出幣別題 ----

@pytest.mark.parametrize("crash", [False, True])
@pytest.mark.parametrize("path", PATHS)
def test_then_asks_currency(ready, fake_extractor, monkeypatch, path, crash):
    tok = ask(ready, fake_extractor, path, amount="$2000")
    stopped(ready, tok)
    if crash:                                                      # 出了題、結束事件前又停太久
        mod = sys.modules["app.context"]
        real = mod.close_job

        def once(*a, **k):
            monkeypatch.setattr(mod, "close_job", real)
            raise JobClosed("x")
        monkeypatch.setattr(mod, "close_job", once)
        post(ready, "rs2", tok, "all")
        assert job_state(ready, "rs2") == "processing"
        sql(ready, "UPDATE event_jobs SET deadline_at='2020-01-01T00:00:00Z' WHERE webhook_event_id='rs2'")
        restart(ready)
        assert ready.choice_token(kind="currency") is None         # 沒送出的那題作廢
    out = tap(ready, tok, "all")
    assert "幣別" in out and NOTICE in out and entries(ready) == []
    assert tap(ready, tok, "all") == inline_add.DONE
    post_events(ready.client, [cmd_event("ans", "MYR")])
    ready.drain()
    check_one(ready)
