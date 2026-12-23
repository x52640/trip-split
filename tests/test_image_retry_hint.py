"""IS-12 讀收據記帳忙碌、逾時、失敗時多一句怎麼再試（不用重傳）；換匯收據、文字記帳、有按鈕可接續的不加。"""

from __future__ import annotations

import dataclasses
import json
from datetime import UTC, datetime, timedelta

import pytest

from app import inline_add, intent
from app import worker as worker_mod
from app.context import BudgetExceeded, Ctx
from app.db import utc_iso
from app.entries import EntryPlan
from app.extractor import ExtractorError
from app.worker.image_flow import _retry_hint

from .test_vm_inline_add_rule import MIN, T0, entries, labels, linked, payload, press, sql, token, upload

BUSY = "目前處理中，請稍後再試，或改打文字記帳"
TIMEOUT = "處理逾時，請稍後再試"
FAILED = "讀圖失敗，請稍後再試，或改打文字記帳"
ONE = "\n長按那張收據照片按回覆，@我 再打一次"
MANY = "\n照片不用重傳，照原句 @我 再打一次"

# 怎麼叫它記 → (句子, 引用, 多的那句)；501、502 都已傳好、還沒記（recent1 只傳 501：張數要剛好）
WAYS = {"quote": ("全部分", "501", ONE), "lookback": ("全部分", None, ONE),
        "recent1": ("記最近 1 張 全部分", None, ONE), "recent2": ("記最近 2 張 全部分", None, MANY),
        "quote_recent2": ("記最近 2 張 全部分", "501", ONE)}          # 引用優先：只記引用那張
HOWS = {"busy": (BUSY, "rejected"), "timeout": (TIMEOUT, "failed"), "expired": (TIMEOUT, "expired"),
        "failed": (FAILED, "failed")}


@pytest.fixture
def ready(bot):
    bot.setup_roster()
    bot.n = 100
    return bot


def break_model(bot, fake_extractor, m, how: str) -> None:
    """busy＝名額占滿；timeout／failed＝模型回錯；expired＝剩餘時間不夠（走 worker._expire）。"""
    if how == "busy":
        until = utc_iso(datetime.now(UTC) + timedelta(minutes=5))
        for i in range(bot.client.app_state.settings.llm_slots):
            sql(bot, "INSERT INTO llm_slots VALUES (?, ?, ?)", (f"other{i}", utc_iso(), until))
    elif how == "expired":
        m.setattr(worker_mod, "MIN_EXTRACT_SEC", 10_000)
    else:
        err = ExtractorError("timeout" if how == "timeout" else "cli", "x")
        fake_extractor.results, fake_extractor.fx_results = [err], [err]


def last_state(bot) -> str:
    return bot.rows("SELECT state FROM event_jobs ORDER BY rowid DESC LIMIT 1")[0][0]


@pytest.mark.parametrize("way", list(WAYS))
@pytest.mark.parametrize("how", list(HOWS))
def test_receipt_reply_says_how_to_retry(ready, fake_extractor, monkeypatch, way, how):
    upload(ready, "501", ts=T0)
    if way != "recent1":
        upload(ready, "502", ts=T0 + MIN)
    text, quoted, hint = WAYS[way]
    base, state = HOWS[how]
    with monkeypatch.context() as m:
        break_model(ready, fake_extractor, m, how)
        assert ready.send(text, quoted=quoted, ts=T0 + 2 * MIN) == base + hint
    assert last_state(ready) == state
    assert entries(ready) == [] and set(linked(ready).values()) == {None}


@pytest.mark.parametrize("how", list(HOWS))
def test_following_the_hint_records_once(ready, fake_extractor, monkeypatch, how):
    """照提示做：一張 → 引用原圖再打一次；兩張 → 照原句再打一次。都記得進去，每張圖只記一筆。"""
    upload(ready, "501", ts=T0)
    with monkeypatch.context() as m:
        break_model(ready, fake_extractor, m, how)
        assert ready.send("全部分", ts=T0 + MIN).endswith(ONE)
    sql(ready, "DELETE FROM llm_slots")
    assert ready.send("全部分", quoted="501", ts=T0 + 2 * MIN).startswith("✅ #1")
    assert len(entries(ready)) == 1 and linked(ready) == {"501": 1}

    upload(ready, "502", ts=T0 + 3 * MIN)
    upload(ready, "503", ts=T0 + 4 * MIN)
    with monkeypatch.context() as m:
        break_model(ready, fake_extractor, m, how)
        assert ready.send("記最近 2 張 全部分", ts=T0 + 5 * MIN).endswith(MANY)
    sql(ready, "DELETE FROM llm_slots")
    ready.send("記最近 2 張 全部分", ts=T0 + 6 * MIN)
    assert len(entries(ready)) == 3 and linked(ready) == {"501": 1, "502": 2, "503": 3}


@pytest.mark.parametrize("how", list(HOWS))
def test_fx_receipt_text_unchanged(ready, fake_extractor, monkeypatch, how):
    upload(ready, "700", ts=T0)
    break_model(ready, fake_extractor, monkeypatch, how)
    assert ready.send("匯率", quoted="700", ts=T0 + MIN) == HOWS[how][0]


def test_text_entry_unchanged(ready, monkeypatch):
    def boom(*a, **k):
        raise BudgetExceeded("x")
    monkeypatch.setattr(intent, "fallback", boom)
    assert ready.send("晚餐 120 全部分") == TIMEOUT


def test_no_hint_without_image():
    plan = EntryPlan(mode="text_llm", sender_id=1, parsed=None, occurred_on="2026-12-23", date_explicit=False,
                     user_text="", members=[])
    ctx = Ctx(group_id="G", event_id="E", user_id="U", text="", event_at="", deadline_at=None)
    assert _retry_hint(ctx, plan) == ""
    assert _retry_hint(ctx, dataclasses.replace(plan, mode="quote")) == ONE


@pytest.mark.parametrize("how", list(HOWS))
def test_continue_button_reply_has_no_hint(ready, fake_extractor, monkeypatch, how):
    """按卡片加人後重跑讀圖（舊的圖片卡）：回覆已附〔接著記這筆〕→ 不再教他重打；按了照樣記一筆。"""
    upload(ready, "501", ts=T0)
    ready.send("晚餐 1000 奶奶付 全部分", ts=T0 + MIN)
    tok = token(ready)
    pl = payload(ready, tok)
    pl.update(text="奶奶付 全部分", quoted="501", images=["501"])
    sql(ready, "UPDATE pending_choices SET payload=? WHERE choice_id=?", (json.dumps(pl, ensure_ascii=False), tok))
    with monkeypatch.context() as m:
        break_model(ready, fake_extractor, m, how)
        assert press(ready, "all") == f"奶奶已加入；這筆還沒記：{HOWS[how][0]}"
    assert labels(ready) == ["接著記這筆", "取消這筆"] and entries(ready) == []
    sql(ready, "DELETE FROM llm_slots")
    press(ready, "go", tok=token(ready, kind=inline_add.GO_KIND))
    assert len(entries(ready)) == 1 and linked(ready) == {"501": 1}
