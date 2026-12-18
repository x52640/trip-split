"""scripts/strip_ignored_payloads.py：改版前存下的「沒理的訊息」原文一次清掉（冪等、只印筆數）。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from app.db import connect, migrate

from .conftest import text_event

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import strip_ignored_payloads as sip  # noqa: E402

T = "2026-12-01T00:00:00.000Z"


def _db(tmp_path):
    path = tmp_path / "ledger.db"
    migrate(path)
    conn = connect(path)
    conn.execute("INSERT INTO groups (group_id, created_at) VALUES ('G', ?)", (T,))
    return path, conn


def _add(conn, eid, ev, etype="message.text", state="completed", reply="skipped", result=None, error=None):
    ev = {k: v for k, v in ev.items() if k != "replyToken"}
    conn.execute("INSERT INTO event_jobs (webhook_event_id, group_id, event_type, payload_json, event_at, "
                 "first_received_at, state, result_json, reply_status, error_code, updated_at) "
                 "VALUES (?,'G',?,?,?,?,?,?,?,?,?)",
                 (eid, etype, json.dumps(ev, ensure_ascii=False), T, T, state,
                  json.dumps(result) if result else None, reply, error, T))


def _payload(conn, eid) -> str:
    return conn.execute("SELECT payload_json FROM event_jobs WHERE webhook_event_id=?", (eid,)).fetchone()[0]


def test_strips_only_old_ignored_text(tmp_path, capsys):
    path, conn = _db(tmp_path)
    ignored = text_event("E1", "今天好累 祕密")
    ignored["message"]["quotedMessageId"] = "q1"
    _add(conn, "E1", ignored)                                                       # 沒理 → 清
    _add(conn, "E2", text_event("E2", "晚餐 120 祕密", mention_self=True))           # 有 @ → 不動
    _add(conn, "E3", text_event("E3", "祕密 3"), result={"intent": "chat"}, reply="sent")   # 有回覆 → 不動
    _add(conn, "E4", text_event("E4", "祕密 4"), state="expired", error="budget_exceeded")   # 逾時 → 不動
    _add(conn, "E5", text_event("E5", "祕密 5"), state="processing", reply="pending")      # 處理中 → 不動
    conn.close()

    assert sip.main(["--db", str(path), "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "將清除 1" in out and "祕密" not in out
    conn = connect(path)
    assert "祕密" in _payload(conn, "E1")                                           # dry-run 沒改
    conn.close()

    assert sip.main(["--db", str(path)]) == 0
    assert "已清除 1" in capsys.readouterr().out
    conn = connect(path)
    p1 = json.loads(_payload(conn, "E1"))
    assert p1["stripped"] and p1["message"] == {"id": "m-E1", "type": "text", "quotedMessageId": "q1"}
    assert p1["webhookEventId"] == "E1" and p1["source"]["userId"] == "Uuser1"
    for eid in ("E2", "E3", "E4", "E5"):
        assert "祕密" in _payload(conn, eid)
    assert sip.strip_ignored(conn) == {"candidates": 1, "skipped_mention": 1, "stripped": 0}   # 冪等
    conn.close()


def test_idempotent_and_skips_purged(tmp_path):
    path, conn = _db(tmp_path)
    _add(conn, "E1", text_event("E1", "hi"))
    conn.execute("UPDATE event_jobs SET payload_json='{\"purged\": true}'")
    assert sip.strip_ignored(conn) == {"candidates": 0, "skipped_mention": 0, "stripped": 0}
    conn.close()


def test_update_only_if_payload_unchanged(tmp_path, monkeypatch):
    """讀到之後 payload 被改了（例如 retention 換成 purged）→ 條件式 UPDATE 不覆蓋。"""
    path, conn = _db(tmp_path)
    _add(conn, "E1", text_event("E1", "祕密"))
    real = sip.mentions_bot

    def racing(payload):                       # 模擬挑選後、改寫前被別人改掉（同一連線內直接改）
        conn.execute("UPDATE event_jobs SET payload_json='{\"purged\": true}'")
        return real(payload)

    monkeypatch.setattr(sip, "mentions_bot", racing)
    assert sip.strip_ignored(conn)["stripped"] == 0
    assert _payload(conn, "E1") == '{"purged": true}'
    conn.close()


def test_selects_inside_write_lock(tmp_path):
    """寫入模式先拿寫鎖再挑選：別的連線正在寫時會等（這裡用 busy 逾時驗證拿不到鎖就不動）。"""
    import sqlite3
    path, conn = _db(tmp_path)
    _add(conn, "E1", text_event("E1", "祕密"))
    other = connect(path)
    other.execute("BEGIN IMMEDIATE")
    conn.execute("PRAGMA busy_timeout = 50")
    try:
        sip.strip_ignored(conn)
        raise AssertionError("應該拿不到寫鎖")
    except sqlite3.OperationalError:
        pass
    other.execute("ROLLBACK")
    assert "祕密" in _payload(conn, "E1")
    assert sip.strip_ignored(conn)["stripped"] == 1
    conn.close()
    other.close()
