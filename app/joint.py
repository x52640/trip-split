"""一起結算的資料層（joint-settlement §5.1）：誰跟誰同一個結算單位、組的變動、單位名稱。

- 真人：members.settle_group＝組號（組內真人最小的 member_id）；沒有組＝NULL。組裡至少兩位真人。
- 代加入的人：settle_joint=1＝跟著有效的負責人，屬於哪一組一律由負責人推出來，所以負責人進出時自動跟著走。
- settle_rev：有人離開組（含代加入的人）、或被邀的人按〔不要〕時 +1；邀請按鈕帶著它判斷過期。
  有人加入不加：連著邀好幾個人時，先同意的人不會讓其他人的邀請過期（擁有者 2026-12-22）。
只有資料動作，權限、按鈕、回覆在 commands/joint_settle.py。這裡的寫入函式都由呼叫端持有交易，audit 與 bump_version 也由呼叫端寫。
"""

from __future__ import annotations

import sqlite3

from . import ledger, virtual
from .settle import Unit, Units, signed, unit_ids

NAMES_MAX = 3               # 單位名稱最多列幾個人；超過寫「阿明＋小美等 4 人」


# ---- 讀 ----

def units(conn: sqlite3.Connection, group_id: str) -> Units:
    """結算單位對照表：member_id → Unit（只有兩人以上的單位；沒有人一起結算 → 空表）。給 settle.derive。
    停用、離開 LINE 群組的真人照樣留在組裡（錢沒變）。"""
    rows = {r["member_id"]: r for r in conn.execute("SELECT * FROM members WHERE group_id=? ORDER BY member_id",
                                                    (group_id,))}
    real: dict[object, list[int]] = {}
    key: dict[int, object] = {}
    for mid, r in rows.items():
        if virtual.is_line(r):
            key[mid] = ("group", r["settle_group"]) if r["settle_group"] is not None else mid
            real.setdefault(key[mid], []).append(mid)
    cared: dict[object, list[int]] = {}
    active = [r for r in rows.values() if r["registered"] and r["active"]]
    for mid, r in rows.items():
        if virtual.is_virtual(r) and r["settle_joint"] and (c := virtual.caretaker_row(r, active)) is not None:
            cared.setdefault(key[c["member_id"]], []).append(mid)
    out: Units = {}
    for k, ids in real.items():
        u = Unit(tuple(ids), tuple(cared.get(k, ())))
        if len(u.ids) > 1:
            out.update(dict.fromkeys(u.ids, u))
    return out


def group_ids(conn: sqlite3.Connection, group_id: str, member_id: int) -> list[int]:
    """跟這位真人同一組的真人（含他自己、含停用的），照編號排；沒有組 → [他自己]。"""
    return [r[0] for r in conn.execute(
        "SELECT member_id FROM members WHERE group_id=? AND kind='line' AND (member_id=? OR settle_group="
        "(SELECT settle_group FROM members WHERE group_id=? AND member_id=?)) ORDER BY member_id",
        (group_id, member_id, group_id, member_id))]


# ---- 名稱 ----

def unit_name(ids, names: dict) -> str:
    """「阿明＋小美」；超過 3 人「阿明＋小美等 4 人」。ids 已照「真人在前、照編號」排好。"""
    shown = [str(names.get(m, f"成員{m}")) for m in ids]
    return "＋".join(shown) if len(shown) <= NAMES_MAX else f"{shown[0]}＋{shown[1]}等 {len(shown)} 人"


def with_units(base: dict, table: Units, names: dict) -> dict:
    """base（member_id → 名字）裡，有單位的人改成單位名稱；名稱裡只寫名字本身，不寫「（阿明負責）」。"""
    return {**base, **{m: unit_name(u.ids, names) for m, u in table.items()}}


def short_names(conn: sqlite3.Connection, group_id: str, table: Units) -> dict:
    """轉帳兩端要寫的名字（不寫負責人）：明細、記帳回覆、網頁送出的那句話用。"""
    names = ledger.all_names(conn, group_id)
    return with_units(names, table, names)


def labels(conn: sqlite3.Connection, group_id: str, table: Units) -> dict:
    """結算轉帳行要寫的名字：單位寫單位名稱，其他人照 virtual.labels（「奶奶（阿明負責）」）。"""
    return with_units(virtual.labels(conn, group_id), table, ledger.all_names(conn, group_id))


def net_parts(ids, balances: dict[int, int], code: str, names: dict, me: int | None = None) -> str:
    """單位裡各人的淨額：「你 −1,200、小美 +300」（0＝不用收付）。個人收付、登記還款網頁共用。"""
    return "、".join(f"{'你' if m == me else names.get(m, f'成員{m}')} "
                    f"{signed(v, code) if (v := balances.get(m, 0)) else '不用收付'}" for m in ids)


# ---- 寫（呼叫端持有交易）----

def touch(conn: sqlite3.Connection, ids) -> None:
    """settle_rev +1：這幾位真人手上的邀請都過期。"""
    conn.executemany("UPDATE members SET settle_rev=settle_rev+1 WHERE member_id=?", [(i,) for i in sorted(set(ids))])


def touch_caretakers(conn: sqlite3.Connection, group_id: str, rows) -> None:
    """跟著負責人結算的家人要離開那一組了（解除負責、撤銷）：那幾組的真人 settle_rev +1。
    rows＝變動前的 members 列；沒有一起結算的列不算。要在解除之前或之後呼叫都可以（只看負責人的組）。"""
    touch(conn, {i for c in {r["caretaker_id"] for r in rows if r["settle_joint"] and r["caretaker_id"] is not None}
                 for i in group_ids(conn, group_id, c)})


def _set_group(conn: sqlite3.Connection, ids) -> None:
    """重算組號：最小的 member_id；只剩一位真人 → NULL。"""
    ids = sorted(ids)
    group = ids[0] if len(ids) > 1 else None
    conn.executemany("UPDATE members SET settle_group=? WHERE member_id=?", [(group, i) for i in ids])


def merge(conn: sqlite3.Connection, group_id: str, a: int, b: int) -> list[int]:
    """a、b 兩位真人（各自的整組）合成一組；回傳合併後的真人。還在等的邀請照樣有效。"""
    ids = sorted({*group_ids(conn, group_id, a), *group_ids(conn, group_id, b)})
    _set_group(conn, ids)
    return ids


def leave(conn: sqlite3.Connection, group_id: str, member_id: int) -> list[int]:
    """這位真人離開他的組（家人跟著他走）；回傳留下來的真人。"""
    before = group_ids(conn, group_id, member_id)
    rest = [i for i in before if i != member_id]
    _set_group(conn, [member_id])
    _set_group(conn, rest)
    touch(conn, before)
    return rest


def set_cared(conn: sqlite3.Connection, row, on: bool) -> None:
    """代加入的人跟／不跟負責人一起結算。row：有有效負責人的 members 列。"""
    conn.execute("UPDATE members SET settle_joint=? WHERE member_id=?", (int(on), row["member_id"]))
    if not on:
        touch(conn, group_ids(conn, row["group_id"], row["caretaker_id"]))


__all__ = ["Unit", "Units", "group_ids", "labels", "leave", "merge", "net_parts", "set_cared", "short_names", "touch",
           "touch_caretakers", "unit_ids", "unit_name", "units", "with_units"]
