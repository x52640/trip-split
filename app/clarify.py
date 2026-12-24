"""機器人問發話者的問題（SPEC §7.5）：送出的訊息 id → 原句與問答紀錄（clarify_messages）。

原發話者長按回覆那則問題（不用 @）→ worker 把「原句＋問題＋回答」再給 LLM 理解一次（intent.followup_plan）。
只有原發話者能回答；同一題最多追問 MAX_FOLLOWUPS 次（intent.py）。24 小時後清掉；到期整群刪除時一併刪（app/deletion.py）。
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

from .db import utc_iso

TTL_HOURS = 24
BY_EVENT = "by_event"            # payload：正在答這題的事件編號（db.finish_job 也讀）
NEXT_CHOICE = "next_choice"      # payload：那個事件又出的按鈕題編號（db.finish_job 也讀）


def remember(conn, group_id: str, message_ids: list[str], payload: dict) -> None:
    """payload：user_id、text、mentions、llm_text、history、question、rounds。"""
    now = datetime.now(UTC)
    body = json.dumps(payload, ensure_ascii=False)
    for mid in message_ids:
        conn.execute("INSERT OR REPLACE INTO clarify_messages (group_id, message_id, user_id, payload, rounds, at) "
                     "VALUES (?,?,?,?,?,?)",
                     (group_id, mid, payload["user_id"], body, int(payload["rounds"]), utc_iso(now)))
    conn.execute("DELETE FROM clarify_messages WHERE at<?", (utc_iso(now - timedelta(hours=TTL_HOURS)),))


def quoted(conn, group_id: str, message_id: str | None, user_id: str | None) -> dict | None:
    """引用的是機器人的問題，而且回答的人就是原發話者 → payload（含 message_id）；否則 None（照一般訊息處理）。"""
    if not message_id or not user_id:
        return None
    row = conn.execute("SELECT * FROM clarify_messages WHERE group_id=? AND message_id=? AND at>=?",
                       (group_id, message_id,
                        utc_iso(datetime.now(UTC) - timedelta(hours=TTL_HOURS)))).fetchone()
    if row is None or row["user_id"] != user_id:
        return None
    return {**json.loads(row["payload"]), "message_id": message_id}


def hold(conn, group_id: str, message_id: str, event_id: str) -> bool:
    """開始照回答記帳之前：這題記下是哪個事件在答（BY_EVENT），結束事件的同一個交易才刪（context.close_job）——
    中途重啟同一個事件還能接著答。題目不在、別的事件還在答、已經答過 → False（同一題不會記兩次）。
    分法的提問卡（§8.4a）同時有按鈕：長按回覆答了 → 這個人還開著的答案按鈕作廢（不會記兩次）。"""
    row = conn.execute("SELECT user_id, payload FROM clarify_messages WHERE group_id=? AND message_id=?",
                       (group_id, message_id)).fetchone()
    if row is None or _held(conn, json.loads(row["payload"]), event_id) \
            or not drop_next(conn, group_id, message_id, event_id):
        return False
    conn.execute("UPDATE clarify_messages SET payload=json_set(payload, ?, ?) WHERE group_id=? AND message_id=?",
                 (f"$.{BY_EVENT}", event_id, group_id, message_id))
    conn.execute("UPDATE pending_choices SET state='cancelled', resolved_at=? WHERE group_id=? AND user_id=? "
                 "AND kind='ask' AND state='open'", (utc_iso(), group_id, row["user_id"]))
    return True


def _held(conn, payload: dict, event_id: str) -> bool:
    """別的事件正在答這題（還沒結束，含重啟後重新排隊的）。"""
    by = payload.get(BY_EVENT)
    if by is None or by == event_id:
        return False
    job = conn.execute("SELECT state FROM event_jobs WHERE webhook_event_id=?", (by,)).fetchone()
    return job is not None and job["state"] in ("queued", "processing")


def drop_next(conn, group_id: str, message_id: str, event_id: str) -> bool:
    """上一次答到一半停掉，出了但沒送出的下一題（NEXT_CHOICE，例：幣別題）→ 作廢，不然打字會答到它、再多記一筆。
    那題已經被答掉＝這筆記過了 → 這題也關掉，回 False（不要再答）。別的事件還在答 → 不動它的。"""
    row = conn.execute("SELECT payload FROM clarify_messages WHERE group_id=? AND message_id=?",
                       (group_id, message_id)).fetchone()
    payload = json.loads(row["payload"]) if row is not None else {}
    if NEXT_CHOICE not in payload or _held(conn, payload, event_id):
        return True
    asked = conn.execute("SELECT state FROM pending_choices WHERE choice_id=?", (payload[NEXT_CHOICE],)).fetchone()
    if asked is not None and asked["state"] == "done":
        close(conn, group_id, message_id)
        return False
    conn.execute("UPDATE pending_choices SET state='cancelled', resolved_at=? WHERE choice_id=? AND state='open'",
                 (utc_iso(), payload[NEXT_CHOICE]))
    conn.execute("UPDATE clarify_messages SET payload=json_remove(payload, ?) WHERE group_id=? AND message_id=?",
                 (f"$.{NEXT_CHOICE}", group_id, message_id))
    return True


def note_next(conn, group_id: str, message_id: str, choice_id: str) -> None:
    """答這題的事件又出了一題按鈕題（choices.create）：記下編號，沒送出就停掉時才找得到（drop_next、db.finish_job）。"""
    conn.execute("UPDATE clarify_messages SET payload=json_set(payload, ?, ?) WHERE group_id=? AND message_id=?",
                 (f"$.{NEXT_CHOICE}", choice_id, group_id, message_id))


def close(conn, group_id: str, message_id: str) -> None:
    """這題答完了 → 刪掉（跟結束事件同一個交易）。"""
    conn.execute("DELETE FROM clarify_messages WHERE group_id=? AND message_id=?", (group_id, message_id))


def forget_text(conn, group_id: str, user_id: str, text: str) -> None:
    """按了提問卡的答案按鈕 → 同一句的長按回覆題目作廢（不會記兩次）。"""
    for row in conn.execute("SELECT message_id, payload FROM clarify_messages WHERE group_id=? AND user_id=?",
                            (group_id, user_id)).fetchall():
        if json.loads(row["payload"]).get("text") == text:
            conn.execute("DELETE FROM clarify_messages WHERE group_id=? AND message_id=?",
                         (group_id, row["message_id"]))


def purge(conn, group_ids: list[str]) -> int:
    """這些群組的問題（含原句）全部刪掉。"""
    if not group_ids:
        return 0
    marks = ",".join("?" * len(group_ids))
    return conn.execute(f"DELETE FROM clarify_messages WHERE group_id IN ({marks})", group_ids).rowcount
