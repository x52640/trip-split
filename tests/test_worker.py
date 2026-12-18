"""worker：@ 判斷、回聲、時限、重啟恢復、圖片下載。"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient

from app.db import connect, utc_iso
from app.worker import strip_self_mentions

from .conftest import GROUP, JPEG, image_event, post_events, text_event


def job(client, eid):
    with connect(client.app_state.settings.db_path) as conn:
        return conn.execute("SELECT * FROM event_jobs WHERE webhook_event_id=?", (eid,)).fetchone()


def drain(client):
    client.portal.call(client.app_state.worker.drain)


def test_unmentioned_text_no_reply(client, fake_line):
    post_events(client, [text_event(text="@別人 晚餐 120")])
    drain(client)
    assert fake_line.replies == []
    row = job(client, "E1")
    assert (row["state"], row["reply_status"]) == ("completed", "skipped")
    assert "replyToken" not in json.loads(row["payload_json"])


def test_unmentioned_text_payload_has_no_text(client, fake_line):
    """隱私（SPEC §9.3）：機器人沒理的一般聊天，處理完 payload 只留 id、類型、時間、發話者、message id、引用 id；
    訊息原文、mention 都不留。重送照樣去重（webhook_event_id 還在）。"""
    ev = text_event(text="@別人 今天好累喔 晚餐 120")
    ev["message"]["mention"] = {"mentionees": [{"index": 0, "length": 3, "type": "user", "userId": "Uother"}]}
    ev["message"]["quotedMessageId"] = "q-1"
    post_events(client, [ev])
    drain(client)
    row = job(client, "E1")
    payload = json.loads(row["payload_json"])
    assert "今天好累" not in row["payload_json"] and "text" not in payload["message"] \
        and "mention" not in payload["message"]
    assert payload["message"] == {"id": "m-E1", "type": "text", "quotedMessageId": "q-1"}
    assert payload["source"]["userId"] == "Uuser1" and payload["timestamp"] and payload["webhookEventId"] == "E1"
    post_events(client, [ev])                      # 重送：仍去重
    drain(client)
    assert fake_line.replies == [] and job(client, "E1")["state"] == "completed"


def test_mentioned_text_payload_kept(client, fake_line):
    """有 @ 機器人的訊息不受影響：原文照舊保留到保存期限（由 retention 清）。"""
    post_events(client, [text_event(text="晚餐 120", mention_self=True)])
    drain(client)
    assert json.loads(job(client, "E1")["payload_json"])["message"]["text"] == "@記帳 晚餐 120"


def test_mentioned_text_replied_once(client, fake_line):
    # M3：回聲改為指令分派；未登記者記帳 → 提示登記
    post_events(client, [text_event(text="晚餐 120", mention_self=True)])
    drain(client)
    drain(client)
    assert len(fake_line.replies) == 1
    sent = fake_line.replies[0]
    assert sent["replyToken"] == "rt-E1"
    assert sent["messages"] == [{"type": "text", "text": "請先登記：@我 我是 你的暱稱\n或按下面〔🙋 我要加入記帳〕，用 LINE 名稱加入",
                                 "quickReply": {"items": [{"type": "action", "action": {
                                     "type": "postback", "label": "🙋 我要加入記帳", "data": "cmd=join",
                                     "displayText": "（我要加入記帳）"}}]}}]
    row = job(client, "E1")
    assert (row["state"], row["reply_status"]) == ("completed", "sent")
    assert "replyToken" not in json.loads(row["payload_json"])


def test_reply_rejected_marked_failed_not_retried(client, fake_line):
    fake_line.reply_status = 400
    post_events(client, [text_event(text="hi", mention_self=True)])
    drain(client)
    drain(client)
    assert len(fake_line.replies) == 1
    assert job(client, "E1")["reply_status"] == "failed"


def test_member_joined_and_left(client):
    base = {"mode": "active", "timestamp": 1, "source": {"type": "group", "groupId": GROUP}}
    joined = {**base, "type": "memberJoined", "webhookEventId": "J1",
              "joined": {"members": [{"type": "user", "userId": "Unew"}]}}
    post_events(client, [joined])
    drain(client)
    db = client.app_state.settings.db_path
    with connect(db) as conn:
        conn.execute("UPDATE members SET registered=1, active=1")
        conn.execute("UPDATE groups SET roster_ready=1")
        conn.commit()
    left = {**base, "type": "memberLeft", "webhookEventId": "L1",
            "left": {"members": [{"type": "user", "userId": "Unew"}]}}
    post_events(client, [left])
    drain(client)
    with connect(db) as conn:
        assert conn.execute("SELECT active FROM members WHERE line_user_id='Unew'").fetchone()[0] == 0
        assert conn.execute("SELECT roster_ready FROM groups").fetchone()[0] == 0


def _insert_job(db_path, eid, state, received: datetime, budget=40, reply_status="pending"):
    ev = text_event(eid=eid, text="x", mention_self=True)
    with connect(db_path) as conn:
        conn.execute("INSERT OR IGNORE INTO groups (group_id, created_at) VALUES (?,?)", (GROUP, utc_iso()))
        conn.execute(
            "INSERT INTO event_jobs (webhook_event_id, group_id, event_type, payload_json, event_at, "
            "first_received_at, deadline_at, state, reply_status, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (eid, GROUP, "message.text", json.dumps(ev), utc_iso(received), utc_iso(received),
             utc_iso(received + timedelta(seconds=budget)), state, reply_status, utc_iso()),
        )
        conn.commit()


def test_restart_recovery(make_app, settings, fake_line):
    from app.db import migrate
    migrate(settings.db_path)
    now = datetime.now(UTC)
    _insert_job(settings.db_path, "fresh-q", "queued", now)
    _insert_job(settings.db_path, "fresh-p", "processing", now - timedelta(seconds=1))
    _insert_job(settings.db_path, "old-q", "queued", now - timedelta(seconds=60))
    _insert_job(settings.db_path, "old-p", "processing", now - timedelta(seconds=60))
    _insert_job(settings.db_path, "unknown", "processing", now, reply_status="unknown")

    app = make_app()
    with TestClient(app) as c:  # lifespan 執行 recover()
        c.app_state = app.state
        c.portal.call(app.state.worker.drain)
        tokens = sorted(r["replyToken"] for r in fake_line.replies)
        assert tokens == ["rt-fresh-p", "rt-fresh-q"]
        for eid in ("old-q", "old-p"):
            row = job(c, eid)
            assert (row["state"], row["reply_status"]) == ("expired", "skipped")
            assert "replyToken" not in json.loads(row["payload_json"])
        row = job(c, "unknown")
        assert (row["state"], row["reply_status"]) == ("completed", "unknown")


def test_budget_exceeded_while_queued_no_reply(client, fake_line):
    _insert_job(client.app_state.settings.db_path, "late", "queued",
                datetime.now(UTC) - timedelta(seconds=38))  # 剩 2 秒 < REPLY_RESERVE_SEC
    drain(client)
    assert fake_line.replies == []
    assert job(client, "late")["state"] == "expired"


# ---- 圖片 ----

def images(client):
    with connect(client.app_state.settings.db_path) as conn:
        return conn.execute("SELECT * FROM images").fetchall()


def test_image_downloaded(client, fake_line):
    post_events(client, [image_event()])
    drain(client)
    rows = images(client)
    assert len(rows) == 1 and rows[0]["content_type"] == "image/jpeg"
    path = client.app_state.settings.images_dir / "100001.jpg"
    assert rows[0]["path"] == str(path) and path.read_bytes() == JPEG
    assert job(client, "I1")["state"] == "completed"
    assert fake_line.replies == []


def test_image_png_and_webp_by_magic(client, fake_line):
    fake_line.image_body = b"\x89PNG\r\n\x1a\n" + b"\x00" * 20
    fake_line.image_headers = {"Content-Type": "image/jpeg"}  # 宣稱的型別不可信
    post_events(client, [image_event(eid="P", message_id="200")])
    drain(client)
    fake_line.image_body = b"RIFF\x00\x00\x00\x00WEBPVP8 " + b"\x00" * 20
    post_events(client, [image_event(eid="W", message_id="300")])
    drain(client)
    assert sorted(r["content_type"] for r in images(client)) == ["image/png", "image/webp"]


def test_image_too_large_rejected(client, fake_line):
    fake_line.image_body = b"\xff\xd8\xff" + b"\x00" * 2000  # 上限 1000
    post_events(client, [image_event()])
    drain(client)
    assert images(client) == []
    assert job(client, "I1")["error_code"] == "download_too_large"
    assert list(client.app_state.settings.images_dir.iterdir()) == []


def test_image_too_large_streamed_without_length(client, fake_line):
    fake_line.stream_chunks = True
    fake_line.image_body = b"\xff\xd8\xff" + b"\x00" * 2000
    post_events(client, [image_event()])
    drain(client)
    assert images(client) == []
    assert job(client, "I1")["error_code"] == "download_too_large"
    assert list(client.app_state.settings.images_dir.iterdir()) == []


def test_image_bad_mime_rejected(client, fake_line):
    fake_line.image_body = b"GIF89a" + b"\x00" * 20
    fake_line.image_headers = {"Content-Type": "image/jpeg"}
    post_events(client, [image_event()])
    drain(client)
    assert images(client) == []
    assert job(client, "I1")["error_code"] == "download_bad_mime"
    assert list(client.app_state.settings.images_dir.iterdir()) == []


def test_image_redelivery_single_row(client, fake_line):
    post_events(client, [image_event()])
    post_events(client, [image_event()])
    drain(client)
    assert len(images(client)) == 1


def test_strip_self_mentions():
    m = {"mentionees": [{"index": 0, "length": 3, "isSelf": True}]}
    assert strip_self_mentions("@記帳 晚餐 120", m) == (True, "晚餐 120")
    other = {"mentionees": [{"index": 0, "length": 3, "isSelf": False}]}
    assert strip_self_mentions("@阿明 hi", other)[0] is False
    assert strip_self_mentions("hi", None)[0] is False
    # emoji 在前：UTF-16 索引
    m2 = {"mentionees": [{"index": 3, "length": 3, "isSelf": True}]}
    assert strip_self_mentions("😀 @記帳 hi", m2) == (True, "😀 hi")
