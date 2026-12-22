"""整群刪除（settlement-report 規格 §5.5、§5.5c）：一個群組的所有資料一次刪光。

- 一個寫入交易（db.connect 對所有連線開 secure_delete，刪掉的內容當場清零）：
  依外鍵從葉子往根刪 → host_audit 裡含這個 groupId 的列匿名化 → llm_usage 改寫成匿名代號 deleted:<12 碼>
  → 寫墓碑 deleted_groups（不存 groupId、不存名稱）→ 被刪收據的檔名一律寫 pending_file_deletes(kind=mirror)
  （scripts/backup.py 刪備份鏡像那份）。
- 群組有其他 queued／processing 事件 → 不刪（回 None）；exclude＝不算的事件（手動刪除當下那個 postback）。
- 要刪的檔（收據、data/backups/ 裡同名的圖片備份、logs/learning.jsonl 含 .1——全域檔分不出群組，整檔刪）
  在同一個交易裡先寫進 pending_file_deletes(kind=file)；交易提交後 wal_checkpoint(TRUNCATE)（沒完成回
  checkpoint_ok=False，呼叫端下一小時再試），再逐一刪檔、刪成功才刪列。刪不掉、或中途當機／丟例外，
  列都還在，每小時 retry_files() 重試。不做孤兒檔掃描。
- check：呼叫端在刪除交易裡重新驗資格（排程判斷是在交易外讀的，期間可能被延後、重新啟用…）。
- 不退群、不發通知（網路操作由 worker 在交易外做）。
"""

from __future__ import annotations

import json
import logging
import secrets
import sqlite3
from collections.abc import Callable
from pathlib import Path

from .config import Settings
from .db import Database, utc_iso
from .usage_stats import DELETED_PREFIX

log = logging.getLogger(__name__)

ACTIVE_STATES = ("queued", "processing")
IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".part"}
BACKUPS_DIR = "backups"

# 這一趟的資料（〔結束這趟〕也刪這些；§5.7）：依外鍵從葉子往根。images 參照 expenses，排在 expenses 前面。
TRIP_TABLES = (
    ("expense_shares", "expense_id IN (SELECT expense_id FROM expenses WHERE group_id=?)"),
    ("audit_log", "group_id=?"),
    ("bot_messages", "group_id=?"),
    ("pending_choices", "group_id=?"),
    ("clarify_messages", "group_id=?"),
    ("fx_quotes", "group_id=?"),
    ("fx_rates_set", "group_id=?"),
    ("images", "group_id=?"),
    ("expenses", "group_id=?"),
)
# 整群刪除（§5.5 資料 1）：這一趟的資料＋群組本身。learned_messages 參照 learned_phrases，排在前面。
_DELETE_ORDER = (
    *TRIP_TABLES,
    ("learned_messages", "group_id=?"),
    ("learned_phrases", "group_id=?"),
    ("members", "group_id=?"),
    ("event_jobs", "group_id=?"),
    ("host_requests", "group_id=?"),
    ("usage_alerts", "scope=?"),            # 參數另給 'group:<id>'
    ("group_settings", "group_id=?"),
    ("groups", "group_id=?"),
)


def new_ref() -> str:
    return DELETED_PREFIX + secrets.token_hex(6)


def busy(conn: sqlite3.Connection, group_id: str, exclude: tuple[str, ...] | list[str] = ()) -> bool:
    """群組有其他 queued／processing 事件（不算 exclude 裡的）。"""
    rows = conn.execute("SELECT webhook_event_id FROM event_jobs WHERE group_id=? AND state IN (?,?)",
                        (group_id, *ACTIVE_STATES)).fetchall()
    return any(r[0] not in exclude for r in rows)


