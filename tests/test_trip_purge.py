"""最終報告＋到期刪除 第 3 批：旅程記號接到按鈕（§5.7a）、刪除相關按鈕（§5.4）、結束這趟（§5.7）、
結算／帳本／設定摘要卡的提醒（§5.2）、刪除前 7 天預告推播（§5.3）。"""

from __future__ import annotations

import json
import time
from datetime import UTC, date, datetime, timedelta

import pytest

from app import group_conf, purge, retention

from .conftest import ADMIN, GROUP, cmd_event, post_events
from .test_flex import postback_event
from .test_group_deletion import NIGHT, NOON, Notes, set_mode, tick, worker


@pytest.fixture
def ready(bot):
    bot.setup_roster()
    bot.n = 100
    return bot


def tap(bot, data: str, user: str = ADMIN) -> str:
    bot.n += 1
    before = len(bot.line.replies)
    post_events(bot.client, [postback_event(f"P{bot.n}", data, user=user)])
    bot.drain()
    return bot.line.texts()[-1] if len(bot.line.replies) > before else ""


def gs(bot) -> dict:
    return dict(bot.rows("SELECT * FROM group_settings WHERE group_id=?", (GROUP,))[0])


def active(bot) -> int:
    return bot.rows("SELECT COUNT(*) FROM expenses WHERE group_id=? AND status='active'", (GROUP,))[0][0]


def last_data(bot) -> list[str]:
    msg = bot.line.replies[-1]["messages"][-1]
    out = [i["action"].get("data") for i in msg.get("quickReply", {}).get("items", [])]
    return [d for d in out if d]


def at_of(bot, step: str) -> int:
    d = next(x for x in last_data(bot) if f"step={step}" in x)
    return int(d.split("at=")[1].split("&")[0])


def local_today(bot) -> date:
    with bot.db() as c:
        conf = group_conf.load(c, GROUP, bot.client.app_state.settings)
    return purge.today_of(conf)


# ---- §5.7a 旅程記號 ----

def test_seq_button_from_other_trip_changes_nothing(ready):
    ready.send("晚餐 120 全部分")
    assert active(ready) == 1
    for data in ("cmd=delete&seq=1&tr=zzzzzz", "cmd=delete&seq=1"):     # 別趟的、沒帶的（不是 legacy 群組）
        assert tap(ready, data, user="Uuser1") == group_conf.STALE_BUTTON
    assert active(ready) == 1
    assert "確定" in tap(ready, f"cmd=delete&seq=1&tr={ready.tr}", user="Uuser1")   # 這趟的照常


def test_legacy_group_accepts_buttons_without_trip(ready):
    ready.send("晚餐 120 全部分")
    with ready.db() as c:
        c.execute("UPDATE groups SET trip_ref='legacy' WHERE group_id=?", (GROUP,))
    assert tap(ready, "cmd=delete&seq=1", user="Uuser1") != group_conf.STALE_BUTTON
    assert not group_conf.trip_ref_ok(None, None) and not group_conf.trip_ref_ok(None, "abc")   # NULL 永遠不符


# ---- §5.4 延後 14 天 ----

def test_extend_permissions_once_and_off(ready):
    with ready.db() as c:
        c.execute("UPDATE group_settings SET co_admin_user_ids='[\"Uming\"]' WHERE group_id=?", (GROUP,))
    tr = ready.tr
    assert tap(ready, f"cmd=purge&step=extend&tr={tr}") == purge.NO_SCHEDULE              # off：不排刪除
    set_mode(ready, "on")
    assert tap(ready, f"cmd=purge&step=extend&tr={tr}", user="Uuser1") == purge.NOT_ADMIN
    with ready.db() as c:
        shown = group_conf.shown_delete_on(group_conf.load(c, GROUP, ready.client.app_state.settings),
                                           local_today(ready))
    out = tap(ready, f"cmd=purge&step=extend&tr={tr}", user="Uming")                       # 共同管理員可以
    day = shown + timedelta(days=14)
    assert out == f"⏳ 好，改成 {day.month}/{day.day} 刪除（只能延後這一次）"
    row = gs(ready)
    assert row["delete_extended"] == 1 and row["delete_announced_on"] == day.isoformat()
    assert "已經延後過一次" in tap(ready, f"cmd=purge&step=extend&tr={tr}")
    assert gs(ready)["delete_announced_on"] == day.isoformat()
    assert tap(ready, "cmd=purge&step=extend&tr=zzzzzz") == group_conf.STALE_BUTTON


