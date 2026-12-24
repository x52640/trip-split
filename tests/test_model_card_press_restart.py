"""RD-05（ISS-0036）：模型出的卡（提問的答案、傳圖後直接打字、語義不明的選項）按下或打字回答之後，
不論何時重啟，要記的那筆剛好記一次、別名剛好設好；沒重啟時的回覆跟原本一樣。

名單（ready）：m1 Remus(Uuser1) m2 阿明(Uming) m3 小王(Uwang) m4 阿傑(Ujie)，已確認。
"""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime

import pytest

from app import inline_add, learn
from app.context import BudgetExceeded, JobClosed
from tests.conftest import ADMIN, cmd_event, intent, post_events, receipt, result

from .test_clarify import opt
from .test_custom_split import custom
from .test_flex import postback_event
from .test_learning import opt as raw_opt
from .test_learning import unclear
from .test_quote_receipt_split import NONE_LEFT, portion
from .test_rule_card_press_restart import job_state, post, restart
from .test_text_after_image import OWNER
from .test_vm_add import shares, sql
from .test_vm_inline_add_rule import MIN, T0, entries, labels, linked, payload, ready, settings, upload  # noqa: F401

DONE = "這題已經處理過了"
CASES = ["ask", "confirm", "text", "receipt", "alias"]
KINDS = {"ask": "ask", "confirm": "ask", "text": "recent_receipt", "receipt": "recent_receipt", "alias": "options"}
OPTS = {"ask": "o2", "confirm": "o1", "text": "text", "receipt": "receipt", "alias": "o1"}
TYPED = {"ask": "晚餐", "alias": "設別名 R"}                     # 打字回答（打按鈕上的字）；有數字的、傳圖的卡只能按
ALL4 = {n: 120000 for n in ("Remus", "阿明", "小王", "阿傑")}
WANT = {"ask": {"Remus": 15000, "阿明": 15000}, "confirm": ALL4, "text": {"Remus": 23000, "阿明": 16000},
        "receipt": {"Remus": 23000, "阿明": 16000}, "alias": None}


def ask(bot, fx, case: str, ts=T0 + MIN) -> str:
    """出卡 → 題目編號。"""
    if case == "ask":
        r = intent(amount="300", clarify="這筆是午餐還是晚餐？")
        r["options"] = [opt("午餐", amount="300", description="午餐", participants=["m1", "m2"]),
                        opt("晚餐", amount="300", description="晚餐", participants=["m1", "m2"])]
        text = "300 我跟阿明分"
    elif case == "confirm":
        r, text = intent(amount="4800", description="包廂費"), "4800 包廂費 全部分"
    elif case == "alias":
        r = unclear(raw_opt("設別名 R", intent="command", commands=[{"name": "別名", "args": "R"}]),
                    raw_opt("看結算", intent="settle"))
        text = "R 是我"
    else:
        upload(bot, "501", ts=ts - MIN)
        r, text = OWNER, "R 230 M 160"
        fx.results = [result(receipt(total="390.00"), portions=[portion("230", "m1"), portion("160", "m2")],
                             rest=NONE_LEFT)]
    fx.text_results = [r]
    bot.send(text, ts=ts)
    tok = bot.choice_token(kind=KINDS[case])
    assert tok is not None, bot.line.texts()[-1]
    return tok


def aliases(bot) -> list[str]:
    return json.loads(bot.rows("SELECT aliases FROM members WHERE nickname='Remus'")[0][0] or "[]")


def nothing(bot) -> bool:
    return entries(bot) == [] and aliases(bot) == []


def check_one(bot, case: str):
    out = bot.line.texts()[-1]
    assert "已加入" not in out and "已經處理過了" not in out and "還沒記" not in out
    assert "接著記這筆" not in labels(bot)
    assert bot.rows("SELECT 1 FROM pending_choices WHERE state='open'") == []
    if case == "alias":
        assert aliases(bot) == ["R"] and entries(bot) == []
        assert bot.rows("SELECT phrase_norm, hits FROM learned_phrases")[0][:] == ("r是我", 1)
        return
    [e] = entries(bot)
    assert shares(bot) == WANT[case] and e["payer_member_id"] == bot.member_id("Remus")
    if case in ("text", "receipt"):
        assert linked(bot) == {"501": 1 if case == "receipt" else None}


