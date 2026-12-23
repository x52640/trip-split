"""重送、並行、重啟、LLM 名額與時限（SPEC §6.3、§6.4、§15.2、§15.3a）。"""

from __future__ import annotations

import pytest

import sqlite3

import dataclasses
import json
import threading
import time
from datetime import UTC, datetime, timedelta

import httpx
from fastapi.testclient import TestClient

from app import worker as worker_mod
from app.db import connect, migrate, utc_iso
from app.extractor import ExtractorError
from app.line_client import LineClient
from app.main import create_app
from app.worker.events import RETRY_IMAGE_HINT

from .conftest import GROUP, Bot, cmd_event, image_at, post_events, receipt, result


def count(bot, sql="SELECT COUNT(*) FROM expenses"):
    return bot.rows(sql)[0][0]


def job(bot, eid):
    return bot.rows("SELECT * FROM event_jobs WHERE webhook_event_id=?", (eid,))[0]


def test_redelivery_single_expense(bot):
    bot.setup_roster()
    ev = cmd_event("E1", "晚餐 120 全部分")
    post_events(bot.client, [ev])
    bot.drain()
    ev["deliveryContext"]["isRedelivery"] = True
    post_events(bot.client, [ev])
    bot.drain()
    assert count(bot) == 1
    assert sum(1 for r in bot.line.replies if r["replyToken"] == "rt-E1") == 1


