"""機器人問發話者的問題（SPEC §7.5）：送出的訊息 id → 原句與問答紀錄（clarify_messages）。

原發話者長按回覆那則問題（不用 @）→ worker 把「原句＋問題＋回答」再給 LLM 理解一次（intent.followup_plan）。
只有原發話者能回答；同一題最多追問 MAX_FOLLOWUPS 次（intent.py）。24 小時後清掉；到期整群刪除時一併刪（app/deletion.py）。
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

from .db import utc_iso

TTL_HOURS = 24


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


def take(conn, group_id: str, message_id: str) -> bool:
    """回答被處理了 → 刪掉這題（同一題不能答兩次）；並發時只有一個會成功。
    分法的提問卡（§8.4a）同時有按鈕：長按回覆答了 → 這個人還開著的答案按鈕作廢（不會記兩次）。"""
    row = conn.execute("SELECT user_id FROM clarify_messages WHERE group_id=? AND message_id=?",
                       (group_id, message_id)).fetchone()
    taken = conn.execute("DELETE FROM clarify_messages WHERE group_id=? AND message_id=?",
                         (group_id, message_id)).rowcount == 1
    if taken:
        conn.execute("UPDATE pending_choices SET state='cancelled', resolved_at=? WHERE group_id=? AND user_id=? "
                     "AND kind='ask' AND state='open'", (utc_iso(), group_id, row["user_id"]))
    return taken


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