# ---- §5.4 現在就刪 ----

def test_delete_now_owner_only_confirm_expiry_busy(ready):
    with ready.db() as c:
        c.execute("UPDATE group_settings SET co_admin_user_ids='[\"Uming\"]' WHERE group_id=?", (GROUP,))
    tr = ready.tr
    assert tap(ready, f"cmd=purge&step=now&tr={tr}", user="Uming") == purge.NOT_OWNER
    assert "確定現在就刪" in tap(ready, f"cmd=purge&step=now&tr={tr}")
    at = at_of(ready, "now_yes")
    assert abs(at - time.time()) < 30
    old = int(time.time()) - 11 * 60
    assert "超過 10 分鐘" in tap(ready, f"cmd=purge&step=now_yes&tr={tr}&at={old}")
    assert tap(ready, f"cmd=purge&step=now_yes&tr={tr}&at={at}", user="Uming") == purge.NOT_OWNER
    with ready.db() as c:                                       # 別的事件還在處理 → 不標記
        c.execute("INSERT INTO event_jobs (webhook_event_id, group_id, event_type, payload_json, event_at, "
                  "first_received_at, state, updated_at) VALUES ('Ebusy', ?, 'message', '{}', 'x', 'x', "
                  "'queued', 'x')", (GROUP,))
    assert tap(ready, f"cmd=purge&step=now_yes&tr={tr}&at={at}") == purge.BUSY
    assert gs(ready)["delete_requested_at"] is None
    with ready.db() as c:
        c.execute("DELETE FROM event_jobs WHERE webhook_event_id='Ebusy'")
    assert "已刪除" in tap(ready, f"cmd=purge&step=now_yes&tr={tr}&at={at}")
    assert gs(ready)["delete_requested_at"] is not None


def test_disabled_group_still_accepts_purge(ready):
    tr = ready.tr
    assert "已停用" in tap(ready, "cmd=setup&step=disable_yes")
    assert "確定現在就刪" in tap(ready, f"cmd=purge&step=now&tr={tr}")
    assert tap(ready, f"cmd=purge&step=end&tr={tr}") == purge.NOT_ENABLED                   # 結束這趟只限啟用中
    assert tap(ready, f"cmd=purge&step=end_yes&tr={tr}&at={int(time.time())}") == purge.NOT_ENABLED
    assert ready.rows("SELECT COUNT(*) FROM members WHERE group_id=? AND registered=1", (GROUP,))[0][0] == 4


# ---- §5.7 結束這趟 ----

def test_end_trip_resets_and_keeps_nicknames(ready):
    ready.send("晚餐 120 全部分")
    old_tr = ready.tr
    assert tap(ready, f"cmd=purge&step=end&tr={old_tr}", user="Uming") == purge.NOT_OWNER
    out = tap(ready, f"cmd=purge&step=end&tr={old_tr}")
    assert "1 筆帳" in out and "沒結清" in out
    at = at_of(ready, "end_yes")
    out = tap(ready, f"cmd=purge&step=end_yes&tr={old_tr}&at={at}")
    assert "上一趟已結束" in out
    assert ready.rows("SELECT COUNT(*) FROM expenses WHERE group_id=?", (GROUP,))[0][0] == 0
    assert ready.rows("SELECT COUNT(*) FROM audit_log WHERE group_id=?", (GROUP,))[0][0] == 0
    members = ready.rows("SELECT line_user_id, nickname, registered FROM members WHERE group_id=? ORDER BY line_user_id",
                         (GROUP,))
    assert {m["nickname"] for m in members} >= {"Remus", "阿明", "小王", "阿傑"}
    assert all(m["registered"] == 0 for m in members)
    row = gs(ready)
    today = local_today(ready)
    assert row["trip_start"] is None and row["trip_end"] is None and row["delete_extended"] == 0
    assert row["retention_until"] == (today + timedelta(days=60)).isoformat()
    assert datetime.fromisoformat(row["trip_started_at"].replace("Z", "+00:00")) > datetime.now(UTC) - timedelta(minutes=5)
    assert ready.tr != old_tr and ready.tr not in (None, "legacy")
    assert "確定刪除" not in tap(ready, "cmd=delete&seq=1&tr=" + old_tr, user="Uuser1")   # 上一趟的卡（先要求登記）
    assert tap(ready, f"cmd=purge&step=end_yes&tr={old_tr}&at={at}") == group_conf.STALE_BUTTON   # 重按不再清