def stop(bot, monkeypatch, where: str):
    """before＝關題後、接著做之前停掉；after＝模型／讀圖回來、寫入之前停掉一次 → 回傳「恢復」。"""
    if where == "before":
        worker = bot.client.app_state.worker

        async def crash(*a, **k):
            return None
        worker._run_resolved = worker._run_use_receipt = crash

        def restore():
            del worker._run_resolved, worker._run_use_receipt
        return restore

    def boom(*a, **k):
        raise JobClosed("x")
    real = [(sys.modules["app.intent"], "commit"), (sys.modules["app.entries"], "commit_extraction_safe")]
    old = [getattr(m, n) for m, n in real]
    for m, n in real:
        monkeypatch.setattr(m, n, boom)

    def restore():
        for (m, n), f in zip(real, old):
            monkeypatch.setattr(m, n, f)
    return restore


def again(fx):
    """讀圖再讀一次（重啟前那次的結果已經用掉）。"""
    fx.results = [result(receipt(total="390.00"), portions=[portion("230", "m1"), portion("160", "m2")], rest=NONE_LEFT)]


# ---- 重啟 ----

@pytest.mark.parametrize("where", ["before", "after"])
@pytest.mark.parametrize("case", CASES)
def test_restart_records_once(ready, fake_extractor, monkeypatch, case, where):
    tok = ask(ready, fake_extractor, case)
    restore = stop(ready, monkeypatch, where)
    post(ready, "rs", tok, OPTS[case])
    assert nothing(ready) and job_state(ready, "rs") == "processing"
    restore()
    again(fake_extractor)
    calls = len(fake_extractor.text_calls)
    assert restart(ready)["requeued"] == 1
    check_one(ready, case)
    assert len(fake_extractor.text_calls) == calls                 # 不再問文字模型
    n = len(ready.line.replies)
    post(ready, "rs", tok, OPTS[case])                             # 重送同一事件
    assert len(ready.line.replies) == n
    post(ready, "more", tok, OPTS[case])                           # 記好之後再按舊卡
    assert ready.line.texts()[-1] == DONE and len(entries(ready)) == (0 if case == "alias" else 1)


@pytest.mark.parametrize("case", CASES)
def test_same_reply_with_or_without_restart(ready, fake_extractor, monkeypatch, case):
    tok = ask(ready, fake_extractor, case)
    post(ready, "p", tok, OPTS[case])
    check_one(ready, case)
    plain = ready.line.texts()[-1]
    ready.send("刪 #1")
    for t in ("pending_choices", "learned_phrases", "images"):
        sql(ready, f"DELETE FROM {t}")
    sql(ready, "UPDATE members SET aliases='[]'")
    sql(ready, "DELETE FROM event_jobs WHERE webhook_event_id='I501'")
    tok = ask(ready, fake_extractor, case)
    restore = stop(ready, monkeypatch, "before")
    post(ready, "rs", tok, OPTS[case])
    restore()
    restart(ready)
    assert ready.line.texts()[-1] == plain.replace("#1", "#2")


@pytest.mark.parametrize("case", CASES)
def test_restart_after_record_before_reply(ready, fake_extractor, case):
    tok = ask(ready, fake_extractor, case)
    worker = ready.client.app_state.worker

    async def crash(*a, **k):
        return None
    worker._deliver = crash                                        # 寫好了、回覆還沒送就停掉
    post(ready, "rs", tok, OPTS[case])
    del worker._deliver
    restart(ready)
    post(ready, "more", tok, OPTS[case])
    assert ready.line.texts()[-1] == DONE
    assert len(entries(ready)) == (0 if case == "alias" else 1) and aliases(ready) == (["R"] if case == "alias" else [])


