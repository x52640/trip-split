"""家人朋友網頁（virtual-members §5.3 入口二、§5.10；VM-06）。

- 開頁：POST /liff/api/family（main.py）→ family_data（唯讀，不含 userId）：開頁的人還沒加入 → 只回「先加入自己」的連結；
  加入了 → 新增要用的規則與已被用的名字、他現在能改的家人朋友（負責的人；管理員另外看得到沒有人負責的與全部代加入的人）、
  上一趟還沒加回的人（lastTrip；VM-10）。
- 送出：網頁以本人名義在群組發固定格式訊息（格式在 app/liff.py）→ 機器人免 @ 辨識 → 身分是 webhook 的發訊者，照現況重驗：
  - 「👪 代加入：…」→ family.add（核心，同打字入口）→ 回 family.added_reply（同一則）。
  - 「👪 加回上次同行的人：…」→ readd.readd（跟〔加回…〕按鈕同一個函式；名字要對上「上一趟、還沒加回」的那一列）。VM-10。
  - 「👪 修改家人朋友…」→ 一行一個人，逐人照成員卡的權限與規則（改名＝成員改名、別名＝別名規則、全部分＝切換規則）；
    整則全部通過才寫（SAVEPOINT），否則整則不做並說是哪一個、為什麼；名單與人數最後走一次 members.roster_changed。
  兩種都比對旅程碼：不是這一趟開的表單 → 不做。
"""

from __future__ import annotations

import hashlib
import secrets

from .. import entries, group_conf, ledger, liff, virtual
from ..config import Settings
from ..context import Ctx, Reply
from ..text_parser import norm_name, normalize

from . import family, member_card, readd
from .aliases import ALIAS_CURRENCY, MAX_ALIASES, _bad_alias, _save_aliases
from .common import _sender_ok
from .members import (NAMED_ONLY, RESERVED_NAMES, _bad_nickname, _name_owner, family_web_action, roster_changed,
                      roster_sets, with_action)

REOPEN_LABEL = "👪 重新打開家人朋友頁"
NOTHING_DONE = "這次都沒有改"
COMMAND_ADD, COMMAND_EDIT, COMMAND_READD = "family_web_add", "family_web_edit", "family_web_readd"
STALE_TRIP = "這是之前開的家人朋友頁（上一趟的，或之後重新開始過）"


# ---- 旅程碼 ----
# 資料庫遷移把既有群組的 trip_ref 都設成 'legacy'：直接拿它當訊息上的旅程碼，兩個舊群組之間把 A 群的訊息貼到 B 群
# 也會通過。所以 legacy 群組在訊息上改用由群組 id 決定的短碼（不改資料庫），驗證時同樣算；其他群組照舊用 trip_ref。

def _legacy_code(group_id: str) -> str:
    """legacy 群組的訊息旅程碼：「lg」＋群組 id 雜湊前 8 碼（10 碼，不會跟隨機 6 碼的 trip_ref 或 'legacy' 撞）。"""
    return "lg" + hashlib.sha256(f"family-trip:{group_id}".encode()).hexdigest()[:8]


def page_trip(conn, group_id: str) -> str | None:
    """家人朋友頁要帶進訊息的旅程碼；沒有 groups 列 → None。"""
    stored = group_conf.current_trip_ref(conn, group_id)
    return _legacy_code(group_id) if stored == group_conf.LEGACY_TRIP_REF else stored


def _trip_ok(conn, group_id: str, given: str | None) -> bool:
    stored = group_conf.current_trip_ref(conn, group_id)
    if stored == group_conf.LEGACY_TRIP_REF:
        return isinstance(given, str) and secrets.compare_digest(given.encode(), _legacy_code(group_id).encode())
    return group_conf.trip_ref_ok(stored, given)


# ---- 開頁資料 ----