def test_rejoin_after_end_trip_brings_back_nickname(ready):
    tr = ready.tr
    tap(ready, f"cmd=purge&step=end&tr={tr}")
    tap(ready, f"cmd=purge&step=end_yes&tr={tr}&at={at_of(ready, 'end_yes')}")
    with ready.db() as c:
        c.execute("UPDATE group_settings SET setup_step='done' WHERE group_id=?", (GROUP,))
    tap(ready, "cmd=join", user="Uming")
    row = ready.rows("SELECT nickname, registered FROM members WHERE group_id=? AND line_user_id='Uming'", (GROUP,))[0]
    assert row["nickname"] == "阿明" and row["registered"] == 1


# ---- §5.2 提醒 ----

def test_reminder_on_settle_writes_announce_only_when_on(ready):
    ready.send("晚餐 120 全部分")
    with ready.db() as c:
        c.execute("UPDATE group_settings SET trip_start='2026-01-01', trip_end='2026-01-05' WHERE group_id=?",
                  (GROUP,))
    out = ready.send("結算", user=ADMIN)
    assert "📦" not in out and gs(ready)["delete_announced_on"] is None                  # off：不提、不寫
    set_mode(ready, "on")
    out = ready.send("結算", user=ADMIN)
    assert "📦 帳本將在" in out and "請先下載報告" in out
    announced = gs(ready)["delete_announced_on"]
    assert announced is not None and announced >= local_today(ready).isoformat()
    out = ready.send("說明", user=ADMIN)
    assert "📦" not in out                                                              # 只附在三種卡


# ---- §5.3 預告推播 ----

def due_soon(bot, retention_until="2027-03-05") -> None:
    with bot.db() as c:
        c.execute("UPDATE group_settings SET retention_until=?, trip_end=NULL, delete_notice_at=NULL, "
                  "delete_announced_on=NULL, delete_last_try_on=NULL, bot_left_at=NULL WHERE group_id=?",
                  (retention_until, GROUP))


@pytest.fixture
def due(ready):
    set_mode(ready, "on")
    due_soon(ready)
    worker(ready).notifier = Notes()
    return ready


def test_notice_push_success_once(due):
    assert tick(due)["notices"] == [{"group_id": GROUP, "status": "ok", "day": "2027-03-08"}]
    (body, headers), = due.line.pushes
    assert body["to"] == GROUP and body["messages"][0]["type"] == "text"           # 測試設定關掉 Flex
    assert "3/8" in str(body["messages"])
    acts = [i["action"] for i in body["messages"][-1]["quickReply"]["items"]]     # 純文字退路：按鈕放 quick reply
    data = " ".join(a.get("data", "") for a in acts)
    assert all(f"step={x}&tr={due.tr}" in data for x in ("extend", "now", "end"))
    key = headers["x-line-retry-key"]
    row = gs(due)
    assert row["delete_notice_at"] is not None and row["delete_announced_on"] == "2027-03-08"
    assert row["delete_last_try_on"] == "2027-03-01"
    tick(due)
    assert len(due.line.pushes) == 1                                       # 已預告：不再推
    with due.db() as c:
        assert retention.notice_targets(c, due.client.app_state.settings, NOON) == []
    assert len(key) == 36


def test_notice_push_409_counts_as_sent(due):
    due.line.push_response = (409, {"message": "The retry key is already accepted"})
    assert tick(due)["notices"][0]["status"] == "ok" and gs(due)["delete_notice_at"] is not None


