"""RD-07（ISS-0038）：長按回覆機器人的提問之後，不論何時重啟，要記的那筆剛好記一次；
沒記到（過期、逾時、出錯）→ 題目留著，可以再回覆一次。

名單（ready）：Remus(Uuser1) 阿明(Uming) 小王(Uwang) 阿傑(Ujie)，已確認。
"""

from __future__ import annotations

import json
import sys

import pytest

from app import clarify
from app import context as context_mod
from app import intent as intent_mod
from app.context import BudgetExceeded, JobClosed
from app.extractor import ExtractorError
from app.worker.events import TIMEOUT_TEXT
from tests.conftest import GROUP, cmd_event, intent, post_events, text_event

from .test_clarify import clarify_rows, cmd, expenses, last_id, opt
from .test_flex import postback_event
from .test_rule_card_press_restart import job_state, restart
from .test_vm_add import shares, sql
from .test_vm_inline_add_rule import ready, settings  # noqa: F401

ALL4 = {n: 7500 for n in ("Remus", "阿明", "小王", "阿傑")}
DINNER = intent(amount="300", description="晚餐")


def with_options(*opts) -> dict:
    return {**intent(amount="300", description="晚餐", clarify="哪些人分？"), "options": list(opts)}


TWO = with_options(opt("我跟阿明", amount="300", participants=["m1", "m2"]),
                   opt("我跟小王", amount="300", participants=["m1", "m3"]))
# 出口 →（回答, 模型的理解, 回覆裡有的字, 記幾筆, 留下幾則新的提問）
EXITS = {
    "record": ("300", DINNER, "#1", 1, 0),
    "currency": ("$300", DINNER, "哪個幣別", 0, 0),
    "foreign": ("300 墨幣", {**DINNER, "currency": "MXN"}, "不在支援清單", 0, 0),
    "ask_text": ("300", intent(amount="300", clarify="是哪一餐？"), "是哪一餐？", 0, 1),
    "ask_card": ("300", TWO, "哪些人分？", 0, 1),
    "guardrail": ("300 MYR 5 USD", DINNER, "請分開記", 0, 0),
    "repay": ("300", intent("repay", amount="300", payer="m1", participants=["m2"]), "登記還款", 0, 0),
    "command": ("成員", cmd("成員"), "阿明", 0, 0),
    "command_write": ("別名 R", cmd("別名", "R"), "Remus 的別名：R", 0, 0),
    "command_card": ("別名 R 再看結算", {**cmd("結算"), "commands": [{"name": n, "args": a} for n, a in
                                                                     (("別名", "R"), ("結算", None))]}, "執行", 0, 0),
    "command_settle": ("結算", cmd("結算", "台幣"), "結清", 0, 0),
    "command_fx": ("匯率", cmd("匯率"), "兆豐匯率", 0, 0),
    "fx": ("匯率多少", intent("fx_quote"), "兆豐匯率", 0, 0),
    "settle": ("誰要給誰", intent("settle"), "結清", 0, 0),
    "chat": ("謝謝", intent("chat"), "只負責記帳", 0, 0),
}


def question(bot, fx) -> str:
    """「晚餐 全部分」→ 問金額 → 那則提問的訊息編號。"""
    fx.text_results = [intent(description="晚餐")]
    bot.send("晚餐 全部分")
    assert len(clarify_rows(bot)) == 1
    return last_id(bot)


def event(eid, text, qid, at=False, user="Uuser1") -> dict:
    if at:
        return cmd_event(eid, text, user=user, quoted=qid)
    ev = text_event(eid, text, user=user)
    ev["message"]["quotedMessageId"] = qid
    return ev


def reply(bot, eid, text, qid, **kw):
    post_events(bot.client, [event(eid, text, qid, **kw)])
    bot.drain()