def family_data(db, settings: Settings, group_id: str, user_id: str, focus: int | None = None) -> dict:
    """家人朋友頁開頁時的資料（唯讀；不含任何 userId）。settings：已套群組設定（判斷管理員）。"""
    with db.read() as conn:
        me = ledger.member_by_user(conn, group_id, user_id)
        if me is None or not me["registered"]:
            return {"status": "new", "join": liff.join_path(settings, group_id)}
        if not me["active"]:
            return {"status": "inactive", "name": ledger.label(me)}
        admin = settings.is_admin(user_id)
        rows = conn.execute("SELECT * FROM members WHERE group_id=? AND registered=1 AND kind<>? ORDER BY member_id",
                            (group_id, virtual.VOID)).fetchall()
        taken: list[list] = []                       # [名字或別名, 成員編號]：即時檢查撞名（自己的名字、別名不算撞）
        for r in rows:
            for n in [ledger.label(r), *entries.aliases_of(r)]:
                taken.append([n, r["member_id"]])
        people = []
        for r in rows:
            if not virtual.is_virtual(r):
                continue
            c = virtual.current_caretaker(conn, r)
            mine = c is not None and c["member_id"] == me["member_id"]
            if not (mine or admin):
                continue
            people.append({"id": r["member_id"], "name": ledger.label(r), "aliases": entries.aliases_of(r),
                           "inDefault": bool(r["in_default"]), "active": bool(r["active"]),
                           "caretaker": ledger.label(c) if c is not None else None, "mine": mine})
        last = [{"id": r["member_id"], "name": ledger.label(r), "aliases": entries.aliases_of(r),
                 "inDefault": bool(r["in_default"])} for r in readd.stale_rows(conn, group_id)]
        tr = page_trip(conn, group_id)
        active = ledger.active_count(conn, group_id)
        default = len(ledger.default_ids(conn, group_id))
    from .liff_join import MAX_NAME
    return {
        "status": "joined",
        "me": {"id": me["member_id"], "name": ledger.label(me)},
        "admin": admin,
        "tr": tr,
        "people": people,
        "lastTrip": last,
        "focus": focus if any(p["id"] == focus for p in people) else None,
        "focusDenied": focus is not None and not any(p["id"] == focus for p in people),
        "taken": taken,
        "activeCount": active,
        "defaultCount": default,
        "rules": {"maxName": MAX_NAME, "maxAliases": MAX_ALIASES, "maxBatch": family.MAX_BATCH,
                  "maxMembers": group_conf.MAX_MEMBERS, "maxLines": liff.MAX_FAMILY_LINES,
                  "reserved": sorted(RESERVED_NAMES), "currency": sorted(ALIAS_CURRENCY)},
    }


# ---- 錯誤 ----

def _error(settings: Settings, ctx: Ctx, text: str, code: str, command: str) -> Reply:
    """格式、旅程碼、重驗不過：原因＋〔👪 重新打開家人朋友頁〕（有 LIFF 才有）。"""
    reply = Reply([text], {"command": command, "error": code})
    act = family_web_action(settings, ctx.group_id, label=REOPEN_LABEL)
    return with_action(settings, reply, act, "orange") if act is not None else reply


# ---- 新增：「👪 代加入：…」----

def liff_family_add(conn, settings: Settings, ctx: Ctx, raw: str) -> Reply:
    try:
        e = liff.parse_family_add(raw)
    except liff.FormatError as exc:
        return _error(settings, ctx, str(exc), "liff_format", COMMAND_ADD)
    if not _trip_ok(conn, ctx.group_id, e.tr):
        return _error(settings, ctx, f"{STALE_TRIP}，這次沒有加入；請重新打開再加", "stale_trip", COMMAND_ADD)
    # 一起結算第一期一律當否（e.joint 照收不用；spec §0 第 3 點）
    added = family.add(conn, settings, ctx, list(e.names), e.in_default)
    if added.error is not None:
        added.error.result["via"] = "web"
        return added.error
    reply = family.added_reply(conn, settings, ctx, added)
    reply.result["via"] = "web"
    return reply


# ---- 加回：「👪 加回上次同行的人：…」（VM-10）----

def liff_family_readd(conn, settings: Settings, ctx: Ctx, raw: str) -> Reply:
    """跟〔加回…〕按鈕同一個函式（readd.readd）照現況重驗；名字＋成員編號都要對上上一趟、還沒加回的那一列。"""
    try:
        e = liff.parse_family_readd(raw)
    except liff.FormatError as exc:
        return _error(settings, ctx, str(exc), "liff_format", COMMAND_READD)
    if not _trip_ok(conn, ctx.group_id, e.tr):
        return _error(settings, ctx, f"{STALE_TRIP}，這次沒有加回；請重新打開再按", "stale_trip", COMMAND_READD)
    reply = readd.readd(conn, settings, ctx, [m for m, _ in e.people], dict(e.people))
    reply.result["via"] = "web"
    return reply


# ---- 修改：「👪 修改家人朋友…」----

class _Stop(Exception):
    """這一行不通過：整則不做。args[0]＝回給使用者的原因，args[1]＝錯誤代碼。"""


def _row(conn, gid: str, mid: int):
    return conn.execute("SELECT * FROM members WHERE group_id=? AND member_id=?", (gid, mid)).fetchone()