def test_notice_push_bot_not_in_group(due):
    due.line.push_response = (400, {"message": "Failed to send messages"})      # 群組摘要沒名字 → FakeLine 回 404
    assert tick(due)["notices"][0]["status"] == "left"
    row = gs(due)
    assert row["bot_left_at"] is not None and row["delete_notice_at"] is None
    assert worker(due).notifier.sent == []                                      # 不通知擁有者
    tick(due)
    assert len(due.line.pushes) == 1


def test_notice_push_400_but_bot_present_is_failure(due):
    due.line.group_names[GROUP] = "測試群"
    due.line.push_response = (400, {"message": "Failed to send messages"})
    assert tick(due)["notices"][0]["status"] == "failed"
    assert gs(due)["bot_left_at"] is None and len(worker(due).notifier.sent) == 1


def test_notice_push_monthly_limit_notifies_and_retries_tomorrow(due):
    due.line.push_response = (429, {"message": "You have reached your monthly limit."})
    assert tick(due)["notices"][0]["status"] == "quota"
    row = gs(due)
    assert row["delete_notice_at"] is None and row["delete_last_try_on"] == "2027-03-01"
    assert "額度" in worker(due).notifier.sent[0]
    tick(due, now=NOON + timedelta(hours=1))
    assert len(due.line.pushes) == 1                                       # 同一天不再試
    due.line.push_response = (200, {})
    tick(due, now=NOON + timedelta(days=1))
    assert len(due.line.pushes) == 2 and gs(due)["delete_notice_at"] is not None


def test_notice_push_unknown_retries_with_same_key(due):
    due.line.push_response = (500, {})
    assert tick(due)["notices"][0]["status"] == "unknown"
    row = gs(due)
    assert row["delete_notice_at"] is None and row["delete_last_try_on"] is None
    assert worker(due).notifier.sent == []
    due.line.push_response = (200, {})
    tick(due, now=NOON + timedelta(hours=1))
    (_, h1), (_, h2) = due.line.pushes
    assert h1["x-line-retry-key"] == h2["x-line-retry-key"]
    assert gs(due)["delete_notice_at"] is not None


@pytest.mark.parametrize("mode", ["off", "dry_run"])
def test_no_push_unless_on(ready, mode):
    set_mode(ready, mode)
    ready.line.push_response = (200, {})
    due_soon(ready)
    tick(ready)
    assert ready.line.pushes == [] and gs(ready)["delete_notice_at"] is None


def test_no_push_outside_local_window(due):
    tick(due, now=NIGHT)
    assert due.line.pushes == [] and gs(due)["delete_notice_at"] is None


# ---- review 第 1 輪 ----

def test_end_trip_keeps_dedupe_so_redelivered_old_event_is_not_redone(ready):
    ready.send("晚餐 120 全部分")
    eid = f"C{ready.n}"
    tr = ready.tr
    tap(ready, f"cmd=purge&step=end&tr={tr}")
    tap(ready, f"cmd=purge&step=end_yes&tr={tr}&at={at_of(ready, 'end_yes')}")
    (payload,) = ready.rows("SELECT payload_json FROM event_jobs WHERE webhook_event_id=?", (eid,))[0]
    assert "晚餐" not in payload                                          # 內容清掉、列留著
    before = len(ready.line.replies)
    post_events(ready.client, [cmd_event(eid, "晚餐 120 全部分")])        # LINE 重送上一趟的事件
    ready.drain()
    assert ready.rows("SELECT COUNT(*) FROM expenses WHERE group_id=?", (GROUP,))[0][0] == 0
    assert len(ready.line.replies) == before


