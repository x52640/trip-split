#!/usr/bin/env python3
"""一次性清理（SPEC §9.1，2026-12-18）：改版前已存的「機器人沒理的訊息」原文，套用同一個 db.ignored_stub。

    .venv/bin/python scripts/strip_ignored_payloads.py [--db data/ledger.db] [--dry-run]

判斷「沒理」用資料庫裡已存的狀態（finish_job 對沒理的事件一律這樣寫，舊資料也一樣）：
- event_type = message.text、state = completed、reply_status = skipped、error_code 與 result_json 都是 NULL
  （有回覆或有處理結果的事件，close_job 都會寫 result_json；逾時／失敗有 error_code）；
- 而且訊息沒有 @ 機器人（mention.mentionees 沒有 isSelf）——多一層保險，有 @ 的一律不動；
- 還沒清過（沒有 stripped、不是 retention 的 {"purged": true}）。
冪等：再跑一次只會是 0。只印筆數，不印任何訊息內容。--dry-run 只數不改。
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.db import connect, ignored_stub  # noqa: E402

CANDIDATES = ("SELECT webhook_event_id, payload_json FROM event_jobs "
              "WHERE event_type='message.text' AND state='completed' AND reply_status='skipped' "
              "AND error_code IS NULL AND result_json IS NULL "
              "AND json_valid(payload_json) AND json_extract(payload_json, '$.type')='message' "
              "AND json_extract(payload_json, '$.stripped') IS NULL "
              "AND json_extract(payload_json, '$.purged') IS NULL")


def mentions_bot(payload: dict) -> bool:
    mention = (payload.get("message") or {}).get("mention") or {}
    return any(isinstance(m, dict) and m.get("isSelf") for m in mention.get("mentionees") or [])


def strip_ignored(conn: sqlite3.Connection, dry_run: bool = False) -> dict:
    """→ {"candidates": 符合狀態條件的, "skipped_mention": 有 @ 機器人而不動的, "stripped": 換成 stub 的}。
    挑選和改寫在同一個寫入交易裡（BEGIN IMMEDIATE 先拿寫鎖）；UPDATE 只在 payload 還是剛讀到的原樣時才改，
    不會蓋掉同時寫入的 retention {"purged": true}。dry-run 用唯讀交易，不改任何東西。"""
    conn.execute("BEGIN" if dry_run else "BEGIN IMMEDIATE")
    try:
        rows = conn.execute(CANDIDATES).fetchall()
        out = {"candidates": len(rows), "skipped_mention": 0, "stripped": 0}
        for row in rows:
            payload = json.loads(row["payload_json"])
            if mentions_bot(payload):
                out["skipped_mention"] += 1
                continue
            if dry_run:
                out["stripped"] += 1
                continue
            out["stripped"] += conn.execute(
                "UPDATE event_jobs SET payload_json=? WHERE webhook_event_id=? AND payload_json=?",
                (json.dumps(ignored_stub(payload), ensure_ascii=False), row["webhook_event_id"],
                 row["payload_json"])).rowcount
        conn.execute("ROLLBACK" if dry_run else "COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="清掉改版前存下的、機器人沒理的訊息原文")
    ap.add_argument("--db", help="ledger.db 路徑（預設讀 .env 的設定）")
    ap.add_argument("--dry-run", action="store_true", help="只數不改")
    a = ap.parse_args(argv)
    if a.db:
        path = Path(a.db)
    else:
        from app.config import Settings
        path = Settings.load().db_path
    if not path.is_file():
        print(f"找不到資料庫：{path}", file=sys.stderr)
        return 2
    conn = connect(path)
    try:
        out = strip_ignored(conn, a.dry_run)
    finally:
        conn.close()
    print(("（dry-run，沒有修改）" if a.dry_run else "") +
          f"符合條件 {out['candidates']}、有 @ 機器人不動 {out['skipped_mention']}、"
          f"{'將清除' if a.dry_run else '已清除'} {out['stripped']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