@pytest.mark.parametrize("where", ["before", "after"])
@pytest.mark.parametrize("case", list(TYPED))
def test_typed_answer_restart(ready, fake_extractor, monkeypatch, case, where):
    """打字回答後重啟：同一則訊息重新排到，接著做，不當成新的一句話。"""
    ask(ready, fake_extractor, case)
    calls = len(fake_extractor.text_calls)
    restore = stop(ready, monkeypatch, where)
    post_events(ready.client, [cmd_event("typed", TYPED[case])])
    ready.drain()
    assert nothing(ready)
    restore()
    assert restart(ready)["requeued"] == 1
    check_one(ready, case)
    assert len(fake_extractor.text_calls) == calls


@pytest.mark.parametrize("where", ["before", "after"])
@pytest.mark.parametrize("case", CASES)
def test_admin_press_restart(ready, fake_extractor, monkeypatch, case, where):
    """管理員代按後重啟：身分還是發問的人；選項不學。"""
    tok = ask(ready, fake_extractor, case)
    restore = stop(ready, monkeypatch, where)
    post(ready, "rs", tok, OPTS[case], user=ADMIN)
    restore()
    again(fake_extractor)
    restart(ready)
    assert ready.rows("SELECT 1 FROM learned_phrases") == []
    if case == "alias":
        assert aliases(ready) == ["R"]
    else:
        check_one(ready, case)
        assert entries(ready)[0]["created_by"] == "Uuser1"


def test_restart_keeps_said_time(ready, fake_extractor, monkeypatch):
    at = int(datetime(2026, 12, 19, 15, 50, tzinfo=UTC).timestamp() * 1000)     # 台北 23:50，過午夜才按
    for i, case in enumerate(("text", "receipt")):
        sql(ready, "DELETE FROM images")
        sql(ready, "DELETE FROM event_jobs WHERE webhook_event_id='I501'")
        tok = ask(ready, fake_extractor, case, ts=at)
        restore = stop(ready, monkeypatch, "before")
        ev = postback_event(f"rs{i}", f"cmd=choice&id={tok}&opt={OPTS[case]}")
        ev["timestamp"] = at + 20 * MIN
        post_events(ready.client, [ev])
        ready.drain()
        restore()
        restart(ready)
        assert entries(ready)[i]["occurred_on"] == "2026-12-19"


def test_restart_keeps_answer_text(ready, fake_extractor, monkeypatch):
    """名單沒確認：分的人只寫在按鈕上，重啟後照樣算使用者說過。"""
    sql(ready, "UPDATE groups SET roster_ready=0")
    r = intent(amount="300", description="晚餐", clarify="哪兩個人分？")
    r["options"] = [opt("阿明和小王", amount="300", participants=["m2", "m3"]),
                    opt("阿明和阿傑", amount="300", participants=["m2", "m4"])]
    fake_extractor.text_results = [r]
    ready.send("晚餐 300 他們兩個分")
    tok = ready.choice_token(kind="ask")
    restore = stop(ready, monkeypatch, "before")
    post(ready, "rs", tok, "o1")
    restore()
    restart(ready)
    assert shares(ready) == {"阿明": 15000, "小王": 15000} and len(entries(ready)) == 1


def test_learned_only_once(ready, fake_extractor, monkeypatch):
    """按下就學好；重啟後接著做時不再學一次（期間被停用的不會又打開）。"""
    seen = []
    real = learn.learn
    monkeypatch.setattr(learn, "learn", lambda *a, **k: seen.append(1) or real(*a, **k))
    tok = ask(ready, fake_extractor, "alias")
    restore = stop(ready, monkeypatch, "before")
    post(ready, "rs", tok, "o1")
    assert len(ready.rows("SELECT 1 FROM learned_phrases")) == 1
    restore()
    restart(ready)
    assert seen == [1]


