"""到期清除（SPEC §9.2）：每個群組的保存期限（群組時區的當地日期；沒設定＝IMAGE_RETENTION_UNTIL）當天起，每日執行。

- 已入帳收據圖片：先刪檔（檔案本來就不在也算刪掉），確定檔案不在了才寫 images.purged_at（正在用的跳過）；
  刪不掉（權限等 OSError）記警告、purged_at 留空，隔天每日排程再試。data/backups/ 裡的圖片備份一併刪（刪不掉同樣記警告、跳過）。
- event_jobs 已結束的事件：payload_json（訊息原文與模型的理解 llm_understanding）換成最小 stub（不含訊息文字）；webhook_event_id、類型、狀態、
  結果、時間都保留，重送去重照常有效。
- 機器人問發話者的問題（clarify_messages，含原句）：整個刪掉。
- 帳目、份額、audit 不動。可重複執行（已清過的不會再動）。
"""

from __future__ import annotations

import json
import logging
from datetime import date
from pathlib import Path

from .config import Settings
from .db import Database, utc_iso

log = logging.getLogger(__name__)

PAYLOAD_STUB = json.dumps({"purged": True})
IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".part"}
DONE_STATES = ("completed", "rejected", "expired", "failed")


def due(settings: Settings, today: date) -> bool:
    return today >= settings.image_retention_until


def _due_groups(settings: Settings, db: Database, today: date | None) -> tuple[list[str], list[str]]:
    """(到期的群組, 還沒到期的群組)。每個群組用自己的保存期限與時區（沒設定的用 .env）；
    today 有給（測試）就所有群組都用這天。"""
    from datetime import datetime
    from .context import tz
    from . import group_conf
    due_ids, keep = [], []
    with db.read() as conn:
        for row in conn.execute("SELECT group_id FROM groups ORDER BY group_id").fetchall():
            gs = group_conf.apply(settings, group_conf.load(conn, row["group_id"], settings))
            day = today or datetime.now(tz(gs)).date()
            (due_ids if due(gs, day) else keep).append(row["group_id"])
    return due_ids, keep


def purge(settings: Settings, db: Database, today: date | None = None,
          in_use: set[str] | frozenset = frozenset()) -> dict:
    """每個群組依自己的保存期限清除（M4d）。備份圖片：檔名是 message_id，只刪到期群組的（不屬於任何未到期群組的
    舊檔也刪）。學習紀錄檔不分群組：任一群組到期就整個刪（寧可早刪）。"""
    due_ids, keep = _due_groups(settings, db, today)
    if not due_ids:
        return {"due": False, "images": 0, "backup_files": 0, "payloads": 0, "learned_examples": 0,
                "learning_logs": 0, "clarify_messages": 0}
    gmarks = ",".join("?" * len(due_ids))
    with db.read() as conn:
        rows = conn.execute(f"SELECT message_id, path FROM images WHERE expense_id IS NOT NULL "
                            f"AND purged_at IS NULL AND group_id IN ({gmarks})", due_ids).fetchall()
        kept_ids: set[str] = set()
        if keep:
            kmarks = ",".join("?" * len(keep))
            kept_ids = {r[0] for r in conn.execute(
                f"SELECT message_id FROM images WHERE group_id IN ({kmarks})", keep)}
    images = 0
    for row in rows:
        if row["message_id"] in in_use:
            continue
        try:
            Path(row["path"]).unlink(missing_ok=True)     # 先刪檔；刪掉了（或本來就不在）才標 purged_at
        except OSError as e:
            log.warning("到期清除：收據圖片 %s 刪不掉（%s），明天再試", row["message_id"], type(e).__name__)
            continue
        with db.write() as conn:
            marked = conn.execute("UPDATE images SET purged_at=? WHERE message_id=? AND purged_at IS NULL",
                                  (utc_iso(), row["message_id"])).rowcount
        images += bool(marked)
    backup_files = 0
    backups = settings.data_dir / "backups"
    if backups.is_dir():
        for f in sorted(backups.rglob("*"), reverse=True):
            if f.is_file() and f.suffix.lower() in IMAGE_SUFFIXES and f.name.split(".")[0].lstrip(".") not in kept_ids:
                try:
                    f.unlink(missing_ok=True)
                except OSError as e:
                    log.warning("到期清除：備份圖片 %s 刪不掉（%s），明天再試", f.name, type(e).__name__)
                    continue
                backup_files += 1
    marks = ",".join("?" * len(DONE_STATES))
    with db.write() as conn:
        payloads = conn.execute(
            f"UPDATE event_jobs SET payload_json=? WHERE state IN ({marks}) AND payload_json<>? "
            f"AND group_id IN ({gmarks})",
            (PAYLOAD_STUB, *DONE_STATES, PAYLOAD_STUB, *due_ids)).rowcount
    from . import clarify, learn
    with db.write() as conn:
        learned = learn.purge(settings, conn, due_ids)   # 學到的說法：例句清空（保留正規化說法＋理解＋次數）；紀錄檔刪除
        asked = clarify.purge(conn, due_ids)             # 問發話者的問題（含原句）
    if images or backup_files or payloads or asked or any(learned.values()):
        log.info("到期清除（%d 個群組）：圖片 %d、備份圖片 %d、事件原文 %d、學到的例句 %d、學習紀錄檔 %d、提問 %d", len(due_ids),
                 images, backup_files, payloads, learned["learned_examples"], learned["learning_logs"], asked)
    return {"due": True, "images": images, "backup_files": backup_files, "payloads": payloads, **learned,
            "clarify_messages": asked}
