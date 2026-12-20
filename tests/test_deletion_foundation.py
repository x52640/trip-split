"""最終報告＋到期刪除 第 1 批（地基）：schema v21、secure_delete、旅程記號 trip_ref、GROUP_DELETION 設定、
刪除日 delete_on／shown_delete_on、沒回程日用 trip_started_at 起算（settlement-report 規格 §5.0、§5.1、§5.5、§5.7a）。"""

from __future__ import annotations

import dataclasses
import re
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from app import db as dbmod
from app import group_conf, main
from app.config import Settings
from app.db import MIGRATIONS, Database, connect, migrate
from app.group_conf import GroupConf, delete_on, shown_delete_on, trip_ref_ok

from .conftest import GROUP
from .test_m4d import NEW, Tapper, conf, enable

APP = Path(__file__).resolve().parent.parent / "app"


# ---- migration v21 ----

def _v20_db(path: Path) -> Path:
    conn = connect(path)
    for step in MIGRATIONS[:20]:
        if callable(step):
            step(conn)
        else:
            for stmt in step.split(";"):
                if stmt.strip():
                    conn.execute(stmt)
    conn.execute("PRAGMA user_version = 20")
    conn.execute("INSERT INTO groups (group_id, created_at) VALUES ('Ga','t'), ('Gb','t'), ('Gc','t')")
    conn.execute("INSERT INTO group_settings (group_id, enabled, enabled_at, updated_at) VALUES "
                 "('Ga', 1, '2026-12-01T03:00:00.000Z', 't'), ('Gb', 0, NULL, 't')")
    conn.close()
    return path


@pytest.fixture
def vacuums(monkeypatch):
    calls = []
    real = dbmod._vacuum
    monkeypatch.setattr(dbmod, "_vacuum", lambda c: (calls.append(1), real(c)))
    return calls


def test_v20_to_v21_backfills(tmp_path, vacuums):
    path = _v20_db(tmp_path / "ledger.db")
    assert migrate(path) == len(MIGRATIONS)
    with connect(path) as c:
        gs = {r["group_id"]: r for r in c.execute("SELECT * FROM group_settings")}
        assert gs["Ga"]["trip_started_at"] == "2026-12-01T03:00:00.000Z" and gs["Gb"]["trip_started_at"] is None
        for r in gs.values():
            assert r["delete_extended"] == 0
            assert all(r[k] is None for k in ("delete_notice_at", "delete_announced_on", "delete_requested_at",
                                              "delete_last_try_on", "bot_left_at"))
        assert [r[0] for r in c.execute("SELECT trip_ref FROM groups")] == ["legacy"] * 3
        assert {r["name"] for r in c.execute("PRAGMA table_info(pending_file_deletes)")} == {"id", "path", "kind", "at"}
        assert {r["name"] for r in c.execute("PRAGMA table_info(deleted_groups)")} == \
            {"ref", "owner_user_id", "deleted_at", "reason"}
        with pytest.raises(sqlite3.IntegrityError):
            c.execute("UPDATE group_settings SET delete_extended=2 WHERE group_id='Ga'")
        with pytest.raises(sqlite3.IntegrityError):
            c.execute("INSERT INTO pending_file_deletes (path, kind, at) VALUES ('x', 'other', 't')")
        c.execute("INSERT INTO pending_file_deletes (path, kind, at) VALUES ('m-1', 'mirror', 't')")
        with pytest.raises(sqlite3.IntegrityError):
            c.execute("INSERT INTO deleted_groups (ref, deleted_at) VALUES ('deleted:x', 't')")       # reason 必填
        assert c.execute("PRAGMA foreign_key_check").fetchall() == []
    assert vacuums == [1]
    assert migrate(path) == len(MIGRATIONS) and vacuums == [1]                  # 重跑：不動、不再 VACUUM


