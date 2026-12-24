"""RD-04（ISS-0034）：規則卡片按〔不是，全部分〕〔是名單上的「…」〕〔照現在的名單記這筆〕（沒有加人），
不論何時重啟，這筆剛好記一次；回覆照一般記帳，不說「已加入」。

名單（ready）：Remus(Uuser1) 阿明(Uming) 小王(Uwang) 阿傑(Ujie)，已確認。FakeExtractor 沒給文字結果 → 模型失敗、走規則備援。
"""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from app import inline_add
from app.context import JobClosed, resume_settled
from tests.conftest import ADMIN, GROUP, cmd_event, intent, post_events

from .test_flex import postback_event
from .test_vm_add import shares, sql
from .test_vm_inline_add_rule import (entries, labels, linked, payload, press, ready, settings, token,  # noqa: F401
                                      upload, virtuals)

ALL4 = {"Remus": 10000, "阿明": 10000, "小王": 10000, "阿傑": 10000}
CASES = ["not", "pick", "pick_maybe", "now", "now_maybe"]


def ask(bot, case: str, amount="400") -> tuple[str, str, dict]:
    """出卡 →（題目編號, 要按的選項, 記好之後的分攤）。"""
    text = {"not": f"晚餐 {amount} 奶奶 分", "pick": f"晚餐 {amount} 阿名付 全部分", "pick_maybe": f"晚餐 {amount} 阿名 分",
            "now": f"晚餐 {amount} 奶奶付 全部分", "now_maybe": f"晚餐 {amount} 奶奶 分"}[case]
    bot.send(text)
    if case.startswith("now"):                                     # 名字被別人先加 → 改出〔照現在的名單記這筆〕
        tok = token(bot)
        bot.add_family("奶奶", user="Uming")
        press(bot, "named", tok=tok)
    opt = {"not": "not", "now": "now", "now_maybe": "now"}.get(case) or f"m{bot.member_id('阿明')}"
    want = {"not": ALL4, "pick": ALL4, "pick_maybe": {"阿明": 40000}, "now_maybe": {"奶奶": 40000},
            "now": {n: 8000 for n in ("奶奶", "Remus", "阿明", "小王", "阿傑")}}[case]
    return token(bot), opt, want


def post(bot, eid: str, tok: str, opt: str, **kw):
    post_events(bot.client, [postback_event(eid, f"cmd=choice&id={tok}&opt={opt}", **kw)])
    bot.drain()


def stop_before_rerun(bot):
    """第一段提交後、重跑原句之前停掉 → 回傳「恢復」。"""
    worker = bot.client.app_state.worker

    async def crash(*a, **k):
        return None
    worker._run_rule_rerun = crash

    def restore():
        del worker._run_rule_rerun
    return restore


def restart(bot) -> dict:
    counts = bot.client.app_state.worker.recover()
    bot.drain()
    return counts


def job_state(bot, eid: str) -> str:
    return bot.rows("SELECT state FROM event_jobs WHERE webhook_event_id=?", (eid,))[0][0]


def check_one(bot, want: dict):
    out = bot.line.texts()[-1]
    assert len(entries(bot)) == 1 and shares(bot) == want
    assert "已加入" not in out and "已經處理過了" not in out and "還沒記" not in out
    assert "接著記這筆" not in labels(bot)
    assert bot.rows("SELECT 1 FROM pending_choices WHERE state='open'") == []


# ---- 重啟 ----

@pytest.mark.parametrize("case", CASES)
def test_restart_before_rerun(ready, fake_extractor, case):
    tok, opt, want = ask(ready, case)
    restore = stop_before_rerun(ready)
    post(ready, "rs", tok, opt)
    assert entries(ready) == [] and job_state(ready, "rs") == "processing"
    restore()
    people = len(virtuals(ready))
    calls = len(fake_extractor.text_calls)
    if case in ("not", "pick_maybe", "now_maybe"):
        fake_extractor.text_results = [intent("chat")]             # 模型恢復了：「是一起分的人嗎」的卡照樣只用規則
    assert restart(ready)["requeued"] == 1
    check_one(ready, want)
    assert len(virtuals(ready)) == people
    assert len(fake_extractor.text_calls) - calls == (0 if case in ("not", "pick_maybe", "now_maybe") else 1)
    post(ready, "again", tok, opt)                                 # 記好之後再按舊卡
    assert ready.line.texts()[-1] == inline_add.DONE and len(entries(ready)) == 1


