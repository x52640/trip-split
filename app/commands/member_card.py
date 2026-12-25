"""成員卡、負責人、成員改名（virtual-members §5.7、§5.10、§5.13；VM-05）。

- 成員卡：`@我 成員 奶奶`、名單卡上那一列（cmd=vm_card）、新增成功回覆的〔奶奶的設定〕。按鈕依開卡的人的權限列。
- 「沒有人負責」小卡（with_unowned）：有人看結算、名單、成員卡時，有沒人負責的家人朋友就多一張〔我來負責奶奶的帳〕。
- 按鈕都不是題目（不放 pending_choices，沒有期限、不會被新題目作廢）：自己帶成員編號，會改資料的再帶旅程記號
  （delivery.stamp_trip 補 tr，router 比對），按下時照資料庫現況與權限重驗。
  cmd=vm_take（我來負責）、vm_drop（不再負責；ok=1＝確認、c＝確認卡出卡時的負責人）、vm_default（切換全部分；v＝切成 0/1）、
  vm_back（把○○算回去；ms＝成員編號清單）、vm_void（這個人建錯了；ok=1＝確認）、vm_rename（改名字／別名的打字說明）、
  vm_entries（用到他的帳）、vm_card（開成員卡）。
- `成員改名 舊 新`：負責人或管理員；只能改代加入的人。

對使用者不說「虛擬成員」「代加入」（§5.0），也不用「她／他」猜性別：寫名字本身，多人寫「他們」。
"""

from __future__ import annotations

import json
import re

from .. import currency, entries, group_conf, joint, ledger, settle, virtual
from .. import format as fmt
from ..config import Settings
from ..context import Ctx, Reply
from ..entries import Roster
from ..text_parser import PLACEHOLDER, norm_name, normalize

from . import joint_settle
from .common import _is_admin, _sender_ok
from .members import (NAMED_ONLY, family_action, _bad_nickname, _name_owner, confirmed_line, confirmed_reply,
                      join_action_pair, join_web_action, over_limit, roster_action, roster_changed, roster_sets,
                      with_action)
from .settle_fx import compute

CARD, TAKE, DROP, DEFAULT, BACK, VOID, RENAME, ENTRIES = (
    "vm_card", "vm_take", "vm_drop", "vm_default", "vm_back", "vm_void", "vm_rename", "vm_entries")
TRIP_CMDS = (TAKE, DROP, DEFAULT, BACK, VOID)        # 會改這一趟的資料：帶旅程記號
RENAME_FORMAT = "成員改名 奶奶 阿嬤"
RENAME_RE = re.compile(r"成員改名\s*(.*)", re.S)
CARD_RE = re.compile(r"成員\s+(\S.*)", re.S)        # 成員 奶奶（「成員停用／啟用」「成員改名」沒有空白，不會對到）
ONE_MORE_LABEL = "👪 再加一個人"
STALE = "這顆按鈕已經失效了"
MAX_TAKE_BUTTONS = 6
MAX_LISTED = 10                                       # 建錯了但還有帳：最多列幾筆
MAX_MORE_SEQS = 15                                    # 〔查看這幾筆〕列不完：最後一行最多列幾個編號


def _fit(text: str, fallback: str) -> str:
    """按鈕字最多 20 字：放得下用 text，否則用 fallback（再放不下就截斷）。"""
    return text if len(text) <= 20 else fallback[:20]


def _pb(label: str, data: str) -> tuple[str, str]:
    return label, data


def _row(conn, gid: str, mid: int):
    return conn.execute("SELECT * FROM members WHERE group_id=? AND member_id=?", (gid, mid)).fetchone()


def _current(row) -> bool:
    """這一趟名單上的人（已登記、不是作廢列）。"""
    return row is not None and bool(row["registered"]) and not virtual.is_void(row)


def _me(conn, ctx: Ctx):
    return ledger.member_by_user(conn, ctx.group_id, ctx.user_id or "")


def is_caretaker(conn, ctx: Ctx, row) -> bool:
    """發話者是 row（代加入的人）現在有效的負責人。"""
    me = _me(conn, ctx)
    return (me is not None and virtual.is_virtual(row) and row["caretaker_id"] == me["member_id"]
            and virtual.valid_caretaker(conn, ctx.group_id, me["member_id"]))


def can_manage(conn, settings: Settings, ctx: Ctx, row) -> bool:
    """改名字、別名、撤銷、放手（§5.10 權限表）：代加入的人 → 負責人或管理員；沒有人負責時只剩管理員。"""
    return virtual.is_virtual(row) and (_is_admin(settings, ctx) or is_caretaker(conn, ctx, row))


