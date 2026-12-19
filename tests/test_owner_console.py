"""擁有者後台補完第 2 批（擁有者後台規格 §5.2、§5.4、§5.5、§5.6 的 /healthz、§8）：
後台用量與系統狀態 API、擁有者暫停／恢復單一群組、停用期間的成員離開、程序與 worker 心跳、/healthz。"""

from __future__ import annotations

import asyncio
import dataclasses
import json
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app import admin_usage, hosts, ledger_web, system_status, usage_stats
from app.db import Database, connect, utc_iso

from .conftest import ADMIN, GROUP, post_events
from .test_hosts import (AMY, FG, FRIEND, FRIEND2, NG, STRANGER, admin, approve_directly, enable,  # noqa: F401
                         friend_group, gconf, make_app, settings, tap)

TS = 1_700_000_000_000


# ---- 小工具 ----

def gid_of(bot, group):
    return hosts.group_ref(bot.client.app_state.settings, group)


def usage_row(conn, at, group_id, kind="image", tokens=(100, 20, 5, 3), cost=0.01, outcome="ok"):
    inp, out, cr, cw = tokens if tokens is not None else (None,) * 4
    conn.execute("INSERT INTO llm_usage (at, group_id, kind, route, model, outcome, input_tokens, output_tokens, "
                 "cache_read_tokens, cache_write_tokens, cost_usd) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                 (at, group_id, kind, "subscription", "sonnet", outcome, inp, out, cr, cw, cost))


def write(bot, fn):
    with bot.db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        fn(conn)
        conn.execute("COMMIT")


def left_event(eid, group, *uids, ts=TS):
    return {"type": "memberLeft", "mode": "active", "timestamp": ts, "webhookEventId": eid,
            "source": {"type": "group", "groupId": group},
            "left": {"members": [{"type": "user", "userId": u} for u in uids]}}


def member(bot, group, uid):
    return bot.rows("SELECT * FROM members WHERE group_id=? AND line_user_id=?", (group, uid))[0]


def audits(bot, action):
    return [json.loads(r["detail_json"]) for r in
            bot.rows("SELECT detail_json FROM host_audit WHERE action=? ORDER BY id", (action,))]


def suspend(bot, group):
    return admin(bot, "group_suspend", gid=gid_of(bot, group)).json()


def resume(bot, group):
    return admin(bot, "group_resume", gid=gid_of(bot, group)).json()


# ---- /healthz ----

def test_healthz_fixed_and_leaks_nothing(bot, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("healthz 不該碰 DB")
    monkeypatch.setattr(Database, "read", boom)
    monkeypatch.setattr(Database, "write", boom)
    monkeypatch.setattr(Database, "snapshot", boom)
    r = bot.client.get("/healthz")
    assert r.status_code == 200 and r.json() == {"ok": True} and r.content == b'{"ok":true}'
    assert r.headers["cache-control"] == "no-store"
    assert bot.client.post("/healthz").status_code == 404
    assert bot.client.get("/healthz/x").status_code == 404


def test_healthz_open_even_without_ledger(client):
    assert client.get("/healthz").json() == {"ok": True}


# ---- 暫停／恢復 ----

def test_suspend_resume_idempotent_and_audited(bot, tap):
    friend_group(bot, tap)
    d = suspend(bot, FG)
    assert d["ok"] and "已暫停" in d["message"]
    g = gconf(bot, FG)
    assert (g["enabled"], g["suspend_prev_enabled"]) == (0, 1) and g["suspended_at"]
    assert "已經暫停" in suspend(bot, FG)["message"]
    assert gconf(bot, FG)["suspended_at"] == g["suspended_at"]
    d = resume(bot, FG)
    assert "已恢復" in d["message"]
    g = gconf(bot, FG)
    assert (g["enabled"], g["suspended_at"], g["suspend_prev_enabled"], g["setup_step"]) == (1, None, None, "done")
    assert "沒有暫停" in resume(bot, FG)["message"]
    assert [a["result"] for a in audits(bot, "group_suspend")] == ["suspended", "already"]
    assert [a["result"] for a in audits(bot, "group_resume")] == ["enabled", "not_suspended"]
    assert all(a["group"] == FG for a in audits(bot, "group_suspend"))


def test_group_ref_hmac_and_not_found(bot, tap):
    friend_group(bot, tap)
    ref = gid_of(bot, FG)
    assert len(ref) == 12 and ref.isupper() and FG not in ref
    assert ref != gid_of(bot, GROUP)
    d = admin(bot, "group_suspend", gid="A" * 12).json()
    assert d["ok"] is False and d["message"] == hosts.GROUP_NOT_FOUND
    for bad in (None, 1, "abc", FG, "a" * 12):
        assert admin(bot, "group_suspend", gid=bad).status_code == 400
    assert gconf(bot, FG)["enabled"] == 1


def test_friend_enable_blocked_writes_nothing(bot, tap):
    friend_group(bot, tap)
    suspend(bot, FG)
    before = dict(gconf(bot, FG))
    n_audit = len(bot.rows("SELECT * FROM host_audit"))
    out = tap("cmd=setup&step=enable", user=FRIEND, group=FG)
    assert hosts.SUSPENDED in out     # ＋〔🗑 現在就刪〕等按鈕（§5.4）
    assert "已被擁有者暫停" in tap("cmd=setup&step=enable", user=STRANGER, group=FG)
    assert dict(gconf(bot, FG)) == before
    assert len(bot.rows("SELECT * FROM host_audit")) == n_audit
    assert not bot.rows("SELECT * FROM host_requests")
    # 其他設定按鈕照舊安靜不回
    assert tap("cmd=setup&step=members&v=4", user=FRIEND, group=FG) == ""


def test_prompt_and_join_while_suspended_keep_wizard_step(bot, tap, fake_line):
    approve_directly(bot)
    tap("cmd=setup&step=enable", user=FRIEND, group=FG)
    tap("cmd=setup&step=country&v=TW&w=1", user=FRIEND, group=FG)
    assert gconf(bot, FG)["setup_step"] == "dates"
    suspend(bot, FG)
    assert hosts.SUSPENDED in bot.send("哈囉", user=FRIEND, group=FG)     # ＋〔🗑 現在就刪〕等按鈕（§5.4）
    assert gconf(bot, FG)["setup_step"] == "dates"
    assert "要在這個群組啟用記帳嗎？" in bot.send("哈囉", user=ADMIN, group=FG)
    assert gconf(bot, FG)["setup_step"] == "dates"
    post_events(bot.client, [{"type": "join", "mode": "active", "timestamp": TS, "webhookEventId": "J1",
                              "replyToken": "rt-J1", "source": {"type": "group", "groupId": FG}}])
    bot.drain()
    assert hosts.SUSPENDED in bot.line.texts()[-1]     # ＋〔🗑 現在就刪〕等按鈕（§5.4）
    assert gconf(bot, FG)["setup_step"] == "dates"
    assert "已恢復" in resume(bot, FG)["message"]
    g = gconf(bot, FG)
    assert (g["enabled"], g["setup_step"]) == (1, "dates")
    assert "還差 2 步" in bot.send("", user=FRIEND, group=FG)          # nudge 接回精靈


def test_owner_enable_in_group_clears_suspension(bot, tap):
    friend_group(bot, tap)
    suspend(bot, FG)
    assert "已啟用記帳" in tap("cmd=setup&step=enable", user=ADMIN, group=FG)
    g = gconf(bot, FG)
    assert (g["enabled"], g["suspended_at"], g["suspend_prev_enabled"], g["owner_user_id"]) == (1, None, None, FRIEND)
    assert audits(bot, "group_resume")[-1]["result"] == "owner_enable"


def test_resume_prev_disabled_stays_off(bot, tap):
    friend_group(bot, tap)
    tap("cmd=setup&step=disable_yes", user=FRIEND, group=FG)
    write(bot, lambda c: c.execute("UPDATE group_settings SET enabled=0 WHERE group_id=?", (FG,)))
    suspend(bot, FG)
    assert gconf(bot, FG)["suspend_prev_enabled"] == 0
    d = resume(bot, FG)
    assert "暫停前就是停用的" in d["message"]
    g = gconf(bot, FG)
    assert (g["enabled"], g["suspended_at"]) == (0, None)
    # 朋友之後可以自己啟用
    assert "已啟用記帳" in tap("cmd=setup&step=enable", user=FRIEND, group=FG)


def test_resume_revoked_host_stays_off_and_revoke_restore_keep_suspension(bot, tap):
    friend_group(bot, tap)
    suspend(bot, FG)
    before = gconf(bot, FG)
    hid = admin(bot).json()["hosts"][0]["id"]
    admin(bot, "revoke", id=hid)
    g = gconf(bot, FG)
    assert (g["suspended_at"], g["suspend_prev_enabled"]) == (before["suspended_at"], 1)
    assert "管理者已撤銷" in resume(bot, FG)["message"]
    assert gconf(bot, FG)["enabled"] == 0 and gconf(bot, FG)["suspended_at"] is None
    # 重新暫停 → 恢復資格不動暫停欄位，朋友按啟用仍被擋
    suspend(bot, FG)
    admin(bot, "restore", id=hid)
    assert gconf(bot, FG)["suspended_at"] is not None
    assert hosts.SUSPENDED in tap("cmd=setup&step=enable", user=FRIEND, group=FG)     # ＋〔🗑 現在就刪〕等按鈕（§5.4）


def test_resume_after_bot_left_stays_off(bot, tap):
    friend_group(bot, tap)
    suspend(bot, FG)
    assert "我先離開了" in tap("cmd=setup&step=leave_yes", user=AMY, group=FG)
    assert gconf(bot, FG)["setup_step"] == "left"
    assert "機器人已經離開" in resume(bot, FG)["message"]
    assert gconf(bot, FG)["enabled"] == 0


def test_replayed_resume_does_not_reopen(bot, tap):
    friend_group(bot, tap)
    suspend(bot, FG)
    resume(bot, FG)
    write(bot, lambda c: c.execute("UPDATE group_settings SET enabled=0 WHERE group_id=?", (FG,)))  # 朋友自己停用
    assert "沒有暫停" in resume(bot, FG)["message"]
    assert gconf(bot, FG)["enabled"] == 0


def test_resume_may_exceed_limit(bot, tap):
    friend_group(bot, tap)
    hid = admin(bot).json()["hosts"][0]["id"]
    admin(bot, "set_limit", id=hid, max_groups=1)
    suspend(bot, FG)
    enable(tap, NG)                                  # 暫停的不算上限 → 可以開另一個
    assert gconf(bot, NG)["enabled"] == 1
    assert "已恢復" in resume(bot, FG)["message"]
    host = admin(bot).json()["hosts"][0]
    assert (host["active"], host["max_groups"]) == (2, 1)
    assert not any(g["suspended"] for g in host["groups"])


def test_host_list_marks_suspended(bot, tap):
    friend_group(bot, tap)
    suspend(bot, FG)
    groups = admin(bot).json()["hosts"][0]["groups"]
    assert len(groups) == 1 and groups[0]["suspended"] is True and groups[0]["enabled"] is False


def test_suspend_never_enabled_group(bot, tap):
    approve_directly(bot)
    bot.send("哈囉", user=FRIEND, group=NG)          # 已核准的人 @我 → 建 group_settings 列（未啟用）
    assert gconf(bot, NG)["enabled"] == 0
    assert "已暫停" in suspend(bot, NG)["message"]
    assert tap("cmd=setup&step=enable", user=FRIEND, group=NG) == hosts.SUSPENDED
    assert gconf(bot, NG)["enabled"] == 0


def test_owner_group_can_be_suspended(bot):
    assert "已暫停" in suspend(bot, GROUP)["message"]
    assert gconf(bot, GROUP)["enabled"] == 0
    assert "已恢復" in resume(bot, GROUP)["message"]
    assert gconf(bot, GROUP)["enabled"] == 1


# ---- 停用期間的成員離開 ----

def test_member_left_while_suspended_applies_in_webhook(bot, tap):
    friend_group(bot, tap)
    bot.send("名單確認", user=FRIEND, group=FG)
    suspend(bot, FG)
    version = bot.rows("SELECT ledger_version FROM groups WHERE group_id=?", (FG,))[0][0]
    post_events(bot.client, [left_event("L1", FG, AMY)])          # 不跑 worker：webhook 交易內就生效
    assert member(bot, FG, AMY)["active"] == 0
    job = bot.rows("SELECT * FROM event_jobs WHERE webhook_event_id='L1'")[0]
    assert (job["state"], job["reply_status"], job["deadline_at"]) == ("completed", "skipped", None)
    assert json.loads(job["payload_json"]) == json.loads(json.dumps(
        {"type": "memberLeft", "webhookEventId": "L1", "timestamp": TS, "source": {"type": "group", "groupId": FG},
         "left": {"members": [{"type": "user", "userId": AMY}]}}))
    g = bot.rows("SELECT roster_ready, ledger_version FROM groups WHERE group_id=?", (FG,))[0]
    assert (g["roster_ready"], g["ledger_version"]) == (0, version + 1)
    resume(bot, FG)
    with bot.db() as conn:
        assert ledger_web.viewer(conn, FG, AMY) is None
        assert ledger_web.viewer(conn, FG, FRIEND) is not None
    # 恢復後管理員重新啟用 AMY，LINE 重送同一個事件 → 不會再停用
    write(bot, lambda c: c.execute("UPDATE members SET active=1 WHERE group_id=? AND line_user_id=?", (FG, AMY)))
    write(bot, lambda c: c.execute("UPDATE group_settings SET enabled=0 WHERE group_id=?", (FG,)))
    post_events(bot.client, [left_event("L1", FG, AMY)])
    assert member(bot, FG, AMY)["active"] == 1


def test_member_left_while_revoked_applies(bot, tap):
    friend_group(bot, tap)
    admin(bot, "revoke", id=admin(bot).json()["hosts"][0]["id"])
    post_events(bot.client, [left_event("L2", FG, AMY)])
    assert member(bot, FG, AMY)["active"] == 0


def test_queued_member_left_then_disabled_still_applies(bot, tap):
    friend_group(bot, tap)
    post_events(bot.client, [left_event("L3", FG, AMY)])          # 啟用中：排進佇列
    assert bot.rows("SELECT state FROM event_jobs WHERE webhook_event_id='L3'")[0][0] == "queued"
    assert member(bot, FG, AMY)["active"] == 1
    suspend(bot, FG)
    bot.drain()
    assert member(bot, FG, AMY)["active"] == 0
    assert bot.rows("SELECT state FROM event_jobs WHERE webhook_event_id='L3'")[0][0] == "completed"


def test_member_left_while_disabled_voids_their_queued_events(bot, tap):
    """停用前排進佇列、還沒處理的同一人事件（例如登記），在停用期間他離群 → 作廢；恢復後不會把他又標回 active。"""
    friend_group(bot, tap)
    msg = {"type": "message", "mode": "active", "timestamp": TS, "webhookEventId": "Q1", "replyToken": "r",
           "source": {"type": "group", "groupId": FG, "userId": AMY},
           "message": {"id": "m1", "type": "text", "text": "我是 阿美"}}
    other = dict(msg, webhookEventId="Q2", source={"type": "group", "groupId": FG, "userId": FRIEND})
    post_events(bot.client, [msg, other])                         # 啟用中：排進佇列（不跑 worker）
    suspend(bot, FG)
    post_events(bot.client, [left_event("L6", FG, AMY)])
    states = dict(bot.rows("SELECT webhook_event_id, state FROM event_jobs WHERE webhook_event_id IN ('Q1','Q2')"))
    assert states == {"Q1": "expired", "Q2": "queued"}
    q1 = json.loads(bot.rows("SELECT payload_json FROM event_jobs WHERE webhook_event_id='Q1'")[0][0])
    assert "replyToken" not in q1 and "我是" not in json.dumps(q1, ensure_ascii=False)
    resume(bot, FG)
    bot.drain()
    assert member(bot, FG, AMY)["active"] == 0


def test_member_left_never_enabled_group_dropped(bot, tap):
    approve_directly(bot)
    bot.send("哈囉", user=FRIEND, group=NG)
    post_events(bot.client, [left_event("L4", NG, AMY), left_event("L5", "Cunknown", AMY)])
    assert not bot.rows("SELECT * FROM event_jobs WHERE webhook_event_id IN ('L4','L5')")


# ---- 後台用量 ----

NOW = datetime(2026, 12, 18, 4, 0, tzinfo=UTC)           # 台北 12/18 12:00


@pytest.fixture
def tz_settings(settings):
    return dataclasses.replace(settings, tz_display="Asia/Taipei", usage_usd_twd=30.0)


def seed_usage(bot):
    """台北時間：今天 00:00:00 一筆（FG）、昨天 23:59:59.999 一筆（FG）、6 天前 00:00 一筆（GROUP）、
    7 天前 23:59 一筆（GROUP，不在近 7 天）、沒有群組情境一筆、沒有 group_settings 的群組一筆。"""
    def fn(c):
        usage_row(c, "2026-12-17T16:00:00.000Z", FG, "image")
        usage_row(c, "2026-12-17T15:59:59.999Z", FG, "text", tokens=None, cost=None, outcome="timeout")
        usage_row(c, "2026-12-11T16:00:00.000Z", GROUP, "fx", cost=0.5)
        usage_row(c, "2026-12-11T15:59:00.000Z", GROUP, "image", cost=1.0)
        usage_row(c, "2026-12-18T01:00:00.000Z", None, "text")
        usage_row(c, "2026-12-18T02:00:00.000Z", "Cgone", "image")
    write(bot, fn)


def build_usage(bot):
    s = bot.client.app_state.settings
    with Database(s.db_path).snapshot() as conn:
        return admin_usage.build(conn, s, NOW)


@pytest.fixture
def tz_bot(tz_settings, fake_line, fake_extractor, fake_fx):
    import httpx

    from app.fx_rates import FxClient
    from app.line_client import LineClient
    from app.main import create_app

    from .conftest import Bot
    from .test_hosts import FakeVerifier
    app = create_app(tz_settings, LineClient("t", transport=httpx.MockTransport(fake_line.handler)),
                     start_worker=False, extractor=fake_extractor,
                     fx=FxClient(transport=httpx.MockTransport(fake_fx.handler)), liff_verifier=FakeVerifier())
    with TestClient(app) as c:
        c.app_state = app.state
        yield Bot(c, fake_line)


def test_usage_grouping_and_boundaries(tz_bot, fake_line):
    bot = tz_bot
    fake_line.group_names[FG] = "朋友團"
    from .test_m4d import Tapper
    friend_group(bot, Tapper(bot))
    write(bot, lambda c: c.execute("UPDATE group_settings SET tz='America/Los_Angeles' WHERE group_id=?", (FG,)))
    write(bot, lambda c: c.execute("UPDATE hosts SET note='同事'"))
    seed_usage(bot)
    u = build_usage(bot)
    assert (u["tz"], u["usd_twd"], u["as_of"]) == ("Asia/Taipei", 30.0, "2026-12-18T04:00:00.000Z")
    s = u["summary"]
    assert (s["today"]["calls"], s["yesterday"]["calls"], s["week"]["calls"], s["total"]["calls"]) == (3, 1, 5, 6)
    assert (s["today"]["image"], s["today"]["text"], s["today"]["fx"]) == (2, 1, 0)
    assert s["yesterday"]["cost_missing"] == 1 and s["yesterday"]["tokens_missing"] == 1
    assert s["active_groups"] == 2 and s["used_groups_week"] == 3
    groups = {g["name"]: g for g in u["groups"]}
    fg = groups["朋友團"]
    assert fg["gid"] == gid_of(bot, FG) and fg["enabled"] and not fg["suspended"]
    assert fg["opener"] == {"host_id": 1, "name": "小明", "note": "同事", "status": "approved"}
    assert (fg["today"]["calls"], fg["week"]["calls"], fg["total"]["calls"]) == (1, 2, 2)   # 群組時區不影響
    assert fg["week"]["tokens"] == 123 and fg["week"]["cache_read"] == 5 and fg["week"]["tokens_missing"] == 1
    assert fg["week"]["cost_usd"] == 0.01 and fg["week"]["cost_missing"] == 1
    assert fg["last_used_at"] == "2026-12-17T16:00:00.000Z"
    own = [g for g in u["groups"] if g["opener"]["status"] == "owner"][0]
    assert own["opener"] == {"host_id": None, "name": "我", "note": "", "status": "owner"}
    assert (own["week"]["calls"], own["total"]["calls"], own["total"]["cost_usd"]) == (1, 2, 1.5)
    assert [g["name"] for g in u["groups"]][0] == "朋友團"          # 近 7 天呼叫次數多的在前
    assert (u["unassigned"]["total"]["calls"], u["unassigned"]["today"]["calls"]) == (2, 2)
    people = {(p["status"], p["host_id"]): p for p in u["by_person"]}
    assert people[("approved", 1)]["group_count"] == 1 and people[("approved", 1)]["gids"] == [fg["gid"]]
    assert people[("owner", None)]["total"]["calls"] == 2
    # 每個期間：群組＋未歸屬＝全站
    for p in ("today", "week", "total"):
        assert sum(g[p]["calls"] for g in u["groups"]) + u["unassigned"][p]["calls"] == s[p]["calls"]
        assert sum(x[p]["calls"] for x in u["by_person"]) + u["unassigned"][p]["calls"] == s[p]["calls"]


def test_usage_revoked_and_unknown_opener(tz_bot):
    bot = tz_bot
    from .test_m4d import Tapper
    friend_group(bot, Tapper(bot))
    admin(bot, "revoke", id=admin(bot).json()["hosts"][0]["id"])
    write(bot, lambda c: (c.execute("INSERT INTO groups (group_id, created_at) VALUES ('Corphan','x')"),
                          c.execute("INSERT INTO group_settings (group_id, enabled, owner_user_id, updated_at) "
                                    "VALUES ('Corphan', 0, 'Ugone', 'x')")))
    u = build_usage(bot)
    statuses = {g["opener"]["status"] for g in u["groups"]}
    assert statuses == {"owner", "revoked", "unknown"}
    assert {p["status"] for p in u["by_person"]} == {"owner", "revoked", "unknown"}


def test_usage_numbers_match_alerts_and_daily_summary(tz_bot):
    bot = tz_bot
    from .test_m4d import Tapper
    friend_group(bot, Tapper(bot))
    seed_usage(bot)
    u = build_usage(bot)
    s = bot.client.app_state.settings
    with connect(s.db_path) as conn:
        p = usage_stats.periods(NOW, "Asia/Taipei")
        assert u["summary"]["yesterday"] == usage_stats.stats(conn, *p["yesterday"])   # 每日彙總的口徑
        today_fg = usage_stats.stats(conn, *p["today"], FG)                            # 暴增判斷的口徑
        top = dict(usage_stats.top_groups(conn, *p["today"]))
    fg = [g for g in u["groups"] if g["gid"] == gid_of(bot, FG)][0]
    assert {k: fg["today"][k] for k in usage_stats.FIELDS} == today_fg
    assert top[FG]["calls"] == today_fg["calls"] == 1


def test_admin_api_usage_and_system_shape_hides_ids(bot, tap):
    friend_group(bot, tap)
    write(bot, lambda c: usage_row(c, utc_iso(), FG))
    r = admin(bot)
    d = r.json()
    assert set(d) >= {"requests", "hosts", "invites", "limits", "usage", "system", "ok", "message", "invite"}
    assert set(d["usage"]) == {"as_of", "tz", "usd_twd", "summary", "groups", "by_person", "unassigned"}
    assert set(d["system"]) == {"started_at", "uptime_sec", "version", "worker_heartbeat_at", "last_backup",
                                "stuck_events", "failed_24h", "llm_mode", "db_size", "disk_free",
                                "health_check_at", "level", "issues"}
    text = r.text
    for secret in (FRIEND, AMY, ADMIN, FG, GROUP, "usage_id", "rowid", "line_user_id", "group_id",
                   str(bot.client.app_state.settings.data_dir)):
        assert secret not in text


def test_list_does_not_open_write_transaction(bot, monkeypatch):
    def boom(self):
        raise AssertionError("list 不該開寫入交易")
    monkeypatch.setattr(Database, "write", boom)
    r = admin(bot)
    assert r.status_code == 200 and r.json()["usage"] is not None


def test_usage_failure_keeps_admin_working(bot, monkeypatch):
    monkeypatch.setattr(admin_usage, "build", lambda *a: 1 / 0)
    monkeypatch.setattr(system_status, "db_part", lambda *a: 1 / 0)
    d = admin(bot).json()
    assert d["usage"] is None and d["system"] is None and "hosts" in d


# ---- 系統狀態 ----

def test_llm_mode_four_kinds(settings, tmp_path):
    tok, key = str(tmp_path / "tok"), str(tmp_path / "key")
    base = dataclasses.replace(settings, claude_bin="/bin/claude")
    assert system_status.llm_mode(settings) == "off"
    assert system_status.llm_mode(base) == "off"
    assert system_status.llm_mode(dataclasses.replace(base, claude_token_file=tok)) == "subscription"
    assert system_status.llm_mode(dataclasses.replace(base, anthropic_api_key_file=key)) == "api"
    assert system_status.llm_mode(dataclasses.replace(base, claude_token_file=tok, anthropic_api_key_file=key)) \
        == "routed"


def test_system_routed_reads_llm_route(settings, tmp_path):
    from app.db import migrate
    s = dataclasses.replace(settings, claude_bin="/bin/claude", claude_token_file=str(tmp_path / "t"),
                            anthropic_api_key_file=str(tmp_path / "k"))
    migrate(s.db_path)
    db = Database(s.db_path)
    with db.write() as c:
        c.execute("UPDATE llm_route SET mode='api', retry_at='2026-12-18T05:00:00.000Z'")
    with db.snapshot() as c:
        out = system_status.db_part(c, s, NOW)
    assert out["llm_mode"] == {"mode": "routed", "route": {"mode": "api", "retry_at": "2026-12-18T05:00:00.000Z"}}
    with db.snapshot() as c:
        assert system_status.db_part(c, settings, NOW)["llm_mode"] == {"mode": "off", "route": None}


def job(conn, eid, state, updated_at, etype="message.text", code=None):
    conn.execute("INSERT OR IGNORE INTO groups (group_id, created_at) VALUES ('Cg', 'x')")
    conn.execute("INSERT INTO event_jobs (webhook_event_id, group_id, event_type, payload_json, event_at, "
                 "first_received_at, state, error_code, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                 (eid, "Cg", etype, '{"secret":"內容"}', updated_at, updated_at, state, code, updated_at))


def test_system_events_and_files(settings):
    from app.db import migrate
    migrate(settings.db_path)
    db = Database(settings.db_path)
    ago = lambda **kw: utc_iso(NOW - timedelta(**kw))      # noqa: E731
    with db.write() as c:
        job(c, "S1", "processing", ago(minutes=30), "message.image")
        job(c, "S2", "queued", ago(minutes=11))
        job(c, "S3", "queued", ago(minutes=5))                       # 還沒 10 分鐘
        job(c, "F1", "failed", ago(hours=1), code="internal_error")
        job(c, "F2", "expired", ago(hours=2), code="expired_in_queue")
        job(c, "F3", "expired", ago(hours=3), code="expired_in_queue")
        job(c, "F4", "failed", ago(hours=30), code="internal_error")  # 超過 24 小時
        system_status.touch_worker(c, ago(seconds=30))
        c.execute("UPDATE app_heartbeat SET started_at=?, version='abc123' WHERE id=1", (ago(hours=2),))
    with db.snapshot() as c:
        part = system_status.db_part(c, settings, NOW)
    assert part["stuck_events"] == {"count": 2, "oldest_at": ago(minutes=30), "oldest_type": "message.image"}
    assert part["failed_24h"] == {"count": 3, "by_code": [{"code": "expired_in_queue", "count": 2},
                                                          {"code": "internal_error", "count": 1}]}
    assert (part["uptime_sec"], part["version"]) == (7200, "abc123")
    # 沒有狀態檔 → 讀不到備份、健康檢查沒跑
    out = system_status.finish(part, settings, NOW)
    assert out["last_backup"]["readable"] is False and out["health_check_at"] is None
    assert out["db_size"] > 0 and out["disk_free"] > 0
    assert out["level"] == "red"
    assert set(out["issues"]) == {"stuck_events", "health_check_stale", "backup_unreadable", "failed_events"}
    # 備份狀態檔＋健康檢查狀態檔
    data = settings.data_dir
    (data / "backup-status.json").write_text(json.dumps(
        {"source_id": system_status.source_id(settings.db_path),
         "attempt_at": ago(hours=1), "exit": 2, "local_ok_at": ago(hours=1), "local_file": "ledger-x.db",
         "local_size": 1, "mirror": "failed", "error": "mirror_copy_failed /tmp/x"}))
    (data / "healthcheck.json").write_text(json.dumps({"checked_at": ago(minutes=3)}))
    out = system_status.finish(part, settings, NOW)
    assert out["last_backup"] == {"readable": True, "attempt_at": ago(hours=1), "local_ok_at": ago(hours=1),
                                  "result": "mirror_warn", "mirror": "failed", "error": None}
    assert out["health_check_at"] == ago(minutes=3)
    assert "ledger-x.db" not in json.dumps(out)
    assert set(out["issues"]) == {"stuck_events", "backup_mirror", "failed_events"}
    # 壞掉的檔 → 讀不到
    (data / "backup-status.json").write_text("{bad")
    assert system_status.finish(part, settings, NOW)["last_backup"]["readable"] is False


@pytest.mark.parametrize("backup,worker,started,expect", [
    ({"exit": 0, "local_ok_at": -1}, -30, -3600, ("green", [])),
    ({"exit": 0, "local_ok_at": -27 * 3600}, -30, -3600, ("yellow", ["backup_stale"])),
    ({"exit": 1, "local_ok_at": -3600}, -30, -3600, ("yellow", ["backup_failed"])),
    ({"exit": 0, "local_ok_at": -1}, -180, -3600, ("red", ["worker_stale"])),
    ({"exit": 0, "local_ok_at": -1}, None, -60, ("green", [])),            # 剛啟動 2 分鐘內還沒心跳
    ({"exit": 0, "local_ok_at": -1}, None, -180, ("red", ["worker_stale"])),
])
def test_level_rules(backup, worker, started, expect):
    at = lambda s: utc_iso(NOW + timedelta(seconds=s)) if s is not None else None     # noqa: E731
    system = {"stuck_events": {"count": 0}, "failed_24h": {"count": 0}, "started_at": at(started),
              "worker_heartbeat_at": at(worker), "health_check_at": at(-60),
              "last_backup": system_status.backup_status({"attempt_at": at(-1), "exit": backup["exit"],
                                                          "local_ok_at": at(backup["local_ok_at"])})}
    assert system_status.level(system, NOW) == expect


# ---- 心跳 ----

def test_startup_clears_worker_heartbeat(settings, make_app):
    from app.db import migrate
    migrate(settings.db_path)
    with Database(settings.db_path).write() as c:
        c.execute("INSERT INTO app_heartbeat (id, started_at, pid, version, worker_at) "
                  "VALUES (1, '2020-01-01T00:00:00.000Z', 1, 'old', '2020-01-01T00:00:00.000Z')")
    app = make_app()
    with TestClient(app):
        with connect(settings.db_path) as c:
            hb = c.execute("SELECT * FROM app_heartbeat").fetchone()
    assert hb["worker_at"] is None and hb["started_at"] > "2026" and hb["version"] is None


def test_startup_records_version(settings, fake_line, fake_extractor, fake_fx):
    import httpx

    from app.fx_rates import FxClient
    from app.line_client import LineClient
    from app.main import create_app
    s = dataclasses.replace(settings, app_version="v1.2.3")
    app = create_app(s, LineClient("t", transport=httpx.MockTransport(fake_line.handler)), start_worker=False,
                     extractor=fake_extractor, fx=FxClient(transport=httpx.MockTransport(fake_fx.handler)))
    with TestClient(app):
        with connect(s.db_path) as c:
            assert c.execute("SELECT version FROM app_heartbeat").fetchone()[0] == "v1.2.3"


def worker_at(bot):
    return bot.rows("SELECT worker_at FROM app_heartbeat WHERE id=1")[0][0]


def test_claim_updates_heartbeat(bot):
    worker = bot.client.app_state.worker
    assert worker_at(bot) is None
    from .conftest import text_event
    post_events(bot.client, [text_event("H1", "hi")])
    row = worker._claim_next()
    assert row["webhook_event_id"] == "H1" and worker_at(bot) is not None
    first = worker_at(bot)
    post_events(bot.client, [text_event("H2", "hi")])
    worker._claim_next()
    assert worker_at(bot) == first                    # 30 秒節流


def test_loop_heartbeat_only_when_round_succeeds(bot, monkeypatch):
    worker = bot.client.app_state.worker
    calls = {"n": 0}

    async def boom():
        calls["n"] += 1
        raise RuntimeError("每輪都壞")
    monkeypatch.setattr(worker, "process_available", boom)

    async def run():
        task = asyncio.create_task(worker.run_forever(poll_sec=0.01))
        await asyncio.sleep(0.1)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    bot.client.portal.call(run)
    assert calls["n"] >= 2 and worker_at(bot) is None

    async def fine():
        calls["n"] += 1
    monkeypatch.setattr(worker, "process_available", fine)
    bot.client.portal.call(run)
    assert worker_at(bot) is not None


def test_backup_status_malformed_fields_are_unreadable_not_crash():
    """備份狀態檔欄位型別錯（exit 是陣列／物件、mirror 是陣列、整份是陣列）→ readable=False 或忽略該欄，不丟例外。"""
    at = "2026-12-18T00:00:00.000Z"
    for raw in ({"exit": [0], "attempt_at": at}, {"exit": {"a": 1}, "attempt_at": at}, [1, 2], "x"):
        assert system_status.backup_status(raw)["readable"] is False
    ok = system_status.backup_status({"exit": 0, "attempt_at": at, "mirror": ["ok"]})
    assert ok["readable"] is True and ok["mirror"] is None


def test_backup_status_must_be_for_this_db(tmp_path, settings):
    """後台跟 scripts/backup.py 用同一個 source_id；狀態檔是別的 DB 的、或舊檔沒有 source_id → 讀不到（黃燈），
    不會顯示綠燈。狀態檔讀的位置是 resolve 後的 DB 所在目錄（DB 是符號連結時跟著連結走）。"""
    import importlib.util
    import sys
    spec = importlib.util.spec_from_file_location("backup_for_test", "scripts/backup.py")
    backup = importlib.util.module_from_spec(spec)
    sys.modules["backup_for_test"] = backup
    spec.loader.exec_module(backup)
    real = tmp_path / "real" / "ledger.db"
    real.parent.mkdir()
    real.write_bytes(b"")
    assert system_status.source_id(real) == backup.source_id(real)
    data = tmp_path / "data"
    data.mkdir()
    (data / "ledger.db").symlink_to(real)
    settings = dataclasses.replace(settings, data_dir=data)
    at = "2026-12-18T00:00:00.000Z"
    status = {"attempt_at": at, "exit": 0, "local_ok_at": at, "mirror": "off"}
    (real.parent / "backup-status.json").write_text(json.dumps({**status, "source_id": backup.source_id(real)}))
    assert system_status.file_part(settings)["last_backup"]["readable"] is True
    (real.parent / "backup-status.json").write_text(json.dumps({**status, "source_id": "0" * 16}))
    assert system_status.file_part(settings)["last_backup"]["readable"] is False
    (real.parent / "backup-status.json").write_text(json.dumps(status))
    assert system_status.file_part(settings)["last_backup"]["readable"] is False


def test_healthcheck_state_newest_of_primary_and_fallback(tmp_path, monkeypatch):
    """健康檢查狀態檔在 <DATA_DIR> 寫不進去時會改存備援位置；後台兩處都看、取 checked_at 較新的。"""
    data = tmp_path / "data"
    data.mkdir()
    fallback = tmp_path / "logs" / "healthcheck.json"
    fallback.parent.mkdir()
    monkeypatch.setattr(system_status, "HEALTHCHECK_FALLBACK", fallback)
    assert system_status._newest_healthcheck(data) is None
    (data / "healthcheck.json").write_text(json.dumps({"checked_at": "2026-12-18T01:00:00.000Z"}))
    fallback.write_text(json.dumps({"checked_at": "2026-12-18T02:00:00.000Z"}))
    assert system_status._newest_healthcheck(data)["checked_at"] == "2026-12-18T02:00:00.000Z"
    fallback.write_text("{bad")
    assert system_status._newest_healthcheck(data)["checked_at"] == "2026-12-18T01:00:00.000Z"