@pytest.mark.parametrize("user, learned", [("Uuser1", True), (ADMIN, False)])
def test_log_says_whether_learned(ready, fake_extractor, monkeypatch, user, learned):
    """紀錄寫的「有沒有學」照事實：本人選的才學，管理員代按不學。"""
    seen = []
    monkeypatch.setattr(learn, "log_event", lambda settings, event, **k: seen.append((event, k.get("learned"))))
    tok = ask(ready, fake_extractor, "alias")
    post(ready, "p", tok, "o1", user=user)
    assert ("chosen", learned) in seen


# ---- 接著又要問別的 ----

@pytest.mark.parametrize("crash", [False, True])
@pytest.mark.parametrize("case", ["text", "receipt"])
def test_then_asks_currency_once(ready, fake_extractor, monkeypatch, case, crash):
    """接著出幣別題：出題後、結束事件前停掉 → 只留新出的那題，答了剛好一筆。"""
    upload(ready, "501")
    r = result(receipt(total="390.00", currency=None), portions=[portion("230", "m1"), portion("160", "m2")],
               rest=NONE_LEFT)
    fake_extractor.results = [r, r]
    fake_extractor.text_results = [custom(amount="390", portions=[("230", ["m1"]), ("160", ["m2"])], rest=[])]
    ready.send("$390 R 230 M 160" if case == "text" else "R 230 M 160", ts=T0 + MIN)
    tok = ready.choice_token(kind="recent_receipt")
    assert tok is not None
    if crash:
        mods = [sys.modules["app.context"], sys.modules["app.entries.commit"]]
        real = mods[0].close_job

        def once(*a, **k):
            for m in mods:
                monkeypatch.setattr(m, "close_job", real)
            raise JobClosed("x")
        for m in mods:
            monkeypatch.setattr(m, "close_job", once)
    post(ready, "rs", tok, OPTS[case])
    if crash:
        assert job_state(ready, "rs") == "processing"
        restart(ready)
    [q] = ready.rows("SELECT * FROM pending_choices WHERE state='open'")
    assert q["kind"] == "currency" and entries(ready) == [] and "幣別" in ready.line.texts()[-1]
    post(ready, "old", tok, OPTS[case])
    assert ready.line.texts()[-1] == DONE and entries(ready) == []
    ready.send("MYR")
    assert len(entries(ready)) == 1 and shares(ready) == WANT[case]
    ready.press(f"cmd=choice&id={q['choice_id']}&opt=MYR")
    assert len(entries(ready)) == 1


def test_unsent_question_dropped_when_rerun_records(ready, fake_extractor, monkeypatch):
    """重啟前出了幣別題但沒送出，重啟後直接記好了 → 那題作廢，不能再被答成第二筆。"""
    upload(ready, "501", ts=T0)
    fake_extractor.text_results = [OWNER]
    ready.send("$390 R 230 M 160", ts=T0 + MIN)
    tok = ready.choice_token(kind="recent_receipt")
    mod = sys.modules["app.context"]
    real = mod.close_job

    def once(*a, **k):
        monkeypatch.setattr(mod, "close_job", real)
        raise JobClosed("x")
    monkeypatch.setattr(mod, "close_job", once)
    post(ready, "rs", tok, "text")
    [q] = ready.rows("SELECT choice_id FROM pending_choices WHERE kind='currency' AND state='open'")
    sql(ready, "UPDATE group_settings SET currency='TWD'")          # 這次不用再問幣別
    restart(ready)
    assert len(entries(ready)) == 1
    assert ready.press(f"cmd=choice&id={q[0]}&opt=MYR") == "這題已經取消了" and len(entries(ready)) == 1


