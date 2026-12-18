"""收件：簽章、白名單、去重、路徑限制。"""

from __future__ import annotations

import json
import threading

from app.db import connect

from .conftest import GROUP, post_events, text_event


def jobs(client):
    with connect(client.app_state.settings.db_path) as conn:
        return conn.execute("SELECT * FROM event_jobs").fetchall()


def drain(client):
    client.portal.call(client.app_state.worker.drain)


def test_valid_signature_accepted(client):
    assert post_events(client, [text_event()]).status_code == 200
    assert len(jobs(client)) == 1


def test_invalid_or_missing_signature_400(client):
    assert post_events(client, [text_event()], signature="bad").status_code == 400
    body = json.dumps({"events": []}).encode()
    assert client.post("/webhook", content=body).status_code == 400
    assert jobs(client) == []


def test_empty_events_200(client):
    assert post_events(client, []).status_code == 200


def test_unauthorized_group_ignored(client, fake_line, caplog):
    """未啟用群組沒 @我 的訊息：丟掉、不建群組列、不記內容（@我 的會回啟用卡但也不存內容：test_hosts.py）。"""
    ev = text_event(group="Cother", text="秘密內容", mention_self=False)
    with caplog.at_level("WARNING"):
        assert post_events(client, [ev]).status_code == 200
    assert jobs(client) == []
    with connect(client.app_state.settings.db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM groups WHERE group_id='Cother'").fetchone()[0] == 0
    assert "Cother" in caplog.text and "秘密內容" not in caplog.text
    drain(client)
    assert fake_line.replies == []


def test_non_group_source_ignored(client):
    ev = text_event()
    ev["source"] = {"type": "user", "userId": "U1"}
    assert post_events(client, [ev]).status_code == 200
    assert jobs(client) == []


def test_duplicate_redelivery_single_row_and_reply(client, fake_line):
    ev = text_event(mention_self=True)
    assert post_events(client, [ev]).status_code == 200
    first = jobs(client)[0]["first_received_at"]
    drain(client)
    ev["deliveryContext"]["isRedelivery"] = True
    assert post_events(client, [ev]).status_code == 200
    drain(client)
    rows = jobs(client)
    assert len(rows) == 1
    assert rows[0]["first_received_at"] == first
    assert len(fake_line.replies) == 1


def test_concurrent_redelivery_single_row_and_reply(client, fake_line):
    ev = text_event(mention_self=True)
    codes = []
    threads = [threading.Thread(target=lambda: codes.append(post_events(client, [ev]).status_code))
               for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert codes == [200] * 8
    assert len(jobs(client)) == 1

    async def two_workers():
        import asyncio
        w = client.app_state.worker
        await asyncio.gather(w.drain(), w.drain())

    client.portal.call(two_workers)
    assert len(fake_line.replies) == 1


def test_db_failure_returns_5xx(client):
    client.app_state.db.path = client.app_state.settings.data_dir / "missing-dir" / "x.db"
    assert post_events(client, [text_event()]).status_code == 500


def test_unknown_paths_404(client):
    assert client.get("/").status_code == 404
    assert client.get("/webhook").status_code == 404
    assert client.post("/other").status_code == 404
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert client.get(path).status_code == 404


def test_groups_row_created(client):
    post_events(client, [text_event()])
    with connect(client.app_state.settings.db_path) as conn:
        assert conn.execute("SELECT group_id FROM groups").fetchone()[0] == GROUP