def _anonymize_audit(conn: sqlite3.Connection, group_id: str, ref: str) -> int:
    """host_audit.detail_json 含這個 groupId 的列：groupId 換成匿名代號；申請那筆的群組名稱、申請人名字刪掉。"""
    n = 0
    for row in conn.execute("SELECT id, detail_json FROM host_audit WHERE instr(detail_json, ?) > 0",
                            (group_id,)).fetchall():
        try:
            detail = json.loads(row["detail_json"])
        except ValueError:
            detail = None
        if not isinstance(detail, dict):
            new = row["detail_json"].replace(group_id, ref)
        else:
            if detail.get("group") == group_id:
                detail["group"] = ref
                detail.pop("name", None)
                detail.pop("group_name", None)
            if isinstance(detail.get("disabled_groups"), list):
                detail["disabled_groups"] = [ref if g == group_id else g for g in detail["disabled_groups"]]
            new = json.dumps(detail, ensure_ascii=False).replace(group_id, ref)   # 其他欄位裡的也一起換
        conn.execute("UPDATE host_audit SET detail_json=? WHERE id=?", (new, row["id"]))
        n += 1
    return n


def _wipe(conn: sqlite3.Connection, settings: Settings, group_id: str, reason: str, tombstone: bool) -> dict:
    """呼叫端持有寫入交易。要刪的檔（所有收據列的 path、data/backups/ 同名圖片備份、學習紀錄檔）在這個交易裡
    先寫進 pending_file_deletes(kind=file)：提交後刪檔前當機或丟例外，下一小時 retry_files 照樣會刪。"""
    gs = conn.execute("SELECT owner_user_id FROM group_settings WHERE group_id=?", (group_id,)).fetchone()
    owner = gs["owner_user_id"] if gs is not None else None
    expenses = conn.execute("SELECT COUNT(*) FROM expenses WHERE group_id=? AND status='active'",
                            (group_id,)).fetchone()[0]
    images = conn.execute("SELECT message_id, path FROM images WHERE group_id=?", (group_id,)).fetchall()
    for table, where in _DELETE_ORDER:
        arg = f"group:{group_id}" if table == "usage_alerts" else group_id
        conn.execute(f"DELETE FROM {table} WHERE {where}", (arg,))
    ref = new_ref()
    audit = _anonymize_audit(conn, group_id, ref)
    usage = conn.execute("UPDATE llm_usage SET group_id=? WHERE group_id=?", (ref, group_id)).rowcount
    now = utc_iso()
    if tombstone or usage:          # 沒啟用過的群組只有改寫到用量時才需要墓碑（後台歸屬用）
        conn.execute("INSERT INTO deleted_groups (ref, owner_user_id, deleted_at, reason) VALUES (?,?,?,?)",
                     (ref, owner, now, reason))
    pending = _queue_files(conn, settings, images, now, learning=tombstone)
    return {"ref": ref, "reason": reason, "expenses": expenses, "images": len(images), "audit_rows": audit,
            "usage_rows": usage, "pending": pending}


def _queue_files(conn: sqlite3.Connection, settings: Settings, images: list, now: str, learning: bool
                 ) -> list[tuple[int, Path]]:
    """被刪的收據：檔名寫 pending_file_deletes(kind=mirror)（backup.py 刪鏡像那份）；要刪的檔（收據、data/backups/
    同名圖片備份、learning＝學習紀錄檔）寫 kind=file。呼叫端持有寫入交易；提交後用 remove_files 刪。"""
    names = sorted({Path(r["path"]).name for r in images if r["path"]})
    conn.executemany("INSERT INTO pending_file_deletes (path, kind, at) VALUES (?, 'mirror', ?)",
                     [(n, now) for n in names])
    # purged_at 有值的列也納入（unlink missing_ok）：寧可多試一次，不漏刪
    files = [Path(r["path"]) for r in images if r["path"]]
    files += _backup_images(settings, {r["message_id"] for r in images})
    if learning:                    # 學習紀錄檔分不出群組：整檔刪（§5.5；沒啟用過的群組不會寫進去）
        files += learning_logs(settings)
    return [(conn.execute("INSERT INTO pending_file_deletes (path, kind, at) VALUES (?, 'file', ?)",
                          (str(f), now)).lastrowid, f) for f in dict.fromkeys(files)]