def _apply(conn, settings: Settings, ctx: Ctx, ch: liff.FamilyChange) -> list[str]:
    """照現況驗＋寫一個人（呼叫端包 SAVEPOINT，任何一行不過整則回滾）。回傳這個人的結果句；不通過 → _Stop。
    順序：改名 → 刪別名 → 加別名 → 全部分（改名後舊名可以當別名加回來；刪了再加的不會超過上限）。"""
    gid = ctx.group_id
    row = _row(conn, gid, ch.member_id)
    if row is None or not virtual.is_virtual(row) or not row["registered"]:
        if row is not None and virtual.is_line(row) and row["registered"]:
            raise _Stop(f"{ledger.label(row)}是自己加入記帳的，不能在家人朋友頁改", "line")
        raise _Stop(f"{ch.name}已經不在名單上了（可能剛被撤銷）", "stale_member")
    name = ledger.label(row)
    if name != ch.name:
        raise _Stop(f"{ch.name}在你打開網頁之後被改名成「{name}」了", "renamed")
    if not member_card.can_manage(conn, settings, ctx, row):
        c = virtual.current_caretaker(conn, row)
        raise _Stop(f"只有負責{name}的人（{ledger.label(c)}）或管理員可以改{name}的設定" if c is not None
                    else f"{name}目前沒有人負責，只有管理員可以改{name}的設定", "forbidden")
    out: list[str] = []
    if ch.rename is not None and (new := normalize(ch.rename)) != row["nickname"]:
        if err := _bad_nickname(new):
            raise _Stop(f"{name}的新名字「{new}」不能用：{err.replace('暱稱', '名字')}", "name")
        if (whose := member_card.name_taken_by(conn, ctx, row, new)) is not None:
            raise _Stop(f"{name}不能改成「{new}」：{whose}", "name_taken")
        member_card.write_rename(conn, ctx, row, new)
        out.append(f"・{name} → {new}（舊帳也會顯示新名字）")
        row = _row(conn, gid, ch.member_id)
        name = new
    current = entries.aliases_of(row)
    gone = {norm_name(normalize(a)) for a in ch.drop_aliases}
    after = [a for a in current if norm_name(a) not in gone]       # 已經不在的別名：略過（結果一樣）
    have = {norm_name(a) for a in after} | {row["nickname_norm"]}
    for raw in ch.add_aliases:
        a = normalize(raw)
        if err := _bad_alias(a):
            raise _Stop(f"{name}的別名「{a}」不能用：{err}", "alias_invalid")
        n = norm_name(a)
        if n in have:
            continue                                                # 自己已經有：略過
        owner = _name_owner(conn, gid, n)
        if owner is not None and owner["member_id"] != row["member_id"]:
            raise _Stop(f"{name}的別名「{a}」已經是 {ledger.label(owner)} 的名字或別名", "alias_taken")
        after.append(a)
        have.add(n)
    if len(after) > MAX_ALIASES:
        raise _Stop(f"{name}的別名最多 {MAX_ALIASES} 個（這次會變成 {len(after)} 個）", "alias_invalid")
    if after != current:
        _save_aliases(conn, ctx, row, current, after)
        out.append(f"・{name}的別名：{'、'.join(after) or '（沒有了）'}")
    if ch.in_default is not None and bool(row["in_default"]) != ch.in_default:
        member_card._write_default(conn, ctx, row, int(ch.in_default))
        out.append(f"・{name}之後算進全部分" if ch.in_default else f"・{name}之後不算進全部分（{NAMED_ONLY}）")
    return out


def liff_family_edit(conn, settings: Settings, ctx: Ctx, raw: str) -> Reply:
    """一則改好幾個人：整則全部通過才寫；名單與人數走一次 roster_changed，回一則。"""
    try:
        e = liff.parse_family_edit(raw)
    except liff.FormatError as exc:
        return _error(settings, ctx, str(exc), "liff_format", COMMAND_EDIT)
    if not _sender_ok(conn, settings, ctx):
        return Reply([entries.NOT_REGISTERED], {"command": COMMAND_EDIT, "error": "not_registered"})
    gid = ctx.group_id
    if not _trip_ok(conn, gid, e.tr):
        return _error(settings, ctx, f"{STALE_TRIP}，{NOTHING_DONE}；請重新打開再改", "stale_trip", COMMAND_EDIT)
    before = roster_sets(conn, gid)
    conn.execute("SAVEPOINT family_edit")
    try:
        lines: list[str] = []
        for ch in e.changes:
            lines += _apply(conn, settings, ctx, ch)
        after = roster_sets(conn, gid)
        added_in = sorted((after.default - before.default))
        if len(after.default) > group_conf.MAX_MEMBERS and len(after.default) > len(before.default):
            names = ledger.all_names(conn, gid)
            raise _Stop(f"「全部分」最多 {group_conf.MAX_MEMBERS} 人，把{'、'.join(names[i] for i in added_in)}"
                        f"算進去會變成 {len(after.default)} 人", "roster_full")
    except _Stop as stop:
        conn.execute("ROLLBACK TO family_edit")
        conn.execute("RELEASE family_edit")
        return _error(settings, ctx, f"{stop.args[0]}；{NOTHING_DONE}，請重新打開家人朋友頁", stop.args[1], COMMAND_EDIT)
    except BaseException:
        conn.execute("ROLLBACK TO family_edit")
        conn.execute("RELEASE family_edit")
        raise
    conn.execute("RELEASE family_edit")
    result = {"command": COMMAND_EDIT, "members": [c.member_id for c in e.changes]}
    if not lines:
        return Reply(["沒有要改的地方（網頁上的設定跟現在一樣）"], {**result, "noop": True})
    head = "\n".join(["✅ 已更新家人朋友的設定", *lines])
    ledger.bump_version(conn, gid)
    if after.default == before.default:
        return Reply([head], result)
    ch = roster_changed(conn, settings, ctx, before, after)
    out_ids = sorted(before.default - after.default)                # 剩 1／0 人時附〔把○○算回去〕
    return member_card._change(conn, settings, ctx, head, before, ch, out_ids, result)