def can_toggle(conn, settings: Settings, ctx: Ctx, row) -> bool:
    """進／出「全部分」：代加入的人 → 負責人或管理員；真人 → 本人或管理員。"""
    if virtual.is_virtual(row):
        return can_manage(conn, settings, ctx, row)
    if not virtual.is_line(row):
        return False
    me = _me(conn, ctx)
    return _is_admin(settings, ctx) or (me is not None and me["member_id"] == row["member_id"]
                                        and bool(me["registered"]) and bool(me["active"]))


def title_of(conn, row) -> str:
    """「奶奶（阿明負責）」／「奶奶（沒有人負責）」；真人只有名字。"""
    name = ledger.label(row)
    if not virtual.is_virtual(row):
        return name
    c = virtual.current_caretaker(conn, row)
    return f"{name}（{ledger.label(c)}負責）" if c is not None else f"{name}（沒有人負責）"


def used_seqs(conn, gid: str, mid: int) -> list[tuple[int, str]]:
    """還沒刪除、用到這個人的帳（付款人或分攤者；消費與還款都算）：[(#編號, 說明)]。"""
    rows = conn.execute(
        "SELECT e.seq_no, e.kind, e.description, e.merchant FROM expenses e WHERE e.group_id=? AND e.status='active' "
        "AND (e.payer_member_id=? OR EXISTS (SELECT 1 FROM expense_shares s WHERE s.expense_id=e.expense_id "
        "AND s.member_id=?)) ORDER BY e.seq_no", (gid, mid, mid)).fetchall()
    return [(r["seq_no"], "還款" if r["kind"] == "repayment" else (r["description"] or r["merchant"] or "—"))
            for r in rows]


def _pending_count(conn, gid: str, mid: int) -> int:
    """用到這個人、還在待確認（needs_review）的帳數：正式結算不算它們（_balance 看不到）。"""
    return conn.execute(
        "SELECT COUNT(*) FROM expenses e WHERE e.group_id=? AND e.status='active' AND e.needs_review=1 "
        "AND (e.payer_member_id=? OR EXISTS (SELECT 1 FROM expense_shares s WHERE s.expense_id=e.expense_id "
        "AND s.member_id=?))", (gid, mid, mid)).fetchone()[0]


def _entries_line(seqs: list, money: list[str], pending: int) -> str:
    """「3 筆帳，應收 MYR 16.00」；有待確認的另外寫「（N 筆待確認，還沒算進結算）」，全部都待確認時不說「不用收付」。"""
    if not seqs:
        return "還沒有帳"
    note = f"（{pending} 筆待確認，還沒算進結算）" if pending else ""
    if pending >= len(seqs):
        return f"{len(seqs)} 筆帳{note}"
    return f"{len(seqs)} 筆帳，{'、'.join(money) or '不用收付'}{note}"


def _balance(conn, settings: Settings, gid: str, mid: int) -> list[str]:
    """還要收付多少，跟「結算」同一個計算（照群組設定的結算幣別）：「應收 MYR 16.00」…；0 → []。
    一起結算的人照個人淨額列（卡上另有一行寫跟誰一起算），台幣不到 1 元不列。"""
    derivs, *_ = compute(conn, settings, gid, ledger.settle_expenses(conn, gid))
    units = joint.units(conn, gid)
    amount = settle.person_due if mid in units else settle.unit_pay
    return [f"{'應收' if net > 0 else '應付'} {currency.format_money(d.currency, abs(net))}"
            for d in derivs if (net := amount(d, units, mid))]


def _toggle_button(conn, row) -> tuple[str, str]:
    """〔全部分不算奶奶（之後改由 4 人分）〕／〔全部分算奶奶（之後改由 5 人分）〕：按鈕直接寫結果。"""
    name, mid = ledger.label(row), row["member_id"]
    n = len(ledger.default_ids(conn, row["group_id"]))
    if row["active"]:
        n += -1 if row["in_default"] else 1
    word = "不算" if row["in_default"] else "算"
    after = f"之後改由 {n} 人分" if n >= 1 else "之後沒有人算進全部分"
    return (_fit(f"全部分{word}{name}（{after}）", after if n >= 1 else f"全部分{word}{name}"),
            f"cmd={DEFAULT}&m={mid}&v={0 if row['in_default'] else 1}")


RENAME_LABEL = "改名字／別名"


def _rename_button(settings: Settings, ctx: Ctx, mid: int):
    """〔改名字／別名〕：有 LIFF → 開家人朋友頁那個人的設定（VM-06）；沒有 → postback 回打字格式。"""
    from .members import family_web_action
    return family_web_action(settings, ctx.group_id, mid, RENAME_LABEL) or _pb(RENAME_LABEL, f"cmd={RENAME}&m={mid}")