@pytest.mark.parametrize("how", ["expired", "timeout", "error"])
def test_unsent_question_dropped_when_event_ends(ready, fake_extractor, monkeypatch, how):
    """出了幣別題、還沒送出，事件就過期／逾時／出錯 → 那題作廢：打字答不到它，再按原本的卡只會有一筆。"""
    upload(ready, "501", ts=T0)
    fake_extractor.text_results = [OWNER]
    ready.send("$390 R 230 M 160", ts=T0 + MIN)
    tok = ready.choice_token(kind="recent_receipt")
    mod = sys.modules["app.context"]
    real = mod.close_job

    def once(*a, **k):
        monkeypatch.setattr(mod, "close_job", real)
        raise {"expired": JobClosed, "timeout": BudgetExceeded, "error": RuntimeError}[how]("x")
    monkeypatch.setattr(mod, "close_job", once)
    post(ready, "rs", tok, "text")
    if how == "expired":
        assert len(ready.rows("SELECT 1 FROM pending_choices WHERE kind='currency' AND state='open'")) == 1
        sql(ready, "UPDATE event_jobs SET deadline_at='2020-01-01T00:00:00Z' WHERE webhook_event_id='rs'")
        assert restart(ready)["expired"] == 1
    assert ready.rows("SELECT state FROM pending_choices WHERE kind='currency'")[0][0] == "cancelled"
    fake_extractor.text_results = [intent("unclear")]
    ready.send("MYR")
    assert entries(ready) == []
    post(ready, "again", tok, "text")
    ready.send("MYR")
    assert len(entries(ready)) == 1
    post(ready, "more", tok, "text")
    assert ready.line.texts()[-1] == DONE and len(entries(ready)) == 1


def test_long_press_after_button_restart(ready, fake_extractor, monkeypatch):
    """按了答案按鈕、重啟後記好 → 再長按那張提問卡回覆，不會記第二筆。"""
    tok = ask(ready, fake_extractor, "ask")
    card = ready.line.sent_ids[-1][0]
    restore = stop(ready, monkeypatch, "before")
    post(ready, "rs", tok, "o2")
    restore()
    restart(ready)
    calls = len(fake_extractor.text_calls)
    ev = cmd_event("reply", "午餐", quoted=card)
    ev["message"].update(text="午餐", mention=None)
    post_events(ready.client, [ev])
    ready.drain()
    check_one(ready, "ask")
    assert len(fake_extractor.text_calls) == calls


# ---- 沒記成 ----

def _expired(bot, monkeypatch, tok, case, eid="rs"):
    restore = stop(bot, monkeypatch, "before")
    post(bot, eid, tok, OPTS[case])
    restore()
    sql(bot, "UPDATE event_jobs SET deadline_at='2020-01-01T00:00:00Z' WHERE webhook_event_id=?", (eid,))
    n = len(bot.line.replies)
    assert restart(bot)["expired"] == 1
    assert len(bot.line.replies) == n and nothing(bot)


@pytest.mark.parametrize("case", CASES)
def test_restart_too_long_card_works_again(ready, fake_extractor, monkeypatch, case):
    """停太久、按鈕事件過期 → 再按同一張卡照樣做一次；別人照舊不能按。"""
    tok = ask(ready, fake_extractor, case)
    _expired(ready, monkeypatch, tok, case)
    data = f"cmd=choice&id={tok}&opt={OPTS[case]}"
    assert ready.press(data, user="Uming") == "只有發問的人或管理員可以選"
    post_events(ready.client, [postback_event("d1", data), postback_event("d2", data)])
    ready.drain()
    assert sorted(t == DONE for t in ready.line.texts()[-2:]) == [False, True]
    assert len(entries(ready)) == (0 if case == "alias" else 1)
    assert aliases(ready) == (["R"] if case == "alias" else [])


@pytest.mark.parametrize("case", list(TYPED))
def test_restart_too_long_typed_answer(ready, fake_extractor, monkeypatch, case):
    tok = ask(ready, fake_extractor, case)
    _expired(ready, monkeypatch, tok, case)
    ready.send(TYPED[case])
    check_one(ready, case)


def test_restart_too_long_can_change_answer(ready, fake_extractor, monkeypatch):
    tok = ask(ready, fake_extractor, "receipt")
    _expired(ready, monkeypatch, tok, "receipt")
    post(ready, "p", tok, "text")
    check_one(ready, "text")


