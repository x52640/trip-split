"""新旅程加回上次同行的家人朋友（virtual-members §5.12「新旅程加回」、§5.3 入口二「上次同行的人」；VM-10）。

「上一趟、還沒加回」＝kind='virtual' AND registered=0（〔結束這趟〕把代加入的人跟真人一樣設回未加入、負責人清掉）。

- 〔加回上次的 N 位家人朋友〕（cmd=vm_readd，唯讀）：加入卡與名單卡上，N＝0 不出。按下 → 一張卡列名字：
  每人〔加回 小宇〕、〔N 位都同行〕（1 位時只有個人那一顆）、〔這次都不同行（之後不再問）〕。
- 〔加回…〕（cmd=vm_readd_go&ms=成員編號…）、〔這次都不同行〕（cmd=vm_readd_no&ms=…）：不是題目（§5.12 最後一條；
  不放 pending_choices、沒有期限、不會被新題目作廢），帶成員編號與旅程記號（delivery.stamp_trip 補 tr、router 比對），
  按下時照現況重驗。家人朋友頁送出的「👪 加回上次同行的人：…」（liff_family.liff_family_readd）跟按鈕走同一個 readd()。
- 加回＝明確表示是同一位：同一列設回已加入、啟用，按的人成為負責人；in_default 沿用上一趟；別名跟著回來，被別人用掉的
  拿掉（members._drop_taken_aliases）；名字本身被別人用了 → 那一位跳過並說明。名單與人數走名單變動表
  （members.roster_changed）。12 人上限：先排除跳過的，剩下的會超過就整批不做。

對使用者不說「虛擬成員」「代加入」（§5.0），不猜性別：寫名字本身，多人寫「他們」。
"""

from __future__ import annotations

from .. import entries, group_conf, ledger, virtual
from ..config import Settings
from ..context import Ctx, Reply
from ..text_parser import norm_name

from . import family
from .members import (FAMILY_LABEL, _drop_taken_aliases, _name_owner, _release_name, family_action, roster_changed,
                      roster_sets, with_action)

SHOW, GO, NO = "vm_readd", "vm_readd_go", "vm_readd_no"
COMMAND = "family_readd"                          # Reply.result["command"]
MAX_SHOWN = 9                                     # 一張卡最多列幾位（9 顆加回＋〔都同行〕〔都不同行〕〔更早的 N 位〕＝12 顆）
NOT_COMING = "這次都不同行（之後不再問）"
FAMILY_WORD = "幫家人或朋友加入"                  # 說明句裡的按鈕名（不帶表情符號）


def stale_rows(conn, group_id: str) -> list:
    """「上一趟、還沒加回」的人（kind='virtual' AND registered=0），照成員編號排。"""
    return conn.execute("SELECT * FROM members WHERE group_id=? AND kind=? AND registered=0 ORDER BY member_id",
                        (group_id, virtual.VIRTUAL)).fetchall()


def stale_count(conn, group_id: str) -> int:
    return len(stale_rows(conn, group_id))


def button_label(n: int) -> str:
    """加入卡／名單卡上的〔加回上次的 N 位家人朋友〕（寫出人數，不寫「上一趟的家人朋友」）。"""
    return f"加回上次的 {n} 位家人朋友"


def entry_pair(n: int) -> tuple[str, str] | None:
    """(字, data)；N＝0 → None（不出這顆）。"""
    return (button_label(n), f"cmd={SHOW}") if n > 0 else None


def _count_word(n: int) -> str:
    return "兩位" if n == 2 else f"{n} 位"


def _fit(label: str) -> str:
    return label if len(label) <= 20 else label[:19] + "…"


def _them(names: list[str]) -> str:
    return names[0] if len(names) == 1 else "他們"


def _setting(row) -> str:
    return "之後全部分也算" if row["in_default"] else f"只在指定{ledger.label(row)}時才算"


# ---- 〔加回上次的 N 位家人朋友〕→ 列名字的卡 ----