def _settings_button(name: str, mid: int) -> tuple[str, str]:
    return _fit(f"{name}的設定", "成員設定"), f"cmd={CARD}&m={mid}"


# ---- 成員卡 ----

def card(conn, settings: Settings, ctx: Ctx, row) -> Reply:
    """成員卡（§5.10 第一期）：標題、帳數與應收付、全部分算不算、依權限的按鈕。"""
    name, mid = ledger.label(row), row["member_id"]
    title = title_of(conn, row) + ("" if row["active"] else "（停用）")
    seqs = used_seqs(conn, ctx.group_id, mid)
    money = _balance(conn, settings, ctx.group_id, mid)
    lines = [_entries_line(seqs, money, _pending_count(conn, ctx.group_id, mid)),
             f"全部分：{'算' if row['in_default'] else '不算'}{name}"]
    if aliases := entries.aliases_of(row):
        lines.append(f"別名：{'、'.join(aliases)}")
    if together := joint_settle.card_line(conn, ctx, row):
        lines.insert(1, together)
    actions: list[tuple[str, str]] = joint_settle.card_buttons(conn, settings, ctx, row)     # 一起結算（§5.4）放最前面
    note = None
    if virtual.is_virtual(row):
        if can_manage(conn, settings, ctx, row):
            actions += [_rename_button(settings, ctx, mid), _toggle_button(conn, row)]
            if virtual.current_caretaker(conn, row) is not None:
                actions.append(_pb(_fit(f"不再負責{name}", "不再負責"), f"cmd={DROP}&m={mid}"))
            actions.append(_pb("這個人建錯了", f"cmd={VOID}&m={mid}"))
        else:
            c = virtual.current_caretaker(conn, row)
            note = (f"只有{ledger.label(c)}或管理員可以改{name}的設定" if c is not None
                    else f"{name}目前沒有人負責，改設定只剩管理員能做")
    elif can_toggle(conn, settings, ctx, row):
        actions += [_toggle_button(conn, row)]
    else:
        note = f"只有{name}本人或管理員可以切換"
    result = {"command": "member_card", "member_id": mid}
    reply = _card_reply(settings, title, lines, actions, note, result)
    return with_unowned(conn, settings, ctx, reply, first=mid)


def _card_reply(settings: Settings, title: str, lines: list[str], actions: list,
                note: str | None, result: dict, accent: str = "dark") -> Reply:
    from .. import flex
    acts = [a if isinstance(a, dict) else flex.postback_action(a[0], a[1], f"（{a[0]}）") for a in actions]
    text = "\n".join([title, *lines, *([note] if note else [])])
    reply = Reply([text], result)
    if settings.settle_flex:
        color = {"green": flex.GREEN, "orange": flex.ORANGE}.get(accent, flex.DARK)
        if (msg := flex.action_card(title, lines, acts, note, accent=color, primary=0)) is not None:
            reply.messages = [msg]
            return reply
    reply.quick = acts or None
    return reply


def card_by_name(conn, settings: Settings, ctx: Ctx, target: str, fallback_list: bool = False) -> Reply:
    """`成員 奶奶`（名字、別名或 @某人）→ 成員卡。找不到：fallback_list（模型給的名字）→ 名單卡；否則說明。"""
    if not _sender_ok(conn, settings, ctx):
        return Reply([entries.NOT_REGISTERED], {"error": "not_registered"})
    target = normalize(target)
    roster = Roster(conn, ctx.group_id)
    row = None
    if m := PLACEHOLDER.fullmatch(target):
        idx = int(m[1])
        uid = ctx.mentions[idx] if idx < len(ctx.mentions) else None
        row = roster.by_user.get(uid) if uid else None
    elif target:
        row = roster.by_name.get(norm_name(target))
    if not _current(row):
        if fallback_list:
            from .members import list_members
            return list_members(conn, settings, ctx)
        return Reply([f"找不到成員「{target}」；@我 成員 看名單"], {"command": "member_card", "error": "member"})
    return card(conn, settings, ctx, row)


def card_press(conn, settings: Settings, ctx: Ctx, mid: int) -> Reply:
    """cmd=vm_card：名單卡那一列、〔奶奶的設定〕。"""
    if not _sender_ok(conn, settings, ctx):
        return Reply([entries.NOT_REGISTERED], {"command": "member_card", "error": "not_registered"})
    row = _row(conn, ctx.group_id, mid)
    if not _current(row):
        return Reply([f"{STALE}（這個人已經不在名單上）"], {"command": "member_card", "error": "stale"})
    return card(conn, settings, ctx, row)


# ---- 「沒有人負責」小卡 ----

