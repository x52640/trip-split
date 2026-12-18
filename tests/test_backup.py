"""scripts/backup.py 與 scripts/restore_drill.py：WAL 開著、連線保持開著時的一致性備份與清理。"""

from __future__ import annotations

import importlib.util
import os
import sqlite3
import stat
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"


def _load(name: str):
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


backup = _load("backup")
restore_drill = _load("restore_drill")


@pytest.fixture(autouse=True)
def _isolate_env(tmp_path, monkeypatch):
    """不讀專案真的 .env（部署機上可能設了 BACKUP_MIRROR_DIR），也不吃外部環境變數。"""
    monkeypatch.setenv("ENV_FILE", str(tmp_path / "no-such.env"))
    for name in ("LEDGER_DB", "BACKUP_DIR", "BACKUP_KEEP_DAYS", "BACKUP_MIRROR_DIR",
                 "BACKUP_MIRROR_KEEP_DAYS"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def live_db(tmp_path):
    """WAL 模式、關掉自動 checkpoint：已提交資料只在 -wal 裡，連線一直開著。"""
    db = tmp_path / "data" / "ledger.db"
    db.parent.mkdir()
    conn = sqlite3.connect(db, isolation_level=None)
    assert conn.execute("PRAGMA journal_mode = WAL").fetchone()[0] == "wal"
    conn.execute("PRAGMA wal_autocheckpoint = 0")
    conn.execute("CREATE TABLE groups (id INTEGER PRIMARY KEY, name TEXT)")
    conn.execute("CREATE TABLE expenses (id INTEGER PRIMARY KEY, group_id INT, amount INT)")
    conn.execute("BEGIN")
    conn.execute("INSERT INTO groups (name) VALUES ('g1')")
    conn.executemany("INSERT INTO expenses (group_id, amount) VALUES (1, ?)",
                     [(i,) for i in range(500)])
    conn.execute("COMMIT")
    assert Path(str(db) + "-wal").stat().st_size > 0
    yield db, conn
    conn.close()


def test_backup_consistent_while_connection_open(live_db, tmp_path):
    db, conn = live_db
    # 另一筆尚未提交的寫入：備份不應包含
    conn.execute("BEGIN IMMEDIATE")
    conn.execute("INSERT INTO expenses (group_id, amount) VALUES (1, 99999)")
    out_dir = tmp_path / "data" / "backups" / "daily"
    target = backup.make_backup(db, out_dir, now=datetime(2026, 12, 11, 4, 30))
    conn.execute("ROLLBACK")

    assert target.name == "ledger-20261211-0430.db"
    assert backup.integrity_ok(target) == (True, "ok")
    b = sqlite3.connect(target)
    try:
        assert b.execute("SELECT COUNT(*), SUM(amount) FROM expenses").fetchone() == (500, sum(range(500)))
        assert b.execute("SELECT name FROM groups").fetchall() == [("g1",)]
        assert b.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
    finally:
        b.close()
    # 不留暫存檔、不產生 -wal
    assert sorted(p.name for p in out_dir.iterdir()) == ["ledger-20261211-0430.db"]
    # 現行 DB 照常可寫
    conn.execute("INSERT INTO groups (name) VALUES ('g2')")


def test_prune_only_old_daily_files(tmp_path):
    backups = tmp_path / "backups"
    daily = backups / "daily"
    daily.mkdir(parents=True)
    now = datetime(2026, 12, 11, 4, 30)
    old = [now - timedelta(days=15), now - timedelta(days=30)]
    keep = [now, now - timedelta(days=1), now - timedelta(days=13, hours=23)]
    for dt in old + keep:
        (daily / f"ledger-{dt.strftime('%Y%m%d-%H%M')}.db").write_bytes(b"x")
    # daily/ 裡不符命名的檔案、以及 backups/ 其他手動備份都不能動
    others = [daily / "notes.txt", daily / "ledger-manual.db", daily / "ledger-20200101-0000.db.tmp",
              backups / "ledger-before-v14.db", backups / "ledger-20200101-0000.db"]
    for p in others:
        p.write_bytes(b"keep")

    removed = backup.prune(daily, 14, now=now)

    assert sorted(p.name for p in removed) == sorted(
        f"ledger-{dt.strftime('%Y%m%d-%H%M')}.db" for dt in old)
    for dt in keep:
        assert (daily / f"ledger-{dt.strftime('%Y%m%d-%H%M')}.db").exists()
    for p in others:
        assert p.read_bytes() == b"keep"


def test_main_runs_and_prunes(live_db, tmp_path, capsys):
    db, _conn = live_db
    daily = tmp_path / "daily"
    daily.mkdir()
    stale = daily / "ledger-20200101-0000.db"
    stale.write_bytes(b"x")
    assert backup.main(["--db", str(db), "--backup-dir", str(daily)]) == 0
    files = list(daily.glob("ledger-*.db"))
    assert len(files) == 1 and files[0] != stale
    assert "ok" in capsys.readouterr().out


def test_env_override(live_db, tmp_path, monkeypatch):
    db, _conn = live_db
    daily = tmp_path / "env-daily"
    monkeypatch.setenv("LEDGER_DB", str(db))
    monkeypatch.setenv("BACKUP_DIR", str(daily))
    assert backup.main([]) == 0
    assert len(list(daily.glob("ledger-*.db"))) == 1


def test_missing_db_fails_nonzero(tmp_path, capsys):
    code = backup.main(["--db", str(tmp_path / "nope.db"), "--backup-dir", str(tmp_path / "d")])
    assert code != 0
    assert "失敗" in capsys.readouterr().err


def test_corrupt_source_fails_and_leaves_nothing(tmp_path, capsys):
    bad = tmp_path / "ledger.db"
    bad.write_bytes(b"this is not sqlite" * 100)
    daily = tmp_path / "daily"
    assert backup.main(["--db", str(bad), "--backup-dir", str(daily)]) != 0
    assert capsys.readouterr().err
    assert list(daily.iterdir()) == []


def test_restore_drill_compares_counts(live_db, tmp_path, capsys):
    db, conn = live_db
    daily = tmp_path / "daily"
    backup.make_backup(db, daily, now=datetime(2026, 12, 10, 4, 30))
    backup.make_backup(db, daily, now=datetime(2026, 12, 11, 4, 30))
    conn.execute("INSERT INTO expenses (group_id, amount) VALUES (1, 1)")
    before = db.read_bytes()

    assert restore_drill.main(["--db", str(db), "--backup-dir", str(daily)]) == 0
    out = capsys.readouterr().out
    assert "ledger-20261211-0430.db" in out
    assert "integrity_check：ok" in out
    line = next(l for l in out.splitlines() if l.startswith("expenses"))
    assert line.split() == ["expenses", "500", "501", "+1"]
    assert db.read_bytes() == before  # 現行 DB 沒被動


def test_restore_drill_no_backup(tmp_path, capsys):
    assert restore_drill.main(["--db", str(tmp_path / "x.db"),
                               "--backup-dir", str(tmp_path)]) != 0
    assert "找不到" in capsys.readouterr().err


# ---- 鏡像（BACKUP_MIRROR_DIR） ----

@pytest.fixture
def img_db(tmp_path):
    """有 images 表的帳本＋data/images/ 收據檔。a、b 已入帳；c 未入帳；d 已到期（purged、檔已刪）。"""
    data = tmp_path / "data"
    images = data / "images"
    images.mkdir(parents=True)
    db = data / "ledger.db"
    conn = sqlite3.connect(db, isolation_level=None)
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("CREATE TABLE images (message_id TEXT PRIMARY KEY, path TEXT, "
                 "expense_id INTEGER, purged_at TEXT)")
    for mid, ext, expense, purged in [("a", "jpg", 1, None), ("b", "png", 2, None),
                                      ("c", "jpg", None, None), ("d", "jpg", 3, "2027-01-31")]:
        conn.execute("INSERT INTO images VALUES (?,?,?,?)",
                     (mid, str(images / f"{mid}.{ext}"), expense, purged))
        if not purged:
            (images / f"{mid}.{ext}").write_bytes(mid.encode() * 100)
            os.chmod(images / f"{mid}.{ext}", 0o600)
    yield db, conn, images
    conn.close()


def _run(db, tmp_path, mirror, *extra):
    return backup.main(["--db", str(db), "--backup-dir", str(tmp_path / "daily"),
                        "--mirror-dir", str(mirror), *extra])


def test_mirror_unset_behaves_as_before(img_db, tmp_path, capsys):
    db, _conn, _images = img_db
    before = sorted(p.relative_to(tmp_path) for p in tmp_path.rglob("*"))
    assert backup.main(["--db", str(db), "--backup-dir", str(tmp_path / "daily")]) == 0
    out = capsys.readouterr()
    assert "鏡像" not in out.out and out.err == ""
    after = sorted(p.relative_to(tmp_path) for p in tmp_path.rglob("*"))
    new = [p for p in after if p not in before]
    assert {p.parts[0] for p in new} <= {"daily", "data"}  # 只多了 daily/ 備份（與來源的 WAL 檔）
    assert len(list((tmp_path / "daily").glob("ledger-*.db"))) == 1


def test_mirror_env_from_dotenv(img_db, tmp_path, monkeypatch):
    db, _conn, _images = img_db
    mirror = tmp_path / "mirror"
    mirror.mkdir()
    env = tmp_path / "test.env"
    env.write_text(f"BACKUP_MIRROR_DIR={mirror}   # 鏡像\n", encoding="utf-8")
    monkeypatch.setenv("ENV_FILE", str(env))
    assert backup.main(["--db", str(db), "--backup-dir", str(tmp_path / "daily")]) == 0
    assert len(list((mirror / "daily").glob("ledger-*.db"))) == 1
    # --mirror-dir "" 這次不鏡像
    for p in (mirror / "daily").iterdir():
        p.unlink()
    assert backup.main(["--db", str(db), "--backup-dir", str(tmp_path / "d2"), "--mirror-dir", ""]) == 0
    assert list((mirror / "daily").iterdir()) == []


def test_mirror_success_copies_db_and_linked_images(img_db, tmp_path, capsys):
    db, _conn, images = img_db
    mirror = tmp_path / "mirror"
    mirror.mkdir()
    assert _run(db, tmp_path, mirror) == 0
    out = capsys.readouterr()
    assert out.err == ""
    assert "鏡像 ok" in out.out and "收據新增 2" in out.out
    local = list((tmp_path / "daily").glob("ledger-*.db"))
    mirrored = list((mirror / "daily").glob("ledger-*.db"))
    assert [p.name for p in mirrored] == [p.name for p in local]
    assert mirrored[0].read_bytes() == local[0].read_bytes()
    assert backup.integrity_ok(mirrored[0]) == (True, "ok")
    # 只有已入帳、未到期的收據；未入帳的 c 不複製
    assert sorted(p.name for p in (mirror / "images").iterdir()) == ["a.jpg", "b.png"]
    assert (mirror / "images" / "a.jpg").read_bytes() == (images / "a.jpg").read_bytes()
    # 權限不比來源寬鬆、沒留暫存檔
    assert stat.S_IMODE((mirror / "images" / "a.jpg").stat().st_mode) == 0o600
    assert stat.S_IMODE(mirrored[0].stat().st_mode) == stat.S_IMODE(local[0].stat().st_mode)
    assert not [p for p in mirror.rglob("*") if p.name.endswith(".tmp")]


def test_mirror_missing_or_unwritable_keeps_local_backup(img_db, tmp_path, capsys):
    db, _conn, _images = img_db
    # 不存在（例如外接硬碟沒掛載）：不自動建立，結束碼 2，本機備份仍在
    gone = tmp_path / "Volumes" / "Backup"
    assert _run(db, tmp_path, gone) == 2
    err = capsys.readouterr().err
    assert "鏡像失敗" in err and "本機備份已完成" in err
    assert not gone.exists()
    assert len(list((tmp_path / "daily").glob("ledger-*.db"))) == 1
    # 存在但寫不進去
    ro = tmp_path / "ro"
    ro.mkdir()
    os.chmod(ro, 0o500)
    try:
        if os.access(ro, os.W_OK):
            pytest.skip("以 root 執行，無法模擬不可寫")
        assert _run(db, tmp_path, ro) == 2
        assert "鏡像失敗" in capsys.readouterr().err
    finally:
        os.chmod(ro, 0o700)
    assert len(list((tmp_path / "daily").glob("ledger-*.db"))) >= 1


def test_mirror_images_incremental(img_db, tmp_path, monkeypatch, capsys):
    db, conn, images = img_db
    mirror = tmp_path / "mirror"
    mirror.mkdir()
    assert _run(db, tmp_path, mirror) == 0
    capsys.readouterr()
    copied: list[str] = []
    real = backup.copy_atomic
    monkeypatch.setattr(backup, "copy_atomic", lambda s, d: (copied.append(d.name), real(s, d)))
    (images / "e.webp").write_bytes(b"e" * 50)
    conn.execute("INSERT INTO images VALUES ('e', ?, 4, NULL)", (str(images / "e.webp"),))
    assert _run(db, tmp_path, mirror) == 0
    out = capsys.readouterr().out
    # 第二次只拷新的 e 與當次 DB 備份，a、b 不重拷
    assert sorted(n for n in copied if not n.startswith("ledger-")) == ["e.webp"]
    assert "收據新增 1、已有 2" in out


def test_mirror_db_retention(img_db, tmp_path):
    db, _conn, _images = img_db
    mirror = tmp_path / "mirror"
    (mirror / "daily").mkdir(parents=True)
    now = datetime.now()
    old = mirror / "daily" / f"ledger-{(now - timedelta(days=8)).strftime('%Y%m%d-%H%M')}.db"
    recent = mirror / "daily" / f"ledger-{(now - timedelta(days=3)).strftime('%Y%m%d-%H%M')}.db"
    other = mirror / "daily" / "notes.txt"
    for p in (old, recent, other):
        p.write_bytes(b"x")
    assert _run(db, tmp_path, mirror, "--mirror-keep-days", "7") == 0
    assert not old.exists() and recent.exists() and other.exists()
    # 本機 daily 照舊用 --keep-days（預設 14），不受鏡像天數影響
    local_old = tmp_path / "daily" / old.name
    local_old.write_bytes(b"x")
    assert _run(db, tmp_path, mirror, "--mirror-keep-days", "7") == 0
    assert local_old.exists()


def test_mirror_deletes_only_db_purged_images(img_db, tmp_path, capsys):
    db, conn, images = img_db
    mirror = tmp_path / "mirror"
    mirror.mkdir()
    assert _run(db, tmp_path, mirror) == 0
    # 鏡像裡有之前留下的 d（DB 標 purged）→ 該刪；不在 DB 的 z → 保留
    (mirror / "images" / "d.jpg").write_bytes(b"old")
    (mirror / "images" / "z.jpg").write_bytes(b"unknown")
    # retention 到期：先寫 purged_at 再刪檔
    conn.execute("UPDATE images SET purged_at='2027-01-31' WHERE message_id='a'")
    (images / "a.jpg").unlink()
    capsys.readouterr()
    assert _run(db, tmp_path, mirror) == 0
    assert sorted(p.name for p in (mirror / "images").iterdir()) == ["b.png", "z.jpg"]
    assert "到期刪除 2" in capsys.readouterr().out


def test_mirror_never_wiped_when_source_images_vanish(img_db, tmp_path, capsys):
    """來源硬碟壞／images 資料夾被清空：DB 沒標 purged → 鏡像一張都不刪，並警告（結束碼 2）。"""
    db, _conn, images = img_db
    mirror = tmp_path / "mirror"
    mirror.mkdir()
    assert _run(db, tmp_path, mirror) == 0
    for p in images.iterdir():
        p.unlink()
    images.rmdir()
    capsys.readouterr()
    assert _run(db, tmp_path, mirror) == 2
    err = capsys.readouterr().err
    assert "2 張已入帳收據" in err and "保留" in err
    assert sorted(p.name for p in (mirror / "images").iterdir()) == ["a.jpg", "b.png"]


def test_mirror_never_wiped_when_db_replaced_by_empty(img_db, tmp_path):
    """帳本被換成空的新 DB（images 表沒資料）：鏡像圖片也不刪。"""
    db, conn, _images = img_db
    mirror = tmp_path / "mirror"
    mirror.mkdir()
    assert _run(db, tmp_path, mirror) == 0
    conn.execute("DELETE FROM images")
    assert _run(db, tmp_path, mirror) == 0
    assert sorted(p.name for p in (mirror / "images").iterdir()) == ["a.jpg", "b.png"]


def test_restore_drill_from_mirror(img_db, tmp_path, capsys):
    db, _conn, _images = img_db
    mirror = tmp_path / "mirror"
    mirror.mkdir()
    assert _run(db, tmp_path, mirror) == 0
    capsys.readouterr()
    args = ["--db", str(db), "--from-mirror", "--mirror-dir", str(mirror)]
    assert restore_drill.main(args) == 0
    out = capsys.readouterr().out
    assert str(mirror / "daily") in out and "應有 2 張，缺 0 張" in out
    (mirror / "images" / "b.png").unlink()
    assert restore_drill.main(args) == 1
    assert "缺 b.png" in capsys.readouterr().out
    # 鏡像沒設定
    assert restore_drill.main(["--db", str(db), "--from-mirror"]) == 1


# ---- 狀態檔 backup-status.json（擁有者後台規格 §5.6） ----

def _status(db: Path) -> dict:
    import json
    return json.loads((db.parent / backup.STATUS_FILE).read_text(encoding="utf-8"))


def _no_paths(status: dict) -> None:
    for value in status.values():
        assert not (isinstance(value, str) and ("/" in value or "\\" in value)), value


def _readable_by_admin(status: dict) -> dict:
    """後台讀狀態檔的函式（app/system_status.py）看得懂這份檔。"""
    from app.system_status import backup_status
    out = backup_status(status)
    assert out["readable"] is True
    return out


def test_status_success_fields(live_db, tmp_path):
    db, _conn = live_db
    assert backup.main(["--db", str(db), "--backup-dir", str(tmp_path / "daily")]) == 0
    st = _status(db)
    local = next((tmp_path / "daily").glob("ledger-*.db"))
    assert st["exit"] == 0 and st["error"] is None and st["mirror"] == "off"
    assert st["local_file"] == local.name and st["local_size"] == local.stat().st_size
    assert datetime.fromisoformat(st["attempt_at"].replace("Z", "+00:00")).tzinfo is not None
    assert datetime.fromisoformat(st["local_ok_at"].replace("Z", "+00:00")).tzinfo is not None
    _no_paths(st)
    import hashlib
    assert st["source_id"] == hashlib.sha256(str(db.resolve()).encode()).hexdigest()[:16]
    assert st["source_id"] == backup.source_id(db) and len(st["source_id"]) == 16
    out = _readable_by_admin(st)
    assert out["result"] == "ok" and out["mirror"] == "off" and out["local_ok_at"] is not None
    # 原子寫入：不留暫存檔
    assert sorted(p.name for p in db.parent.iterdir() if p.name.endswith(".tmp")) == []


def test_status_local_failure_keeps_last_ok(live_db, tmp_path, capsys):
    db, _conn = live_db
    assert backup.main(["--db", str(db), "--backup-dir", str(tmp_path / "daily")]) == 0
    first = _status(db)
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x")
    assert backup.main(["--db", str(db), "--backup-dir", str(blocker / "daily")]) == 1
    st = _status(db)
    assert st["exit"] == 1 and st["error"] == "os_error" and st["mirror"] == "off"
    assert st["attempt_at"] >= first["attempt_at"]
    # 本機失敗：沿用上一次成功的時間、檔名、大小
    assert (st["local_ok_at"], st["local_file"], st["local_size"]) == (
        first["local_ok_at"], first["local_file"], first["local_size"])
    _no_paths(st)
    assert _readable_by_admin(st)["result"] == "local_failed"
    assert str(tmp_path) not in st["error"]


def test_status_first_run_failure_and_codes(tmp_path, capsys):
    bad = tmp_path / "ledger.db"
    bad.write_bytes(b"this is not sqlite" * 100)
    assert backup.main(["--db", str(bad), "--backup-dir", str(tmp_path / "daily")]) == 1
    st = _status(bad)
    assert st["exit"] == 1 and st["local_ok_at"] is None and st["local_file"] is None
    assert st["error"] in backup.ERROR_CODES and st["error"] == "sqlite_error"
    # 資料庫不在：分類是 db_not_found（狀態檔寫在資料庫所在目錄）
    gone = tmp_path / "sub"
    gone.mkdir()
    assert backup.main(["--db", str(gone / "ledger.db"), "--backup-dir", str(tmp_path / "d2")]) == 1
    assert _status(gone / "ledger.db")["error"] == "db_not_found"


def test_status_mirror_failed_and_warn(img_db, tmp_path, capsys):
    db, _conn, images = img_db
    assert _run(db, tmp_path, tmp_path / "Volumes" / "Backup") == 2
    st = _status(db)
    assert (st["exit"], st["mirror"], st["error"]) == (2, "failed", "mirror_dir_missing")
    assert st["local_ok_at"] is not None          # 本機成功
    _no_paths(st)
    assert _readable_by_admin(st)["result"] == "mirror_warn"
    # 鏡像有警告（已入帳的收據不見）
    mirror = tmp_path / "mirror"
    mirror.mkdir()
    (images / "a.jpg").unlink()
    assert _run(db, tmp_path, mirror) == 2
    st = _status(db)
    assert (st["exit"], st["mirror"], st["error"]) == (2, "warn", "mirror_warning")
    _no_paths(st)
    # 鏡像成功
    (images / "a.jpg").write_bytes(b"a" * 100)
    assert _run(db, tmp_path, mirror) == 0
    st = _status(db)
    assert (st["exit"], st["mirror"], st["error"]) == (0, "ok", None)
    for code in backup.ERROR_CODES:
        import re
        assert re.fullmatch(r"[a-z0-9_]{1,40}", code)


def test_status_write_failure_keeps_exit_code(live_db, tmp_path, monkeypatch, capsys):
    db, _conn = live_db
    assert backup.main(["--db", str(db), "--backup-dir", str(tmp_path / "daily")]) == 0
    before = (db.parent / backup.STATUS_FILE).read_text(encoding="utf-8")
    real = os.replace

    def boom(src, dst):
        if str(dst).endswith(backup.STATUS_FILE):
            raise PermissionError("denied")
        return real(src, dst)

    monkeypatch.setattr(backup.os, "replace", boom)
    assert backup.main(["--db", str(db), "--backup-dir", str(tmp_path / "daily")]) == 0
    assert "寫狀態檔失敗" in capsys.readouterr().err
    # 舊的狀態檔完整保留（原子寫入：不會只寫一半）、不留暫存檔
    assert (db.parent / backup.STATUS_FILE).read_text(encoding="utf-8") == before
    assert not [p for p in db.parent.iterdir() if p.name.endswith(".tmp")]
    # 本機失敗時寫不了狀態檔，結束碼仍是 1
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x")
    assert backup.main(["--db", str(db), "--backup-dir", str(blocker / "d")]) == 1


def test_setting_empty_env_overrides_dotenv(tmp_path, monkeypatch):
    """擁有者裁決 Q7=b：環境變數只要存在（空字串也算）就蓋掉 .env，同 app/config.py。"""
    env = tmp_path / "x.env"
    env.write_text("BACKUP_MIRROR_DIR=/mnt/m\nBACKUP_KEEP_DAYS=9\n", encoding="utf-8")
    monkeypatch.setenv("ENV_FILE", str(env))
    assert backup.setting("BACKUP_MIRROR_DIR") == "/mnt/m"
    monkeypatch.setenv("BACKUP_MIRROR_DIR", "")
    assert backup.setting("BACKUP_MIRROR_DIR") == ""
    assert backup.default_mirror_dir() is None
    monkeypatch.setenv("BACKUP_KEEP_DAYS", " 3 ")
    assert backup.setting("BACKUP_KEEP_DAYS") == "3"


# ---- 第二次 codex review ----

def test_status_carry_over_only_same_source(live_db, tmp_path, capsys):
    """本機失敗時只沿用同一個 DB（source_id 相同）的上次成功；不同或舊檔沒有 source_id → 三欄 null。"""
    db, _conn = live_db
    assert backup.main(["--db", str(db), "--backup-dir", str(tmp_path / "daily")]) == 0
    path = db.parent / backup.STATUS_FILE
    import json
    raw = json.loads(path.read_text(encoding="utf-8"))
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x")
    for prev_source in ("0123456789abcdef", None):
        if prev_source is None:
            raw.pop("source_id", None)
        else:
            raw["source_id"] = prev_source
        path.write_text(json.dumps(raw), encoding="utf-8")
        assert backup.main(["--db", str(db), "--backup-dir", str(blocker / "d")]) == 1
        st = _status(db)
        assert (st["local_ok_at"], st["local_file"], st["local_size"]) == (None, None, None)
        assert st["source_id"] == backup.source_id(db)


def test_status_written_next_to_resolved_db(live_db, tmp_path):
    """LEDGER_DB 是符號連結：狀態檔寫在連結指向的 DB 所在目錄（跟 source_id 同一個基準）。"""
    db, _conn = live_db
    links = tmp_path / "links"
    links.mkdir()
    link = links / "ledger.db"
    link.symlink_to(db)
    assert backup.main(["--db", str(link), "--backup-dir", str(tmp_path / "daily")]) == 0
    assert not (links / backup.STATUS_FILE).exists()
    st = _status(db)
    assert st["exit"] == 0 and st["source_id"] == backup.source_id(db) == backup.source_id(link)


@pytest.mark.parametrize("exc", [KeyboardInterrupt, RuntimeError])
def test_status_mirror_interrupted_not_recorded_as_ok(img_db, tmp_path, monkeypatch, exc):
    db, _conn, _images = img_db
    mirror = tmp_path / "mirror"
    mirror.mkdir()

    def boom(*a, **k):
        raise exc("stop")

    monkeypatch.setattr(backup, "mirror", boom)
    with pytest.raises(exc):
        _run(db, tmp_path, mirror)
    st = _status(db)
    assert (st["exit"], st["mirror"], st["error"]) == (2, "failed", "mirror_interrupted")
    assert st["local_ok_at"] is not None and st["local_file"]      # 本機備份成功照記
    assert _readable_by_admin(st)["mirror"] == "failed"


def test_setting_empty_env_file_reads_no_dotenv(tmp_path, monkeypatch):
    """ENV_FILE 設成空字串 → 不讀 .env（同 app 的 Settings.load），不會退回專案的 .env。"""
    dotenv = tmp_path / "x.env"
    dotenv.write_text("BACKUP_TEST_KEY=from-file\n", encoding="utf-8")
    monkeypatch.delenv("BACKUP_TEST_KEY", raising=False)
    monkeypatch.setenv("ENV_FILE", str(dotenv))
    assert backup.setting("BACKUP_TEST_KEY") == "from-file"
    monkeypatch.setenv("ENV_FILE", "")
    assert backup.setting("BACKUP_TEST_KEY") == ""
