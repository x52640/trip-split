#!/usr/bin/env python3
"""每日帳本備份（SPEC §9.2）。

用 SQLite backup API 做一致性備份（WAL 開著、服務在跑也安全，不直接 cp），
輸出 data/backups/daily/ledger-YYYYMMDD-HHMM.db，備份後跑 integrity_check，
再刪掉 daily/ 裡超過 14 天的 ledger-*.db。只碰 daily/，data/backups/ 其他檔案不動。

鏡像（選配，預設關閉）：設了 BACKUP_MIRROR_DIR 時，本機備份成功後再
  1. 把當天的 DB 備份複製到 <鏡像>/daily/，並清掉 <鏡像>/daily/ 超過保留天數的檔；
  2. 把已入帳、還沒到期的收據圖片增量複製到 <鏡像>/images/（已有且大小相同就跳過）；
  3. 鏡像裡的圖片，只有在「剛做好的 DB 備份」記錄該圖 purged_at 已寫入（retention／未入帳清理刪的）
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
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import sqlite3
import stat
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
NAME_RE = re.compile(r"^ledger-(\d{8}-\d{4})\.db$")
NAME_FMT = "%Y%m%d-%H%M"
IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp"}
MIRROR_DB_DIR = "daily"
MIRROR_IMAGES_DIR = "images"


class BackupError(Exception):
    pass


class MirrorError(Exception):
    pass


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
    """環境變數優先，其次 .env（ENV_FILE 或 <專案>/.env）；沒設定回空字串。"""
    if os.environ.get(name):
        return os.environ[name].strip()
    env_file = Path(os.environ.get("ENV_FILE") or ".env")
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
        raise BackupError(f"找不到資料庫：{db}")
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
            raise BackupError(f"備份 integrity_check 失敗：{detail}")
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

    安全判斷：刪鏡像的唯一依據是 DB 備份裡該圖 purged_at 有值（retention 與未入帳清理都是
    「先寫 purged_at 再刪檔」）。來源檔不見、來源資料夾空了或不見、DB 換成空的（查無此圖）
    都不刪鏡像——那些情況鏡像正是要拿來救的。"""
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
        raise MirrorError(f"鏡像位置不存在或不是資料夾（外接硬碟沒掛載？）：{mirror_dir}")
    result = MirrorResult()
    try:
        mirror_db = mirror_dir / MIRROR_DB_DIR
        _mkdir_private(mirror_db)
        target = mirror_db / backup.name
        copy_atomic(backup, target)
        ok, detail = integrity_ok(target)
        if not ok:
            raise MirrorError(f"鏡像的 DB 備份 integrity_check 失敗：{detail}")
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
    except (BackupError, OSError) as exc:
        print(f"[backup] 失敗：{exc}", file=sys.stderr)
        return 1
    stamp = datetime.now().isoformat(timespec="seconds")
    print(f"[backup] {stamp} ok {target} ({target.stat().st_size} bytes)"
          f"；清除舊備份 {len(removed)} 份")
    for path in removed:
        print(f"[backup]   已刪 {path.name}")
    if mirror_dir is None:
        return 0
    try:
        res = mirror(target, images_dir, mirror_dir, mirror_keep)
    except MirrorError as exc:
        print(f"[backup] {stamp} 鏡像失敗（本機備份已完成）：{exc}", file=sys.stderr)
        return 2
    print(f"[backup] 鏡像 ok {res.db_copy}；清除鏡像舊備份 {len(res.db_pruned)} 份；"
          f"收據新增 {res.images_copied}、已有 {res.images_skipped}、到期刪除 {res.images_deleted}")
    for msg in res.notes:
        print(f"[backup]   {msg}")
    for msg in res.warnings:
        print(f"[backup] {stamp} 鏡像警告：{msg}", file=sys.stderr)
    return 2 if res.warnings else 0


if __name__ == "__main__":
    sys.exit(main())