def unowned_reply(conn, settings: Settings, ctx: Ctx, first: int | None = None) -> Reply | None:
    """「奶奶目前沒有人負責。〔我來負責奶奶的帳〕」（第一期只有這一顆）；沒有這種人 → None。
    first：優先排第一的成員編號（成員卡正在看的那位；按鈕最多 MAX_TAKE_BUTTONS 顆，排後面的會被截掉）。"""
    rows = virtual.unowned(conn, ctx.group_id)
    if not rows:
        return None
    if first is not None:
        rows = sorted(rows, key=lambda r: r["member_id"] != first)        # 穩定排序：其他人維持原順序
    names = [ledger.label(r) for r in rows]
    them = names[0] if len(names) == 1 else "他們"
    title = f"{'、'.join(names)}目前沒有人負責。"
    lines = [f"按下面的按鈕就由你負責（幫{them}處理帳款，不代表替{them}付錢）"]
    actions = [_pb(_fit(f"我來負責{n}的帳", f"我來負責{n}"), f"cmd={TAKE}&m={r['member_id']}")
               for n, r in zip(names, rows)][:MAX_TAKE_BUTTONS]
    return _card_reply(settings, title, lines, actions, None, {"command": "unowned",
                                                               "members": [r["member_id"] for r in rows]})


def with_unowned(conn, settings: Settings, ctx: Ctx, reply: Reply, first: int | None = None) -> Reply:
    """回覆後面接「沒有人負責」小卡（不主動發訊息，只在有人看結算、名單、成員卡時附上）。原本的回覆不變：
    卡片模式多一則訊息（已滿 5 則就不加）；純文字模式文字接在後面、按鈕排在 quick reply 最前面。"""
    extra = unowned_reply(conn, settings, ctx, first)
    if extra is None:
        return reply
    reply.result["unowned"] = extra.result["members"]
    if extra.messages:
        msgs = list(reply.messages) if reply.messages else \
            [{"type": "text", "text": t} for t in fmt.pack(reply.texts)]
        if len(msgs) < fmt.MAX_MESSAGES:
            reply.messages = [*msgs, *extra.messages]
            reply.texts = [*reply.texts, *extra.texts]
        return reply
    reply.texts = [*reply.texts, *extra.texts]
    reply.quick = [*(extra.quick or []), *(reply.quick or [])][:13]
    return reply


# ---- 我來負責／不再負責 ----

def _stale(cmd: str, why: str = "") -> Reply:
    return Reply([STALE + (f"（{why}）" if why else "")], {"command": cmd, "error": "stale"})


def _virtual_target(conn, ctx: Ctx, mid: int, cmd: str):
    """按鈕上的對象還是這一趟名單上的家人朋友 → (row, None)；不是 → (None, 失效回覆)。"""
    row = _row(conn, ctx.group_id, mid)
    if row is None or not virtual.is_virtual(row) or not row["registered"]:
        return None, _stale(cmd, "這個人已經不在名單上")
    return row, None


def _set_caretaker(conn, ctx: Ctx, row, caretaker_id: int | None) -> None:
    joint.touch_caretakers(conn, ctx.group_id, [row])          # 原本跟著舊負責人一起結算 → 那組的內容變了
    conn.execute("UPDATE members SET caretaker_id=?, settle_joint=0 WHERE member_id=?",
                 (caretaker_id, row["member_id"]))
    ledger.audit(conn, ctx.group_id, ctx.event_id, "member", ctx.user_id or "", None,
                 {"member_id": row["member_id"], "caretaker_id": row["caretaker_id"],
                  "settle_joint": row["settle_joint"]},
                 {"member_id": row["member_id"], "caretaker_id": caretaker_id, "settle_joint": 0})
    ledger.bump_version(conn, ctx.group_id)


def take(conn, settings: Settings, ctx: Ctx, mid: int) -> Reply:
    """〔我來負責奶奶的帳〕：任何已登記啟用的真人；第一個按的人接手（照現況重驗：對象還在、仍沒人負責）。"""
    row, err = _virtual_target(conn, ctx, mid, TAKE)
    if err is not None:
        return err
    name = ledger.label(row)
    me = _me(conn, ctx)
    if me is None or not me["registered"]:
        action = join_web_action(settings, ctx.group_id) or join_action_pair()
        return with_action(settings, Reply([f"先加入記帳才能負責{name}的帳"], {"command": TAKE,
                                                                             "error": "not_registered"}),
                           action, "orange")
    if not me["active"]:
        return Reply([f"你（{ledger.label(me)}）被管理員停用了，不能負責別人的帳"], {"command": TAKE, "error": "inactive"})
    current = virtual.current_caretaker(conn, row)
    if current is not None and current["member_id"] == me["member_id"]:
        return Reply([f"你已經在負責{name}的帳了"], {"command": TAKE, "noop": True})
    if current is not None:
        return Reply([f"{name}已經由 {ledger.label(current)} 負責了"], {"command": TAKE, "error": "taken"})
    _set_caretaker(conn, ctx, row, me["member_id"])
    text = (f"✅ {name}之後由你（{ledger.label(me)}）負責\n"
            f"負責＝幫{name}處理帳款（登記還款、改名字），不代表替{name}付錢")
    return with_action(settings, Reply([text], {"command": TAKE, "member_id": mid}),
                       [_settings_button(name, mid)], "green")