def test_v21_vacuum_clears_free_pages(tmp_path):
    """升級前（沒開 secure_delete）刪掉的內容留在空頁；升 v21 的 VACUUM 之後檔案裡找不到。"""
    path = _v20_db(tmp_path / "ledger.db")
    raw = sqlite3.connect(path)
    raw.execute("PRAGMA secure_delete = OFF")
    secret = "舊商家-SECRET-XYZ"
    raw.executemany("INSERT INTO host_audit (actor, action, detail_json, at) VALUES ('a', 'x', ?, 't')",
                    [(secret * 50,) for _ in range(200)])
    raw.commit()
    raw.execute("DELETE FROM host_audit")
    raw.commit()
    raw.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    assert raw.execute("PRAGMA freelist_count").fetchone()[0] > 0
    raw.close()
    assert secret.encode() in path.read_bytes()
    migrate(path)
    with connect(path) as c:
        assert c.execute("PRAGMA freelist_count").fetchone()[0] == 0
        c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    assert secret.encode() not in path.read_bytes()


def test_new_db_has_v21_and_vacuums_once(tmp_path, vacuums):
    path = tmp_path / "fresh.db"
    assert migrate(path) == len(MIGRATIONS)
    assert vacuums == [1]
    with connect(path) as c:
        cols = {r["name"] for r in c.execute("PRAGMA table_info(group_settings)")}
        assert {"trip_started_at", "delete_extended", "delete_notice_at", "delete_announced_on",
                "delete_requested_at", "delete_last_try_on", "bot_left_at"} <= cols
        assert "trip_ref" in {r["name"] for r in c.execute("PRAGMA table_info(groups)")}
    migrate(path)
    assert vacuums == [1]


def test_vacuum_failure_does_not_block_startup(tmp_path, monkeypatch, caplog):
    def boom(conn):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(dbmod, "_vacuum", boom)
    path = _v20_db(tmp_path / "ledger.db")
    assert migrate(path) == len(MIGRATIONS)
    assert "VACUUM 失敗" in caplog.text
    with connect(path) as c:
        assert c.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS)
    assert dbmod.vacuum_marker(path).exists()                               # 留記號


def test_vacuum_retried_next_start_until_success(tmp_path, monkeypatch):
    calls = []
    real = dbmod._vacuum

    def flaky(conn):
        calls.append(1)
        if len(calls) <= 2:
            raise sqlite3.OperationalError("database is locked")
        real(conn)
    monkeypatch.setattr(dbmod, "_vacuum", flaky)
    path = _v20_db(tmp_path / "ledger.db")
    marker = dbmod.vacuum_marker(path)
    assert migrate(path) == len(MIGRATIONS) and marker.exists() and len(calls) == 1     # 升級時失敗
    assert migrate(path) == len(MIGRATIONS) and marker.exists() and len(calls) == 2     # 下次啟動再試，又失敗
    assert migrate(path) == len(MIGRATIONS) and not marker.exists() and len(calls) == 3  # 再下次成功 → 記號清掉
    assert migrate(path) == len(MIGRATIONS) and len(calls) == 3                          # 之後不再跑


# ---- 收據檔案檢查出錯 ----

def test_receipt_check_oserror_is_unavailable(settings, monkeypatch):
    from app import ledger_web
    assert ledger_web._receipt_ok(settings, "bad\x00path") is False                # 路徑含 NUL
    assert ledger_web._receipt_ok(settings, None) is False

    def denied(self, *a, **k):
        raise PermissionError("denied")
    monkeypatch.setattr(Path, "is_file", denied)
    assert ledger_web._receipt_ok(settings, str(settings.images_dir / "x.jpg")) is False
    monkeypatch.setattr(Path, "resolve", denied)
    assert ledger_web._receipt_ok(settings, str(settings.images_dir / "x.jpg")) is False


# ---- secure_delete ----

def test_secure_delete_on_every_connection(tmp_path):
    path = tmp_path / "ledger.db"
    migrate(path)
    d = Database(path)
    with d.read() as c:
        assert c.execute("PRAGMA secure_delete").fetchone()[0] == 1
    with d.snapshot() as c:
        assert c.execute("PRAGMA secure_delete").fetchone()[0] == 1
    with d.write() as c:
        assert c.execute("PRAGMA secure_delete").fetchone()[0] == 1


def test_deleted_content_not_left_in_file(tmp_path):
    path = tmp_path / "ledger.db"
    migrate(path)
    d = Database(path)
    secret = "改名前的商家-ABC123"
    with d.write() as c:
        c.execute("INSERT INTO host_audit (actor, action, detail_json, at) VALUES ('a', 'x', ?, 't')", (secret,))
    with d.write() as c:
        c.execute("DELETE FROM host_audit")
    with d.read() as c:
        c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    assert secret.encode() not in path.read_bytes()