def test_rejoin_drops_aliases_taken_by_others(ready):
    with ready.db() as c:
        c.execute("UPDATE members SET aliases='[\"明仔\", \"阿明哥\"]' WHERE group_id=? AND line_user_id='Uming'",
                  (GROUP,))
    tr = ready.tr
    tap(ready, f"cmd=purge&step=end&tr={tr}")
    tap(ready, f"cmd=purge&step=end_yes&tr={tr}&at={at_of(ready, 'end_yes')}")
    with ready.db() as c:
        c.execute("UPDATE group_settings SET setup_step='done' WHERE group_id=?", (GROUP,))
    tap(ready, "cmd=join", user="Uwang")
    with ready.db() as c:                       # 阿明還沒回來時，小王拿走了「明仔」（未加入的人的別名不擋）
        c.execute("UPDATE members SET aliases='[\"明仔\"]' WHERE group_id=? AND line_user_id='Uwang'", (GROUP,))
    tap(ready, "cmd=join", user="Uming")
    row = ready.rows("SELECT aliases, registered FROM members WHERE group_id=? AND line_user_id='Uming'", (GROUP,))[0]
    assert row["registered"] == 1 and json.loads(row["aliases"]) == ["阿明哥"]


def test_edit_data_reads_in_one_snapshot(ready):
    from app import liff
    ready.send("晚餐 120 全部分")
    db = worker(ready).db

    class OnlySnapshot:
        def snapshot(self):
            return db.snapshot()

        def read(self):
            raise AssertionError("要用 snapshot（同一個讀取交易）")
    s = ready.client.app_state.settings
    assert liff.edit_data(OnlySnapshot(), s, GROUP, "Uuser1", 1, ready.tr)["tr"] == ready.tr
    assert liff.edit_data(OnlySnapshot(), s, GROUP, "Uuser1", 1, "zzzzzz") is None


def test_notice_retry_key_is_per_trip_not_per_day(due):
    due.line.push_response = (500, {})
    tick(due)
    due.line.push_response = (200, {})
    tick(due, now=NOON + timedelta(days=1))              # 公告日從 3/8 變 3/9，key 不變
    (_, h1), (_, h2) = due.line.pushes
    assert h1["x-line-retry-key"] == h2["x-line-retry-key"]
    assert gs(due)["delete_announced_on"] == "2027-03-09"
    with due.db() as c:                                  # 換一趟（結束這趟換 trip_ref）→ 新 key
        c.execute("UPDATE groups SET trip_ref='bbbbbb' WHERE group_id=?", (GROUP,))
    due_soon(due)
    tick(due)
    assert due.line.pushes[-1][1]["x-line-retry-key"] != h1["x-line-retry-key"]


def test_bot_left_not_written_if_newer_event_after_query(due):
    due.line.push_response = (400, {"message": "Failed to send messages"})
    with due.db() as c:                                  # 查詢之後又有事件（剛被邀回來）
        c.execute("INSERT INTO event_jobs (webhook_event_id, group_id, event_type, payload_json, event_at, "
                  "first_received_at, state, updated_at) VALUES ('Enew', ?, 'join', '{}', '2999-01-01T00:00:00.000Z', "
                  "'x', 'completed', 'x')", (GROUP,))
    assert tick(due)["notices"][0]["status"] == "unknown"
    row = gs(due)
    assert row["bot_left_at"] is None and row["delete_last_try_on"] is None


# ---- review 第 2 輪 ----

def test_late_remember_after_end_trip_is_dropped(ready):
    w = worker(ready)
    old = ready.tr
    tap(ready, f"cmd=purge&step=end&tr={old}")
    tap(ready, f"cmd=purge&step=end_yes&tr={old}&at={at_of(ready, 'end_yes')}")
    w._remember_sent(GROUP, "m-old", [1], old)                      # 回覆送出時已經換了一趟
    w._remember_clarify(GROUP, ["m-old"], {"text": "x", "user_id": "Uuser1"}, old)
    assert ready.rows("SELECT COUNT(*) FROM bot_messages WHERE message_id='m-old'")[0][0] == 0
    assert ready.rows("SELECT COUNT(*) FROM clarify_messages WHERE message_id='m-old'")[0][0] == 0
    w._remember_sent(GROUP, "m-new", [1], ready.tr)                 # 同一趟照常記
    assert ready.rows("SELECT COUNT(*) FROM bot_messages WHERE message_id='m-new'")[0][0] == 1