def drop(conn, settings: Settings, ctx: Ctx, mid: int, ok: bool = False, was: int | None = None) -> Reply:
    """〔不再負責奶奶〕：負責人或管理員；確認一次 → 解除 → 出「沒有人負責」小卡。
    確認鈕帶出卡當下的負責人（c），按下時負責人已經換了就不動。"""
    row, err = _virtual_target(conn, ctx, mid, DROP)
    if err is not None:
        return err
    name = ledger.label(row)
    current = virtual.current_caretaker(conn, row)
    if current is None:
        return with_unowned(conn, settings, ctx, Reply([f"{name}現在沒有人負責"], {"command": DROP, "noop": True}))
    if not can_manage(conn, settings, ctx, row):
        return Reply([f"只有負責{name}的人（{ledger.label(current)}）或管理員可以按"],
                     {"command": DROP, "error": "forbidden"})
    if not ok:
        label = _fit(f"確定不再負責{name}", "確定不再負責")
        return _card_reply(settings, f"不再負責{name}？", [f"放手後{name}暫時沒有人負責"],
                           [_pb(label, f"cmd={DROP}&m={mid}&c={current['member_id']}&ok=1")],
                           "不放手就不用按", {"command": DROP, "confirm": True}, "orange")
    if was != current["member_id"]:
        return Reply([f"負責{name}的人已經換了，這顆按鈕失效了；要放手請重新打開：@我 成員 {name}"],
                     {"command": DROP, "error": "stale"})
    _set_caretaker(conn, ctx, row, None)
    reply = Reply([f"✅ {ledger.label(current)}不再負責{name}；{name}暫時沒有人負責"], {"command": DROP,
                                                                                    "member_id": mid})
    return with_unowned(conn, settings, ctx, reply)


# ---- 切換全部分／算回去 ----

def _change(conn, settings: Settings, ctx: Ctx, head: str, before, ch, back: list[int], result: dict) -> Reply:
    """名單變動後的回覆（名單變動表 §5.5）：完整的新名單；剩 1／0 人 → 說明＋〔👪 再加一個人〕
    （切出全部分造成的再附〔把○○算回去〕）；未確認時照舊提示；剛好自動確認 → ＋開始使用卡。"""
    gid = ctx.group_id
    names = ledger.all_names(conn, gid)
    after = roster_sets(conn, gid)
    lines, actions = [head], []
    if ch.kind == "low":
        lines += ch.lines
        actions.append(family_action(settings, gid, label=ONE_MORE_LABEL))
        if back:
            who = "、".join(names[m] for m in back)
            actions.append(_pb(_fit(f"把{who}算回去", "算回去"), f"cmd={BACK}&ms={','.join(map(str, back))}"))
    elif ch.auto is not None:
        lines.append(confirmed_line(ch.auto, auto=True))
    else:
        order = sorted(after.default)
        lines += ch.lines or [f"之後「全部分」是這 {len(order)} 人：{'、'.join(names[i] for i in order)}"]
        if not ch.confirmed and ch.count >= group_conf.MIN_MEMBERS:
            if ch.count < ch.expected:
                lines.append(f"目前 {ch.count}／{ch.expected} 人，還有 {ch.expected - ch.count} 人沒加入；"
                             "人到齊會自動確認名單")
            elif ch.count > ch.expected:
                if act := roster_action(ch.count, ch.expected, over=over_limit(conn, gid)):
                    lines.append(f"人數設定是 {ch.expected} 人；管理員按下面的按鈕改成 {ch.count} 人並確認名單")
                    actions.append(act)
                else:                                   # 啟用成員超過上限：名單不能確認，按鈕按了也會被拒
                    lines.append(f"人數設定是 {ch.expected} 人；最多 {group_conf.MAX_MEMBERS} 人，"
                                 "請管理員先停用不一起分帳的成員（成員停用 暱稱）")
    reply = with_action(settings, Reply(["\n".join(lines)], result), actions, "green")
    if ch.auto is None:
        return reply
    out = confirmed_reply(settings, ctx, reply)
    if reply.quick:
        out.quick = [*reply.quick, *(out.quick or [])][:13]
    return out