def show(conn, settings: Settings, ctx: Ctx, before: int | None = None) -> Reply:
    """唯讀：列出上一趟、還沒加回的人＋按鈕。按的人還不能加（沒加入、被停用）→ 先說（之後按鈕也會擋）。
    太多人時一張列最近的 MAX_SHOWN 位，〔更早的 N 位〕翻到編號比 before 小的那些（每一位都按得到個別加回）。"""
    from .member_card import _card_reply
    if (err := family.who_can(conn, settings, ctx, COMMAND)) is not None:
        return err
    every = stale_rows(conn, ctx.group_id)
    rows = [r for r in every if before is None or r["member_id"] < before] or every   # 舊的翻頁按鈕那一頁空了 → 列全部
    if not rows:
        return with_action(settings, Reply([f"上次同行的家人朋友都已經加回或不再同行了；要加新的人請按〔{FAMILY_LABEL}〕"],
                                           {"command": COMMAND, "error": "none"}),
                           family_action(settings, ctx.group_id), "green")
    shown = rows[-MAX_SHOWN:]                      # 太多時列最近的（編號大的）
    names = [ledger.label(r) for r in shown]
    them = _them(names)
    lines = [f"上次有{'、'.join(names)}同行，這次也一起嗎？",
             f"按加回的人會負責{them}的帳款（幫{them}處理帳款，不代表替{them}付錢）"]
    for r in shown:
        al = entries.aliases_of(r)
        lines.append(f"・{ledger.label(r)}：{_setting(r)}" + (f"；別名：{'、'.join(al)}" if al else ""))
    older = len(rows) - len(shown)
    if older:
        lines.append(f"・還有更早的 {older} 位，按〔更早的 {older} 位〕看")
    ids = ",".join(str(r["member_id"]) for r in shown)
    actions = [(_fit(f"加回 {n}"), f"cmd={GO}&ms={r['member_id']}") for n, r in zip(names, shown)]
    if len(shown) > 1:
        actions.append((f"{_count_word(len(shown))}都同行", f"cmd={GO}&ms={ids}"))
    actions.append((NOT_COMING, f"cmd={NO}&ms={ids}"))
    if older:
        actions.append((f"更早的 {older} 位", f"cmd={SHOW}&b={shown[0]['member_id']}"))
    return _card_reply(settings, "👪 上次同行的家人朋友", lines, actions, "已加入記帳的人都能按；按的人會成為負責人",
                       {"command": COMMAND, "shown": [r["member_id"] for r in shown]}, "green")


# ---- 加回（按鈕與家人朋友頁共用）----

def _row(conn, gid: str, mid: int):
    return conn.execute("SELECT * FROM members WHERE group_id=? AND member_id=?", (gid, mid)).fetchone()


def _done_line(conn, row) -> str:
    """已經加回的人：「小宇已經加回了，由阿明負責」（沒有有效負責人 → 目前沒有人負責）。"""
    name = ledger.label(row)
    c = virtual.current_caretaker(conn, row)
    return f"{name}已經加回了，由{ledger.label(c)}負責" if c is not None else f"{name}已經加回了（目前沒有人負責）"


