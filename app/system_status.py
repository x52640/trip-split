"""系統狀態（擁有者後台規格 §5.5）：程序心跳（app_heartbeat）與後台的 system 欄位。

- 心跳：lifespan 啟動時 record_start 寫 started_at／pid／version，**同時把 worker_at 清成 NULL**（不沿用上一個程序）；
  worker 有實際進度才 touch_worker（claim 到事件、或一輪 process_available 沒有例外地結束；30 秒節流在 worker）。
- db_part：在呼叫端的唯讀交易（Database.snapshot）裡讀心跳、卡住／失敗事件、模型路由。
- file_part：在任何交易之外讀備份狀態檔、健康檢查狀態檔、檔案大小、磁碟剩餘。
- 回應只有時間、數字、固定的分類字串；不回任何路徑、例外原文、userId、groupId。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .config import Settings
from .db import Database, utc_iso

log = logging.getLogger(__name__)

HEARTBEAT_THROTTLE_SEC = 30        # worker 心跳最多幾秒寫一次
STUCK_AFTER = timedelta(minutes=10)
FAILED_WINDOW = timedelta(hours=24)
FAILED_TOP = 5
BACKUP_STALE = timedelta(hours=26)
WORKER_STALE = timedelta(minutes=2)
HEALTHCHECK_STALE = timedelta(minutes=15)
BACKUP_STATUS_FILE = "backup-status.json"     # <DATA_DIR>/backup-status.json（scripts/backup.py 寫）
HEALTHCHECK_FILE = "healthcheck.json"         # <DATA_DIR>/healthcheck.json（scripts/healthcheck.py 寫）
MAX_STATUS_BYTES = 64 * 1024
_CODE_RE = re.compile(r"[a-z0-9_]{1,40}")
_BACKUP_RESULT = {0: "ok", 1: "local_failed", 2: "mirror_warn"}
_MIRROR = ("off", "ok", "failed", "warn")


# ---- 心跳 ----

def record_start(db: Database, settings: Settings, now: str | None = None) -> None:
    """程序啟動：寫 started_at、pid、version，清掉上一個程序的 worker_at。失敗只寫 log（不擋啟動）。"""
    try:
        with db.write() as conn:
            conn.execute(
                "INSERT INTO app_heartbeat (id, started_at, pid, version, worker_at) VALUES (1,?,?,?,NULL) "
                "ON CONFLICT(id) DO UPDATE SET started_at=excluded.started_at, pid=excluded.pid, "
                "version=excluded.version, worker_at=NULL",
                (now or utc_iso(), os.getpid(), settings.base.app_version or None))
    except Exception:   # noqa: BLE001 — 心跳失敗只寫 log
        log.warning("寫入啟動心跳失敗", exc_info=True)


def touch_worker(conn: sqlite3.Connection, now: str | None = None) -> None:
    """worker 有實際進度（呼叫端持有交易、負責節流）。"""
    conn.execute("INSERT INTO app_heartbeat (id, worker_at) VALUES (1, ?) "
                 "ON CONFLICT(id) DO UPDATE SET worker_at=excluded.worker_at", (now or utc_iso(),))


# ---- 後台 system 欄位 ----

def llm_mode(settings: Settings) -> str:
    """off（讀圖停用）／subscription（只訂閱）／api（只 API）／routed（訂閱＋API）；同 main.build_extractor 的判斷。"""
    env = settings.base
    if not env.claude_bin or not (env.claude_token_file or env.anthropic_api_key_file):
        return "off"
    if not env.claude_token_file:
        return "api"
    return "routed" if env.anthropic_api_key_file else "subscription"


def db_part(conn: sqlite3.Connection, settings: Settings, now: datetime) -> dict:
    """在呼叫端的唯讀交易裡讀：心跳、卡住事件、近 24 小時失敗、模型路由。"""
    hb = conn.execute("SELECT started_at, version, worker_at FROM app_heartbeat WHERE id=1").fetchone()
    started = hb["started_at"] if hb is not None else None
    stuck_before = utc_iso(now - STUCK_AFTER)
    stuck = conn.execute("SELECT COUNT(*) FROM event_jobs WHERE state IN ('queued','processing') AND updated_at<?",
                         (stuck_before,)).fetchone()[0]
    oldest = conn.execute("SELECT updated_at, event_type FROM event_jobs WHERE state IN ('queued','processing') "
                          "AND updated_at<? ORDER BY updated_at LIMIT 1", (stuck_before,)).fetchone()
    since = utc_iso(now - FAILED_WINDOW)
    codes = conn.execute("SELECT error_code, COUNT(*) AS n FROM event_jobs WHERE state IN ('failed','expired') "
                         "AND updated_at>=? GROUP BY error_code ORDER BY n DESC, error_code LIMIT ?",
                         (since, FAILED_TOP)).fetchall()
    failed = conn.execute("SELECT COUNT(*) FROM event_jobs WHERE state IN ('failed','expired') AND updated_at>=?",
                          (since,)).fetchone()[0]
    mode = llm_mode(settings)
    route = None
    if mode == "routed":
        r = conn.execute("SELECT mode, retry_at FROM llm_route WHERE id=1").fetchone()
        route = {"mode": r["mode"], "retry_at": r["retry_at"]} if r is not None else None
    return {
        "started_at": started,
        "uptime_sec": _age_sec(started, now),
        "version": (hb["version"] if hb is not None else None) or "",
        "worker_heartbeat_at": hb["worker_at"] if hb is not None else None,
        "stuck_events": {"count": stuck, "oldest_at": oldest["updated_at"] if oldest else None,
                         "oldest_type": oldest["event_type"] if oldest else None},
        "failed_24h": {"count": failed, "by_code": [{"code": c["error_code"] or "unknown", "count": c["n"]}
                                                    for c in codes]},
        "llm_mode": {"mode": mode, "route": route},
    }


def source_id(db: Path) -> str:
    """DB 的識別碼；必須跟 scripts/backup.py 的 source_id 一致（tests 鎖住）。"""
    return hashlib.sha256(str(Path(db).resolve()).encode("utf-8")).hexdigest()[:16]


HEALTHCHECK_FALLBACK = Path(__file__).resolve().parent.parent / "logs" / HEALTHCHECK_FILE   # DATA_DIR 寫不進去時的備援


def _newest_healthcheck(data: Path) -> dict | None:
    """健康檢查狀態檔：<DATA_DIR> 與備援位置（scripts/healthcheck.py 的 FALLBACK_STATE）取 checked_at 較新的。"""
    best, best_at = None, None
    for path in (data / HEALTHCHECK_FILE, HEALTHCHECK_FALLBACK):
        raw = _read_json(path)
        at = _iso_or_none(raw.get("checked_at")) if isinstance(raw, dict) else None
        if at is not None and (best_at is None or at > best_at):
            best, best_at = raw, at
    return best


def file_part(settings: Settings) -> dict:
    """在任何交易之外讀：備份狀態檔、健康檢查狀態檔、DB 檔大小、磁碟剩餘。讀不到 → None／readable=False。"""
    data = settings.base.data_dir
    try:
        db_size = settings.base.db_path.stat().st_size
    except OSError:
        db_size = None
    try:
        disk_free = shutil.disk_usage(data).free
    except OSError:
        disk_free = None
    hc = _newest_healthcheck(data)
    db = settings.base.db_path.resolve()          # 跟 scripts/backup.py 寫的位置、source_id 同一個基準
    raw = _read_json(db.parent / BACKUP_STATUS_FILE)
    if isinstance(raw, dict) and raw.get("source_id") != source_id(db):
        raw = None                                  # 不是 bot 這個 DB 的備份（或舊檔沒有 source_id）→ 讀不到
    return {"last_backup": backup_status(raw),
            "health_check_at": _iso_or_none(hc.get("checked_at")) if hc else None,
            "db_size": db_size, "disk_free": disk_free}


def backup_status(raw: dict | None) -> dict:
    """備份狀態檔（scripts/backup.py 寫）→ 後台要的欄位；檔不存在、壞掉、欄位不對 → readable=False。
    error 只收固定的分類字串（小寫英數底線）；local_file、local_size 不回（後台不需要）。"""
    bad = {"readable": False, "attempt_at": None, "local_ok_at": None, "result": None, "mirror": None,
           "error": None}
    if not raw or not isinstance(raw, dict):
        return bad
    code = raw.get("exit")
    attempt = _iso_or_none(raw.get("attempt_at"))
    if not isinstance(code, int) or isinstance(code, bool) or code not in _BACKUP_RESULT or attempt is None:
        return bad
    mirror, error = raw.get("mirror"), raw.get("error")
    mirror = mirror if isinstance(mirror, str) else None
    return {"readable": True, "attempt_at": attempt, "local_ok_at": _iso_or_none(raw.get("local_ok_at")),
            "result": _BACKUP_RESULT[code], "mirror": mirror if mirror in _MIRROR else None,
            "error": error if isinstance(error, str) and _CODE_RE.fullmatch(error) else None}


def level(system: dict, now: datetime) -> tuple[str, list[str]]:
    """狀態列顏色（§5.5）與原因代碼。紅：有卡住事件、worker 心跳超過 2 分鐘（啟動 2 分鐘後還沒有心跳也算）、
    健康檢查超過 15 分鐘沒跑（含從沒跑過）。黃：最後一次本機備份成功超過 26 小時、讀不到備份狀態、
    最後一次備份是鏡像失敗／警告或本機失敗、近 24 小時有失敗事件。"""
    red, yellow = [], []
    if system["stuck_events"]["count"]:
        red.append("stuck_events")
    started = _parse(system["started_at"])
    worker = _parse(system["worker_heartbeat_at"])
    if worker is not None:
        if now - worker > WORKER_STALE:
            red.append("worker_stale")
    elif started is None or now - started > WORKER_STALE:
        red.append("worker_stale")
    hc = _parse(system["health_check_at"])
    if hc is None or now - hc > HEALTHCHECK_STALE:
        red.append("health_check_stale")
    b = system["last_backup"]
    if not b["readable"]:
        yellow.append("backup_unreadable")
    else:
        ok_at = _parse(b["local_ok_at"])
        if ok_at is None or now - ok_at > BACKUP_STALE:
            yellow.append("backup_stale")
        if b["result"] == "mirror_warn":
            yellow.append("backup_mirror")
        elif b["result"] == "local_failed":
            yellow.append("backup_failed")
    if system["failed_24h"]["count"]:
        yellow.append("failed_events")
    return ("red" if red else "yellow" if yellow else "green"), red + yellow


def finish(system: dict, settings: Settings, now: datetime) -> dict:
    """db_part 的結果在交易結束之後補上檔案類欄位與狀態列顏色。"""
    out = {**system, **file_part(settings)}
    out["level"], out["issues"] = level(out, now)
    return out


# ---- 小工具 ----

def _read_json(path) -> dict | None:
    try:
        if path.stat().st_size > MAX_STATUS_BYTES:
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _parse(value) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else None


def _iso_or_none(value) -> str | None:
    """ISO 時間（要有時區）→ 統一成 utc_iso 格式；看不懂 → None。"""
    dt = _parse(value)
    return utc_iso(dt.astimezone(UTC)) if dt is not None else None


def _age_sec(value, now: datetime) -> int | None:
    dt = _parse(value)
    return max(0, int((now - dt).total_seconds())) if dt is not None else None