def _write_default(conn, ctx: Ctx, row, value: int) -> None:
    conn.execute("UPDATE members SET in_default=? WHERE member_id=?", (value, row["member_id"]))
    ledger.audit(conn, ctx.group_id, ctx.event_id, "member", ctx.user_id or "", None,
                 {"member_id": row["member_id"], "in_default": row["in_default"]},
                 {"member_id": row["member_id"], "in_default": value})


def _forbidden_toggle(row) -> str:
    name = ledger.label(row)
    return (f"只有負責{name}的人或管理員可以切換" if virtual.is_virtual(row)
            else f"只有{name}本人或管理員可以切換")


def toggle(conn, settings: Settings, ctx: Ctx, mid: int, value: int) -> Reply:
    """〔全部分不算奶奶（之後改由 4 人分）〕／〔全部分算…〕：照現況與權限重驗；按完回完整的新名單。"""
    row = _row(conn, ctx.group_id, mid)
    if not _current(row):
        return _stale(DEFAULT, "這個人已經不在名單上")
    name = ledger.label(row)
    if not can_toggle(conn, settings, ctx, row):
        return Reply([_forbidden_toggle(row)], {"command": DEFAULT, "error": "forbidden"})
    if row["in_default"] == value:
        return Reply([f"{name}本來就{'算進' if value else '不算進'}全部分"], {"command": DEFAULT, "noop": True})
    gid = ctx.group_id
    default = ledger.default_ids(conn, gid)
    if value and row["active"] and len(default) + 1 > group_conf.MAX_MEMBERS:
        return Reply([f"「全部分」已經有 {len(default)} 人，最多 {group_conf.MAX_MEMBERS} 人，不能再把{name}算進去"],
                     {"command": DEFAULT, "error": "roster_full"})
    before = roster_sets(conn, gid)
    _write_default(conn, ctx, row, value)
    ledger.bump_version(conn, gid)
    ch = roster_changed(conn, settings, ctx, before, roster_sets(conn, gid))
    head = f"✅ {name}之後算進全部分" if value else f"✅ {name}之後不算進全部分（{NAMED_ONLY}）"
    return _change(conn, settings, ctx, head, before, ch, [] if value else [mid],
                   {"command": DEFAULT, "member_id": mid, "in_default": value})


def back(conn, settings: Settings, ctx: Ctx, ids: list[int]) -> Reply:
    """〔把小宇、小安算回去〕：按的人要對每一位都有權限，否則整顆不做；已經算回去的略過。"""
    gid = ctx.group_id
    rows = [_row(conn, gid, m) for m in ids]
    if not rows or any(not _current(r) for r in rows):
        return _stale(BACK, "有人已經不在名單上")
    names = "、".join(ledger.label(r) for r in rows)
    if not all(can_toggle(conn, settings, ctx, r) for r in rows):
        bad = [ledger.label(r) for r in rows if not can_toggle(conn, settings, ctx, r)]
        return Reply([f"你不能切換{'、'.join(bad)}；按鈕上的人這次都沒有改（{names}）"],
                     {"command": BACK, "error": "forbidden"})
    todo = [r for r in rows if not r["in_default"]]
    if not todo:
        return Reply([f"{names}已經算進全部分了"], {"command": BACK, "noop": True})
    default = ledger.default_ids(conn, gid)
    if len(default) + sum(1 for r in todo if r["active"]) > group_conf.MAX_MEMBERS:
        return Reply([f"「全部分」最多 {group_conf.MAX_MEMBERS} 人，{names}這次都沒有算回去"],
                     {"command": BACK, "error": "roster_full"})
    before = roster_sets(conn, gid)
    for r in todo:
        _write_default(conn, ctx, r, 1)
    ledger.bump_version(conn, gid)
    ch = roster_changed(conn, settings, ctx, before, roster_sets(conn, gid))
    return _change(conn, settings, ctx, f"✅ {'、'.join(ledger.label(r) for r in todo)}之後算進全部分", before, ch, [],
                   {"command": BACK, "members": [r["member_id"] for r in todo]})


# ---- 這個人建錯了 ----