def stop(bot, monkeypatch, where: str):
    """held＝佔住題目之後、照理解做之前停掉；end＝要結束事件的那個交易停掉（沒提交） → 回傳「恢復」。"""
    worker = bot.client.app_state.worker

    def boom(*a, **k):
        raise JobClosed("x")
    if where == "held":
        async def crash(*a, **k):
            boom()
        worker._dispatch_ti = crash
        return lambda: delattr(worker, "_dispatch_ti")
    real = context_mod.finish_job
    monkeypatch.setattr(context_mod, "finish_job", boom)
    return lambda: monkeypatch.setattr(context_mod, "finish_job", real)


def expire(bot, eid):
    sql(bot, "UPDATE event_jobs SET deadline_at='2020-01-01T00:00:00Z' WHERE webhook_event_id=?", (eid,))


def open_choices(bot) -> list:
    return bot.rows("SELECT * FROM pending_choices WHERE state='open'")


def held_row(bot, qid) -> dict:
    [row] = bot.rows("SELECT payload FROM clarify_messages WHERE message_id=?", (qid,))
    return json.loads(row[0])


def check_exit(bot, name: str, qid: str):
    _, _, said, count, asks = EXITS[name]
    assert said in bot.line.texts()[-1] and len(expenses(bot)) == count
    rows = clarify_rows(bot)
    assert len(rows) == asks and qid not in {r["message_id"] for r in rows}
    assert len(open_choices(bot)) == (name in ("currency", "foreign", "ask_card", "repay", "command_card"))


# ---- 重啟：每個出口 ----

@pytest.mark.parametrize("name", EXITS)
def test_exit_without_restart(ready, fake_extractor, name):  # noqa: F811
    """沒重啟：每個出口都跟結束事件一起關題，再回覆同一題不理。"""
    qid = question(ready, fake_extractor)
    text, understood, *_ = EXITS[name]
    fake_extractor.text_results = [understood, DINNER]
    reply(ready, "A1", text, qid)
    assert job_state(ready, "A1") == "completed"
    check_exit(ready, name, qid)
    n = len(ready.line.replies)
    reply(ready, "A2", "300", qid)
    assert len(ready.line.replies) == n
    check_exit(ready, name, qid)


@pytest.mark.parametrize("at", [False, True], ids=["plain", "mention"])
@pytest.mark.parametrize("where", ["held", "end"])
@pytest.mark.parametrize("name", EXITS)
def test_restart_each_exit(ready, fake_extractor, monkeypatch, name, where, at):  # noqa: F811
    qid = question(ready, fake_extractor)
    text, understood, *_ = EXITS[name]
    fake_extractor.text_results = [understood, understood, DINNER]
    n = len(ready.line.replies)
    restore = stop(ready, monkeypatch, where)
    reply(ready, "A1", text, qid, at=at)
    assert job_state(ready, "A1") == "processing" and expenses(ready) == [] and len(ready.line.replies) == n
    assert held_row(ready, qid)[clarify.BY_EVENT] == "A1"
    restore()
    assert restart(ready)["requeued"] == 1
    assert len(ready.line.replies) == n + 1
    check_exit(ready, name, qid)
    reply(ready, "A1", text, qid, at=at)                            # LINE 重送同一事件
    reply(ready, "A2", "300", qid)                                  # 記好之後又回覆同一題
    assert len(ready.line.replies) == n + 1
    check_exit(ready, name, qid)


@pytest.mark.parametrize("where", ["held", "end"])
@pytest.mark.parametrize("name", EXITS)
def test_expired_then_answer_again(ready, fake_extractor, monkeypatch, name, where):  # noqa: F811
    """停太久、事件過期（沒記到）→ 題目留著，再回覆一次照常。"""
    qid = question(ready, fake_extractor)
    text, understood, *_ = EXITS[name]
    fake_extractor.text_results = [understood, understood]
    restore = stop(ready, monkeypatch, where)
    reply(ready, "A1", text, qid)
    restore()
    expire(ready, "A1")
    assert restart(ready)["expired"] == 1
    assert expenses(ready) == [] and open_choices(ready) == [] and len(clarify_rows(ready)) == 1
    reply(ready, "A2", text, qid)
    check_exit(ready, name, qid)