def readd(conn, settings: Settings, ctx: Ctx, ids: list[int], names: dict[int, str] | None = None) -> Reply:
    """把 ids（上一趟、還沒加回的人）加回這一趟，由按的人負責。照現況逐人重驗：
    不在這個群組／不是上一趟的家人朋友（names 給了＝家人朋友頁：名字也要對上）→ 跳過並說明；已作廢 → 已經不在名單；
    已經加回 → 不動（不換負責人）；名字被別人用了 → 跳過並說明。剩下的會讓啟用成員超過 12 人 → 整批不做。
    呼叫端持有交易。"""
    if (err := family.who_can(conn, settings, ctx, COMMAND)) is not None:
        return err
    gid = ctx.group_id
    me = ledger.member_by_user(conn, gid, ctx.user_id or "")
    skipped: list[str] = []
    name_taken = False
    done = 0                                        # 跳過的人裡「已經加回了」幾位（全是 → noop）
    todo: list = []
    batch: set[str] = set()
    for mid in dict.fromkeys(ids):
        row = _row(conn, gid, mid)
        want = names.get(mid) if names is not None else None
        if names is not None and (row is None or not virtual.is_virtual(row)
                                  or norm_name(row["nickname"] or "") != norm_name(want or "")):
            # 家人朋友頁：編號不是這個群組上次同行的人，或開頁後被改了名字
            if row is not None and virtual.is_void(row) and norm_name(row["nickname"] or "") == norm_name(want or ""):
                skipped.append(f"{want}已經不在名單上了（選過這次不同行，或已經另外加了同名的人）")
            else:
                skipped.append(f"{want}：對不上上次同行的人，沒有加回")
            continue
        if row is None or virtual.is_line(row):
            skipped.append("按鈕上有人不是上次同行的家人朋友，沒有加回")
            continue
        name = ledger.label(row)
        if virtual.is_void(row):
            skipped.append(f"{name}已經不在名單上了（選過這次不同行，或已經另外加了同名的人）")
            continue
        if row["registered"]:
            skipped.append(_done_line(conn, row))
            done += 1
            continue
        norm = norm_name(row["nickname"] or "")
        owner = _name_owner(conn, gid, norm)
        if owner is not None or norm in batch:
            whose = (f"「{name}」已經是 {ledger.label(owner)} 的別名" if owner is not None
                     and owner["nickname_norm"] != norm else f"名單上已經有{name}了")
            skipped.append(f"{name}：{whose}，沒有加回；要加請用〔{FAMILY_WORD}〕換個名字")
            name_taken = True
            continue
        batch.add(norm)
        todo.append(row)
    family_btn = family_action(settings, gid)
    if not todo:
        return with_action(settings, Reply(["\n".join(skipped) or "沒有要加回的人"],
                                           {"command": COMMAND, "error": "noop" if done == len(skipped) else "skipped"}),
                           [family_btn] if name_taken else [], "orange")
    n = ledger.active_count(conn, gid)
    if n + len(todo) > group_conf.MAX_MEMBERS:
        return family.full_reply(settings, n, len(todo), COMMAND)       # 整批不做（不做「加到滿為止」）
    before = roster_sets(conn, gid)
    old_entries = conn.execute("SELECT COUNT(*) FROM expenses WHERE group_id=? AND status='active'",
                               (gid,)).fetchone()[0]
    for row in todo:                                # 先全部設回已加入，別名衝突才看得到同一批的人
        norm = norm_name(row["nickname"] or "")
        _release_name(conn, gid, ctx.user_id or "", norm)                # 同名的未加入者先讓出名字（同新增核心）
        conn.execute("UPDATE members SET registered=1, active=1, nickname_norm=?, caretaker_id=?, settle_joint=0 "
                     "WHERE member_id=?", (norm, me["member_id"], row["member_id"]))
        ledger.audit(conn, gid, ctx.event_id, "member", ctx.user_id or "", None,
                     {"member_id": row["member_id"], "kind": virtual.VIRTUAL, "registered": 0,
                      "active": row["active"], "caretaker_id": row["caretaker_id"]},
                     {"member_id": row["member_id"], "kind": virtual.VIRTUAL, "registered": 1, "active": 1,
                      "caretaker_id": me["member_id"], "in_default": row["in_default"], "readd": True})
    lines_people: list[str] = []
    for row in todo:
        had = entries.aliases_of(row)
        _drop_taken_aliases(conn, ctx, _row(conn, gid, row["member_id"]))   # 被別人用掉的別名不帶
        fresh = _row(conn, gid, row["member_id"])
        kept = entries.aliases_of(fresh)
        lost = []
        for a in had:
            if a in kept:
                continue
            o = _name_owner(conn, gid, norm_name(a))
            lost.append(f"{a}（已經是 {ledger.label(o)} 的名字或別名）" if o is not None else a)
        line = f"{ledger.label(fresh)}：{_setting(fresh)}"
        if kept:
            line += f"；別名：{'、'.join(kept)}"
        if lost:
            line += f"；沒帶回的別名：{'、'.join(lost)}"
        lines_people.append(line)
    ledger.bump_version(conn, gid)
    ch = roster_changed(conn, settings, ctx, before, roster_sets(conn, gid))
    people = [(r["member_id"], ledger.label(r)) for r in todo]
    who = "、".join(n for _, n in people)
    them = _them([n for _, n in people])
    head = [f"✅ {who}已加回，由你負責（幫{them}處理帳款，不代表替{them}付錢）", *lines_people, *skipped]
    named = None if any(r["in_default"] for r in todo) else "「全部分」的名單不變"
    result = {"command": COMMAND, "readded": [m for m, _ in people],
              "skipped": len(skipped), "in_default": [int(r["in_default"]) for r in todo]}
    return family.people_reply(conn, settings, ctx, head, people, ch, old_entries, named,
                               [family_btn] if name_taken else [], result)


# ---- 〔這次都不同行（之後不再問）〕----

def decline(conn, settings: Settings, ctx: Ctx, ids: list[int]) -> Reply:
    """卡上還沒加回的那些人作廢（virtual.void，寫 audit）：之後加入卡、名單卡不再問。已經加回的不動。"""
    if (err := family.who_can(conn, settings, ctx, COMMAND)) is not None:
        return err
    gid = ctx.group_id
    gone, other = [], []
    for mid in dict.fromkeys(ids):
        row = _row(conn, gid, mid)
        if row is None or virtual.is_line(row):
            continue
        name = ledger.label(row)
        if virtual.is_void(row):
            other.append(f"{name}已經不在名單上了")
        elif row["registered"]:
            other.append(_done_line(conn, row) + "（沒有動）")
        else:
            virtual.void(conn, mid)
            ledger.audit(conn, gid, ctx.event_id, "member", ctx.user_id or "", None,
                         {"member_id": mid, "kind": virtual.VIRTUAL, "registered": 0},
                         {"member_id": mid, "kind": virtual.VOID, "declined": True})
            gone.append(name)
    family_btn = family_action(settings, gid)
    if not gone:
        return with_action(settings, Reply(["\n".join(other) or "沒有要處理的人"],
                                           {"command": COMMAND, "error": "noop"}), [family_btn], "green")
    ledger.bump_version(conn, gid)
    lines = [f"好，這次不加回{'、'.join(gone)}。之後要再加，用〔{FAMILY_WORD}〕重新加就好", *other]
    return with_action(settings, Reply(["\n".join(lines)], {"command": COMMAND, "declined": True,
                                                            "members": [m for m in ids]}),
                       [family_btn], "green")