# ---- 旅程記號 ----

def test_trip_ref_ok():
    assert trip_ref_ok("legacy", None) and trip_ref_ok("legacy", "")          # 上線前的舊卡（沒帶記號）
    assert trip_ref_ok("legacy", "legacy")
    assert not trip_ref_ok("a1b2c3", None)                                    # 新旅程：沒帶記號的舊卡不算
    assert trip_ref_ok("a1b2c3", "a1b2c3") and not trip_ref_ok("a1b2c3", "ffffff")
    assert not trip_ref_ok(None, None) and not trip_ref_ok(None, "legacy") and not trip_ref_ok(None, "a1b2c3")
    for bad in ("旅程", "a1b2c3旅", "a" * 10_000, 123, b"a1b2c3", ["a1b2c3"]):          # 怪輸入一律不符、不丟例外
        assert not trip_ref_ok("a1b2c3", bad) and not trip_ref_ok("legacy", bad)
    assert trip_ref_ok("旅程", "旅程") and not trip_ref_ok("旅程", "a1b2c3")              # stored 非 ASCII 也不丟例外
    assert not trip_ref_ok(123, "a1b2c3")


def test_new_trip_ref_random_and_never_legacy():
    refs = {group_conf.new_trip_ref() for _ in range(200)}
    assert len(refs) > 190 and all(re.fullmatch(r"[0-9a-f]{6}", r) for r in refs)
    assert group_conf.LEGACY_TRIP_REF not in refs


def _trip_ref(conn, gid):
    return conn.execute("SELECT trip_ref FROM groups WHERE group_id=?", (gid,)).fetchone()[0]


def test_every_groups_insert_gets_trip_ref(tmp_path, settings):
    path = settings.db_path
    migrate(path)
    d = Database(path)
    assert group_conf.bootstrap(d, settings) == 1                             # 1. ALLOWED_GROUP_IDS
    with d.write() as c:
        group_conf.ensure_row(c, "Cvia-ensure-row")                           # 2. 設定寫入
    join = {"type": "join", "mode": "active", "timestamp": 1_700_000_000_000, "webhookEventId": "J1",
            "replyToken": "rt", "source": {"type": "group", "groupId": "Cvia-webhook"}}
    assert main.persist_events(d, settings, [join]) == 1                      # 3. webhook
    with d.read() as c:
        refs = [_trip_ref(c, g) for g in (GROUP, "Cvia-ensure-row", "Cvia-webhook")]
        started = c.execute("SELECT trip_started_at, enabled_at FROM group_settings WHERE group_id=?",
                            (GROUP,)).fetchone()
    assert all(r and re.fullmatch(r"[0-9a-f]{6}", r) for r in refs) and len(set(refs)) == 3
    assert started[0] == started[1]                                           # bootstrap 的起算＝啟用時間
    with d.write() as c:                                                      # 已經在 → 不換記號
        group_conf.ensure_row(c, "Cvia-ensure-row")
    with d.read() as c:
        assert _trip_ref(c, "Cvia-ensure-row") == refs[1]


def test_no_raw_groups_insert_outside_ensure_group():
    """4. main._left_while_disabled 與其他地方都走 group_conf.ensure_group（新增的建列處也要）。"""
    hits = []
    for f in APP.rglob("*.py"):
        for m in re.finditer(r"INSERT[^\"']*INTO groups\b", f.read_text(encoding="utf-8")):
            hits.append(f.name)
    assert hits == ["group_conf.py"]
    src = (APP / "main.py").read_text(encoding="utf-8")
    body = src.split("def _left_while_disabled", 1)[1].split("\ndef ", 1)[0]
    assert "group_conf.ensure_group(conn, gid, now)" in body


# ---- GROUP_DELETION ----