@pytest.mark.parametrize("at", [False, True], ids=["plain", "mention"])
def test_restart_while_waiting_model(ready, fake_extractor, at):  # noqa: F811
    qid = question(ready, fake_extractor)
    worker = ready.client.app_state.worker

    async def crash(*a, **k):
        return None
    worker._run_followup = crash
    fake_extractor.text_results = [DINNER]
    reply(ready, "A1", "300", qid, at=at)
    del worker._run_followup
    restart(ready)
    assert len(expenses(ready)) == 1 and shares(ready) == ALL4 and clarify_rows(ready) == []


def test_restart_after_record_before_reply(ready, fake_extractor):  # noqa: F811
    """帳寫好了、回覆還沒送就停掉：不再記。"""
    qid = question(ready, fake_extractor)
    worker = ready.client.app_state.worker

    async def crash(*a, **k):
        return None
    worker._deliver = crash
    fake_extractor.text_results = [DINNER, DINNER]
    reply(ready, "A1", "300", qid)
    del worker._deliver
    restart(ready)
    reply(ready, "A2", "300", qid)
    assert len(expenses(ready)) == 1 and clarify_rows(ready) == []


@pytest.mark.parametrize("where", ["held", "end"])
def test_restart_in_second_round(ready, fake_extractor, monkeypatch, where):  # noqa: F811
    """第二輪追問：第一輪的題目已經關了，第二輪的回答重啟後接著記，問答紀錄不變。"""
    q1 = question(ready, fake_extractor)
    fake_extractor.text_results = [intent(amount="300", clarify="是哪一餐？"), DINNER, DINNER, DINNER]
    reply(ready, "A1", "300", q1)
    q2 = last_id(ready)
    restore = stop(ready, monkeypatch, where)
    reply(ready, "A2", "晚餐", q2)
    restore()
    restart(ready)
    assert [f["a"] for f in fake_extractor.text_calls[-1]["followup"]] == ["300", "晚餐"]
    reply(ready, "A3", "300", q1)
    reply(ready, "A4", "晚餐", q2)
    assert len(expenses(ready)) == 1 and shares(ready) == ALL4 and clarify_rows(ready) == []


def test_restart_when_giving_up(ready, fake_extractor, monkeypatch):  # noqa: F811
    """追問用完（請整句重打）：重啟後照樣回那句，題目關掉。"""
    vague = intent(amount="300", clarify="是哪一餐？")
    qid = question(ready, fake_extractor)
    fake_extractor.text_results = [vague, vague, vague]
    reply(ready, "A1", "300", qid)
    restore = stop(ready, monkeypatch, "end")
    reply(ready, "A2", "不知道", last_id(ready))
    restore()
    restart(ready)
    assert ready.line.texts()[-1] == intent_mod.RETYPE and clarify_rows(ready) == [] and expenses(ready) == []


# ---- 沒記到：題目留著 ----

def test_model_failure_and_unregistered_keep_question(ready, fake_extractor):  # noqa: F811
    """模型失敗、沒登記：還沒佔住題目 → 留著，之後再回覆照樣記。"""
    qid = question(ready, fake_extractor)
    fake_extractor.text_results = [ExtractorError("timeout")]
    reply(ready, "A1", "300", qid)
    assert ready.line.texts()[-1] == intent_mod.BUSY_FOLLOWUP and clarify.BY_EVENT not in held_row(ready, qid)
    sql(ready, "UPDATE members SET active=0 WHERE nickname='Remus'")
    reply(ready, "A2", "300", qid)
    assert clarify.BY_EVENT not in held_row(ready, qid)
    sql(ready, "UPDATE members SET active=1 WHERE nickname='Remus'")
    fake_extractor.text_results = [DINNER]
    reply(ready, "A3", "300", qid)
    assert len(expenses(ready)) == 1 and clarify_rows(ready) == []