@pytest.mark.parametrize("case", CASES)
def test_restart_too_long_then_cancel_or_expire(ready, fake_extractor, monkeypatch, case):
    tok = ask(ready, fake_extractor, case)
    _expired(ready, monkeypatch, tok, case)
    data = f"cmd=choice&id={tok}&opt="
    sql(ready, "UPDATE pending_choices SET expires_at='2020-01-01T00:00:00Z' WHERE choice_id=?", (tok,))
    assert "過期" in ready.press(data + OPTS[case])
    sql(ready, "UPDATE pending_choices SET expires_at='2999-01-01T00:00:00Z' WHERE choice_id=?", (tok,))
    assert ready.press(data + "cancel") == "好，已取消，沒有記帳"
    assert ready.press(data + OPTS[case]) == "這題已經取消了" and nothing(ready)


@pytest.mark.parametrize("how", ["timeout", "error"])
@pytest.mark.parametrize("case", CASES)
def test_fails_then_press_again(ready, fake_extractor, monkeypatch, case, how):
    """逾時、程式出錯（沒有記到）：回覆跟原本一樣，再按那張卡照樣能記。"""
    tok = ask(ready, fake_extractor, case)
    n = len(ready.line.replies)

    def boom(*a, **k):
        raise BudgetExceeded("x") if how == "timeout" else RuntimeError("x")
    with monkeypatch.context() as m:
        m.setattr(sys.modules["app.intent"], "commit", boom)
        m.setattr(sys.modules["app.entries"], "commit_extraction_safe", boom)
        post(ready, "rs", tok, OPTS[case])
    assert nothing(ready) and job_state(ready, "rs") != "processing"
    hint = "\n長按那張收據照片按回覆，@我 再打一次" if case == "receipt" else ""
    assert ready.line.texts()[n:] == ([f"處理逾時，請稍後再試{hint}"] if how == "timeout" else [])
    again(fake_extractor)
    post(ready, "again", tok, OPTS[case])
    check_one(ready, case)


def test_busy_then_press_again(ready, fake_extractor):
    """讀圖名額滿（沒有記到）：照舊多一句怎麼再試；再按那張卡也能記。"""
    tok = ask(ready, fake_extractor, "receipt")
    until = "2999-01-01T00:00:00Z"
    for i in range(ready.client.app_state.settings.llm_slots):
        sql(ready, "INSERT INTO llm_slots VALUES (?, ?, ?)", (f"other{i}", until, until))
    post(ready, "rs", tok, "receipt")
    assert ready.line.texts()[-1] == "目前處理中，請稍後再試，或改打文字記帳\n長按那張收據照片按回覆，@我 再打一次"
    sql(ready, "DELETE FROM llm_slots")
    post(ready, "again", tok, "receipt")
    check_one(ready, "receipt")


def test_error_reply_closes_card(ready, fake_extractor):
    """有回原因的（名單沒確認）照舊關題：請他整句重打，舊卡不能再記一次。"""
    tok = ask(ready, fake_extractor, "confirm")
    sql(ready, "UPDATE groups SET roster_ready=0")
    post(ready, "p", tok, "o1")
    assert ready.line.texts()[-1].startswith("名單尚未確認")
    sql(ready, "UPDATE groups SET roster_ready=1")
    post(ready, "again", tok, "o1")
    assert ready.line.texts()[-1] == DONE and entries(ready) == []


# ---- 連按、別人按、過期、取消、同時又出題 ----

@pytest.mark.parametrize("second", ["Uuser1", ADMIN])
@pytest.mark.parametrize("case", CASES)
def test_double_press(ready, fake_extractor, case, second):
    """連按兩下、發問的人與管理員同時按。"""
    tok = ask(ready, fake_extractor, case)
    data = f"cmd=choice&id={tok}&opt={OPTS[case]}"
    post_events(ready.client, [postback_event("d1", data), postback_event("d2", data, user=second)])
    ready.drain()
    assert ready.line.texts()[-2:].count(DONE) == 1
    assert len(entries(ready)) == (0 if case == "alias" else 1)
    assert aliases(ready) == (["R"] if case == "alias" else [])