@pytest.mark.parametrize("case", CASES)
def test_same_reply_with_or_without_restart(ready, case):
    tok, opt, want = ask(ready, case)
    post(ready, "p", tok, opt)
    check_one(ready, want)
    plain = ready.line.texts()[-1]
    ready.send("刪 #1")
    sql(ready, "DELETE FROM pending_choices")
    if case.startswith("now"):
        sql(ready, "UPDATE members SET kind='void', active=0, registered=0, nickname='', nickname_norm='' "
                   "WHERE kind='virtual'")
    tok, opt, _ = ask(ready, case)
    restore = stop_before_rerun(ready)
    post(ready, "rs", tok, opt)
    restore()
    restart(ready)
    assert ready.line.texts()[-1] == plain.replace("#1", "#2")


@pytest.mark.parametrize("case", CASES)
def test_restart_after_record_before_reply(ready, monkeypatch, case):
    tok, opt, want = ask(ready, case)
    worker = ready.client.app_state.worker

    async def crash(*a, **k):
        return None
    worker._deliver = crash                                        # 帳寫好了、回覆還沒送就停掉
    post(ready, "rs", tok, opt)
    del worker._deliver
    assert len(entries(ready)) == 1
    restart(ready)
    assert len(entries(ready)) == 1 and shares(ready) == want
    post(ready, "again", tok, opt)
    assert ready.line.texts()[-1] == inline_add.DONE and len(entries(ready)) == 1


def test_restart_keeps_said_time(ready):
    at = int(datetime(2026, 12, 19, 15, 50, tzinfo=UTC).timestamp() * 1000)     # 台北 23:50，過午夜才按
    post_events(ready.client, [cmd_event("late", "昨天 晚餐 400 奶奶 分", ts=at)])
    ready.drain()
    restore = stop_before_rerun(ready)
    ev = postback_event("rs", f"cmd=choice&id={token(ready)}&opt=not")
    ev["timestamp"] = at + 20 * 60_000
    post_events(ready.client, [ev])
    ready.drain()
    restore()
    restart(ready)
    check_one(ready, ALL4)
    assert entries(ready)[0]["occurred_on"] == "2026-12-18"


def test_restart_keeps_pinned_image(ready, fake_extractor):
    """舊的圖片卡（payload 存了選定的圖片）：重啟後還是只用那張，不回找後來傳的。"""
    upload(ready, "501")
    tok, opt, _ = ask(ready, "pick")
    pl = payload(ready, tok)
    pl.update(text="阿名付 全部分", images=["501"])
    sql(ready, "UPDATE pending_choices SET payload=? WHERE choice_id=?", (json.dumps(pl, ensure_ascii=False), tok))
    upload(ready, "502")
    restore = stop_before_rerun(ready)
    post(ready, "rs", tok, opt)
    restore()
    restart(ready)
    assert [p.name for p in fake_extractor.calls[-1]["images"]] == ["501.jpg"]
    assert linked(ready) == {"501": 1, "502": None} and "已加入" not in ready.line.texts()[-1]


@pytest.mark.parametrize("case", ["pick", "pick_maybe"])
def test_typed_answer_restart(ready, case):
    """打字回答「阿明」後重啟：同一則訊息重新排到，接著記，不當成新的一句話。"""
    tok, _, want = ask(ready, case)
    restore = stop_before_rerun(ready)
    post_events(ready.client, [cmd_event("typed", "阿明")])
    ready.drain()
    assert entries(ready) == []
    restore()
    assert restart(ready)["requeued"] == 1
    check_one(ready, want)


def test_short_sentence_rerun_is_not_an_answer(ready, fake_extractor):
    """要重跑的那句沒有數字、又很短：重跑時不能當成「回答上一題」又繞回來。"""
    upload(ready, "501")
    ready.send("晚餐 400 阿名付 全部分")
    tok = token(ready)
    sql(ready, "UPDATE pending_choices SET payload=json_set(payload, '$.text', '阿名付 全部分') WHERE choice_id=?", (tok,))
    post(ready, "p", tok, f"m{ready.member_id('阿明')}")
    assert job_state(ready, "p") == "completed" and len(entries(ready)) == 1


# ---- 重跑後又要問別的 ----

