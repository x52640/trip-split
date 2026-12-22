"""M4d 群組自助設定（SPEC §16-8）：migration v11、啟動補設定、未啟用群組的收件過濾、設定精靈、
共同管理員權限、停用／退出、每群組的幣別／時區／人數／保存期限。"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from app import group_conf
from app.config import Settings
from app.db import MIGRATIONS, Database, connect, migrate

from .conftest import ADMIN, GROUP, intent, post_events, text_event

NEW = "Cnew-group"
TS = 1_700_000_000_000        # 2023-11-14T22:13:20Z：吉隆坡已是 11/15、洛杉磯還是 11/14


def pb_event(eid: str, data: str, user: str = ADMIN, group: str = NEW, day: str | None = None) -> dict:
    ev = {"type": "postback", "mode": "active", "timestamp": TS, "webhookEventId": eid, "replyToken": "rt-" + eid,
          "source": {"type": "group", "groupId": group, "userId": user}, "postback": {"data": data}}
    if day:
        ev["postback"]["params"] = {"date": day}
    return ev


class Tapper:
    def __init__(self, bot):
        self.bot = bot
        self.n = 0

    def __call__(self, data: str, user: str = ADMIN, group: str = NEW, day: str | None = None) -> str:
        self.n += 1
        before = len(self.bot.line.replies)
        post_events(self.bot.client, [pb_event(f"P{self.n}", data, user, group, day)])
        self.bot.drain()
        return self.bot.line.texts()[-1] if len(self.bot.line.replies) > before else ""


@pytest.fixture
def tap(bot):
    return Tapper(bot)


def quick(fake_line) -> list[dict]:
    """最後一則回覆的 quick reply 動作（fixture 關掉 Flex，按鈕都在 quick reply）。"""
    last = fake_line.replies[-1]["messages"][-1]
    return [i["action"] for i in last.get("quickReply", {}).get("items", [])]


def conf(bot, group=NEW):
    return bot.rows("SELECT * FROM group_settings WHERE group_id=?", (group,))[0]


def jobs(bot, group=NEW):
    return bot.rows("SELECT * FROM event_jobs WHERE group_id=?", (group,))


def enable(bot, tap, group=NEW) -> None:
    bot.send("哈囉", user=ADMIN, group=group)
    tap("cmd=setup&step=enable", group=group)


# ---- migration／啟動補設定 ----

def test_migration_from_v10_keeps_data(tmp_path: Path):
    path = tmp_path / "ledger.db"
    conn = connect(path)
    for sql in MIGRATIONS[:10]:
        for stmt in sql.split(";"):
            if stmt.strip():
                conn.execute(stmt)
    conn.execute("PRAGMA user_version = 10")
    conn.execute("INSERT INTO groups (group_id, fx_rate, roster_ready, created_at) VALUES ('Cold', '7.5', 1, 'x')")
    conn.execute("INSERT INTO members (group_id, line_user_id, display_name, nickname, registered, active) "
                 "VALUES ('Cold', 'U1', 'd', 'Remus', 1, 1)")
    conn.close()
    assert migrate(path) == len(MIGRATIONS)
    with connect(path) as c:
        assert tuple(c.execute("SELECT fx_rate, roster_ready FROM groups").fetchone()) == ("7.5", 1)
        assert c.execute("SELECT nickname FROM members").fetchone()[0] == "Remus"
        assert c.execute("SELECT COUNT(*) FROM group_settings").fetchone()[0] == 0
    assert migrate(path) == len(MIGRATIONS)                                         # 重跑不動


def test_bootstrap_seeds_from_env_and_is_idempotent(tmp_path: Path):
    s = Settings("sec", "tok", frozenset({"Ca", "Cb"}), tmp_path, admin_user_ids=frozenset({ADMIN}),
                 default_currency="TWD", tz_display="Asia/Taipei", expected_member_count=2,
                 image_retention_until=date(2027, 1, 31), settle_mentions=True)
    migrate(s.db_path)
    db = Database(s.db_path)
    assert group_conf.bootstrap(db, s) == 2
    with db.read() as conn:
        row = conn.execute("SELECT * FROM group_settings WHERE group_id='Ca'").fetchone()
        assert (row["enabled"], row["country"], row["currency"], row["tz"], row["expected_members"],
                row["retention_until"], row["settle_mentions"], row["setup_step"]) == \
            (1, "TW", "TWD", "Asia/Taipei", 2, "2027-01-31", 1, "done")
        c = group_conf.load(conn, "Ca", s)
        assert c.max_split == 4                                          # 2 人群組：上限仍是舊的 4
    with db.write() as conn:
        conn.execute("UPDATE group_settings SET expected_members=6, enabled=0 WHERE group_id='Ca'")
    changed = Settings("sec", "tok", frozenset({"Ca", "Cb", "Cc"}), tmp_path, default_currency="MYR")
    assert group_conf.bootstrap(db, changed) == 1                       # 只補 Cc；Ca 不覆蓋
    with db.read() as conn:
        ca = conn.execute("SELECT * FROM group_settings WHERE group_id='Ca'").fetchone()
        assert (ca["expected_members"], ca["enabled"], ca["currency"]) == (6, 0, "TWD")
    assert group_conf.bootstrap(db, changed) == 0


def test_existing_group_behaves_as_before(bot):
    """啟動時從 .env 補設定的群組：幣別、人數、時區跟以前一樣（fixture：MYR、4 人、吉隆坡）。"""
    row = conf(bot, GROUP)
    assert (row["enabled"], row["currency"], row["expected_members"], row["tz"]) == (1, "MYR", 4, "Asia/Kuala_Lumpur")
    bot.setup_roster()
    assert "MYR 120.00" in bot.send("晚餐 120 全部分")
    assert bot.rows("SELECT occurred_on FROM expenses")[0][0] == "2023-11-15"


# ---- 未啟用群組：收件過濾 ----

def test_webhook_filters_non_enabled_group(bot):
    """2026-12-16 起未啟用群組不分人：join、任何人 @我、任何人按 cmd=setup 都收（只存回卡片要的欄位，不存內容）。"""
    events = [
        text_event("N1", "秘密內容", mention_self=True, group=NEW, user="Uuser1"),        # 非管理員 @我 → 收（不存內容）
        text_event("N2", "沒有 @", group=NEW, user=ADMIN),                                # 管理員沒 @ → 丟
        pb_event("N3", "cmd=setup&step=enable", user="Uuser1"),                           # 非管理員按啟用 → 收（申請）
        pb_event("N4", "cmd=settle"),                                                     # 不是 setup → 丟
        {"type": "join", "timestamp": TS, "webhookEventId": "N5", "replyToken": "rt",
         "source": {"type": "group", "groupId": NEW}},                                    # 被邀入群組 → 回啟用卡
        text_event("N6", "你好", mention_self=True, group=NEW, user=ADMIN),               # 管理員 @我 → 收
        pb_event("N7", "cmd=setup&step=later"),                                           # 管理員 setup 按鈕 → 收
    ]
    post_events(bot.client, events)
    assert sorted(j["webhook_event_id"] for j in jobs(bot)) == ["N1", "N3", "N5", "N6", "N7"]
    raw = json.dumps([dict(j) for j in bot.rows("SELECT * FROM event_jobs")], ensure_ascii=False)
    assert "秘密內容" not in raw and "沒有 @" not in raw and "你好" not in raw
    bot.drain()
    out = bot.line.texts()
    assert len(out) == 5
    assert sum("要在這個群組啟用記帳嗎？" in t for t in out) == 3                        # N1、N5、N6
    assert any("已送出申請" in t for t in out) and any("要啟用時" in t for t in out)
    assert conf(bot)["enabled"] == 0 and conf(bot)["setup_step"] == "enable"


# ---- 設定精靈 ----

def test_full_wizard_with_datetimepicker(bot, tap):
    out = bot.send("隨便說", user=ADMIN, group=NEW)
    assert "要在這個群組啟用記帳嗎？" in out
    assert [a["data"] for a in quick(bot.line)] == ["cmd=setup&step=enable", "cmd=setup&step=leave"]
    out = tap("cmd=setup&step=enable")
    assert "已啟用記帳" in out and "要去哪個國家" in out and conf(bot)["enabled"] == 1
    # 多幣別 §5.6：常用前 8 國＋〔🌏 更多國家〕
    assert [a["data"] for a in quick(bot.line)] == [
        *(f"cmd=setup&step=country&v={c}&w=1" for c in ("TW", "MY", "JP", "KR", "TH", "SG", "HK", "MO")),
        "cmd=setup&step=country_page&v=1&w=1"]
    out = tap("cmd=setup&step=country&v=MY&w=1")
    assert "出發日" in out
    picker = quick(bot.line)[0]
    assert picker["type"] == "datetimepicker" and picker["mode"] == "date"
    assert picker["data"] == "cmd=setup&step=start&w=1" and picker["min"] <= picker["initial"] <= picker["max"]
    start = date.today() + timedelta(days=30)
    end = start + timedelta(days=7)
    out = tap(picker["data"], day=start.isoformat())
    assert "回程日" in out
    end_picker = quick(bot.line)[0]
    assert end_picker["min"] == start.isoformat()
    bad = tap(end_picker["data"], day=(start - timedelta(days=1)).isoformat())
    assert "不能早於出發日" in bad and conf(bot)["trip_end"] is None
    out = tap(end_picker["data"], day=end.isoformat())
    assert "總共幾個人" in out
    assert [a["data"] for a in quick(bot.line)][-1] == "cmd=setup&step=members&v=12&w=1"
    out = tap("cmd=setup&step=members&v=5&w=1")
    assert "⚙️ 群組設定" in out and "人數：5 人（每筆最多 5 人分）" in out
    row = conf(bot)
    assert (row["country"], row["currency"], row["tz"], row["trip_start"], row["trip_end"], row["expected_members"],
            row["setup_step"]) == ("MY", "MYR", "Asia/Kuala_Lumpur", start.isoformat(), end.isoformat(), 5, "done")
    assert row["retention_until"] == (end + timedelta(days=21)).isoformat()
    # 啟用後一般指令照常
    assert "已登記" in bot.send("我是 Remus", group=NEW)


def test_skip_dates_retention_60_days_and_country_tw(bot, tap):
    enable(bot, tap)
    tap("cmd=setup&step=country&v=TW&w=1")
    out = tap("cmd=setup&step=dates_skip&w=1")
    assert "總共幾個人" in out
    row = conf(bot)
    # 啟用日＝群組當地日期（app 用 group_conf.enabled_on）；enabled_at 是 UTC，直接切 [:10] 在台北午夜前後會差一天
    enabled_day = datetime.fromisoformat(row["enabled_at"].replace("Z", "+00:00")).astimezone(
        ZoneInfo(row["tz"])).date()
    assert row["trip_start"] is None and row["retention_until"] == (enabled_day + timedelta(days=60)).isoformat()
    assert (row["currency"], row["tz"]) == ("TWD", "Asia/Taipei")
    tap("cmd=setup&step=members&v=2&w=1")
    bot.send("我是 Remus", group=NEW)
    bot.send("我是 阿明", user="Uming", group=NEW)
    assert "TWD 100.00" in bot.send("晚餐 100 我跟阿明分", group=NEW)          # 新群組預設幣別＝台幣


def test_date_validation_rejects_out_of_range(bot, tap):
    enable(bot, tap)
    far = (date.today() + timedelta(days=800)).isoformat()
    assert "不行" in tap("cmd=setup&step=start", day=far) and conf(bot)["trip_start"] is None
    assert tap("cmd=setup&step=start", day="2027-02-30") == ""                # 不存在的日期：忽略


def test_members_set_split_limit(bot, tap):
    enable(bot, tap)
    tap("cmd=setup&step=members&v=12")
    names = ["甲", "乙", "丙", "丁", "戊", "己", "庚", "辛", "壬", "癸", "子", "丑", "寅"]
    for i, n in enumerate(names):
        bot.send(f"我是 {n}", user=f"U{i}x", group=NEW)
    out = bot.send("晚餐 1300 " + " ".join(names) + " 分", user="U0x", group=NEW)
    assert "最多 12 人" in out and bot.rows("SELECT COUNT(*) FROM expenses")[0][0] == 0
    bot.send("晚餐 1000 " + " ".join(names[:12]) + " 分", user="U0x", group=NEW)   # 1000÷12：零頭照登記順序
    bot.send("午餐 500 " + " ".join(names[:5]) + " 分", user="U0x", group=NEW)
    counts = [r[0] for r in bot.rows("SELECT COUNT(*) FROM expense_shares GROUP BY expense_id ORDER BY expense_id")]
    assert counts == [12, 5]
    shares = [r[0] for r in bot.rows("SELECT share_minor FROM expense_shares WHERE expense_id="
                                     "(SELECT MIN(expense_id) FROM expenses) ORDER BY member_id")]
    assert sum(shares) == 100000 and sorted(set(shares)) == [8333, 8334]
    out = tap("cmd=setup&step=members&v=6")                                    # 已登記 13 人 → 不能設 6
    assert "「全部分」已經有 13 人" in out and conf(bot)["expected_members"] == 12
    # 舊群組（4 人）仍是 4 人上限
    with bot.db() as c:
        assert group_conf.load(c, GROUP, bot.client.app_state.settings).max_split == 4


def test_summary_readonly_for_members_and_editable_for_admin(bot, tap):
    bot.setup_roster()                      # 名單沒確認時摘要後面會接加入卡（test_onboarding）
    out = bot.send("設定")
    assert "⚙️ 群組設定" in out and "幣別：MYR" in out and "只有管理員或共同管理員可以修改" in out
    assert not bot.line.replies[-1]["messages"][-1].get("quickReply")
    bot.send("設定", user=ADMIN)
    data = [a["data"] for a in quick(bot.line)]
    assert "cmd=setup&step=coadmin" in data and "cmd=setup&step=stop" in data and "cmd=setup&step=disable" not in data
    assert "只有管理員或共同管理員" in tap("cmd=setup&step=members&v=4", user="Uuser1", group=GROUP)


def test_llm_settings_command_is_read_only(bot, fake_extractor):
    bot.setup_roster()
    fake_extractor.text_results = [{**intent("command"), "commands": [{"name": "設定", "args": None}]}]
    out = bot.send("現在群組設定是什麼")
    assert "⚙️ 群組設定" in out and len(fake_extractor.text_calls) == 1


def test_country_change_after_entries_keeps_old_entries(bot, tap):
    bot.setup_roster()
    bot.send("晚餐 120 全部分")
    out = tap("cmd=setup&step=country&v=TW", group=GROUP)
    assert "已記的帳不變" in out
    bot.send("午餐 100 全部分")
    assert [r[0] for r in bot.rows("SELECT currency FROM expenses ORDER BY seq_no")] == ["MYR", "TWD"]


# ---- 共同管理員 ----

def test_co_admin_permissions(bot, tap):
    bot.setup_roster(confirm=False)
    assert "只有管理員" in bot.send("名單確認", user="Uming")
    out = tap("cmd=setup&step=coadmin", group=GROUP)
    toggles = [a["data"] for a in quick(bot.line) if "coadmin_toggle" in a["data"]]
    assert len(toggles) == 4 and "共同管理員可以" in out
    ming = bot.rows("SELECT member_id FROM members WHERE line_user_id='Uming'")[0][0]
    out = tap(f"cmd=setup&step=coadmin_toggle&m={ming}", group=GROUP)
    assert "阿明 設為共同管理員" in out and json.loads(conf(bot, GROUP)["co_admin_user_ids"]) == ["Uming"]
    assert "名單已確認" in bot.send("名單確認", user="Uming")
    assert "1 MYR = 7.05 TWD" in bot.send("匯率 7.05", user="Uming")
    assert "人數：4 人" in tap("cmd=setup&step=members&v=4", user="Uming", group=GROUP)
    for step in ("coadmin", "disable", "disable_yes", f"coadmin_toggle&m={ming}"):
        assert "只有管理員本人" in tap(f"cmd=setup&step={step}", user="Uming", group=GROUP)
    assert conf(bot, GROUP)["enabled"] == 1
    bot.send("設定", user="Uming")
    data = [a["data"] for a in quick(bot.line)]
    assert "cmd=setup&step=edit&v=country" in data and "cmd=setup&step=coadmin" not in data
    # 只在自己的群組有效
    enable(bot, tap)
    assert "只有管理員" in bot.send("匯率 9", user="Uming", group=NEW)
    tap(f"cmd=setup&step=coadmin_toggle&m={ming}", group=GROUP)                    # 再按一次：取消
    assert "只有管理員" in bot.send("匯率 8", user="Uming")


# ---- 停用／退出 ----

def test_disable_then_group_ignored(bot, tap):
    bot.setup_roster()
    bot.send("晚餐 120 全部分")
    assert "確定停用" in tap("cmd=setup&step=disable", group=GROUP)
    assert conf(bot, GROUP)["enabled"] == 1                                    # 第一下只問
    assert "已停用" in tap("cmd=setup&step=disable_yes", group=GROUP)
    assert conf(bot, GROUP)["enabled"] == 0
    n = len(bot.line.replies)
    post_events(bot.client, [text_event("D1", "結算", mention_self=True)])
    bot.drain()                                                                # 一般成員 @我：只回啟用卡，不結算
    assert len(bot.line.replies) == n + 1 and "要在這個群組啟用記帳嗎？" in bot.line.texts()[-1]
    assert "結算" not in bot.rows("SELECT payload_json FROM event_jobs WHERE webhook_event_id='D1'")[0][0]
    assert "要在這個群組啟用記帳嗎？" in bot.send("結算", user=ADMIN)
    assert bot.rows("SELECT COUNT(*) FROM expenses")[0][0] == 1                 # 帳本保留
    tap("cmd=setup&step=enable", group=GROUP)
    assert conf(bot, GROUP)["enabled"] == 1 and "Remus +90.00" in bot.send("結算")


def test_leave_group_after_confirm(bot, tap):
    bot.send("嗨", user=ADMIN, group=NEW)
    assert "確定要我退出" in tap("cmd=setup&step=leave")
    assert bot.line.leaves == []
    assert "我先離開了" in tap("cmd=setup&step=leave_yes")
    assert bot.line.leaves == [NEW]


# ---- 每群組時區 ----

def test_group_timezone_changes_today(bot):
    bot.setup_roster()
    bot.send("晚餐 100 全部分")
    with bot.db() as c:
        c.execute("UPDATE group_settings SET tz='America/Los_Angeles' WHERE group_id=?", (GROUP,))
    bot.send("午餐 100 全部分")
    assert [r[0] for r in bot.rows("SELECT occurred_on FROM expenses ORDER BY seq_no")] == ["2023-11-15", "2023-11-14"]


def test_retention_per_group(bot, tap):
    """刪除日各群組自己算：舊群組 2027-01-31 到期（已預告）→ 整群刪除；另一群組還沒到、不動。"""
    from .test_group_deletion import make_due, set_mode, tick
    enable(bot, tap)
    with bot.db() as c:
        c.execute("INSERT INTO learned_phrases (group_id, phrase_norm, example_text, resolved_json, created_by, "
                  "created_at) VALUES (?, 'a', '原句A', '{}', 'x', 'x'), (?, 'b', '原句B', '{}', 'x', 'x')",
                  (GROUP, NEW))
    set_mode(bot, "on")
    make_due(bot)
    make_due(bot, NEW)
    with bot.db() as c:     # NEW 已預告，但保存期限還沒到（排程在 2027-03-01 跑）
        c.execute("UPDATE group_settings SET retention_until='2027-04-30' WHERE group_id=?", (NEW,))
    out = tick(bot)
    assert [d["reason"] for d in out["deleted"]] == ["expired"]
    assert dict(bot.rows("SELECT group_id, example_text FROM learned_phrases")) == {NEW: "原句B"}
    assert [r[0] for r in bot.rows("SELECT group_id FROM group_settings")] == [NEW]


def test_setup_cards_are_flex_with_buttons(bot, tap, monkeypatch, settings):
    import dataclasses
    monkeypatch.setattr(bot.client.app_state.worker, "settings", dataclasses.replace(settings, settle_flex=True))
    enable(bot, tap)
    tap("cmd=setup&step=country&v=MY&w=1")
    msg = bot.line.replies[-1]["messages"][0]
    assert msg["type"] == "flex" and "出發日" in msg["altText"] and "quickReply" not in msg
    actions = [b["action"] for box in msg["contents"]["footer"]["contents"] for b in box["contents"]]
    assert actions[0]["type"] == "datetimepicker" and actions[1]["data"] == "cmd=setup&step=dates_skip&w=1"