def test_group_deletion_setting(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    base = "LINE_CHANNEL_SECRET=x\nLINE_CHANNEL_ACCESS_TOKEN=y\n"
    monkeypatch.delenv("GROUP_DELETION", raising=False)
    env.write_text(base, encoding="utf-8")
    assert Settings.load(env).group_deletion == "off"
    for raw, want in (("off", "off"), ("dry_run", "dry_run"), ("ON", "on"), ("", "off")):
        env.write_text(base + f"GROUP_DELETION={raw}\n", encoding="utf-8")
        assert Settings.load(env).group_deletion == want
    env.write_text(base + "GROUP_DELETION=yes\n", encoding="utf-8")
    with pytest.raises(ValueError, match="GROUP_DELETION"):
        Settings.load(env)


# ---- 刪除日 ----

BASE = GroupConf("G", True, True, "TW", "TWD", "Asia/Taipei", None, None, 4, date(2027, 1, 31), True,
                 frozenset(), "done", "2026-12-01T03:00:00.000Z")


def gc(**kw) -> GroupConf:
    return dataclasses.replace(BASE, **kw)


def test_delete_on_is_retention_by_default():
    assert delete_on(BASE) == date(2027, 1, 31)
    assert shown_delete_on(BASE, date(2026, 12, 18)) == date(2027, 1, 31)


def test_trip_end_change_moves_retention_both_ways_until_announced():
    assert delete_on(gc(retention_until=date(2027, 2, 10))) == date(2027, 2, 10)     # 回程日改晚 → 變晚
    assert delete_on(gc(retention_until=date(2027, 1, 10))) == date(2027, 1, 10)     # 還沒公告：改早也跟著早
    announced = gc(delete_announced_on=date(2027, 1, 20))
    for keep in (date(2027, 1, 5), date(2027, 1, 20)):                                # 公告過 → 只升不降
        assert delete_on(dataclasses.replace(announced, retention_until=keep)) == date(2027, 1, 20)
    assert delete_on(dataclasses.replace(announced, retention_until=date(2027, 1, 25))) == date(2027, 1, 25)


def test_already_expired_at_launch_shows_future_date():
    old = gc(retention_until=date(2026, 12, 1))
    today = date(2026, 12, 18)
    assert delete_on(old) == date(2026, 12, 1)                    # 實際刪除日：過去（安全閥另外擋：沒預告不刪）
    assert shown_delete_on(old, today) == today + timedelta(days=7)
    assert shown_delete_on(gc(retention_until=date(2026, 12, 30)), today) == date(2026, 12, 30)


def test_after_notice_at_least_seven_days_in_local_date():
    # 2026-12-18 17:00 UTC＝台北 12/19 01:00 → 當地預告日 12/19＋7＝12/26
    noticed = gc(retention_until=date(2026, 12, 1), delete_notice_at="2026-12-18T17:00:00.000Z")
    assert delete_on(noticed) == date(2026, 12, 26)
    assert shown_delete_on(noticed, date(2026, 12, 24)) == date(2026, 12, 26)   # 已預告：不再加今天＋7
    la = dataclasses.replace(noticed, tz="America/Los_Angeles")                  # 洛杉磯 12/18 09:00 → 12/25
    assert delete_on(la) == date(2026, 12, 25)
    later = dataclasses.replace(noticed, retention_until=date(2027, 1, 31))      # 保存期限更晚 → 照保存期限
    assert delete_on(later) == date(2027, 1, 31)
    both = dataclasses.replace(noticed, delete_announced_on=date(2027, 1, 9))    # 延後過（公告日更晚）
    assert delete_on(both) == shown_delete_on(both, date(2026, 12, 20)) == date(2027, 1, 9)


def test_load_reads_new_columns(tmp_path, settings):
    migrate(settings.db_path)
    d = Database(settings.db_path)
    with d.write() as c:
        group_conf.update(c, "Cg", enabled=1, retention_until="2027-01-31", trip_started_at="2026-12-01T00:00:00.000Z",
                          delete_extended=1, delete_notice_at="2027-01-24T02:00:00.000Z",
                          delete_announced_on="2027-02-14", delete_requested_at="x", delete_last_try_on="2027-01-24",
                          bot_left_at="y")
        g = group_conf.load(c, "Cg", settings)
    assert (g.trip_started_at, g.delete_extended, g.delete_notice_at, g.delete_announced_on, g.delete_requested_at,
            g.delete_last_try_on, g.bot_left_at) == \
        ("2026-12-01T00:00:00.000Z", True, "2027-01-24T02:00:00.000Z", date(2027, 2, 14), "x", date(2027, 1, 24), "y")
    assert delete_on(g) == date(2027, 2, 14)
    with d.read() as c:
        missing = group_conf.load(c, "Cnone", settings)
    assert not missing.delete_extended and missing.delete_notice_at is None and missing.trip_started_at is None


# ---- 沒填回程日：用 trip_started_at 起算 ----

@pytest.fixture
def tap(bot):
    return Tapper(bot)


def _local(iso: str, tz: str) -> date:
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(ZoneInfo(tz)).date()


def test_enable_sets_trip_started_at_once(bot, tap):
    enable(bot, tap)
    row = conf(bot)
    assert row["trip_started_at"] == row["enabled_at"] is not None
    tap("cmd=setup&step=country&v=TW&w=1")
    tap("cmd=setup&step=dates_skip&w=1")
    tap("cmd=setup&step=members&v=2&w=1")
    old = "2026-10-01T04:00:00.000Z"                                      # 這趟起算日早於啟用日（例：結束這趟後）
    with bot.db() as c:
        c.execute("UPDATE group_settings SET trip_started_at=? WHERE group_id=?", (old, NEW))
    assert "已停用" in tap("cmd=setup&step=disable_yes")
    tap("cmd=setup&step=enable")                                          # 重新啟用：不重設起算時間
    row = conf(bot)
    assert row["enabled"] == 1 and row["enabled_at"] != old and row["trip_started_at"] == old
    assert row["retention_until"] == (_local(old, row["tz"]) + timedelta(days=60)).isoformat()


def test_dates_skip_and_country_use_trip_started_at(bot, tap):
    enable(bot, tap)
    tap("cmd=setup&step=country&v=TW&w=1")
    start = "2026-11-02T17:30:00.000Z"                                    # 台北 11/03 01:30、洛杉磯 11/02
    with bot.db() as c:
        c.execute("UPDATE group_settings SET trip_started_at=?, setup_step='done' WHERE group_id=?", (start, NEW))
    out = tap("cmd=setup&step=dates_skip")
    assert conf(bot)["retention_until"] == "2027-01-02"                             # 台北 11/03＋60
    assert "2027-01-02" not in out and "1/2" not in out          # GROUP_DELETION=off：不對使用者公告日期（§5.0）
    tap("cmd=setup&step=country&v=US-W")
    assert conf(bot)["retention_until"] == "2027-01-01"                             # 洛杉磯 11/02＋60


def test_trip_started_on_fallbacks():
    tz = ZoneInfo("Asia/Taipei")
    today = date(2026, 12, 18)
    assert group_conf.trip_started_on(gc(trip_started_at="2026-11-02T17:30:00.000Z"), tz, today) == date(2026, 11, 3)
    assert group_conf.trip_started_on(BASE, tz, today) == date(2026, 12, 1)             # 沒有 → 啟用日
    assert group_conf.trip_started_on(gc(enabled_at=None), tz, today) == today          # 都沒有 → fallback


def test_review_round2_edge_inputs(tmp_path):
    """codex review 第 2 次：落單 surrogate 不丟例外；symlink 迴圈的收據當作不可用；COMMIT 前就有 VACUUM 記號。"""
    from app import group_conf, ledger_web
    from types import SimpleNamespace
    assert group_conf.trip_ref_ok("abc123", "\ud800") is False
    images = tmp_path / "images"
    images.mkdir()
    loop = images / "loop.jpg"
    loop.symlink_to(loop)
    assert ledger_web._receipt_ok(SimpleNamespace(images_dir=images), str(loop)) is False


def test_vacuum_marker_survives_crash_after_commit(tmp_path, monkeypatch):
    """提交 v21 之後、VACUUM 完成前當機 → 記號已在，下次啟動補跑。"""
    real = dbmod._vacuum

    def crash(conn):
        raise SystemExit("當機")
    monkeypatch.setattr(dbmod, "_vacuum", crash)
    path = _v20_db(tmp_path / "ledger.db")
    with pytest.raises(SystemExit):
        migrate(path)
    marker = dbmod.vacuum_marker(path)
    assert marker.exists()
    monkeypatch.setattr(dbmod, "_vacuum", real)
    assert migrate(path) == len(MIGRATIONS) and not marker.exists()
