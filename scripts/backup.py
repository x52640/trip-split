#!/usr/bin/env python3
"""每日帳本備份（SPEC §9.2）。

用 SQLite backup API 做一致性備份（WAL 開著、服務在跑也安全，不直接 cp），
輸出 data/backups/daily/ledger-YYYYMMDD-HHMM.db，備份後跑 integrity_check，
再刪掉 daily/ 裡超過 14 天的 ledger-*.db；部署前手動做的 data/backups/ledger-pre-*.db 依檔案修改時間
併入同一個保留天數輪替（settlement-report §5.8）。data/backups/ 其他檔案不動。

整群刪除的鏡像收據（settlement-report §5.5、§5.8）：正式 DB 的 pending_file_deletes(kind=mirror) 記著被刪收據的檔名。
有鏡像時刪 <鏡像>/images/ 對應的檔並刪掉那些列；沒設鏡像時超過 90 天的列直接清掉。這一步會**寫正式 DB**
（短交易、busy timeout）；失敗只寫 stderr，不影響備份結果、狀態檔與結束碼。

鏡像（選配，預設關閉）：設了 BACKUP_MIRROR_DIR 時，本機備份成功後再
  1. 把當天的 DB 備份複製到 <鏡像>/daily/，並清掉 <鏡像>/daily/ 超過保留天數的檔；
  2. 把已入帳、還沒到期的收據圖片增量複製到 <鏡像>/images/（已有且大小相同就跳過）；
  3. 鏡像裡的圖片，只有在「剛做好的 DB 備份」記錄該圖 purged_at 已寫入（未入帳清理刪的）
     時才刪；來源檔不見但 DB 沒標 purged → 一律保留並警告（可能是硬碟出事）。
鏡像根目錄必須已存在（不自動建立：外接硬碟沒掛載時不會誤寫到內建硬碟的 /Volumes/...）。
鏡像失敗不影響本機備份：本機備份照常完成，stderr 記一行「[backup] 鏡像失敗：…」，結束碼 2。

只用標準函式庫，不依賴 app/。路徑預設以專案根目錄（本檔上一層）為準，
可用參數或設定覆寫（設定先看環境變數，再看專案的 .env；ENV_FILE 可指定別的 .env）：
  --db / LEDGER_DB            來源資料庫（預設 <專案>/data/ledger.db）
  --backup-dir / BACKUP_DIR   備份目錄（預設 <專案>/data/backups/daily）
  --keep-days / BACKUP_KEEP_DAYS  保留天數（預設 14）
  --images-dir                收據圖片目錄（預設 <資料庫所在目錄>/images）
  --mirror-dir / BACKUP_MIRROR_DIR  鏡像位置（空白＝不鏡像）
  --mirror-keep-days / BACKUP_MIRROR_KEEP_DAYS  鏡像端 DB 備份保留天數（預設同 --keep-days）
結束碼：0 全部成功；1 本機備份失敗；2 本機備份成功但鏡像失敗或有警告。

狀態檔（擁有者後台規格 §5.6）：每次結束（含失敗）原子寫入 <來源資料庫所在目錄>/backup-status.json，
後台（app/system_status.py）與健康檢查（scripts/healthcheck.py）讀它：
  attempt_at   這次開始的時間（UTC ISO，帶時區）
  exit         0／1／2（同結束碼）
  local_ok_at  最後一次本機備份成功的時間；這次本機失敗就沿用上一次的值（連同 local_file、local_size）
  local_file   本機備份檔名（只有檔名，不含路徑）
  local_size   本機備份檔大小（bytes）
  mirror       off（沒設鏡像或這次本機失敗沒做）／ok／failed／warn
  error        固定的分類字串（見 ERROR_CODES），不含路徑或例外原文；成功＝null
  source_id    備份的是哪個 DB：sha256(resolve 後的 DB 絕對路徑) 前 16 碼（不洩漏路徑；健康檢查比對用）
寫狀態檔失敗只寫 stderr，不改結束碼。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
NAME_RE = re.compile(r"^ledger-(\d{8}-\d{4})\.db$")
PRE_GLOB = "ledger-pre-*.db"            # 部署前手動的 migration 備份（data/backups/ 底下）
MIRROR_PENDING_MAX_DAYS = 90            # 沒設鏡像時，mirror 待刪列留這麼久就清掉
DB_BUSY_MS = 5000
NAME_FMT = "%Y%m%d-%H%M"
IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp"}
MIRROR_DB_DIR = "daily"
MIRROR_IMAGES_DIR = "images"
STATUS_FILE = "backup-status.json"
# 狀態檔 error 欄位的固定分類（小寫英數底線；後台只收這種格式）
ERROR_CODES = ("db_not_found", "sqlite_error", "integrity_failed", "os_error", "unexpected",
               "mirror_dir_missing", "mirror_integrity_failed", "mirror_io_error", "mirror_warning",
               "mirror_interrupted")


class BackupError(Exception):
    def __init__(self, message: str, code: str = "sqlite_error"):
        super().__init__(message)
        self.code = code


class MirrorError(Exception):
    def __init__(self, message: str, code: str = "mirror_io_error"):
        super().__init__(message)
        self.code = code


def _parse_env_file(path: Path) -> dict[str, str]:
    """跟 app/config.py 同規則的 .env 解析（不 import app，備份腳本保持獨立）。"""
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip()
        if value[:1] in ("'", '"') and value[-1:] == value[:1] and len(value) >= 2:
            value = value[1:-1]
        else:
            for sep in (" #", "\t#"):
                if sep in value:
                    value = value.split(sep, 1)[0].rstrip()
            if value.startswith("#"):
                value = ""
        values[key.strip()] = value
    return values


def setting(name: str) -> str:
    """環境變數優先，其次 .env（ENV_FILE 或 <專案>/.env）；沒設定回空字串。
    跟 app/config.py 的 Settings.load 同規則：環境變數只要存在（即使是空字串）就蓋掉 .env。"""
    if name in os.environ:
        return os.environ[name].strip()
    raw = os.environ.get("ENV_FILE", ".env")
    if not raw:                     # ENV_FILE 設成空字串 → 不讀 .env（同 Settings.load：Path("") 不是檔案）
        return ""
    env_file = Path(raw)
    if not env_file.is_absolute():
        env_file = PROJECT_ROOT / env_file
    return _parse_env_file(env_file).get(name, "").strip()


def default_db() -> Path:
    return Path(setting("LEDGER_DB") or PROJECT_ROOT / "data" / "ledger.db")


def default_backup_dir() -> Path:
    return Path(setting("BACKUP_DIR") or PROJECT_ROOT / "data" / "backups" / "daily")


def default_mirror_dir() -> Path | None:
    value = setting("BACKUP_MIRROR_DIR")
    return Path(value).expanduser() if value else None


def integrity_ok(path: Path) -> tuple[bool, str]:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        rows = [r[0] for r in conn.execute("PRAGMA integrity_check").fetchall()]
    finally:
        conn.close()
    return rows == ["ok"], "; ".join(rows)


def make_backup(db: Path, backup_dir: Path, now: datetime | None = None) -> Path:
    """一致性備份；成功回傳備份檔路徑，失敗丟 BackupError（不留半成品）。"""
    if not db.is_file():
        raise BackupError(f"找不到資料庫：{db}", "db_not_found")
    now = now or datetime.now()
    backup_dir.mkdir(parents=True, exist_ok=True)
    target = backup_dir / f"ledger-{now.strftime(NAME_FMT)}.db"
    tmp = target.with_name(target.name + ".tmp")
    tmp.unlink(missing_ok=True)
    try:
        src = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30)
        try:
            dst = sqlite3.connect(tmp)
            try:
                src.backup(dst)
                # 備份檔改回單一檔案模式，複製或搬移時不用管 -wal/-shm
                dst.execute("PRAGMA journal_mode = DELETE")
            finally:
                dst.close()
        finally:
            src.close()
        ok, detail = integrity_ok(tmp)
        if not ok:
            raise BackupError(f"備份 integrity_check 失敗：{detail}", "integrity_failed")
        os.replace(tmp, target)
    except sqlite3.Error as exc:
        raise BackupError(f"備份失敗：{exc}") from exc
    finally:
        tmp.unlink(missing_ok=True)
    return target


def prune(backup_dir: Path, keep_days: int, now: datetime | None = None) -> list[Path]:
    """刪 backup_dir 裡檔名日期超過 keep_days 天的 ledger-YYYYMMDD-HHMM.db；其他檔案一律不碰。"""
    now = now or datetime.now()
    cutoff = now - timedelta(days=keep_days)
    removed: list[Path] = []
    for path in sorted(backup_dir.iterdir()):
        m = NAME_RE.match(path.name)
        if not m or not path.is_file():
            continue
        try:
            stamp = datetime.strptime(m.group(1), NAME_FMT)
        except ValueError:
            continue
        if stamp < cutoff:
            path.unlink()
            removed.append(path)
    return removed


def prune_pre(backups_root: Path, keep_days: int, now: datetime | None = None) -> list[Path]:
    """刪 backups_root 底下修改時間超過 keep_days 天的 ledger-pre-*.db（不往子目錄找）。"""
    cutoff = (now or datetime.now()).timestamp() - keep_days * 86400
    removed: list[Path] = []
    if not backups_root.is_dir():
        return removed
    for path in sorted(backups_root.glob(PRE_GLOB)):
        if path.is_file() and path.stat().st_mtime < cutoff:
            path.unlink()
            removed.append(path)
    return removed


# ---- 整群刪除的鏡像收據（pending_file_deletes kind=mirror）----

def _safe_name(name) -> bool:
    return isinstance(name, str) and bool(name) and Path(name).name == name and name not in (".", "..")


def mirror_deletes(db: Path, mirror_dir: Path | None, now: datetime | None = None) -> tuple[int, int]:
    """有鏡像：刪 <鏡像>/images/<檔名> 並刪列；沒鏡像：刪超過 90 天的列。回傳 (刪掉的鏡像檔, 清掉的列)。
    每段都是短交易＋busy timeout；失敗丟例外，呼叫端只寫 stderr。"""
    conn = sqlite3.connect(db, timeout=DB_BUSY_MS / 1000, isolation_level=None)
    try:
        conn.execute(f"PRAGMA busy_timeout = {DB_BUSY_MS}")
        conn.execute("PRAGMA secure_delete = ON")
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='pending_file_deletes'").fetchone():
            return 0, 0                 # 還沒升到 v21 的 DB
        if mirror_dir is None:
            cutoff = utc_iso((now or datetime.now(UTC)) - timedelta(days=MIRROR_PENDING_MAX_DAYS))
            conn.execute("BEGIN IMMEDIATE")
            n = conn.execute("DELETE FROM pending_file_deletes WHERE kind='mirror' AND at<?", (cutoff,)).rowcount
            conn.execute("COMMIT")
            return 0, n
        rows = conn.execute("SELECT id, path FROM pending_file_deletes WHERE kind='mirror'").fetchall()
        images = mirror_dir / MIRROR_IMAGES_DIR
        files, done = 0, []
        for rid, name in rows:
            if _safe_name(name):
                target = images / name
                try:
                    if target.is_file():
                        target.unlink()
                        files += 1
                except OSError as exc:  # 這一檔刪不掉：列留著下次再試，其他照做
                    print(f"[backup] 鏡像收據刪不掉（下次再試）：{name}：{type(exc).__name__}", file=sys.stderr)
                    continue
            done.append(rid)            # 刪掉了、本來就不在、或檔名不合法（不可能在鏡像裡）→ 列都清掉
        if done:
            conn.execute("BEGIN IMMEDIATE")
            conn.executemany("DELETE FROM pending_file_deletes WHERE id=?", [(i,) for i in done])
            conn.execute("COMMIT")
        return files, len(done)
    finally:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        conn.close()


def run_mirror_deletes(db: Path, mirror_dir: Path | None) -> None:
    try:
        files, rows = mirror_deletes(db, mirror_dir)
    except (OSError, sqlite3.Error) as exc:
        print(f"[backup] 鏡像收據待刪處理失敗（不影響備份）：{type(exc).__name__}: {exc}", file=sys.stderr)
        return
    if files or rows:
        print(f"[backup] 整群刪除的鏡像收據：刪檔 {files}、清掉待刪紀錄 {rows}")


# ---- 鏡像 ----

def copy_atomic(src: Path, dst: Path) -> None:
    """先寫 dst 旁的暫存檔、fsync、再改名；權限跟來源一樣（不會比來源寬鬆）。"""
    tmp = dst.with_name(f".{dst.name}.tmp")
    tmp.unlink(missing_ok=True)
    try:
        mode = stat.S_IMODE(src.stat().st_mode)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as out, open(src, "rb") as inp:
            shutil.copyfileobj(inp, out, 1024 * 1024)
            out.flush()
            os.fsync(out.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, dst)
    finally:
        tmp.unlink(missing_ok=True)


def _mkdir_private(path: Path) -> None:
    path.mkdir(mode=0o700, exist_ok=True)


@dataclass
class MirrorResult:
    db_copy: Path | None = None
    db_pruned: list[Path] = field(default_factory=list)
    images_copied: int = 0
    images_skipped: int = 0
    images_deleted: int = 0
    warnings: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def image_rows(backup: Path) -> dict[str, tuple[bool, bool]] | None:
    """從剛做好的 DB 備份讀 images：{檔名: (已入帳, 已 purged)}。沒有 images 表回 None。
    用備份檔（一致性快照）而不是現行 DB，判斷跟本次備份同一個時間點。"""
    conn = sqlite3.connect(f"file:{backup}?mode=ro", uri=True)
    try:
        has = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='images'").fetchone()
        if not has:
            return None
        rows: dict[str, tuple[bool, bool]] = {}
        for path, expense_id, purged_at in conn.execute(
                "SELECT path, expense_id, purged_at FROM images"):
            rows[Path(path).name] = (expense_id is not None, purged_at is not None)
        return rows
    finally:
        conn.close()


def sync_images(images_dir: Path, mirror_images: Path, rows: dict[str, tuple[bool, bool]],
                result: MirrorResult) -> None:
    """增量複製已入帳、未 purged 的圖片；只刪 DB 標了 purged 的鏡像圖片。

    安全判斷：刪鏡像的唯一依據是 DB 備份裡該圖 purged_at 有值（未入帳清理是
    「先寫 purged_at 再刪檔」）。來源檔不見、來源資料夾空了或不見、DB 換成空的（查無此圖）
    都不刪鏡像——那些情況鏡像正是要拿來救的。整群刪除的收據另走 pending_file_deletes（mirror_deletes）。"""
    _mkdir_private(mirror_images)
    missing: list[str] = []
    for name, (linked, purged) in sorted(rows.items()):
        if not linked or purged or Path(name).suffix.lower() not in IMAGE_SUFFIXES:
            continue
        src = images_dir / name
        dst = mirror_images / name
        if not src.is_file():
            missing.append(name)
            continue
        if dst.is_file() and dst.stat().st_size == src.stat().st_size:
            result.images_skipped += 1
            continue
        copy_atomic(src, dst)
        result.images_copied += 1
    for dst in sorted(mirror_images.iterdir()):
        if not dst.is_file() or dst.suffix.lower() not in IMAGE_SUFFIXES:
            continue
        state = rows.get(dst.name)
        if state is not None and state[1]:
            dst.unlink()
            result.images_deleted += 1
    if missing:
        sample = "、".join(missing[:3]) + ("…" if len(missing) > 3 else "")
        result.warnings.append(
            f"{len(missing)} 張已入帳收據在 {images_dir} 找不到（DB 沒標到期刪除；鏡像那份保留不動）：{sample}")


def mirror(backup: Path, images_dir: Path, mirror_dir: Path, keep_days: int,
           now: datetime | None = None) -> MirrorResult:
    """把本次 DB 備份與收據圖片同步到 mirror_dir。失敗丟 MirrorError。"""
    if not mirror_dir.is_dir():
        raise MirrorError(f"鏡像位置不存在或不是資料夾（外接硬碟沒掛載？）：{mirror_dir}", "mirror_dir_missing")
    result = MirrorResult()
    try:
        mirror_db = mirror_dir / MIRROR_DB_DIR
        _mkdir_private(mirror_db)
        target = mirror_db / backup.name
        copy_atomic(backup, target)
        ok, detail = integrity_ok(target)
        if not ok:
            raise MirrorError(f"鏡像的 DB 備份 integrity_check 失敗：{detail}", "mirror_integrity_failed")
        result.db_copy = target
        result.db_pruned = prune(mirror_db, keep_days, now)
        rows = image_rows(backup)
        if rows is None:
            result.notes.append("DB 沒有 images 表，略過收據圖片")
        else:
            sync_images(images_dir, mirror_dir / MIRROR_IMAGES_DIR, rows, result)
    except (OSError, sqlite3.Error) as exc:
        raise MirrorError(f"{type(exc).__name__}: {exc}") from exc
    return result


# ---- 狀態檔 ----

def utc_iso(dt: datetime) -> str:
    """跟 app.db.utc_iso 同一個格式（UTC、毫秒、Z）。"""
    dt = dt.astimezone(UTC)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def _previous_status(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def write_status(path: Path, status: dict) -> None:
    """暫存檔＋os.replace 原子寫入。本機這次失敗 → local_ok_at／local_file／local_size 沿用上一次的值，
    但只在上一次是同一個 DB（source_id 相同）時；不同或舊檔沒有 source_id → 三欄 null。
    寫失敗只寫 stderr（不含例外原文以外的東西），不丟例外。"""
    out = dict(status)
    if out.get("local_ok_at") is None:
        prev = _previous_status(path)
        same = prev.get("source_id") is not None and prev.get("source_id") == out.get("source_id")
        for key in ("local_ok_at", "local_file", "local_size"):
            out[key] = prev.get(key) if same else None
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    except OSError as exc:
        print(f"[backup] 寫狀態檔失敗（不影響備份結果）：{type(exc).__name__}", file=sys.stderr)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def source_id(db: Path) -> str:
    """DB 的識別碼：sha256(resolve 後的絕對路徑) 前 16 碼。健康檢查用它確認狀態檔是 bot 那個 DB 的備份。"""
    return hashlib.sha256(str(Path(db).resolve()).encode("utf-8")).hexdigest()[:16]


def new_status(now: datetime) -> dict:
    return {"attempt_at": utc_iso(now), "exit": 1, "local_ok_at": None, "local_file": None,
            "local_size": None, "mirror": "off", "error": "unexpected"}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="帳本每日一致性備份")
    parser.add_argument("--db", type=Path, default=None)
    parser.add_argument("--backup-dir", type=Path, default=None)
    parser.add_argument("--keep-days", type=int, default=None)
    parser.add_argument("--images-dir", type=Path, default=None)
    parser.add_argument("--mirror-dir", default=None,
                        help="鏡像位置（覆寫 BACKUP_MIRROR_DIR；給空字串＝這次不鏡像）")
    parser.add_argument("--mirror-keep-days", type=int, default=None)
    args = parser.parse_args(argv)
    db = args.db or default_db()
    status = new_status(datetime.now(UTC))
    status["source_id"] = source_id(db)
    try:
        return run(args, db, status)
    finally:
        # 跟 source_id 同一個基準：LEDGER_DB 是符號連結時寫在連結指向的 DB 所在目錄（健康檢查讀那裡）
        write_status(Path(db).resolve().parent / STATUS_FILE, status)


def run(args: argparse.Namespace, db: Path, status: dict) -> int:
    """備份＋鏡像；結果同時記進 status（main 結束時寫狀態檔）。"""
    backup_dir = args.backup_dir or default_backup_dir()
    keep_days = args.keep_days if args.keep_days is not None else int(setting("BACKUP_KEEP_DAYS") or 14)
    images_dir = args.images_dir or db.parent / "images"
    if args.mirror_dir is None:
        mirror_dir = default_mirror_dir()
    else:
        mirror_dir = Path(args.mirror_dir).expanduser() if args.mirror_dir.strip() else None
    mirror_keep = (args.mirror_keep_days if args.mirror_keep_days is not None
                   else int(setting("BACKUP_MIRROR_KEEP_DAYS") or keep_days))
    try:
        target = make_backup(db, backup_dir)
        removed = prune(backup_dir, keep_days)
    except BackupError as exc:
        print(f"[backup] 失敗：{exc}", file=sys.stderr)
        status.update(exit=1, error=exc.code)
        return 1
    except OSError as exc:
        print(f"[backup] 失敗：{exc}", file=sys.stderr)
        status.update(exit=1, error="os_error")
        return 1
    size = target.stat().st_size
    status.update(exit=0, error=None, local_ok_at=utc_iso(datetime.now(UTC)), local_file=target.name,
                  local_size=size)
    stamp = datetime.now().isoformat(timespec="seconds")
    print(f"[backup] {stamp} ok {target} ({size} bytes)"
          f"；清除舊備份 {len(removed)} 份")
    for path in removed:
        print(f"[backup]   已刪 {path.name}")
    try:
        for path in prune_pre(Path(db).parent / "backups", keep_days):
            print(f"[backup]   已刪部署前備份 {path.name}")
    except OSError as exc:
        print(f"[backup] 清部署前備份失敗（不影響備份）：{type(exc).__name__}", file=sys.stderr)
    if mirror_dir is None:
        run_mirror_deletes(db, None)
        return 0
    # 鏡像真的完成前先記成失敗：Ctrl-C 或非預期例外中斷時，finally 寫的狀態檔不會把它記成成功（例外照往外丟）
    status.update(exit=2, mirror="failed", error="mirror_interrupted")
    try:
        res = mirror(target, images_dir, mirror_dir, mirror_keep)
    except MirrorError as exc:
        print(f"[backup] {stamp} 鏡像失敗（本機備份已完成）：{exc}", file=sys.stderr)
        status.update(exit=2, mirror="failed", error=exc.code)
        return 2
    run_mirror_deletes(db, mirror_dir)
    print(f"[backup] 鏡像 ok {res.db_copy}；清除鏡像舊備份 {len(res.db_pruned)} 份；"
          f"收據新增 {res.images_copied}、已有 {res.images_skipped}、到期刪除 {res.images_deleted}")
    for msg in res.notes:
        print(f"[backup]   {msg}")
    for msg in res.warnings:
        print(f"[backup] {stamp} 鏡像警告：{msg}", file=sys.stderr)
    if res.warnings:
        status.update(exit=2, mirror="warn", error="mirror_warning")
        return 2
    status.update(exit=0, mirror="ok", error=None)
    return 0


if __name__ == "__main__":
    sys.exit(main())
