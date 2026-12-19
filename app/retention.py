"""到期自動刪除的排程判斷（settlement-report 規格 §5.0、§5.1、§5.3、§5.5）。真正刪資料在 deletion.py。

取代舊的「到期只刪收據圖片／原文」部分清除：中間狀態取消，收據保存到實際刪除日，到期整群刪除。
worker（core.run_retention）每小時呼叫；一律以 DB 狀態判斷，重啟不會多做。

- 手動刪除（delete_requested_at 有值）：管理員按的，不受 GROUP_DELETION 影響；沒有其他進行中事件才刪。
- GROUP_DELETION=off：不自動刪任何群組（含沒啟用過的）；pending_file_deletes 重試照跑。
- dry_run：只算「今天會刪誰／會預告誰／會清掉幾個沒啟用過的群組」，一天一則 Telegram 給擁有者（群組名稱與日期）。
- on：群組當地 10:00–20:00 才刪；條件＝今天 ≥ delete_on 且（已預告 或 bot 已不在群組）（安全閥）。
  沒啟用過的群組最後一個事件超過 30 天 → 靜默清掉（不退群、不看時段）。
跟到期無關的定期清理不在這裡：未入帳圖片（worker.cleanup_unlinked_images）、提問 24 小時、
bot_messages／learned_messages 30 天（寫入時順手清）。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from . import group_conf
from .config import Settings
from .db import utc_iso
from .group_conf import DELETE_NOTICE_DAYS, GroupConf, delete_on, shown_delete_on
from .notify import PREFIX

WINDOW_HOURS = (10, 20)             # 群組當地 [10:00, 20:00) 才推播、才自動刪
NEVER_ENABLED_IDLE_DAYS = 30        # 沒啟用過的群組：最後一個事件超過這麼久就清掉
DRY_RUN_SCOPE, DRY_RUN_KIND = "deletion", "dry_run"     # usage_alerts 借來記「今天的試跑通知發過了」
NO_GROUP_NAME = "（群組名稱不明）"


@dataclass(frozen=True)
class Target:
    group_id: str
    name: str
    day: date | None = None         # 刪除：實際刪除日；預告：預告後的刪除日


def local_now(conf: GroupConf, now: datetime) -> datetime:
    return now.astimezone(group_conf.zone(conf))


def in_window(conf: GroupConf, now: datetime) -> bool:
    return WINDOW_HOURS[0] <= local_now(conf, now).hour < WINDOW_HOURS[1]


def delete_due(conf: GroupConf, today: date) -> bool:
    """啟用過、沒在手動刪除中、今天 ≥ 實際刪除日，且（已預告 或 bot 已不在群組）。"""
    return (conf.enabled_at is not None and conf.delete_requested_at is None and today >= delete_on(conf)
            and (conf.delete_notice_at is not None or conf.bot_left_at is not None))


def notice_due(conf: GroupConf, today: date) -> bool:
    """預告推播的對象（第 3 批用）：啟用過、還沒預告、bot 還在、實際刪除日－7 ≤ 今天；不論目前是否啟用。"""
    return (conf.enabled_at is not None and conf.delete_requested_at is None and conf.delete_notice_at is None
            and conf.bot_left_at is None and delete_on(conf) - timedelta(days=DELETE_NOTICE_DAYS) <= today)


def _confs(conn: sqlite3.Connection, settings: Settings) -> list[tuple[GroupConf, str]]:
    rows = conn.execute("SELECT gs.group_id, g.name FROM group_settings gs JOIN groups g ON g.group_id=gs.group_id "
                        "ORDER BY gs.group_id").fetchall()
    return [(group_conf.load(conn, r["group_id"], settings), r["name"] or NO_GROUP_NAME) for r in rows]


def manual_targets(conn: sqlite3.Connection) -> list[str]:
    return [r[0] for r in conn.execute("SELECT group_id FROM group_settings WHERE delete_requested_at IS NOT NULL "
                                       "ORDER BY delete_requested_at")]


def auto_targets(conn: sqlite3.Connection, settings: Settings, now: datetime, window: bool = True) -> list[Target]:
    """今天該自動刪的群組。window＝只算當地時段內的（dry_run 列清單時不看時段）。"""
    out = []
    for conf, name in _confs(conn, settings):
        today = local_now(conf, now).date()
        if delete_due(conf, today) and (not window or in_window(conf, now)):
            out.append(Target(conf.group_id, name, delete_on(conf)))
    return out


def notice_targets(conn: sqlite3.Connection, settings: Settings, now: datetime) -> list[Target]:
    out = []
    for conf, name in _confs(conn, settings):
        today = local_now(conf, now).date()
        if notice_due(conf, today):
            out.append(Target(conf.group_id, name, shown_delete_on(conf, today)))
    return out


def never_enabled_targets(conn: sqlite3.Connection, now: datetime, group_id: str | None = None) -> list[Target]:
    """沒啟用過（沒有 group_settings 列，或 enabled_at 是 NULL）、最後一個事件超過 30 天的群組。
    最後一個事件＝event_jobs.first_received_at 最大值；沒有事件就看 groups.created_at。"""
    cutoff = utc_iso(now - timedelta(days=NEVER_ENABLED_IDLE_DAYS))
    rows = conn.execute(
        "SELECT g.group_id, g.name, MAX(g.created_at, COALESCE((SELECT MAX(first_received_at) FROM event_jobs e "
        "WHERE e.group_id=g.group_id), '')) AS last_at FROM groups g "
        "LEFT JOIN group_settings gs ON gs.group_id=g.group_id "
        "WHERE (gs.group_id IS NULL OR (gs.enabled_at IS NULL AND gs.delete_requested_at IS NULL)) "
        "AND (? IS NULL OR g.group_id=?) ORDER BY g.group_id", (group_id, group_id)).fetchall()
    return [Target(r["group_id"], r["name"] or NO_GROUP_NAME) for r in rows if r["last_at"] < cutoff]


# ---- 刪除交易裡重新驗資格（deletion.delete_group 的 check；呼叫端持有寫入交易）----

def still_manual(conn: sqlite3.Connection, group_id: str) -> bool:
    row = conn.execute("SELECT delete_requested_at FROM group_settings WHERE group_id=?", (group_id,)).fetchone()
    return row is not None and row[0] is not None


def still_due(conn: sqlite3.Connection, settings: Settings, group_id: str, now: datetime) -> bool:
    """排程判斷之後到真的刪之間，群組可能被延後、改日期、按了手動刪除…：同一個條件再算一次（含時段）。"""
    if conn.execute("SELECT 1 FROM group_settings WHERE group_id=?", (group_id,)).fetchone() is None:
        return False
    conf = group_conf.load(conn, group_id, settings)
    return delete_due(conf, local_now(conf, now).date()) and in_window(conf, now)


def still_never_enabled(conn: sqlite3.Connection, group_id: str, now: datetime) -> bool:
    return any(t.group_id == group_id for t in never_enabled_targets(conn, now, group_id))


def _owner_day(settings: Settings, now: datetime) -> str:
    return now.astimezone(ZoneInfo(settings.base.tz_display)).date().isoformat()


def dry_run_sent(conn: sqlite3.Connection, settings: Settings, now: datetime) -> bool:
    """今天（TZ_DISPLAY）的試跑通知已經送成功過。"""
    return conn.execute("SELECT 1 FROM usage_alerts WHERE scope=? AND day=? AND kind=?",
                        (DRY_RUN_SCOPE, _owner_day(settings, now), DRY_RUN_KIND)).fetchone() is not None


def claim_dry_run(conn: sqlite3.Connection, settings: Settings, now: datetime) -> bool:
    """送成功後記成今天已發；回 True＝這次記進去。呼叫端持有寫入交易。"""
    day = _owner_day(settings, now)
    return conn.execute("INSERT OR IGNORE INTO usage_alerts (scope, day, kind, at) VALUES (?,?,?,?)",
                        (DRY_RUN_SCOPE, day, DRY_RUN_KIND, utc_iso(now))).rowcount == 1


def owner_daytime(settings: Settings, now: datetime) -> bool:
    """擁有者時區（TZ_DISPLAY）的 10:00–20:00：試跑通知只在這段送。"""
    return WINDOW_HOURS[0] <= now.astimezone(ZoneInfo(settings.base.tz_display)).hour < WINDOW_HOURS[1]


def _md(day: date | None) -> str:
    return f"{day.month}/{day.day}" if day else ""


def dry_run_text(deletes: list[Target], notices: list[Target], never: list[Target]) -> str | None:
    """試跑通知（只有群組名稱與日期）；三張清單都空 → None（不發）。"""
    if not (deletes or notices or never):
        return None
    lines = [f"{PREFIX}到期刪除試跑（GROUP_DELETION=dry_run，沒有真的推播或刪除）"]
    if deletes:
        lines.append("今天會刪除：" + "、".join(f"「{t.name}」（{_md(t.day)}）" for t in deletes))
    if notices:
        lines.append("會推預告：" + "、".join(f"「{t.name}」（{_md(t.day)} 刪除）" for t in notices))
    if never:
        lines.append(f"沒啟用過、會清掉：{len(never)} 個群組")
    return "\n".join(lines)