def void_press(conn, settings: Settings, ctx: Ctx, mid: int, ok: bool = False) -> Reply:
    """〔這個人建錯了〕：負責人或管理員。沒有任何未刪除的帳用到他 → 確認後作廢（名字讓出、從名單消失、編號不重用）；
    還有帳 → 列出哪幾筆＋〔查看這幾筆〕，說明先改或刪。"""
    row = _row(conn, ctx.group_id, mid)
    if row is not None and virtual.is_void(row):
        return Reply([f"{ledger.label(row)}已經撤銷了"], {"command": VOID, "error": "stale"})
    row, err = _virtual_target(conn, ctx, mid, VOID)
    if err is not None:
        return err
    name = ledger.label(row)
    if not can_manage(conn, settings, ctx, row):
        return Reply([f"只有負責{name}的人或管理員可以撤銷{name}"], {"command": VOID, "error": "forbidden"})
    seqs = used_seqs(conn, ctx.group_id, mid)
    if seqs:
        shown = "、".join(f"#{s} {d}" for s, d in seqs[:MAX_LISTED]) + (f" 等 {len(seqs)} 筆" if len(seqs) > MAX_LISTED
                                                                         else "")
        text = (f"{name}還有 {len(seqs)} 筆帳用到，不能撤銷：{shown}\n"
                f"請先把這幾筆改成對的人（改付款人／分攤者）或刪掉，再按一次〔這個人建錯了〕")
        return with_action(settings, Reply([text], {"command": VOID, "error": "has_entries",
                                                   "seqs": [s for s, _ in seqs]}),
                           [_pb("查看這幾筆", f"cmd={ENTRIES}&m={mid}")], "orange")
    if not ok:
        return _card_reply(settings, f"{name}是建錯的？", [f"撤銷後{name}會從名單消失，名字可以再用（沒有任何帳用到{name}）"],
                           [_pb("確定撤銷", f"cmd={VOID}&m={mid}&ok=1")], "不撤銷就不用按",
                           {"command": VOID, "confirm": True}, "orange")
    gid = ctx.group_id
    before = roster_sets(conn, gid)
    virtual.void(conn, mid)
    ledger.audit(conn, gid, ctx.event_id, "member", ctx.user_id or "", None,
                 {"member_id": mid, "kind": virtual.VIRTUAL, "registered": 1},
                 {"member_id": mid, "kind": virtual.VOID})
    ledger.bump_version(conn, gid)
    ch = roster_changed(conn, settings, ctx, before, roster_sets(conn, gid))
    return _change(conn, settings, ctx, f"✅ 已撤銷{name}，名字可以再用", before, ch, [],
                   {"command": VOID, "member_id": mid})


def entries_view(conn, settings: Settings, ctx: Ctx, mid: int) -> Reply:
    """〔查看這幾筆〕：用到這個人、還沒刪除的帳（唯讀）。"""
    if not _sender_ok(conn, settings, ctx):
        return Reply([entries.NOT_REGISTERED], {"command": ENTRIES, "error": "not_registered"})
    row = _row(conn, ctx.group_id, mid)
    if row is None:
        return _stale(ENTRIES)
    from .. import flex
    seqs = {s for s, _ in used_seqs(conn, ctx.group_id, mid)}
    rows = sorted((r for r in ledger.list_expenses(conn, ctx.group_id) if r["seq_no"] in seqs),
                  key=lambda r: (r["occurred_on"], r["seq_no"]))
    heading = f"用到{ledger.label(row)}的帳"
    # 沒有分頁指令（明細的「下一頁」查的是整個群組）：列不完就在最後寫出沒列到的帳的編號
    text = fmt.details(rows, heading, 1, None)
    if more := _more_line(rows[fmt.PAGE_SIZE:]):
        text += "\n" + more
    reply = Reply([text], {"command": ENTRIES, "count": len(rows)})
    if settings.settle_flex and rows:
        shown = rows[:flex.DETAIL_PAGE_ROWS]
        if (msg := flex.details_message(shown, heading, 1, fmt.detail_totals(rows),
                                        _more_line(rows[flex.DETAIL_PAGE_ROWS:]), None, 1)) is not None:
            reply.messages = [msg]
    return reply


def _more_line(rest: list) -> str | None:
    """列不完的帳：「還有 3 筆：#41、#45、#52」（太多就截斷加「…」）；沒有 → None。"""
    if not rest:
        return None
    nums = "、".join(f"#{r['seq_no']}" for r in rest[:MAX_MORE_SEQS])
    return f"還有 {len(rest)} 筆：{nums}" + ("…" if len(rest) > MAX_MORE_SEQS else "")


# ---- 改名字／別名 ----

def rename_hint(conn, settings: Settings, ctx: Ctx, mid: int) -> Reply:
    """〔改名字／別名〕的 postback（沒有 LIFF；或有 LIFF 時舊卡片上的）：已填好舊名字的打字格式＋三句說明。唯讀。"""
    row = _row(conn, ctx.group_id, mid)
    if not _current(row):
        return _stale(RENAME, "這個人已經不在名單上")
    name = ledger.label(row)
    text = "\n".join([f"✏️ 改{name}的名字或別名，請打：",
                      f"@我 成員改名 {name} 新名字", f"@我 別名 {name} 阿嬤",
                      "・改名字：舊帳也會顯示新名字",
                      f"・加別名：兩種叫法都找得到{name}",
                      "・某一筆記錯人：改那一筆的付款人／分攤者"])
    reply = Reply([text], {"command": RENAME, "member_id": mid})
    from .members import family_web_action
    if virtual.is_virtual(row) and (act := family_web_action(settings, ctx.group_id, mid, RENAME_LABEL)) is not None:
        return with_action(settings, reply, act)          # 舊卡片的 postback：有 LIFF 時多一顆開網頁
    return reply


