"""後台用量區（擁有者後台規格 §5.2）：以群組為主、可依人彙總；數字一律來自 app/usage_stats.py
（跟暴增通知、每日彙總同一組函式）。呼叫端給唯讀交易（Database.snapshot）。

- 主清單 groups：group_settings 每一列一個群組（含沒有用量、未啟用、暫停中的），gid＝hosts.group_ref。
- 歸屬（誰開的）：owner_user_id → hosts；NULL 或屬於 ADMIN_USER_IDS → 擁有者（status owner、名稱「我」）；
  hosts 裡找不到 → status unknown。被撤銷的人照列（status revoked）。
- 已刪除的群組：llm_usage.group_id＝deleted:<代號>、deleted_groups 有墓碑 → 列成「已刪除的群組（M/D）」（deleted=True），
  歸屬看墓碑的 owner_user_id。
- unassigned：group_id 是 NULL（沒有群組情境、刪除後才寫的遲到用量）或找不到群組／墓碑的用量。
- 不回 userId、groupId、rowid。日界線一律 TZ_DISPLAY（不用群組時區）。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime

from . import hosts, usage_stats
from .config import Settings
from .db import utc_iso

OWNER_NAME = "我"
UNKNOWN_NAME = "（找不到開的人）"
_PER = ("today", "week", "total")


def _add(a: dict, b: dict) -> dict:
    out = {k: a[k] + b[k] for k in usage_stats.FIELDS}
    out["cost_usd"] = round(out["cost_usd"], 6)
    return out


def _latest(a: str | None, b: str | None) -> str | None:
    return max((x for x in (a, b) if x), default=None)


def _empty_usage() -> dict:
    return {**{p: usage_stats.empty() for p in _PER}, "last_used_at": None}


def _merge(into: dict, u: dict) -> None:
    for p in _PER:
        into[p] = _add(into[p], u[p])
    into["last_used_at"] = _latest(into["last_used_at"], u["last_used_at"])


def _opener(settings: Settings, owner_uid: str | None, host_rows: dict) -> dict:
    if not owner_uid or settings.is_global_owner(owner_uid):
        return {"host_id": None, "name": OWNER_NAME, "note": "", "status": "owner"}
    h = host_rows.get(owner_uid)
    if h is None:
        return {"host_id": None, "name": UNKNOWN_NAME, "note": "", "status": "unknown"}
    return {"host_id": h["host_id"], "name": h["display_name"] or hosts.NO_NAME, "note": h["note"] or "",
            "status": h["status"]}


def build(conn: sqlite3.Connection, settings: Settings, now: datetime) -> dict:
    env = settings.base
    tz = env.tz_display
    used = usage_stats.per_group(conn, now, tz)
    host_rows = {h["line_user_id"]: h for h in conn.execute("SELECT * FROM hosts")}
    groups, people = [], {}
    known = set()
    for g in conn.execute("SELECT gs.group_id, gs.enabled, gs.suspended_at, gs.owner_user_id, g.name "
                          "FROM group_settings gs LEFT JOIN groups g ON g.group_id=gs.group_id"):
        known.add(g["group_id"])
        u = used.get(g["group_id"]) or _empty_usage()
        opener = _opener(settings, g["owner_user_id"], host_rows)
        gid = hosts.group_ref(settings, g["group_id"])
        groups.append({"gid": gid, "name": g["name"] or hosts.NO_GROUP_NAME, "enabled": bool(g["enabled"]),
                       "suspended": g["suspended_at"] is not None, "deleted": False, "opener": opener,
                       **{p: u[p] for p in _PER}, "last_used_at": u["last_used_at"]})
        key = (opener["status"] if opener["host_id"] is None else "host", opener["host_id"])
        person = people.setdefault(key, {**opener, "group_count": 0, "gids": [], **_empty_usage()})
        person["group_count"] += 1
        person["gids"].append(gid)
        _merge(person, u)
    # 已刪除的群組（settlement-report §5.5c）：用量列成「已刪除的群組（M/D）」、算進當初開的人；只列有用量的
    tombs = usage_stats.deleted_groups(conn)
    for ref, u in used.items():
        if ref not in tombs:
            continue
        owner_uid, deleted_at = tombs[ref]
        known.add(ref)
        opener = _opener(settings, owner_uid, host_rows)
        gid = hosts.group_ref(settings, ref)
        groups.append({"gid": gid, "name": usage_stats.deleted_label(deleted_at, tz), "enabled": False,
                       "suspended": False, "deleted": True, "opener": opener,
                       **{p: u[p] for p in _PER}, "last_used_at": u["last_used_at"]})
        key = (opener["status"] if opener["host_id"] is None else "host", opener["host_id"])
        person = people.setdefault(key, {**opener, "group_count": 0, "gids": [], **_empty_usage()})
        person["gids"].append(gid)               # 不算進 group_count（群組數＝現有的群組）
        _merge(person, u)
    unassigned = _empty_usage()
    for group_id, u in used.items():
        if group_id is None or group_id not in known:
            _merge(unassigned, u)
    order = lambda d: (-d["week"]["calls"], -d["total"]["calls"], d["name"])     # noqa: E731
    groups.sort(key=order)
    by_person = sorted(people.values(), key=order)
    return {"as_of": utc_iso(now), "tz": tz, "usd_twd": env.usage_usd_twd,
            "summary": usage_stats.summary(conn, now, tz),
            "groups": groups, "by_person": by_person, "unassigned": unassigned}