def test_slot_full_keeps_question(ready, fake_extractor, monkeypatch):  # noqa: F811
    qid = question(ready, fake_extractor)
    worker = ready.client.app_state.worker
    with monkeypatch.context() as m:
        m.setattr(worker, "_reserve_slot", lambda *a, **k: False)
        reply(ready, "A1", "300", qid)
    assert ready.line.texts()[-1] == intent_mod.BUSY_FOLLOWUP and len(clarify_rows(ready)) == 1


def test_model_fails_after_restart(ready, fake_extractor, monkeypatch):  # noqa: F811
    """重跑時模型剛好連不上：上次沒送出的幣別題已經作廢，題目留著，再回覆只記一筆。"""
    qid = question(ready, fake_extractor)
    fake_extractor.text_results = [DINNER, ExtractorError("timeout"), DINNER]
    restore = stop(ready, monkeypatch, "end")
    reply(ready, "A1", "$300", qid)
    assert len(open_choices(ready)) == 1
    restore()
    restart(ready)
    assert ready.line.texts()[-1] == intent_mod.BUSY_FOLLOWUP and open_choices(ready) == []
    reply(ready, "A2", "300 MYR", qid)
    assert len(expenses(ready)) == 1 and clarify_rows(ready) == []


@pytest.mark.parametrize("how", ["timeout", "error"])
@pytest.mark.parametrize("text", ["300", "$300"])
def test_fails_after_hold_then_answer_again(ready, fake_extractor, monkeypatch, how, text):  # noqa: F811
    """佔到題目之後逾時、出錯：題目留著，沒送出的幣別題作廢，再回覆一次剛好一筆。"""
    qid = question(ready, fake_extractor)
    fake_extractor.text_results = [DINNER, DINNER]

    def boom(*a, **k):
        raise BudgetExceeded("x") if how == "timeout" else RuntimeError("x")
    with monkeypatch.context() as m:
        m.setattr(context_mod, "finish_job", boom)
        reply(ready, "A1", text, qid, at=True)
    assert job_state(ready, "A1") == ("expired" if how == "timeout" else "failed")
    assert ready.line.texts()[-1] == (TIMEOUT_TEXT if how == "timeout" else "處理失敗，請稍後再試")
    assert expenses(ready) == [] and open_choices(ready) == []
    reply(ready, "A2", "300 MYR", qid)
    assert len(expenses(ready)) == 1 and clarify_rows(ready) == []


# ---- 出了幣別題還沒送出就停 ----

def unsent(bot, fx, monkeypatch) -> tuple[str, str]:
    """回答「$300」→ 出了幣別題、結束事件前停掉 →（提問的訊息編號, 幣別題編號）。"""
    qid = question(bot, fx)
    fx.text_results = [DINNER]
    restore = stop(bot, monkeypatch, "end")
    reply(bot, "A1", "$300", qid)
    restore()
    [q] = open_choices(bot)
    assert q["kind"] == "currency" and held_row(bot, qid)[clarify.NEXT_CHOICE] == q["choice_id"]
    return qid, q["choice_id"]


def typed(bot, eid, text):
    """直接打字（不引用）；不等 A1 重跑：只處理這一則。"""
    sql(bot, "UPDATE event_jobs SET state='processing' WHERE webhook_event_id='A1'")
    post_events(bot.client, [cmd_event(eid, text)])
    bot.drain()