def end_trip(conn: sqlite3.Connection, settings: Settings, group_id: str, now_iso: str, retention_until: str
             ) -> dict:
    """〔結束這趟、開新旅程〕的資料部分（§5.7；呼叫端持有寫入交易、已確認沒有其他進行中事件）：
    刪這趟的帳、份額、audit、收據列、換匯、匯率、bot 訊息對照、待選、提問、已結束的事件；學到的說法清空例句；
    成員全部設回未加入（暱稱、別名保留，各自按加入會帶回舊暱稱；Q13=c；代加入的人同樣設回未加入、清掉負責人／
    一起結算／接手快照，virtual-members §5.12；已離開或停用的人的收款帳號清掉）；設定重設成新旅程、換新的旅程記號。
    回傳 expenses、images 與 pending（提交後交給 remove_files 刪的檔）。"""
    from . import group_conf, ledger
    expenses = conn.execute("SELECT COUNT(*) FROM expenses WHERE group_id=? AND status='active'",
                            (group_id,)).fetchone()[0]
    images = conn.execute("SELECT message_id, path FROM images WHERE group_id=?", (group_id,)).fetchall()
    for table, where in TRIP_TABLES:
        conn.execute(f"DELETE FROM {table} WHERE {where}", (group_id,))
    # 已結束的事件：內容清掉、列留著當 webhook 去重紀錄（§5.7 的「刪已結束的 event_jobs」改成清內容）。
    # 整列刪掉的話，LINE 重送上一趟的舊事件會被當新事件重做（例：舊的〔確定〕、舊的記帳訊息）。
    # 不用「事件時間早於 trip_started_at 就拒收」：LINE 的 timestamp 跟本機時鐘有誤差，結束後幾秒內的新訊息會被誤擋。
    conn.execute(f"UPDATE event_jobs SET payload_json='{{\"stripped\": true}}', result_json=NULL "
                 f"WHERE group_id=? AND state NOT IN ({','.join('?' * len(ACTIVE_STATES))})",
                 (group_id, *ACTIVE_STATES))
    conn.execute("UPDATE learned_phrases SET example_text='' WHERE group_id=? AND example_text<>''", (group_id,))
    # 代加入的人跟真人一樣設回未加入（名字、別名、in_default 留著，新旅程按〔加回上次的 N 位家人朋友〕帶回）；
    # 負責人、一起結算（組也清掉；joint-settlement §5.1）、接手快照清掉（virtual-members §5.2 鐵則 4、§5.12）。作廢列不動。
    # 收款帳號：還在群組裡的人留著（下一趟不用重填），已離開或停用的人清掉（remittance-info §5.5）。要在下面全部設成 active=0 之前做。
    conn.execute("UPDATE members SET remit_bank=NULL, remit_account=NULL WHERE group_id=? AND active=0", (group_id,))
    conn.execute("UPDATE members SET registered=0, active=0, caretaker_id=NULL, settle_joint=0, settle_group=NULL, "
                 "settle_rev=settle_rev+1, claim_info=NULL WHERE group_id=? AND kind<>'void'", (group_id,))
    group_conf.update(conn, group_id, trip_start=None, trip_end=None, trip_started_at=now_iso,
                      retention_until=retention_until, delete_extended=0, delete_notice_at=None,
                      delete_announced_on=None, delete_requested_at=None, delete_last_try_on=None,
                      setup_step="country")
    conn.execute("UPDATE groups SET roster_ready=0, trip_ref=? WHERE group_id=?",
                 (group_conf.new_trip_ref(), group_id))
    ledger.bump_version(conn, group_id)
    pending = _queue_files(conn, settings, images, now_iso, learning=True)
    return {"expenses": expenses, "images": len(images), "pending": pending}


def checkpoint(db: Database) -> bool:
    """PRAGMA wal_checkpoint(TRUNCATE)；回傳值第一欄 0＝完成（WAL 清空）。忙碌（有讀取者）→ False。"""
    try:
        with db.read() as conn:
            row = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        return row is not None and row[0] == 0
    except sqlite3.Error as e:
        log.warning("wal_checkpoint 失敗：%s", type(e).__name__)
        return False