@pytest.mark.parametrize("user", ["Uuser1", "Uming", ADMIN])
@pytest.mark.parametrize("case", CASES)
def test_press_while_still_working(ready, fake_extractor, monkeypatch, case, user):
    """第一次按下還沒做完：任何人再按（含取消）都回已經處理過了，不會多一筆，也不會弄丟第一筆。"""
    tok = ask(ready, fake_extractor, case)
    restore = stop(ready, monkeypatch, "before")
    post(ready, "rs", tok, OPTS[case])
    restore()
    for o in (OPTS[case], "cancel"):
        assert ready.press(f"cmd=choice&id={tok}&opt={o}", user=user) == DONE
    assert nothing(ready)
    restart(ready)
    check_one(ready, case)


@pytest.mark.parametrize("case", CASES)
def test_other_question_meanwhile(ready, fake_extractor, monkeypatch, case):
    """第一次按下還沒做完，同一個人另一句話又出題：這筆照樣做完，那題也還能答。"""
    tok = ask(ready, fake_extractor, case)
    restore = stop(ready, monkeypatch, "before")
    post(ready, "rs", tok, OPTS[case])
    restore()
    fake_extractor.text_results = [intent(amount="80", description="午餐")]
    ready.send("午餐 $80 全部分", ts=T0 + 2 * MIN)
    q = ready.choice_token(kind="currency")
    assert q is not None
    restart(ready)
    if case == "alias":
        assert aliases(ready) == ["R"]
    else:
        assert len(entries(ready)) == 1 and shares(ready) == WANT[case]
    n = len(entries(ready))
    ready.send("MYR")
    assert len(entries(ready)) == n + 1


@pytest.mark.parametrize("case", CASES)
def test_new_question_retires_failed_card(ready, fake_extractor, monkeypatch, case):
    tok = ask(ready, fake_extractor, case)
    _expired(ready, monkeypatch, tok, case)
    fake_extractor.text_results = [intent(amount="80", description="午餐")]
    ready.send("午餐 $80 全部分", ts=T0 + 2 * MIN)
    assert ready.press(f"cmd=choice&id={tok}&opt={OPTS[case]}") == "這題已經取消了" and nothing(ready)


@pytest.mark.parametrize("case", CASES)
def test_others_expired_cancel(ready, fake_extractor, case):
    tok = ask(ready, fake_extractor, case)
    data = f"cmd=choice&id={tok}&opt="
    assert ready.press(data + OPTS[case], user="Uming") == "只有發問的人或管理員可以選"
    sql(ready, "UPDATE pending_choices SET expires_at='2020-01-01T00:00:00Z' WHERE choice_id=?", (tok,))
    assert "過期" in ready.press(data + OPTS[case])
    sql(ready, "UPDATE pending_choices SET expires_at='2999-01-01T00:00:00Z' WHERE choice_id=?", (tok,))
    assert ready.press(data + "cancel") == "好，已取消，沒有記帳"
    assert ready.press(data + OPTS[case]) == "這題已經取消了" and nothing(ready)


def test_go_row_remembers_original_card(ready, fake_extractor, monkeypatch):
    """按下後題目換成「接著記這筆」：記著原本的種類與內容，事件結束前不當成還能按。"""
    tok = ask(ready, fake_extractor, "ask")
    before = payload(ready, tok)
    restore = stop(ready, monkeypatch, "before")
    post(ready, "rs", tok, "o2")
    restore()
    with ready.db() as conn:
        row = conn.execute("SELECT * FROM pending_choices WHERE choice_id=?", (tok,)).fetchone()
        assert row["kind"] == inline_add.GO_KIND and inline_add.reopened(conn, row) is row
        conn.execute("UPDATE event_jobs SET state='failed' WHERE webhook_event_id='rs'")
        back = inline_add.reopened(conn, row)
    assert back["kind"] == "ask" and json.loads(back["payload"]) == before