def _crash_after(monkeypatch, name: str, exc):
    """重跑時出了下一題（已提交）、結束事件前停掉一次。"""
    mod = sys.modules["app.entries.plan"]
    real = getattr(mod, name)

    def once(*a, **k):
        real(*a, **k)
        monkeypatch.setattr(mod, name, real)
        raise exc
    monkeypatch.setattr(mod, name, once)


@pytest.mark.parametrize("crash", [False, True])
def test_then_asks_currency_once(ready, monkeypatch, crash):
    tok, opt, want = ask(ready, "not", amount="$400")
    if crash:
        _crash_after(monkeypatch, "currency_choice", JobClosed("x"))
    post(ready, "rs", tok, opt)
    if crash:
        restart(ready)
    out = ready.line.texts()[-1]
    assert "幣別" in out and "已加入" not in out and entries(ready) == []
    [q] = ready.rows("SELECT * FROM pending_choices WHERE state='open'")       # 只有一張能按
    assert q["kind"] == "currency"
    post(ready, "old", tok, opt)
    assert ready.line.texts()[-1] == inline_add.DONE and entries(ready) == []
    code = json.loads(q["payload"])["options"][0][0]
    ready.send(code)                                               # 打字回答對到新的那題
    check_one(ready, want)
    press(ready, code, tok=q["choice_id"])
    assert len(entries(ready)) == 1


def test_then_asks_another_name(ready):
    ready.send("晚餐 1000 阿名付 我跟小美分")
    tok = token(ready)
    post(ready, "p", tok, f"m{ready.member_id('阿明')}")
    out = ready.line.texts()[-1]
    assert out.startswith("名單上沒有「小美」") and "已加入" not in out and entries(ready) == []
    [q] = ready.rows("SELECT * FROM pending_choices WHERE state='open'")
    assert q["kind"] == inline_add.RULE_KIND and q["choice_id"] != tok
    press(ready, "named")
    assert shares(ready) == {"Remus": 50000, "小美": 50000} and len(entries(ready)) == 1


# ---- 沒記成 ----

def test_error_reply_is_plain_and_closes(ready):
    """名單尚未確認：原樣回錯誤、題目關掉（使用者會整句重打，舊卡不能再記一次）。"""
    tok, opt, _ = ask(ready, "not")
    sql(ready, "UPDATE groups SET roster_ready=0")
    post(ready, "p", tok, opt)
    out = ready.line.texts()[-1]
    assert out.startswith("名單尚未確認") and "還沒記" not in out and "接著記這筆" not in labels(ready)
    sql(ready, "UPDATE groups SET roster_ready=1")
    post(ready, "again", tok, opt)
    assert ready.line.texts()[-1] == inline_add.DONE and entries(ready) == []


def _expired_on_restart(bot, tok, opt, eid="rs"):
    restore = stop_before_rerun(bot)
    post(bot, eid, tok, opt)
    restore()
    sql(bot, "UPDATE event_jobs SET deadline_at='2020-01-01T00:00:00Z' WHERE webhook_event_id=?", (eid,))
    n = len(bot.line.replies)
    assert restart(bot)["expired"] == 1
    assert len(bot.line.replies) == n and entries(bot) == []


@pytest.mark.parametrize("case", CASES)
def test_restart_too_long_card_works_again(ready, case):
    """停太久、按鈕事件過期（沒有回覆也沒記帳）→ 再按同一張卡照樣記一筆，不說「已經處理過了」。"""
    tok, opt, want = ask(ready, case)
    _expired_on_restart(ready, tok, opt)
    assert press(ready, opt, user="Uming", tok=tok) == inline_add.ONLY_ASKER
    data = f"cmd=choice&id={tok}&opt={opt}"
    post_events(ready.client, [postback_event("d1", data), postback_event("d2", data)])
    ready.drain()
    assert len(entries(ready)) == 1 and shares(ready) == want
    assert "已加入" not in "".join(ready.line.texts()[-2:])


def test_restart_too_long_can_change_answer(ready):
    tok, opt, _ = ask(ready, "not")
    _expired_on_restart(ready, tok, opt)
    out = press(ready, "named", tok=tok)
    assert shares(ready) == {"奶奶": 40000} and "👪 奶奶已加入" in out and len(entries(ready)) == 1


def test_restart_too_long_typed_answer(ready):
    tok, opt, want = ask(ready, "pick_maybe")
    _expired_on_restart(ready, tok, opt)
    ready.send("阿明")
    check_one(ready, want)


