"""最終報告＋到期刪除 第 2 批：整群刪除引擎、每小時排程（off／dry_run／on）、bot 在不在群組、刪除中的群組、
用量歸屬、待刪檔重試、備份輪替與鏡像待刪（settlement-report 規格 §5.0、§5.1、§5.5、§5.5a–c、§5.8、§8）。"""

from __future__ import annotations

import dataclasses
import json
import os
import sqlite3
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from app import admin_usage, deletion, hosts, retention, usage_stats
from app.db import Database, connect, utc_iso
from app.usage import AlertConfig, UsageRecorder, UsageRow
from app.worker import Worker

from .conftest import ADMIN, GROUP, image_at, post_events, receipt, result, text_event
from .test_backup import _isolate_env, backup  # noqa: F401 — 備份測試不讀真的 .env
from .test_healthcheck import hc
from .test_m4d import NEW, Tapper, enable

NOON = datetime(2027, 3, 1, 4, 0, tzinfo=UTC)          # 吉隆坡 12:00（測試群組時區）
NIGHT = datetime(2027, 3, 1, 14, 0, tzinfo=UTC)        # 吉隆坡 22:00（時段外）
NOTICE = "2027-01-01T00:00:00.000Z"
HOST = "Uhost1"


class Notes:
    """假 Notifier：send_now 回 ok（False＝送失敗）；enabled＝有設 Telegram。"""
    def __init__(self, ok=True, enabled=True):
        self.sent: list[str] = []
        self.ok, self.enabled = ok, enabled

    async def send_now(self, text: str) -> bool:
        self.sent.append(text)
        return self.ok and self.enabled


def worker(bot) -> Worker:
    return bot.client.app_state.worker


def set_mode(bot, mode: str) -> None:
    w = worker(bot)
    w.settings = dataclasses.replace(w._settings, group_deletion=mode)
    if mode == "on" and bot.line.push_response is None:      # on 會推刪除預告（§5.3，第 3 批）：讓推播成功
        bot.line.push_response = (200, {"sentMessages": []})


def make_due(bot, group=GROUP, notice=True, left=False) -> None:
    """保存期限已過（2027-01-31）；notice＝已預告、left＝bot 已不在群組。
    （公告日 delete_announced_on 一起清掉：沒預告時 tick 會真的推預告、把公告日改成 7 天後，這裡模擬「早就預告過」。）"""
    with bot.db() as c:
        c.execute("UPDATE group_settings SET retention_until='2027-01-31', delete_announced_on=NULL, "
                  "delete_last_try_on=NULL, delete_notice_at=?, bot_left_at=? "
                  "WHERE group_id=?", (NOTICE if notice else None, "2027-01-02T00:00:00.000Z" if left else None, group))


def tick(bot, now=NOON, hourly=True) -> dict:
    return bot.client.portal.call(worker(bot).deletion_tick, now, hourly)