def test_concurrent_redelivery_single_expense(bot):
    bot.setup_roster()
    ev = cmd_event("E1", "晚餐 120 全部分")
    threads = [threading.Thread(target=lambda: post_events(bot.client, [ev])) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    async def two():
        import asyncio
        w = bot.client.app_state.worker
        await asyncio.gather(w.drain(), w.drain())

    bot.client.portal.call(two)
    assert count(bot) == 1


def _app(settings, fake_line, fake_extractor):
    line = LineClient("t", transport=httpx.MockTransport(fake_line.handler))
    return create_app(settings, line, start_worker=False, extractor=fake_extractor)


def _roster(settings, fake_line, fake_extractor):
    app = _app(settings, fake_line, fake_extractor)
    with TestClient(app) as c:
        c.app_state = app.state
        Bot(c, fake_line).setup_roster()


def test_restart_before_write_processes_once(settings, fake_line, fake_extractor):
    _roster(settings, fake_line, fake_extractor)
    now = datetime.now(UTC)
    ev = cmd_event("R1", "晚餐 80 我跟阿明分")
    with connect(settings.db_path) as conn:  # 當機時正在處理、尚未寫帳
        conn.execute(
            "INSERT INTO event_jobs (webhook_event_id, group_id, event_type, payload_json, event_at, "
            "first_received_at, deadline_at, state, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
            ("R1", GROUP, "message.text", json.dumps(ev), utc_iso(now), utc_iso(now),
             utc_iso(now + timedelta(seconds=40)), "processing", utc_iso(now)))
    app = _app(settings, fake_line, fake_extractor)
    with TestClient(app) as c:
        c.app_state = app.state
        bot = Bot(c, fake_line)
        bot.drain()
        bot.drain()
        assert count(bot) == 1
        assert job(bot, "R1")["state"] == "completed"
        assert fake_line.texts()[-1].startswith("✅ #1")


def test_committed_but_reply_unknown_not_redone(settings, fake_line, fake_extractor):
    _roster(settings, fake_line, fake_extractor)
    fake_line.reply_error = httpx.ConnectError("boom")
    app = _app(settings, fake_line, fake_extractor)
    ev = cmd_event("R2", "晚餐 80 我跟阿明分")
    with TestClient(app) as c:
        c.app_state = app.state
        post_events(c, [ev])
        Bot(c, fake_line).drain()
    fake_line.reply_error = None
    sent = len(fake_line.replies)
    app = _app(settings, fake_line, fake_extractor)  # 重啟後 LINE 重送同一事件
    with TestClient(app) as c:
        c.app_state = app.state
        bot = Bot(c, fake_line)
        ev["deliveryContext"]["isRedelivery"] = True
        post_events(c, [ev])
        bot.drain()
        assert count(bot) == 1
        row = job(bot, "R2")
        assert (row["state"], row["reply_status"]) == ("completed", "unknown")
        assert len(fake_line.replies) == sent


def test_llm_busy_text_still_immediate_and_download_not_blocked(settings, fake_line, fake_extractor):
    # 名額池設為 1：讀圖 A 占住後，讀圖 B 回忙碌；文字 C 不被拒絕，立即走規則路徑入帳
    one = dataclasses.replace(settings, llm_slots=1)
    _roster(one, fake_line, fake_extractor)
    app = _app(one, fake_line, fake_extractor)
    with TestClient(app) as c:
        c.app_state = app.state
        _busy_scenario(Bot(c, fake_line), fake_extractor)


def _busy_scenario(bot, fake_extractor):
    bot.n = 100   # 避開名單設定時用掉的事件 ID
    post_events(bot.client, [image_at("I1", "501"), image_at("I2", "502")])
    bot.drain()
    fake_extractor.gate = threading.Event()
    worker = bot.client.app_state.worker
    post_events(bot.client, [cmd_event("A", "全部分", quoted="501")])
    bot.client.portal.call(worker.process_available)       # A 取得名額，背景抽取中
    assert fake_extractor.started.wait(2)
    post_events(bot.client, [cmd_event("B", "全部分", quoted="502"),
                             cmd_event("C", "晚餐 120 全部分"),
                             image_at("I3", "503")])
    bot.client.portal.call(worker.process_available)
    texts = bot.line.texts()
    assert texts[-2] == worker_mod.BUSY_TEXT + RETRY_IMAGE_HINT
    assert texts[-1].startswith("✅ #1 晚餐")                 # 名額滿：文字改走規則，立即入帳
    assert fake_extractor.text_calls == []
    assert job(bot, "B")["state"] == "rejected"
    for _ in range(50):                                     # 圖片下載不被 LLM 卡住
        if bot.rows("SELECT 1 FROM images WHERE message_id='503'"):
            break
        time.sleep(0.02)
    assert bot.rows("SELECT 1 FROM images WHERE message_id='503'")
    fake_extractor.gate.set()
    bot.drain()
    assert bot.line.texts()[-1].startswith("✅ #2")
    assert count(bot) == 2
    assert count(bot, "SELECT COUNT(*) FROM llm_slots") == 0
    fake_extractor.gate = None
    assert bot.send("全部分", quoted="502").startswith("✅ #3")   # 名額已釋放


def test_extract_timeout_releases_slot(bot, fake_extractor):
    bot.setup_roster()
    post_events(bot.client, [image_at("I1", "501")])
    bot.drain()
    fake_extractor.results = [ExtractorError("timeout")]
    assert bot.send("全部分", quoted="501") == worker_mod.TIMEOUT_TEXT + RETRY_IMAGE_HINT
    assert count(bot) == 0
    assert count(bot, "SELECT COUNT(*) FROM llm_slots") == 0
    assert bot.rows("SELECT expense_id FROM images")[0][0] is None   # 未入帳圖片仍可重試
    assert bot.send("全部分", quoted="501").startswith("✅ #1")


def test_schema_error_retried_once(bot, fake_extractor):
    bot.setup_roster()
    post_events(bot.client, [image_at("I1", "501"), image_at("I2", "502")])
    bot.drain()
    fake_extractor.results = [ExtractorError("schema"), result(receipt())]
    assert bot.send("全部分", quoted="501").startswith("✅ #1")
    assert len(fake_extractor.calls) == 2
    fake_extractor.results = [ExtractorError("schema"), ExtractorError("schema")]
    assert bot.send("全部分", quoted="502") == worker_mod.EXTRACT_FAILED_TEXT + RETRY_IMAGE_HINT
    assert len(fake_extractor.calls) == 4


def test_needs_clarification_no_entry(bot, fake_extractor):
    bot.setup_roster()
    post_events(bot.client, [image_at("I1", "501")])
    bot.drain()
    fake_extractor.results = [result(receipt(), needs_clarification=True, reason="看不出要記哪一筆")]
    assert "看不出要記哪一筆" in bot.send("全部分", quoted="501")
    assert count(bot) == 0


def test_budget_exhausted_during_llm_no_write(settings, fake_line, fake_extractor, monkeypatch):
    monkeypatch.setattr(worker_mod, "MIN_EXTRACT_SEC", 0)
    _roster(settings, fake_line, fake_extractor)
    tight = dataclasses.replace(settings, command_budget_sec=6.5, reply_reserve_sec=5)
    app = _app(tight, fake_line, fake_extractor)
    with TestClient(app) as c:
        c.app_state = app.state
        bot = Bot(c, fake_line)
        post_events(c, [image_at("I1", "501")])
        bot.drain()

        def slow(images):
            time.sleep(1.7)          # 超過 1.5 秒的工作時間
            return result(receipt())

        fake_extractor.results = [slow]
        out = bot.send("全部分", quoted="501", eid="TIGHT")
        assert out == worker_mod.TIMEOUT_TEXT + RETRY_IMAGE_HINT
        assert count(bot) == 0
        row = job(bot, "TIGHT")
        assert (row["state"], row["error_code"]) == ("expired", "budget_exceeded")


def test_restart_clears_stale_llm_slot(settings, fake_line, fake_extractor):
    migrate(settings.db_path)
    with connect(settings.db_path) as conn:
        conn.execute("INSERT INTO llm_slots VALUES ('dead', ?, ?)",
                     (utc_iso(), utc_iso(datetime.now(UTC) + timedelta(minutes=5))))
    app = _app(settings, fake_line, fake_extractor)
    with TestClient(app):
        with connect(settings.db_path) as conn:
            assert conn.execute("SELECT COUNT(*) FROM llm_slots").fetchone()[0] == 0


def test_migration_on_existing_v1_db(tmp_path):
    from app.db import MIGRATIONS, SCHEMA_V1
    path = tmp_path / "old.db"
    with connect(path) as conn:
        for stmt in SCHEMA_V1.split(";"):
            if stmt.strip():
                conn.execute(stmt)
        conn.execute("PRAGMA user_version = 1")
        conn.execute("INSERT INTO groups (group_id, created_at) VALUES ('G', 'x')")
        conn.execute("INSERT INTO members (group_id, line_user_id, display_name) VALUES ('G','U','u')")
        conn.execute("INSERT INTO event_jobs (webhook_event_id, group_id, event_type, payload_json, event_at, "
                     "first_received_at, state, updated_at) VALUES ('E','G','t','{}','x','x','completed','x')")
        conn.execute("INSERT INTO expenses (group_id, seq_no, payer_member_id, amount_minor, currency, "
                     "occurred_on, source, source_event_id, source_item_index, created_by, created_at, "
                     "updated_at) VALUES ('G',1,1,100,'MYR','2027-01-09','text','E',0,'U','x','x')")
    assert migrate(path) == len(MIGRATIONS)
    with connect(path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM groups").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM llm_slots").fetchone()[0] == 0
        assert conn.execute("SELECT kind FROM expenses").fetchone()[0] == "expense"   # 舊帳預設一般帳
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE expenses SET kind='gift'")


def test_display_name_cached_from_profile(bot, fake_line):
    fake_line.profiles["Uuser1"] = "Remus LINE"
    bot.send("說明")
    bot.send("說明")
    assert bot.rows("SELECT display_name FROM members WHERE line_user_id='Uuser1'")[0][0] == "Remus LINE"
    assert fake_line.profile_calls == 1        # 快取
    assert len(fake_line.replies) == 2         # 名稱查詢不影響回覆


def test_internal_error_fails_job_and_replies(bot, monkeypatch):
    from app import commands

    def boom(*a, **k):
        raise RuntimeError("bug")

    monkeypatch.setattr(commands, "run", boom)
    assert bot.send("晚餐 120", eid="X1") == "處理失敗，請稍後再試"
    assert job(bot, "X1")["state"] == "failed"