def test_restart_too_long_cancel_and_timeout(ready):
    tok, opt, _ = ask(ready, "not")
    _expired_on_restart(ready, tok, opt)
    assert press(ready, "cancel", tok=tok) == "好，已取消，沒有記帳"
    assert press(ready, opt, tok=tok) == "這題已經取消了"
    tok, opt, _ = ask(ready, "not")
    _expired_on_restart(ready, tok, opt, eid="rs2")
    sql(ready, "UPDATE pending_choices SET expires_at='2020-01-01T00:00:00Z' WHERE choice_id=?", (tok,))
    assert "過期" in press(ready, opt, tok=tok)
    assert entries(ready) == []


def test_restart_too_long_drops_unsent_question(ready, monkeypatch):
    """上次出了幣別題但沒送出就過期：那題當場作廢，不會再被打字回答對到（不然答完再按原本的卡會記兩筆；RD-05）。"""
    tok, opt, want = ask(ready, "not", amount="$400")
    _crash_after(monkeypatch, "currency_choice", JobClosed("x"))
    post(ready, "rs", tok, opt)
    sql(ready, "UPDATE event_jobs SET deadline_at='2020-01-01T00:00:00Z' WHERE webhook_event_id='rs'")
    [unsent] = ready.rows("SELECT choice_id FROM pending_choices WHERE kind='currency' AND state='open'")
    restart(ready)
    assert ready.rows("SELECT state FROM pending_choices WHERE choice_id=?", (unsent[0],))[0][0] == "cancelled"
    assert press(ready, "cancel", tok=tok).startswith("好，已取消")
    assert ready.rows("SELECT 1 FROM pending_choices WHERE state='open'") == [] and entries(ready) == []


@pytest.mark.parametrize("how", ["timeout", "error", "no_time"])
def test_rerun_fails_then_press_again(ready, monkeypatch, how):
    """逾時、出錯：不說「已加入」、不出〔接著記這筆〕；沒記到 → 再按那張卡照樣能記。"""
    from app.context import BudgetExceeded
    tok, opt, want = ask(ready, "not")
    mod = sys.modules["app.entries.plan"]
    worker = ready.client.app_state.worker
    n = len(ready.line.replies)
    with monkeypatch.context() as m:
        if how == "no_time":
            real, seen = worker._remaining, []
            m.setattr(worker, "_remaining", lambda job: seen.append(1) or (real(job) if len(seen) == 1 else 0))
        else:
            def boom(*a, **k):
                raise BudgetExceeded("x") if how == "timeout" else RuntimeError("x")
            m.setattr(mod, "commit_text", boom)
        post(ready, "rs", tok, opt)
    assert entries(ready) == [] and job_state(ready, "rs") != "processing"
    # 跟加人之前的行為一樣：逾時回一句；按鈕事件出錯、一開始就沒時間 → 不回覆
    assert ready.line.texts()[n:] == (["處理逾時，請稍後再試"] if how == "timeout" else [])
    post(ready, "again", tok, opt)
    check_one(ready, want)


# ---- 連按、重送、別人按、過期、取消 ----

@pytest.mark.parametrize("case", CASES)
def test_double_press_and_redelivery(ready, case):
    tok, opt, want = ask(ready, case)
    data = f"cmd=choice&id={tok}&opt={opt}"
    post_events(ready.client, [postback_event("d1", data), postback_event("d2", data)])
    ready.drain()
    n = len(ready.line.replies)
    post_events(ready.client, [postback_event("d1", data)])
    ready.drain()
    assert len(entries(ready)) == 1 and shares(ready) == want
    assert len(ready.line.replies) == n                            # 重送的事件不再處理
    out = ready.line.texts()[-2:]                                  # 等模型的那筆比較晚回：兩則的先後不一定
    assert out.count(inline_add.DONE) == 1 and "已加入" not in "".join(out)


@pytest.mark.parametrize("opt2", ["same", "cancel"])
def test_press_while_still_recording(ready, opt2):
    """第一次按下還在處理（等模型、或等重啟後重新排到）：別人按、再按一次、按取消都不會記第二筆，也不會弄丟第一筆。"""
    tok, opt, want = ask(ready, "pick")
    restore = stop_before_rerun(ready)
    post(ready, "rs", tok, opt)
    restore()
    assert press(ready, opt, user="Uming", tok=tok) == inline_add.ONLY_ASKER
    assert press(ready, opt if opt2 == "same" else "cancel", tok=tok) == inline_add.DONE
    assert entries(ready) == []
    restart(ready)
    check_one(ready, want)