def name_taken_by(conn, ctx: Ctx, row, new: str) -> str | None:
    """新名字被別人（暱稱或別名）用了 →「名單上已經有「X」了」／「「X」已經是 Y 的別名」；沒有 → None。"""
    norm = norm_name(new)
    owner = _name_owner(conn, ctx.group_id, norm)
    if owner is None or owner["member_id"] == row["member_id"]:
        return None
    return (f"名單上已經有「{ledger.label(owner)}」了" if owner["nickname_norm"] == norm
            else f"「{new}」已經是 {ledger.label(owner)} 的別名")


def write_rename(conn, ctx: Ctx, row, new: str) -> None:
    """改名（呼叫端已驗過名字規則與撞名）：新名字剛好是自己的別名 → 那個別名拿掉；同名的未登記列先讓出名字；audit。"""
    norm = norm_name(new)
    aliases = entries.aliases_of(row)
    keep = [a for a in aliases if norm_name(a) != norm]
    # 同名的未登記列（上一趟沒再加入的人）讓出名字。不排除操作者：被改名的人是已登記的家人朋友，本來就不會被選到；
    # 操作者若是上一趟的舊暱稱還沒重新加入的管理員，他那列也要讓出，否則 UPDATE 撞 UNIQUE（_release_name 會排除操作者）
    conn.execute("UPDATE members SET nickname_norm=NULL WHERE group_id=? AND nickname_norm=? AND registered=0 "
                 "AND member_id<>?", (ctx.group_id, norm, row["member_id"]))
    conn.execute("UPDATE members SET nickname=?, nickname_norm=?, aliases=? WHERE member_id=?",
                 (new, norm, json.dumps(keep, ensure_ascii=False), row["member_id"]))
    ledger.audit(conn, ctx.group_id, ctx.event_id, "member", ctx.user_id or "", None,
                 {"member_id": row["member_id"], "nickname": row["nickname"], "aliases": aliases},
                 {"member_id": row["member_id"], "nickname": new, "aliases": keep})
    ledger.bump_version(conn, ctx.group_id)


def rename(conn, settings: Settings, ctx: Ctx, args: str) -> Reply:
    """`成員改名 奶奶 阿嬤`：負責人或管理員；只能改代加入的人（真人請本人打「我是 新名字」）。
    新名字照代加入的名字規則；剛好是自己的別名 → 那個別名拿掉（變成名字）。回覆寫出舊名與新名。"""
    usage = f"格式：@我 {RENAME_FORMAT}（舊名字 新名字）"
    if not _sender_ok(conn, settings, ctx):
        return Reply([entries.NOT_REGISTERED], {"command": "rename", "error": "not_registered"})
    words = normalize(args or "").split()
    if len(words) != 2:
        return Reply([usage], {"command": "rename", "error": "format"})
    old, new = words
    roster = Roster(conn, ctx.group_id)
    row = roster.by_name.get(norm_name(old))
    if not _current(row):
        return Reply([f"找不到成員「{old}」；{usage}"], {"command": "rename", "error": "member"})
    name = ledger.label(row)
    if not virtual.is_virtual(row):
        return Reply([f"{name}是自己加入記帳的，名字請本人打：@我 我是 新名字"], {"command": "rename", "error": "line"})
    if not can_manage(conn, settings, ctx, row):
        return Reply([f"只有負責{name}的人或管理員可以改{name}的名字"], {"command": "rename", "error": "forbidden"})
    if err := _bad_nickname(new):
        return Reply([f"「{new}」不能用：{err.replace('暱稱', '名字')}"], {"command": "rename", "error": "name"})
    if new == row["nickname"]:
        return Reply([f"{name}的名字本來就是 {new}"], {"command": "rename", "noop": True})
    if (whose := name_taken_by(conn, ctx, row, new)) is not None:
        return Reply([f"{whose}，請換一個名字"], {"command": "rename", "error": "name_taken"})
    write_rename(conn, ctx, row, new)
    return Reply([f"✅ 已改名：{name} → {new}（舊帳也會顯示新名字）"], {"command": "rename",
                                                                     "member_id": row["member_id"]})