def test_unsent_question_replaced_on_restart(ready, fake_extractor, monkeypatch):  # noqa: F811
    qid, old = unsent(ready, fake_extractor, monkeypatch)
    fake_extractor.text_results = [DINNER]
    restart(ready)
    [q] = open_choices(ready)
    assert q["choice_id"] != old and clarify_rows(ready) == []
    assert ready.press(f"cmd=choice&id={old}&opt=MYR") == "這題已經取消了"
    ready.send("MYR")
    ready.press(f"cmd=choice&id={q['choice_id']}&opt=MYR")
    assert len(expenses(ready)) == 1 and shares(ready) == ALL4


def test_unsent_question_dropped_before_model(ready, fake_extractor, monkeypatch):  # noqa: F811
    """重跑一開始（問模型之前）就作廢：等模型時打「MYR」不會答到它，這筆照樣只有一筆。"""
    qid, old = unsent(ready, fake_extractor, monkeypatch)
    worker = ready.client.app_state.worker

    async def crash(*a, **k):
        return None
    worker._run_followup = crash
    restart(ready)
    del worker._run_followup
    assert open_choices(ready) == [] and clarify.NEXT_CHOICE not in held_row(ready, qid)
    fake_extractor.text_results = [intent("chat")]
    typed(ready, "T1", "MYR")
    assert expenses(ready) == []
    fake_extractor.text_results = [DINNER]
    restart(ready)
    ready.send("MYR")
    assert len(expenses(ready)) == 1


@pytest.mark.parametrize("again", ["rerun", "expired"])
def test_unsent_question_already_answered(ready, fake_extractor, monkeypatch, again):  # noqa: F811
    """沒送出的幣別題剛好被打字答掉（已經記了一筆）→ 重跑、或過期後再回覆，都不再記，題目關掉。"""
    qid, old = unsent(ready, fake_extractor, monkeypatch)
    typed(ready, "T1", "MYR")
    assert len(expenses(ready)) == 1
    n = len(ready.line.replies)
    fake_extractor.text_results = [DINNER]
    if again == "expired":
        expire(ready, "A1")
    restart(ready)
    reply(ready, "A2", "300", qid)
    assert len(expenses(ready)) == 1 and clarify_rows(ready) == [] and len(ready.line.replies) == n
    assert job_state(ready, "A2") == "completed" and len(fake_extractor.text_results) == 1     # 沒有再問模型


@pytest.mark.parametrize("state, count", [("queued", 1), ("processing", 1), ("failed", 0)])
def test_other_event_leaves_next_question_alone(ready, fake_extractor, monkeypatch, state, count):  # noqa: F811
    """別的事件還在答這題（處理中、排隊中）→ 不動它的下一題、也佔不到；它結束了才能清掉、接手。"""
    qid, old = unsent(ready, fake_extractor, monkeypatch)
    sql(ready, "UPDATE event_jobs SET state=? WHERE webhook_event_id='A1'", (state,))
    with ready.db() as conn:
        assert clarify.drop_next(conn, GROUP, qid, "A2")
        conn.commit()
        assert len(open_choices(ready)) == count
        assert clarify.hold(conn, GROUP, qid, "A2") is (count == 0)
        conn.commit()
    assert held_row(ready, qid)[clarify.BY_EVENT] == ("A1" if count else "A2")


def test_taken_over_after_next_question_answered(ready, fake_extractor, monkeypatch):  # noqa: F811
    """A2 等模型的時候，A1 出的幣別題被答掉、A1 才出錯結束 → A2 佔題時再看一次，不記第二筆。"""
    qid, old = unsent(ready, fake_extractor, monkeypatch)
    worker = ready.client.app_state.worker
    real = worker._hold_clarify

    def late(ctx, message_id):
        sql(ready, "UPDATE pending_choices SET state='done' WHERE choice_id=?", (old,))
        sql(ready, "UPDATE event_jobs SET state='failed' WHERE webhook_event_id='A1'")
        return real(ctx, message_id)
    monkeypatch.setattr(worker, "_hold_clarify", late)
    fake_extractor.text_results = [DINNER]
    reply(ready, "A2", "300", qid)
    assert expenses(ready) == [] and clarify_rows(ready) == [] and job_state(ready, "A2") == "completed"