def test_typed_cancel_while_still_recording(ready, fake_extractor):
    """第一次按下還在處理時打「取消」：題目已經答過了，不當成在回答它。"""
    tok, opt, want = ask(ready, "pick")
    restore = stop_before_rerun(ready)
    post(ready, "rs", tok, opt)
    restore()
    fake_extractor.text_results = [intent("chat")]
    assert ready.send("取消") != inline_add.DONE
    restart(ready)
    check_one(ready, want)


@pytest.mark.parametrize("state,back", [("queued", False), ("processing", False), ("expired", True), ("failed", True)])
def test_card_reopens_only_after_event_ended(ready, state, back):
    tok, opt, _ = ask(ready, "not")
    restore = stop_before_rerun(ready)
    post(ready, "rs", tok, opt)
    restore()
    sql(ready, "UPDATE event_jobs SET state=? WHERE webhook_event_id='rs'", (state,))
    with ready.db() as conn:
        row = conn.execute("SELECT * FROM pending_choices WHERE choice_id=?", (tok,)).fetchone()
        assert (inline_add.reopened(conn, row) is not row) is back


def test_other_question_meanwhile_does_not_lose_this(ready):
    """第一次按下還在處理時，同一個人另一句話出了題：兩筆各記各的。"""
    tok, opt, want = ask(ready, "pick")
    restore = stop_before_rerun(ready)
    post(ready, "rs", tok, opt)
    restore()
    ready.send("午餐 $80 全部分")
    q = token(ready, kind="currency")
    assert q is not None
    restart(ready)
    assert len(entries(ready)) == 1 and shares(ready) == want
    assert ready.rows("SELECT 1 FROM pending_choices WHERE choice_id=? AND state='open'", (q,))


def test_new_question_retires_failed_card(ready):
    """沒記到的卡（事件已結束）照舊被同一個人的新題取代。"""
    tok, opt, _ = ask(ready, "not")
    _expired_on_restart(ready, tok, opt)
    ready.send("晚餐 $400 全部分")
    assert press(ready, opt, tok=tok) == "這題已經取消了" and entries(ready) == []


@pytest.mark.parametrize("case", CASES)
def test_others_expired_cancel(ready, case):
    tok, opt, _ = ask(ready, case)
    for user in ("Uming", ADMIN):
        assert press(ready, opt, user=user, tok=tok) == inline_add.ONLY_ASKER
    sql(ready, "UPDATE pending_choices SET expires_at='2020-01-01T00:00:00Z' WHERE choice_id=?", (tok,))
    assert "過期" in press(ready, opt, tok=tok)
    sql(ready, "UPDATE pending_choices SET expires_at='2999-01-01T00:00:00Z' WHERE choice_id=?", (tok,))
    assert press(ready, "cancel", tok=tok) == "好，已取消，沒有記帳"
    assert press(ready, opt, tok=tok) == "這題已經取消了"
    assert entries(ready) == []


def test_typed_answer_quoting_entry_card(ready, fake_extractor):
    """打字回答時引用著別筆的記帳卡：記的是題目那句，不是改引用的那筆。"""
    ready.send("午餐 80 全部分")
    ask(ready, "pick")
    with ready.db() as conn:
        conn.execute("INSERT INTO bot_messages (group_id, message_id, seq_no, at) VALUES (?, 'card1', 1, "
                     "'2026-12-23T00:00:00Z')", (GROUP,))
    n = len(fake_extractor.text_calls)
    ready.send("阿明", quoted="card1")
    assert [c.get("quoted_entry") for c in fake_extractor.text_calls[n:]] == [None]   # 沒去問「是不是要改這筆」
    assert [e["amount_minor"] for e in entries(ready)] == [8000, 40000]


@pytest.mark.parametrize("result,closed", [
    ({"seq_nos": [1]}, True), ({"command": "repay", "seq_no": 1}, True), ({"clarify": "x"}, True),
    ({"command": "repay"}, False), ({"command": "edit", "seq_no": 1}, False), ({}, False), (None, False),
    ({"seq_nos": [1], "error": "x"}, False)])
def test_joined_card_closes_only_when_recorded(ready, result, closed):
    """有加人的「接著記這筆」：入帳、登記了還款、又問一句才關；沒記到就留著可以再按。"""
    with ready.db() as conn:
        assert resume_settled(conn, SimpleNamespace(resume="t", event_id="e"), result) is closed