def group_tables(conn) -> list[str]:
    return [n for (n,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            if "group_id" in {r[1] for r in conn.execute(f"PRAGMA table_info({n})")}]


def rows_of(bot, group: str) -> dict:
    """這個群組在每張有 group_id 的表的所有列（加上 expense_shares、usage_alerts）。"""
    with bot.db() as c:
        out = {t: sorted(tuple(r) for r in c.execute(f"SELECT * FROM {t} WHERE group_id=?", (group,)))
               for t in group_tables(c)}
        out["expense_shares"] = sorted(tuple(r) for r in c.execute(
            "SELECT s.* FROM expense_shares s JOIN expenses e ON e.expense_id=s.expense_id WHERE e.group_id=?",
            (group,)))
        out["usage_alerts"] = sorted(tuple(r) for r in c.execute("SELECT * FROM usage_alerts WHERE scope=?",
                                                                    (f"group:{group}",)))
    return out


@pytest.fixture
def tap(bot):
    return Tapper(bot)


@pytest.fixture
def full(bot, fake_extractor, tap):
    """GROUP：名單、一張收據（商家改過名）、文字帳、各種附屬列；NEW：另一個啟用中的群組（不能被動到）。"""
    bot.setup_roster()
    post_events(bot.client, [image_at("I500", "500")])
    bot.drain()
    fake_extractor.results = [result(receipt(merchant="ZqOldShopName"))]
    bot.send("全部分", quoted="500")
    post_events(bot.client, [image_at("I501", "501")])          # 未入帳的圖
    bot.drain()
    enable(bot, tap)
    s = bot.client.app_state.settings
    with bot.db() as c:
        c.execute("UPDATE expenses SET merchant='ZqNewShopName' WHERE group_id=?", (GROUP,))   # 改過名
        c.execute("UPDATE groups SET name='測試群' WHERE group_id=?", (GROUP,))
        for g, text in ((GROUP, "ZqSecretPhrase"), (NEW, "ZqOtherKeep")):
            c.execute("INSERT INTO learned_phrases (group_id, phrase_norm, example_text, resolved_json, created_by, "
                      "created_at) VALUES (?, 'p', ?, '{}', 'x', 'x')", (g, text))
        lid = c.execute("SELECT id FROM learned_phrases WHERE group_id=?", (GROUP,)).fetchone()[0]
        c.execute("INSERT INTO learned_messages VALUES (?, 'bm1', ?, 'x')", (GROUP, lid))
        c.execute("INSERT INTO bot_messages VALUES (?, 'bm2', 1, 'x')", (GROUP,))
        c.execute("INSERT INTO clarify_messages VALUES (?, 'bm3', 'Uuser1', '{\"text\": \"ZqSecretPhrase\"}', 1, 'x')",
                  (GROUP,))
        c.execute("INSERT INTO fx_rates_set VALUES (?, 'JPY', 'TWD', 1, 5, 'x', 'x')", (GROUP,))
        c.execute("INSERT INTO fx_rates_set VALUES (?, 'JPY', 'TWD', 1, 5, 'x', 'x')", (NEW,))
        c.execute("INSERT INTO host_requests (line_user_id, display_name, group_id, group_name, created_at) "
                  "VALUES ('Ux', '小明', ?, '測試群', 'x')", (GROUP,))
        c.execute("INSERT INTO usage_alerts VALUES (?, '2027-01-01', 'calls', 'x')", (f"group:{GROUP}",))
        c.execute("INSERT INTO usage_alerts VALUES ('all', '2027-01-01', 'calls', 'x')")
        c.execute("INSERT INTO llm_usage (at, group_id, kind, route, model, outcome) "
                  "VALUES ('2027-01-01T00:00:00.000Z', ?, 'text', 'subscription', 'm', 'ok')", (GROUP,))
        c.execute("INSERT INTO hosts (line_user_id, display_name, note, status, created_at, updated_at) "
                  "VALUES (?, '阿朋', '同事', 'approved', 'x', 'x')", (HOST,))
        c.execute("UPDATE group_settings SET owner_user_id=? WHERE group_id=?", (HOST, GROUP))
        hosts.log(c, "Ux", "request", None, group=GROUP, name="小明", group_name="測試群")
        hosts.log(c, ADMIN, "revoke", 1, disabled_groups=[GROUP, NEW])
        hosts.log(c, ADMIN, "group_suspend", None, group=NEW, result="suspended")
    backups = s.data_dir / "backups" / "img"
    backups.mkdir(parents=True)
    (backups / "500.jpg").write_bytes(b"x")
    (backups / "999.jpg").write_bytes(b"other")
    (s.data_dir / "backups" / "ledger-1.db").write_bytes(b"db")
    s.learning_log.parent.mkdir(parents=True, exist_ok=True)
    s.learning_log.write_text('{"text": "ZqSecretPhrase"}\n')
    return bot


# ---- 整群刪除（§5.5 資料、檔案；§8）----

def test_delete_group_wipes_everything_and_only_that_group(full):
    bot = full
    s = bot.client.app_state.settings
    paths = {r[0]: Path(r[1]) for r in bot.rows("SELECT message_id, path FROM images WHERE group_id=?", (GROUP,))}
    assert paths["500"].exists() and paths["501"].exists()
    before_new = rows_of(bot, NEW)
    assert sum(map(len, rows_of(bot, GROUP).values())) > 10
    out = deletion.delete_group(s, worker(bot).db, GROUP, "manual")
    assert out["expenses"] == 1 and out["images"] == 2 and out["checkpoint_ok"] is True and out["pending_files"] == 0
    after = rows_of(bot, GROUP)
    assert {t: n for t, v in after.items() if (n := len(v))} == {}            # 每張有 group_id 的表 0 列
    assert rows_of(bot, NEW) == before_new                                    # 別的群組不變
    assert bot.rows("SELECT COUNT(*) FROM usage_alerts WHERE scope='all'")[0][0] == 1
    assert not paths["500"].exists() and not paths["501"].exists()
    backups = s.data_dir / "backups"
    assert not (backups / "img" / "500.jpg").exists() and (backups / "img" / "999.jpg").exists()
    assert (backups / "ledger-1.db").exists() and not s.learning_log.exists()
    assert bot.rows("PRAGMA foreign_key_check") == []
    # host_audit：groupId 換成代號、申請人與群組名稱拿掉；別的群組照舊
    audit = {r[0]: json.loads(r[1]) for r in bot.rows("SELECT action, detail_json FROM host_audit")}
    assert all(GROUP not in json.dumps(a, ensure_ascii=False) for a in audit.values())
    assert audit["request"] == {"group": out["ref"]} and audit["revoke"]["disabled_groups"] == [out["ref"], NEW]
    assert audit["group_suspend"]["group"] == NEW and audit["enable"]["group"] == NEW
    # 用量改成匿名代號、墓碑不存 groupId／名稱；鏡像待刪記檔名
    ref = out["ref"]
    assert ref.startswith("deleted:") and len(ref) == len("deleted:") + 12
    assert bot.rows("SELECT group_id FROM llm_usage")[0][0] == ref
    tomb = dict(bot.rows("SELECT * FROM deleted_groups")[0])
    assert (tomb["ref"], tomb["owner_user_id"], tomb["reason"]) == (ref, HOST, "manual")
    assert sorted(r[0] for r in bot.rows("SELECT path FROM pending_file_deletes WHERE kind='mirror'")) == \
        [paths["500"].name, paths["501"].name]


def test_delete_order_covers_every_group_table(tmp_path):
    """之後新增有 group_id 的表卻忘了加進刪除順序 → 這裡會失敗。llm_usage 是改寫成代號、不刪。"""
    from app.db import migrate
    migrate(tmp_path / "x.db")
    with connect(tmp_path / "x.db") as c:
        tables = set(group_tables(c))
    assert tables - {t for t, _ in deletion._DELETE_ORDER} == {"llm_usage"}


def test_deleted_strings_gone_from_db_file_wal_and_new_backup(full, tmp_path):
    bot = full
    s = bot.client.app_state.settings
    deletion.delete_group(s, worker(bot).db, GROUP, "manual")
    raw = s.db_path.read_bytes()
    wal = s.db_path.with_name(s.db_path.name + "-wal")
    raw += wal.read_bytes() if wal.exists() else b""
    copy = backup.make_backup(s.db_path, tmp_path / "bk").read_bytes()
    for blob in (raw, copy):
        for word in ("ZqOldShopName", "ZqNewShopName", "ZqSecretPhrase", GROUP, "測試群"):
            assert word.encode() not in blob, word
        assert b"ZqOtherKeep" in blob                                         # 別的群組的資料還在（檢查有效）


def test_busy_group_not_deleted_and_exclude(full):
    bot = full
    s, db = bot.client.app_state.settings, worker(bot).db
    with bot.db() as c:
        c.execute("INSERT INTO event_jobs (webhook_event_id, group_id, event_type, payload_json, event_at, "
                  "first_received_at, state, updated_at) VALUES ('Ebusy', ?, 'postback', '{}', 'x', 'x', "
                  "'processing', 'x')", (GROUP,))
    before = rows_of(bot, GROUP)
    assert deletion.delete_group(s, db, GROUP, "manual") is None
    assert rows_of(bot, GROUP) == before and bot.rows("SELECT COUNT(*) FROM deleted_groups")[0][0] == 0
    assert deletion.delete_group(s, db, GROUP, "manual", exclude=["Ebusy"]) is not None   # 當下這個事件不擋自己
    assert bot.rows("SELECT COUNT(*) FROM groups WHERE group_id=?", (GROUP,))[0][0] == 0


def test_unlink_failure_goes_to_pending_and_retried_hourly(full, monkeypatch):
    bot = full
    s = bot.client.app_state.settings
    path = Path(bot.rows("SELECT path FROM images WHERE message_id='500'")[0][0])
    real = Path.unlink

    def flaky(self, missing_ok=False):
        if self.name in (path.name, "500.jpg"):
            raise PermissionError("denied")
        return real(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", flaky)
    out = deletion.delete_group(s, worker(bot).db, GROUP, "manual")
    assert out["pending_files"] == 2 and path.exists()
    pending = sorted(r[0] for r in bot.rows("SELECT path FROM pending_file_deletes WHERE kind='file'"))
    assert pending == sorted([str(path), str(s.data_dir / "backups" / "img" / "500.jpg")])
    assert tick(bot)["files_retried"] == 0                                     # 還是刪不掉：列留著
    monkeypatch.setattr(Path, "unlink", real)
    assert tick(bot, hourly=False)["files_retried"] == 0                       # 不是整點：不重試
    assert tick(bot)["files_retried"] == 2                                     # off 也照重試
    assert not path.exists() and bot.rows("SELECT COUNT(*) FROM pending_file_deletes WHERE kind='file'")[0][0] == 0


def test_crash_after_commit_files_still_retried(full, monkeypatch):
    """刪檔清單在刪除交易裡就寫進 pending_file_deletes：提交後 checkpoint、刪檔出錯都不影響「已刪除」的結果，
    下一小時 retry 照樣刪掉。"""
    bot = full
    s = bot.client.app_state.settings
    paths = [Path(r[0]) for r in bot.rows("SELECT path FROM images WHERE group_id=?", (GROUP,))]
    backup_img = s.data_dir / "backups" / "img" / "500.jpg"

    def boom(*a):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(deletion, "checkpoint", boom)
    monkeypatch.setattr(deletion, "remove_files", boom)
    out = deletion.delete_group(s, worker(bot).db, GROUP, "manual")
    assert out["checkpoint_ok"] is False and out["files"] == 0 and out["pending_files"] >= 4
    assert bot.rows("SELECT COUNT(*) FROM groups WHERE group_id=?", (GROUP,))[0][0] == 0   # 資料已刪
    assert all(p.exists() for p in paths) and backup_img.exists() and s.learning_log.exists()
    pending = {r[0] for r in bot.rows("SELECT path FROM pending_file_deletes WHERE kind='file'")}
    assert {str(p) for p in paths} | {str(backup_img), str(s.learning_log)} <= pending
    monkeypatch.undo()
    tick(bot)
    assert not any(p.exists() for p in paths) and not backup_img.exists() and not s.learning_log.exists()
    assert bot.rows("SELECT COUNT(*) FROM pending_file_deletes WHERE kind='file'")[0][0] == 0


def test_post_commit_errors_still_leave_and_mark_checkpoint(full, fake_line, monkeypatch):
    """worker：刪除交易提交後刪檔丟 OperationalError → 仍算刪除成功、照常退群、記 checkpoint 待重試。"""
    bot = full

    def boom(*a):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(deletion, "remove_files", boom)
    monkeypatch.setattr(deletion, "checkpoint", lambda db: False)
    with bot.db() as c:
        c.execute("UPDATE group_settings SET delete_requested_at=? WHERE group_id=?", (utc_iso(), GROUP))
    out = tick(bot, hourly=False)
    assert len(out["deleted"]) == 1 and out["skipped"] == 0 and fake_line.leaves == [GROUP]
    assert worker(bot)._checkpoint_pending is True


def test_purged_image_path_still_removed(full):
    """purged_at 已有值的列也照樣嘗試刪檔（例如標了 purged 但檔案還在）。"""
    bot = full
    path = Path(bot.rows("SELECT path FROM images WHERE message_id='501'")[0][0])
    with bot.db() as c:
        c.execute("UPDATE images SET purged_at='x' WHERE message_id='501'")
    deletion.delete_group(bot.client.app_state.settings, worker(bot).db, GROUP, "manual")
    assert not path.exists()


def test_delete_rechecks_eligibility_inside_transaction(full, monkeypatch):
    """排程在交易外讀到的清單過期了（例如剛被延後、取消手動刪除、群組剛啟用）：交易裡重驗不符就不刪。"""
    bot = full
    set_mode(bot, "on")
    make_due(bot)
    stale = retention.Target(GROUP, "x")
    monkeypatch.setattr(retention, "auto_targets", lambda *a, **k: [stale])
    with bot.db() as c:             # 判斷之後才延後
        c.execute("UPDATE group_settings SET delete_announced_on='2027-03-15' WHERE group_id=?", (GROUP,))
    out = tick(bot)
    assert out["deleted"] == [] and out["skipped"] == 1
    with bot.db() as c:
        assert retention.still_due(c, bot.client.app_state.settings, GROUP, NOON) is False
        assert retention.still_manual(c, GROUP) is False
        c.execute("UPDATE group_settings SET delete_announced_on=NULL WHERE group_id=?", (GROUP,))
        assert retention.still_due(c, bot.client.app_state.settings, GROUP, NOON) is True
        assert retention.still_due(c, bot.client.app_state.settings, GROUP, NIGHT) is False   # 時段外
    s, db = bot.client.app_state.settings, worker(bot).db
    assert deletion.delete_group(s, db, GROUP, "manual", check=lambda c: retention.still_manual(c, GROUP)) is None
    assert bot.rows("SELECT COUNT(*) FROM groups WHERE group_id=?", (GROUP,))[0][0] == 1


def test_never_enabled_rechecked_and_checkpoint_wired(bot, monkeypatch):
    bot.send("嗨", user=ADMIN, group=NEW)
    set_mode(bot, "on")
    later = (datetime.now(UTC) + timedelta(days=31)).replace(hour=4)
    with bot.db() as c:
        assert retention.still_never_enabled(c, NEW, later) is True
        assert retention.still_never_enabled(c, GROUP, later) is False         # 啟用過
        assert retention.still_never_enabled(c, NEW, datetime.now(UTC)) is False   # 還不到 30 天
    monkeypatch.setattr(deletion, "checkpoint", lambda db: False)
    assert tick(bot, now=later)["never_enabled"] == 1
    assert worker(bot)._checkpoint_pending is True


def test_missing_receipt_file_still_deletes(full):
    bot = full
    Path(bot.rows("SELECT path FROM images WHERE message_id='500'")[0][0]).unlink()
    out = deletion.delete_group(bot.client.app_state.settings, worker(bot).db, GROUP, "manual")
    assert out is not None and out["pending_files"] == 0


def test_checkpoint_busy_retried_next_hour(full, monkeypatch):
    bot = full
    w = worker(bot)
    results = iter([False, True])
    monkeypatch.setattr(deletion, "checkpoint", lambda db: next(results))
    with bot.db() as c:
        c.execute("UPDATE group_settings SET delete_requested_at='x' WHERE group_id=?", (GROUP,))
    tick(bot, hourly=False)
    assert w._checkpoint_pending is True
    tick(bot)
    assert w._checkpoint_pending is False


# ---- 排程：手動、off／dry_run／on、時段、安全閥、重啟（§5.0、§5.1、§5.5）----

def test_manual_delete_runs_even_when_off_and_leaves(full, fake_line):
    bot = full
    with bot.db() as c:
        c.execute("UPDATE group_settings SET delete_requested_at=? WHERE group_id=?", (utc_iso(), GROUP))
    out = tick(bot, now=NIGHT, hourly=False)                                 # off、時段外、不是整點：照刪
    assert [d["reason"] for d in out["deleted"]] == ["manual"] and fake_line.leaves == [GROUP]
    assert bot.rows("SELECT COUNT(*) FROM groups WHERE group_id=?", (GROUP,))[0][0] == 0


def test_manual_delete_waits_for_running_events(full):
    bot = full
    with bot.db() as c:
        c.execute("UPDATE group_settings SET delete_requested_at=? WHERE group_id=?", (utc_iso(), GROUP))
        c.execute("INSERT INTO event_jobs (webhook_event_id, group_id, event_type, payload_json, event_at, "
                  "first_received_at, state, updated_at) VALUES ('Eq', ?, 'message.image', '{}', 'x', 'x', "
                  "'queued', 'x')", (GROUP,))
    out = tick(bot, hourly=False)
    assert out["deleted"] == [] and out["skipped"] == 1
    with bot.db() as c:
        c.execute("UPDATE event_jobs SET state='completed' WHERE webhook_event_id='Eq'")
    assert len(tick(bot, hourly=False)["deleted"]) == 1


def test_off_deletes_nothing(full):
    bot = full
    make_due(bot)
    out = tick(bot)
    assert out["mode"] == "off" and out["deleted"] == [] and out["notice"] is None
    assert bot.rows("SELECT COUNT(*) FROM expenses WHERE group_id=?", (GROUP,))[0][0] == 1


def test_off_after_reenable_with_past_retention_keeps_new_receipts(bot, fake_extractor):
    """codex review：重新啟用沒回程日的群組時 retention_until 可能已過；舊 purge 會立刻刪新收據。現在 off 什麼都不刪，
    on 也要先預告（安全閥）才刪。"""
    bot.setup_roster()
    with bot.db() as c:
        c.execute("UPDATE group_settings SET retention_until='2026-01-01' WHERE group_id=?", (GROUP,))
    post_events(bot.client, [image_at("I500", "500")])
    bot.drain()
    fake_extractor.results = [result(receipt())]
    bot.send("全部分", quoted="500")
    path = Path(bot.rows("SELECT path FROM images WHERE message_id='500'")[0][0])
    for mode in ("off", "on"):
        set_mode(bot, mode)
        assert tick(bot)["deleted"] == []
    assert path.exists() and bot.rows("SELECT purged_at FROM images")[0][0] is None


def test_on_window_safety_valve_and_bot_left(full, fake_line):
    bot = full
    set_mode(bot, "on")
    make_due(bot, notice=False)
    assert tick(bot)["deleted"] == []                                        # 沒預告、bot 還在：不刪
    make_due(bot)
    assert tick(bot, now=NIGHT)["deleted"] == []                              # 時段外
    assert tick(bot, hourly=False)["deleted"] == []                           # 不是整點
    with bot.db() as c:
        c.execute("UPDATE group_settings SET delete_announced_on='2027-03-02' WHERE group_id=?", (GROUP,))
    assert tick(bot)["deleted"] == []                                         # 不比公告的日期早刪
    with bot.db() as c:
        c.execute("UPDATE group_settings SET delete_announced_on=NULL WHERE group_id=?", (GROUP,))
    out = tick(bot)
    assert [d["reason"] for d in out["deleted"]] == ["expired"] and fake_line.leaves == [GROUP]
    assert tick(bot)["deleted"] == []                                         # 再跑一次（重啟）不會多做


def test_on_bot_left_deletes_without_notice_or_leave(bot, fake_line):
    set_mode(bot, "on")
    make_due(bot, notice=False, left=True)
    out = tick(bot)
    assert len(out["deleted"]) == 1 and fake_line.leaves == []


def test_dry_run_lists_once_a_day_and_survives_restart(full, tap):
    bot = full
    set_mode(bot, "dry_run")
    w = worker(bot)
    w.notifier = Notes()
    make_due(bot)
    with bot.db() as c:     # NEW：還沒預告、3/5 到期 → 會推預告（顯示日＝max(3/5, 今天＋7)＝3/8）
        c.execute("UPDATE group_settings SET retention_until='2027-03-05' WHERE group_id=?", (NEW,))
        c.execute("UPDATE groups SET name='另一群' WHERE group_id=?", (NEW,))
    assert tick(bot, now=NIGHT)["notice"] is None                             # 擁有者晚上不發
    out = tick(bot)
    assert out["deleted"] == [] and bot.rows("SELECT COUNT(*) FROM expenses WHERE group_id=?", (GROUP,))[0][0] == 1
    (text,) = w.notifier.sent
    assert "「測試群」（1/31）" in text and "「另一群」（3/8 刪除）" in text and GROUP not in text
    assert tick(bot)["notice"] is None                                        # 同一天只發一則（送成功才算）
    again = Worker(w._settings, w.db, w.line)                                 # 重啟：狀態在 DB
    again.notifier = Notes()
    bot.client.portal.call(again.deletion_tick, NOON + timedelta(hours=2), True)
    assert again.notifier.sent == []
    bot.client.portal.call(again.deletion_tick, NOON + timedelta(days=1), True)
    assert len(again.notifier.sent) == 1                                      # 隔天再一則


def test_dry_run_counts_only_successful_send(full):
    bot = full
    set_mode(bot, "dry_run")
    make_due(bot)
    w = worker(bot)
    for notes in (Notes(enabled=False), Notes(ok=False)):                    # 沒設 Telegram／送失敗：不佔名額
        w.notifier = notes
        tick(bot)
        tick(bot)
        assert len(notes.sent) == 2
    assert bot.rows("SELECT COUNT(*) FROM usage_alerts WHERE scope='deletion'")[0][0] == 0
    w.notifier = Notes()
    tick(bot)
    tick(bot)
    assert len(w.notifier.sent) == 1                                          # 送成功後當天不再送


def test_notice_targets_rules(bot, tap):
    s = bot.client.app_state.settings
    enable(bot, tap)
    with bot.db() as c:
        c.execute("UPDATE group_settings SET retention_until='2027-03-08'")
        c.execute("UPDATE group_settings SET bot_left_at='x' WHERE group_id=?", (NEW,))
    with bot.db() as c:
        assert [t.group_id for t in retention.notice_targets(c, s, NOON)] == [GROUP]   # 3/8－7 ≤ 3/1；bot 不在的不推
        c.execute("UPDATE group_settings SET delete_notice_at=? WHERE group_id=?", (NOTICE, GROUP))
        assert retention.notice_targets(c, s, NOON) == []                              # 已預告


# ---- 沒啟用過的群組（§5.1）----

def test_never_enabled_group_cleared_after_30_days_only_when_on(bot, tap, fake_line):
    bot.send("嗨", user=ADMIN, group=NEW)                                     # 未啟用：event_jobs＋group_settings 列
    with bot.db() as c:
        c.execute("INSERT INTO host_requests (line_user_id, group_id, created_at) VALUES ('Ux', ?, 'x')", (NEW,))
    assert bot.rows("SELECT enabled_at FROM group_settings WHERE group_id=?", (NEW,))[0][0] is None
    later = datetime.now(UTC) + timedelta(days=31)
    later = later.replace(hour=4)
    assert tick(bot, now=later)["never_enabled"] == 0                         # off：不動
    set_mode(bot, "on")
    assert tick(bot, now=datetime.now(UTC) + timedelta(days=29))["never_enabled"] == 0   # 還不到 30 天
    out = tick(bot, now=later)
    assert out["never_enabled"] == 1 and fake_line.leaves == []
    for t in ("groups", "event_jobs", "host_requests", "group_settings"):
        assert bot.rows(f"SELECT COUNT(*) FROM {t} WHERE group_id=?", (NEW,))[0][0] == 0
    assert bot.rows("SELECT COUNT(*) FROM groups WHERE group_id=?", (GROUP,))[0][0] == 1   # 啟用過的不碰
    assert bot.rows("SELECT COUNT(*) FROM deleted_groups")[0][0] == 0


def test_never_enabled_listed_in_dry_run(bot):
    bot.send("嗨", user=ADMIN, group=NEW)
    set_mode(bot, "dry_run")
    worker(bot).notifier = Notes()
    out = tick(bot, now=(datetime.now(UTC) + timedelta(days=31)).replace(hour=4))
    assert "沒啟用過、會清掉：1 個群組" in out["notice"]
    assert bot.rows("SELECT COUNT(*) FROM groups WHERE group_id=?", (NEW,))[0][0] == 1


# ---- bot 在不在群組（§5.5a）、刪除中的群組（§5.5）----

T0 = 1_700_000_000_000


def leave_event(eid, group, ts=T0 + 1000):
    return {"type": "leave", "mode": "active", "timestamp": ts, "webhookEventId": eid,
            "source": {"type": "group", "groupId": group}}


def join_event(eid, group, ts):
    return {"type": "join", "mode": "active", "timestamp": ts, "webhookEventId": eid, "replyToken": "rt-" + eid,
            "source": {"type": "group", "groupId": group}}


def at_ts(ev, ts):
    return {**ev, "timestamp": ts}


def left_at(bot, group):
    return bot.rows("SELECT bot_left_at FROM group_settings WHERE group_id=?", (group,))[0][0]


def test_kicked_sets_and_any_event_clears_bot_left(bot, tap):
    bot.send("嗨", user=ADMIN, group=NEW)                                     # NEW：未啟用（有 group_settings 列）
    for g in (GROUP, NEW):
        post_events(bot.client, [leave_event("L-" + g, g)])
        bot.drain()
        assert left_at(bot, g) is not None
    post_events(bot.client, [at_ts(text_event("T0", "舊訊息", group=GROUP), T0 + 500)])   # 比 leave 早的（重送）
    assert left_at(bot, GROUP) is not None
    post_events(bot.client, [at_ts(text_event("T1", "隨便聊", group=GROUP), T0 + 2000)])  # 沒 @ 的訊息也算 bot 還在
    post_events(bot.client, [at_ts(text_event("T2", "隨便聊", group=NEW), T0 + 2000)])    # 未啟用群組丟掉的也算
    bot.drain()
    assert left_at(bot, GROUP) is None and left_at(bot, NEW) is None
    post_events(bot.client, [leave_event("L-x", "Cnever")])                  # 沒有設定列的群組：不建列
    assert bot.rows("SELECT COUNT(*) FROM group_settings WHERE group_id='Cnever'")[0][0] == 0


def test_redelivered_old_leave_after_rejoin_ignored(bot, tap):
    bot.send("嗨", user=ADMIN, group=NEW)
    for g in (GROUP, NEW):                                                   # 啟用、未啟用群組都測
        post_events(bot.client, [leave_event("L-" + g, g, T0 + 1000)])
        bot.drain()
        post_events(bot.client, [join_event("J-" + g, g, T0 + 5000)])        # 重邀
        bot.drain()
        assert left_at(bot, g) is None
        post_events(bot.client, [leave_event("L-" + g, g, T0 + 1000)])       # LINE 重送舊的 leave（同一個 id）
        bot.drain()
        assert left_at(bot, g) is None
        post_events(bot.client, [leave_event("L2-" + g, g, T0 + 3000)])      # 不同 id、但比重邀早的 leave
        bot.drain()
        assert left_at(bot, g) is None
        post_events(bot.client, [leave_event("L3-" + g, g, T0 + 9000)])      # 真的又被踢
        bot.drain()
        assert left_at(bot, g) is not None


def test_leave_yes_writes_bot_left_only_after_success(bot, tap, monkeypatch):
    bot.send("嗨", user=ADMIN, group=NEW)
    w = worker(bot)
    real = w.line.leave_group

    async def fail(group_id, timeout=8):
        return False

    monkeypatch.setattr(w.line, "leave_group", fail)
    tap("cmd=setup&step=leave_yes")
    assert left_at(bot, NEW) is None
    monkeypatch.setattr(w.line, "leave_group", real)
    tap("cmd=setup&step=leave_yes")
    assert left_at(bot, NEW) is not None and bot.line.leaves == [NEW]


def test_mark_left_skips_when_reinvited_or_already_set(bot, tap, monkeypatch):
    """退群呼叫開始之後群組又有事件（剛退又被邀回）→ 不寫 bot_left_at；已經有值 → 不覆寫。"""
    bot.send("嗨", user=ADMIN, group=NEW)
    w = worker(bot)
    real = w.line.leave_group

    async def rejoin_during_leave(group_id, timeout=8):
        future = int((datetime.now(UTC) + timedelta(minutes=1)).timestamp() * 1000)
        post_events(bot.client, [join_event("Jre", group_id, future)])     # 退群途中被邀回來（事件時間較晚）
        return await real(group_id, timeout)

    monkeypatch.setattr(w.line, "leave_group", rejoin_during_leave)
    tap("cmd=setup&step=leave_yes")
    assert left_at(bot, NEW) is None
    with bot.db() as c:
        c.execute("UPDATE group_settings SET bot_left_at='2020-01-01T00:00:00.000Z' WHERE group_id=?", (NEW,))
    w._mark_left(NEW, utc_iso(datetime.now(UTC) + timedelta(hours=1)))
    assert left_at(bot, NEW) == "2020-01-01T00:00:00.000Z"


def test_deleting_group_skips_new_events(bot):
    bot.setup_roster()
    with bot.db() as c:
        c.execute("UPDATE group_settings SET delete_requested_at=? WHERE group_id=?", (utc_iso(), GROUP))
    n = bot.rows("SELECT COUNT(*) FROM event_jobs")[0][0]
    replies = len(bot.line.replies)
    post_events(bot.client, [text_event("D1", "結算", mention_self=True)])
    bot.drain()
    assert bot.rows("SELECT COUNT(*) FROM event_jobs")[0][0] == n and len(bot.line.replies) == replies


def test_late_writes_after_delete_do_not_raise(full, caplog):
    import logging
    bot = full
    w = worker(bot)
    deletion.delete_group(bot.client.app_state.settings, w.db, GROUP, "manual")
    caplog.set_level(logging.INFO)
    w._remember_sent(GROUP, "m9", [1])
    w._remember_clarify(GROUP, ["m9"], {"text": "x"})
    w._remember_learned(GROUP, ["m9"], 1)
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert bot.rows("SELECT COUNT(*) FROM bot_messages")[0][0] == 0
    assert bot.rows("SELECT COUNT(*) FROM clarify_messages")[0][0] == 0


def test_redelivered_old_event_after_delete_not_processed(full, fake_line):
    bot = full
    deletion.delete_group(bot.client.app_state.settings, worker(bot).db, GROUP, "manual")
    n = len(fake_line.replies)
    post_events(bot.client, [image_at("I500", "500")])
    bot.drain()
    assert len(fake_line.replies) == n and bot.rows("SELECT COUNT(*) FROM images")[0][0] == 0


# ---- 用量歸屬（§5.5c）----

def test_usage_after_delete_goes_to_opener_and_reenable_does_not_mix(full):
    bot = full
    s = bot.client.app_state.settings
    db = worker(bot).db
    out = deletion.delete_group(s, db, GROUP, "manual")
    rec = UsageRecorder(db, AlertConfig())
    late = UsageRow(at=utc_iso(), group_id=GROUP, kind="text", route="subscription", model="m", outcome="ok")
    rec.write(late)                                                           # 遲到的用量：寫 NULL
    assert bot.rows("SELECT group_id FROM llm_usage ORDER BY usage_id")[-1][0] is None
    with bot.db() as c:                                                       # 同一個 LINE 群組重新啟用
        c.execute("INSERT INTO groups (group_id, created_at, trip_ref) VALUES (?, 'x', 'abcdef')", (GROUP,))
        c.execute("INSERT INTO group_settings (group_id, enabled, owner_user_id, updated_at) VALUES (?, 1, ?, 'x')",
                  (GROUP, ADMIN))
    rec.write(late)
    rec.write(late)
    with db.snapshot() as c:
        view = admin_usage.build(c, s, datetime.now(UTC))
    gone = [g for g in view["groups"] if g["deleted"]]
    assert len(gone) == 1 and gone[0]["total"]["calls"] == 1 and gone[0]["opener"]["name"] == "阿朋"
    day = usage_stats.local_day(bot.rows("SELECT deleted_at FROM deleted_groups")[0][0], s.tz_display)
    assert gone[0]["name"] == f"已刪除的群組（{day.month}/{day.day}）"
    live = [g for g in view["groups"] if not g["deleted"] and g["total"]["calls"]]
    assert len(live) == 1 and live[0]["total"]["calls"] == 2 and live[0]["opener"]["status"] == "owner"
    friend = next(p for p in view["by_person"] if p["host_id"] is not None)
    assert friend["total"]["calls"] == 1 and friend["group_count"] == 0 and gone[0]["gid"] in friend["gids"]
    assert view["unassigned"]["total"]["calls"] == 1
    assert out["ref"] not in json.dumps(view)                                 # 不洩漏內部代號


def test_healthcheck_names_deleted_group(full):
    bot = full
    s = bot.client.app_state.settings
    ref = deletion.delete_group(s, worker(bot).db, GROUP, "manual")["ref"]
    cfg = hc.Config(data_dir=s.data_dir, backup_db=s.db_path, tz=s.tz_display, admin_user_ids=frozenset({ADMIN}))
    conn = sqlite3.connect(s.db_path)
    conn.row_factory = sqlite3.Row
    try:
        who = hc._who(conn, cfg, ref)
    finally:
        conn.close()
    assert who["group"].startswith("已刪除的群組（") and (who["opener"], who["note"]) == ("阿朋", "同事")


# ---- 備份（§5.8）----

def _bk_db(tmp_path) -> Path:
    from app.db import migrate
    path = tmp_path / "data" / "ledger.db"
    migrate(path)
    return path


def test_backup_rotates_ledger_pre_by_mtime(tmp_path):
    db = _bk_db(tmp_path)
    root = db.parent / "backups"
    root.mkdir()
    old, new = root / "ledger-pre-v20.db", root / "ledger-pre-v21.db"
    for p in (old, new, root / "notes.txt"):
        p.write_bytes(b"x")
    past = time.time() - 15 * 86400
    os.utime(old, (past, past))
    os.utime(root / "notes.txt", (past, past))
    code = backup.main(["--db", str(db), "--backup-dir", str(root / "daily"), "--keep-days", "14", "--mirror-dir", ""])
    assert code == 0 and not old.exists() and new.exists() and (root / "notes.txt").exists()


def _pending(db: Path, *rows):
    with connect(db) as c:
        c.executemany("INSERT INTO pending_file_deletes (path, kind, at) VALUES (?,?,?)", rows)


def test_backup_mirror_pending_deletes(tmp_path):
    db = _bk_db(tmp_path)
    mirror = tmp_path / "mirror"
    (mirror / "images").mkdir(parents=True)
    for n in ("500.jpg", "keep.jpg"):
        (mirror / "images" / n).write_bytes(b"x")
    _pending(db, ("500.jpg", "mirror", utc_iso()), ("gone.jpg", "mirror", utc_iso()),
             ("../evil.jpg", "mirror", utc_iso()), ("/tmp/x", "file", utc_iso()))
    code = backup.main(["--db", str(db), "--backup-dir", str(tmp_path / "bk"), "--mirror-dir", str(mirror)])
    assert code == 0
    assert not (mirror / "images" / "500.jpg").exists() and (mirror / "images" / "keep.jpg").exists()
    with connect(db) as c:
        assert [tuple(r) for r in c.execute("SELECT path, kind FROM pending_file_deletes")] == [("/tmp/x", "file")]


def test_backup_mirror_unlink_failure_does_not_block_others(tmp_path, monkeypatch, capsys):
    db = _bk_db(tmp_path)
    mirror = tmp_path / "mirror"
    (mirror / "images").mkdir(parents=True)
    for n in ("a.jpg", "b.jpg"):
        (mirror / "images" / n).write_bytes(b"x")
    _pending(db, ("a.jpg", "mirror", utc_iso()), ("b.jpg", "mirror", utc_iso()))
    real = Path.unlink

    def flaky(self, missing_ok=False):
        if self.name == "a.jpg":
            raise PermissionError("denied")
        return real(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", flaky)
    assert backup.mirror_deletes(db, mirror) == (1, 1)
    assert "a.jpg" in capsys.readouterr().err
    assert (mirror / "images" / "a.jpg").exists() and not (mirror / "images" / "b.jpg").exists()
    with connect(db) as c:
        assert [r[0] for r in c.execute("SELECT path FROM pending_file_deletes")] == ["a.jpg"]


def test_backup_without_mirror_drops_old_pending_only(tmp_path):
    db = _bk_db(tmp_path)
    _pending(db, ("old.jpg", "mirror", utc_iso(datetime.now(UTC) - timedelta(days=91))),
             ("new.jpg", "mirror", utc_iso()))
    assert backup.main(["--db", str(db), "--backup-dir", str(tmp_path / "bk"), "--mirror-dir", ""]) == 0
    with connect(db) as c:
        assert [r[0] for r in c.execute("SELECT path FROM pending_file_deletes")] == ["new.jpg"]


def test_backup_pending_step_failure_does_not_change_result(tmp_path, monkeypatch, capsys):
    db = _bk_db(tmp_path)

    def boom(*a, **k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(backup, "mirror_deletes", boom)
    assert backup.main(["--db", str(db), "--backup-dir", str(tmp_path / "bk"), "--mirror-dir", ""]) == 0
    assert "鏡像收據待刪處理失敗" in capsys.readouterr().err
    status = json.loads((db.parent / backup.STATUS_FILE).read_text())
    assert status["exit"] == 0 and status["error"] is None