def test_finish_job_drops_only_its_own(ready, fake_extractor, monkeypatch):  # noqa: F811
    """作廢只限同一個群組、這個事件、沒做完就結束的。"""
    from app.db import finish_job
    qid, old = unsent(ready, fake_extractor, monkeypatch)
    row = ready.rows("SELECT * FROM event_jobs WHERE webhook_event_id='A1'")[0]
    for eid, gid, state in (("X1", GROUP, "failed"), ("X2", "Gother", "failed"), ("A1", GROUP, "completed")):
        with ready.db() as conn:
            conn.execute("INSERT OR IGNORE INTO groups (group_id, created_at) VALUES ('Gother','t')")
            if eid != "A1":
                conn.execute("INSERT INTO event_jobs (webhook_event_id, group_id, event_type, payload_json, event_at, "
                             "first_received_at, state, updated_at) VALUES (?,?,'message.text','{}',?,?,'processing',?)",
                             (eid, gid, row["event_at"], row["event_at"], row["event_at"]))
            if eid == "X2":                                          # 別的群組的事件：編號對得上也不動
                conn.execute("UPDATE clarify_messages SET payload=json_set(payload, '$.by_event', 'X2')")
            if eid == "A1":
                conn.execute("UPDATE clarify_messages SET payload=json_set(payload, '$.by_event', 'A1')")
            finish_job(conn, eid, state, None)
            conn.commit()
        assert len(open_choices(ready)) == 1, eid


# ---- 連回兩次、兩人同時 ----

def test_two_answers_at_once(ready, fake_extractor):  # noqa: F811
    qid = question(ready, fake_extractor)
    fake_extractor.text_results = [DINNER, DINNER]
    n = len(ready.line.replies)
    post_events(ready.client, [event("A1", "300", qid), event("A2", "300", qid)])
    ready.drain()
    assert len(expenses(ready)) == 1 and len(ready.line.replies) == n + 1 and clarify_rows(ready) == []


@pytest.mark.parametrize("where", ["held", "end"])
def test_two_answers_at_once_restart(ready, fake_extractor, monkeypatch, where):  # noqa: F811
    """兩則都在處理時重啟：一則佔住、一則還在等模型 → 重跑後剛好一筆。"""
    qid = question(ready, fake_extractor)
    fake_extractor.text_results = [DINNER] * 4
    restore = stop(ready, monkeypatch, where)
    post_events(ready.client, [event("A1", "300", qid), event("A2", "300", qid)])
    ready.drain()
    sql(ready, "UPDATE event_jobs SET state='processing' WHERE webhook_event_id IN ('A1','A2')")
    restore()
    assert restart(ready)["requeued"] == 2
    assert len(expenses(ready)) == 1 and clarify_rows(ready) == []


def test_answer_again_while_first_is_held(ready, fake_extractor, monkeypatch):  # noqa: F811
    """第一則佔住、還沒做完，第二則回來了 → 不記也不回；重啟後第一則剛好一筆。"""
    qid = question(ready, fake_extractor)
    fake_extractor.text_results = [DINNER] * 3
    restore = stop(ready, monkeypatch, "held")
    reply(ready, "A1", "300", qid)
    restore()
    reply(ready, "A2", "300", qid)
    assert expenses(ready) == [] and job_state(ready, "A2") == "completed"
    restart(ready)
    assert len(expenses(ready)) == 1 and clarify_rows(ready) == []


def test_two_people_at_once_restart(ready, fake_extractor, monkeypatch):  # noqa: F811
    """別人同時回覆：不算回答（照舊不理），原發話者那則重啟後剛好一筆。"""
    qid = question(ready, fake_extractor)
    fake_extractor.text_results = [DINNER, DINNER]
    restore = stop(ready, monkeypatch, "held")
    post_events(ready.client, [event("B1", "500", qid, user="Uming"), event("A1", "300", qid)])
    ready.drain()
    restore()
    restart(ready)
    reply(ready, "B2", "500", qid, user="Uming")
    [e] = expenses(ready)
    assert e["amount_minor"] == 30000 and e["payer_member_id"] == ready.member_id("Remus")