def _unlink(path: Path) -> bool:
    try:
        path.unlink(missing_ok=True)
        return True
    except OSError as e:
        log.warning("刪檔失敗（%s），之後重試", type(e).__name__)
        return False


def _backup_images(settings: Settings, message_ids: set[str]) -> list[Path]:
    """data/backups/ 裡檔名是這些 message_id 的圖片備份（檔名＝message_id，含下載中的 .<id>.part；不碰 DB 備份檔）。"""
    root = settings.data_dir / BACKUPS_DIR
    if not message_ids or not root.is_dir():
        return []
    return [f for f in sorted(root.rglob("*")) if f.is_file() and f.suffix.lower() in IMAGE_SUFFIXES
            and f.name.lstrip(".").split(".")[0] in message_ids]


def learning_logs(settings: Settings) -> list[Path]:
    p = settings.learning_log
    return [p, p.with_name(p.name + ".1")]


def remove_files(db: Database, pending: list[tuple[int, Path]]) -> tuple[int, int]:
    """逐一刪 pending_file_deletes(kind=file) 的列；刪掉（或本來就不在）才刪列。回傳 (刪掉的檔, 還待重試)。"""
    done, removed = [], 0
    for rid, p in pending:
        existed = p.exists()
        if _unlink(p):
            done.append(rid)
            removed += existed
    if done:
        with db.write() as conn:
            conn.executemany("DELETE FROM pending_file_deletes WHERE id=?", [(i,) for i in done])
    return removed, len(pending) - len(done)


def delete_group(settings: Settings, db: Database, group_id: str, reason: str,
                 exclude: tuple[str, ...] | list[str] = (), tombstone: bool = True,
                 check: Callable[[sqlite3.Connection], bool] | None = None) -> dict | None:
    """刪光一個群組。群組不存在、有其他進行中事件、或 check(conn)（呼叫端在同一個寫入交易裡重新驗資格）
    不成立 → None（什麼都沒改）。
    回傳摘要：expenses（有效帳筆數）、images（收據張數）、files（刪掉的檔）、pending_files、checkpoint_ok、
    bot_left（刪之前 bot 是否已不在群組；呼叫端決定要不要退群）。"""
    with db.write() as conn:
        exists = conn.execute("SELECT 1 FROM groups WHERE group_id=?", (group_id,)).fetchone()
        if exists is None or busy(conn, group_id, exclude) or (check is not None and not check(conn)):
            return None
        left = conn.execute("SELECT bot_left_at FROM group_settings WHERE group_id=?", (group_id,)).fetchone()
        out = _wipe(conn, settings, group_id, reason, tombstone)
    # 以下都在交易提交之後：資料已刪，任何一步出錯都不能讓呼叫端當成「沒刪」（退群、checkpoint 重試照做）
    out["bot_left"] = bool(left and left["bot_left_at"])
    try:
        out["checkpoint_ok"] = checkpoint(db)
    except Exception:   # noqa: BLE001
        log.exception("刪除後 checkpoint 失敗，之後重試")
        out["checkpoint_ok"] = False
    pending = out.pop("pending")
    try:
        out["files"], out["pending_files"] = remove_files(db, pending)
    except Exception:   # noqa: BLE001 — 待刪列在刪除交易裡就寫好了，retry_files 會接手
        log.exception("刪除後刪檔失敗，之後重試")
        out["files"], out["pending_files"] = 0, len(pending)
    log.info("整群刪除（%s）：帳 %d 筆、收據 %d 張、檔案 %d、待重試 %d", reason, out["expenses"], out["images"],
             out["files"], out["pending_files"])
    return out


def retry_files(db: Database) -> int:
    """pending_file_deletes(kind=file) 重試：刪掉（或已不在）就刪列。回傳這次清掉幾列。"""
    with db.read() as conn:
        rows = conn.execute("SELECT id, path FROM pending_file_deletes WHERE kind='file'").fetchall()
    done = [r["id"] for r in rows if _unlink(Path(r["path"]))]
    if done:
        with db.write() as conn:
            conn.executemany("DELETE FROM pending_file_deletes WHERE id=?", [(i,) for i in done])
    return len(done)
