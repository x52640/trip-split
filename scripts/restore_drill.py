#!/usr/bin/env python3
"""還原演練（SPEC §9.2「至少演練一次還原」）：不動現行 DB。

拿 daily/ 最新一份備份，複製到暫存目錄開起來，跑 integrity_check，
印出每張表在「備份」與「現行 DB」的筆數並列比較。
路徑覆寫同 scripts/backup.py（--db / LEDGER_DB、--backup-dir / BACKUP_DIR），
另可用 --backup 指定某一份備份檔。integrity 不是 ok 或找不到備份時非 0 結束。

--from-mirror：改從鏡像位置（--mirror-dir / BACKUP_MIRROR_DIR）的 daily/ 拿最新備份，
並檢查備份裡已入帳、未到期的收據在鏡像的 images/ 是否都在（缺的列出並非 0 結束）。
"""

from __future__ import annotations

import argparse
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from backup import (  # noqa: E402
    IMAGE_SUFFIXES, MIRROR_DB_DIR, MIRROR_IMAGES_DIR, NAME_RE, default_backup_dir, default_db,
    default_mirror_dir, image_rows, integrity_ok,
)


def latest_backup(backup_dir: Path) -> Path | None:
    files = sorted(p for p in backup_dir.glob("ledger-*.db") if NAME_RE.match(p.name))
    return files[-1] if files else None


def table_counts(path: Path) -> dict[str, int]:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        names = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        return {n: conn.execute(f'SELECT COUNT(*) FROM "{n}"').fetchone()[0] for n in names}
    finally:
        conn.close()


def user_version(path: Path) -> int:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return conn.execute("PRAGMA user_version").fetchone()[0]
    finally:
        conn.close()


def check_images(backup: Path, images_dir: Path, out) -> int:
    """備份裡已入帳、未 purged 的收據，images_dir 裡要都有。回傳缺幾張。"""
    rows = image_rows(backup)
    if rows is None:
        print("收據圖片：備份沒有 images 表，略過", file=out)
        return 0
    want = sorted(n for n, (linked, purged) in rows.items()
                  if linked and not purged and Path(n).suffix.lower() in IMAGE_SUFFIXES)
    missing = [n for n in want if not (images_dir / n).is_file()]
    print(f"收據圖片（{images_dir}）：應有 {len(want)} 張，缺 {len(missing)} 張", file=out)
    for n in missing[:20]:
        print(f"  缺 {n}", file=out)
    return len(missing)


def drill(db: Path, backup: Path, out=None) -> int:
    out = out or sys.stdout
    with tempfile.TemporaryDirectory(prefix="ledger-restore-") as tmp:
        restored = Path(tmp) / "ledger.db"
        shutil.copy2(backup, restored)
        ok, detail = integrity_ok(restored)
        print(f"備份檔：{backup}", file=out)
        print(f"還原到：{restored}（演練完即刪）", file=out)
        print(f"integrity_check：{detail}", file=out)
        if not ok:
            return 1
        restored_counts = table_counts(restored)
        print(f"schema 版本（user_version）：備份 {user_version(restored)}", end="", file=out)
        current_counts: dict[str, int] = {}
        if db.is_file():
            current_counts = table_counts(db)
            print(f"／現行 {user_version(db)}", file=out)
        else:
            print(f"／現行 DB 不存在（{db}）", file=out)
        names = sorted(set(restored_counts) | set(current_counts))
        width = max([len(n) for n in names] + [4])
        print(f"\n{'表':<{width}}  {'備份':>8}  {'現行':>8}  {'差':>6}", file=out)
        for n in names:
            b = restored_counts.get(n)
            c = current_counts.get(n)
            diff = "" if b is None or c is None else f"{c - b:+d}"
            print(f"{n:<{width}}  {'-' if b is None else b:>8}  "
                  f"{'-' if c is None else c:>8}  {diff:>6}", file=out)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="還原演練（不動現行 DB）")
    parser.add_argument("--db", type=Path, default=None)
    parser.add_argument("--backup-dir", type=Path, default=None)
    parser.add_argument("--backup", type=Path, default=None, help="指定備份檔（預設最新一份）")
    parser.add_argument("--from-mirror", action="store_true",
                        help="從鏡像位置演練（含收據圖片檢查）")
    parser.add_argument("--mirror-dir", type=Path, default=None)
    args = parser.parse_args(argv)
    db = args.db or default_db()
    mirror_dir = None
    if args.from_mirror:
        mirror_dir = args.mirror_dir or default_mirror_dir()
        if mirror_dir is None or not mirror_dir.is_dir():
            print(f"[restore_drill] 鏡像位置沒設定或不存在：{mirror_dir or '（BACKUP_MIRROR_DIR 空白）'}",
                  file=sys.stderr)
            return 1
        backup = args.backup or latest_backup(mirror_dir / MIRROR_DB_DIR)
    else:
        backup = args.backup or latest_backup(args.backup_dir or default_backup_dir())
    if backup is None or not backup.is_file():
        print("[restore_drill] 找不到備份檔", file=sys.stderr)
        return 1
    try:
        code = drill(db, backup)
        if code:
            print("[restore_drill] 備份 integrity_check 不是 ok", file=sys.stderr)
            return code
        if mirror_dir is not None:
            missing = check_images(backup, mirror_dir / MIRROR_IMAGES_DIR, sys.stdout)
            if missing:
                print(f"[restore_drill] 鏡像缺 {missing} 張收據", file=sys.stderr)
                return 1
    except (sqlite3.Error, OSError) as exc:
        print(f"[restore_drill] 失敗：{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