# ---- 按鈕與長按同時來 ----

def card(bot, fx) -> tuple[str, str]:
    """有按鈕、也能長按回覆的提問卡 →（訊息編號, 題目編號）。"""
    fx.text_results = [TWO]
    bot.send("晚餐 300 兩個人分")
    return last_id(bot), bot.choice_token(kind="ask")


@pytest.mark.parametrize("first", ["button", "answer"])
def test_button_and_answer_at_once(ready, fake_extractor, first):  # noqa: F811
    qid, tok = card(ready, fake_extractor)
    fake_extractor.text_results = [DINNER]
    evs = [postback_event("P1", f"cmd=choice&id={tok}&opt=o1"), event("A1", "全部分", qid)]
    post_events(ready.client, evs if first == "button" else evs[::-1])
    ready.drain()
    assert len(expenses(ready)) == 1 and clarify_rows(ready) == [] and open_choices(ready) == []


def test_button_while_answer_is_held(ready, fake_extractor, monkeypatch):  # noqa: F811
    """長按佔住之後按鈕作廢；停掉期間按也不記，重啟後照長按的記一筆。"""
    qid, tok = card(ready, fake_extractor)
    fake_extractor.text_results = [DINNER, DINNER]
    restore = stop(ready, monkeypatch, "held")
    reply(ready, "A1", "全部分", qid)
    restore()
    assert ready.press(f"cmd=choice&id={tok}&opt=o1") == "這題已經取消了" and expenses(ready) == []
    restart(ready)
    assert len(expenses(ready)) == 1 and shares(ready) == ALL4
    assert ready.press(f"cmd=choice&id={tok}&opt=o1") == "這題已經取消了" and len(expenses(ready)) == 1


def test_answer_while_button_is_running(ready, fake_extractor):  # noqa: F811
    """按鈕先按、還沒記好就停掉：長按回覆不算數，重啟後照按鈕記一筆。"""
    qid, tok = card(ready, fake_extractor)
    worker = ready.client.app_state.worker

    async def crash(*a, **k):
        return None
    worker._run_resolved = crash
    post_events(ready.client, [postback_event("P1", f"cmd=choice&id={tok}&opt=o1")])
    ready.drain()
    del worker._run_resolved
    reply(ready, "A1", "全部分", qid)
    assert expenses(ready) == []
    restart(ready)
    assert len(expenses(ready)) == 1 and shares(ready) == {"Remus": 15000, "阿明": 15000}


# ---- 收據分攤提問：走另一條路，不受影響 ----

def test_receipt_question_untouched(ready, fake_extractor, monkeypatch):  # noqa: F811
    """長按回覆收據分攤提問卡：不佔題；寫入前停掉，重啟後剛好一筆。"""
    from .test_quote_receipt_split import NONE_LEFT, portion
    from .test_receipt_ask_card import follow, mismatch
    mismatch(ready, fake_extractor)
    qid = last_id(ready)
    fake_extractor.followup_results = [follow(portion("230", "m1"), portion("150", "m2"), rest_=NONE_LEFT)] * 2
    mod = sys.modules["app.entries.commit"]
    real = mod.close_job

    def boom(*a, **k):
        raise JobClosed("x")
    monkeypatch.setattr(mod, "close_job", boom)
    reply(ready, "A1", "M 改 150", qid)
    monkeypatch.setattr(mod, "close_job", real)
    assert expenses(ready) == [] and clarify.BY_EVENT not in held_row(ready, qid)
    restart(ready)
    assert len(expenses(ready)) == 1