def test_notice_push_uses_short_timeouts_and_cap(due, monkeypatch):
    from app.worker import core
    seen = {}
    real_push, real_check = worker(due).line.push_messages, worker(due).line.bot_in_group

    async def push(to, messages, key, timeout=10):
        seen["push"] = timeout
        return await real_push(to, messages, key, timeout=timeout)

    async def check(gid, timeout=5):
        seen["check"] = timeout
        return await real_check(gid, timeout=timeout)
    monkeypatch.setattr(worker(due).line, "push_messages", push)
    monkeypatch.setattr(worker(due).line, "bot_in_group", check)
    due.line.push_response = (400, {"message": "Failed to send messages"})
    tick(due)
    assert seen == {"push": core.NOTICE_PUSH_TIMEOUT_SEC, "check": core.NOTICE_CHECK_TIMEOUT_SEC} == {"push": 5, "check": 3}
    due_soon(due)
    monkeypatch.setattr(core, "NOTICE_MAX_PER_TICK", 0)                 # 這小時額滿 → 留給下一小時
    assert tick(due)["notices"] == [] and len(due.line.pushes) == 1


def test_notice_card_failure_only_skips_that_group_and_notifies_once(due, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("x")
    monkeypatch.setattr(purge, "notice_message", boom)
    assert tick(due)["notices"][0]["status"] == "broken"
    assert due.line.pushes == [] and len(worker(due).notifier.sent) == 1
    assert gs(due)["delete_last_try_on"] == "2027-03-01" and gs(due)["delete_notice_at"] is None
    tick(due, now=NOON + timedelta(hours=1))                             # 同一天不再通知
    assert len(worker(due).notifier.sent) == 1


def test_left_member_releases_nickname_to_newcomer(ready):
    tr = ready.tr
    tap(ready, f"cmd=purge&step=end&tr={tr}")
    tap(ready, f"cmd=purge&step=end_yes&tr={tr}&at={at_of(ready, 'end_yes')}")
    out = ready.send("我是 阿明", user="Unew")                          # 阿明還沒回來：名字讓給新朋友
    assert "已登記：阿明" in out
    old = ready.rows("SELECT nickname, nickname_norm, registered FROM members WHERE line_user_id='Uming'")[0]
    assert old["nickname"] == "阿明" and old["nickname_norm"] is None and old["registered"] == 0
    with ready.db() as c:
        c.execute("UPDATE group_settings SET setup_step='done' WHERE group_id=?", (GROUP,))
    assert "已經有人用了" in tap(ready, "cmd=join", user="Uming")      # 回來時照一般撞名檢查


def test_roster_and_fx_buttons_check_trip(ready):
    from app.worker.delivery import stamp_trip
    for data in ("cmd=roster_fix&n=4&tr=zzzzzz", "cmd=roster_fix&n=4",
                 "cmd=fx_set&c=MYR&b=TWD&n=500&d=59&tr=zzzzzz", "cmd=fx_set&c=MYR&b=TWD&n=500&d=59"):
        assert tap(ready, data) == group_conf.STALE_BUTTON, data
    assert ready.rows("SELECT COUNT(*) FROM fx_rates_set")[0][0] == 0
    assert "MYR" in tap(ready, f"cmd=fx_set&c=MYR&b=TWD&n=500&d=59&tr={ready.tr}")
    gsettings = group_conf.for_group(worker(ready).db, ready.client.app_state.settings, GROUP)
    msg = {"type": "text", "text": "x", "quickReply": {"items": [
        {"type": "action", "action": {"type": "postback", "data": "cmd=roster_fix&n=4"}},
        {"type": "action", "action": {"type": "postback", "data": "cmd=settle"}}]}}
    items = stamp_trip([msg], gsettings)[0]["quickReply"]["items"]
    assert [i["action"]["data"] for i in items] == [f"cmd=roster_fix&n=4&tr={ready.tr}", "cmd=settle"]


def test_end_trip_checkpoint_failure_is_retried(ready, monkeypatch):
    from app import deletion
    monkeypatch.setattr(deletion, "checkpoint", lambda db: False)
    tr = ready.tr
    tap(ready, f"cmd=purge&step=end&tr={tr}")
    tap(ready, f"cmd=purge&step=end_yes&tr={tr}&at={at_of(ready, 'end_yes')}")
    assert worker(ready)._checkpoint_pending is True
