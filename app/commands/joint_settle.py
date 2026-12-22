"""一起結算的設定流程（joint-settlement §5.4；JS-02）：同一個錢包的人（夫妻、帶小孩或長輩）結算時合成一筆轉帳。

- 打字「一起結算」「分開算」、結算卡下方〔👫 一起結算〕、成員卡上的按鈕。
- 真人：按〔小美〕→ 群組出邀請卡並 @ 小美 → 只有小美本人按〔同意〕才生效；兩邊原本各有組就整組合併。管理員不能替兩個真人設定。
- 代加入的人：負責人按〔奶奶跟我一起結算〕就生效；負責人或管理員能關。
- 分開算：本人按，立刻生效，他負責的家人跟他走。
- 按鈕都不是題目（同 member_card）：自己帶成員編號，會改資料的由 delivery.stamp_trip 補旅程記號、router 比對；按下時全部在
  寫入交易裡照現況重驗。邀請另外帶兩人的 settle_rev（ra／rb）：之後有人離開那一組就過期，有人加入不會。
  cmd=joint_open（列出可以找誰）、joint_ask（發邀請；m）、joint_yes／joint_no（a＝邀請的人、b＝被邀的人）、joint_leave、
  joint_on／joint_off（家人；m）。
資料層在 app/joint.py。只改「最後誰轉給誰」，每一筆帳與每個人的淨額都不動。
"""

from __future__ import annotations

from .. import entries, joint, ledger, virtual
from ..config import Settings
from ..context import Ctx, Reply

from .common import _is_admin, _sender_ok

OPEN, ASK, YES, NO, LEAVE, ON, OFF = (
    "joint_open", "joint_ask", "joint_yes", "joint_no", "joint_leave", "joint_on", "joint_off")
CMDS = (OPEN, ASK, YES, NO, LEAVE, ON, OFF)
TRIP_CMDS = (ASK, YES, NO, LEAVE, ON, OFF)            # 只作用在這一趟：帶旅程記號（OPEN 只列按鈕，不用）
OPEN_WORDS, LEAVE_WORDS = {"一起結算"}, {"分開算"}
JOINT_LABEL, SPLIT_LABEL = "一起結算", "分開算"
KEEP = "帳還是各記各的，只有最後轉帳合成一筆"
EXPIRED = "這個邀請過期了，請重新按一起結算"
GONE = "這個人已經不在名單上，或已經停用"


# ---- 小工具 ----

def _row(conn, ctx: Ctx, mid: int):
    return conn.execute("SELECT * FROM members WHERE group_id=? AND member_id=?", (ctx.group_id, mid)).fetchone()


def _me(conn, ctx: Ctx):
    """發話者：已登記、啟用中的真人；不是 → None（不是成員的管理員也不能跟別人一起結算）。"""
    row = ledger.member_by_user(conn, ctx.group_id, ctx.user_id or "")
    return row if _usable(row) else None


def _usable(row) -> bool:
    """可以邀請／被邀請的人：這一趟已登記、啟用中的真人。"""
    return row is not None and virtual.is_line(row) and bool(row["registered"]) and bool(row["active"])


def _label(before: str, name: str, after: str = "") -> str:
    """按鈕字最多 20 字：太長縮短名字，留住動作（「奶奶分開算」不能縮成跟自己的〔分開算〕一樣）。"""
    room = 20 - len(before) - len(after)
    return before + (name if len(name) <= room else name[:room - 1] + "…") + after


def on_button(name: str, mid: int) -> tuple[str, str]:
    return _label("", name, "跟我一起結算"), f"cmd={ON}&m={mid}"


def off_button(name: str, mid: int) -> tuple[str, str]:
    return _label("", name, SPLIT_LABEL), f"cmd={OFF}&m={mid}"


LEAVE_BUTTON = (SPLIT_LABEL, f"cmd={LEAVE}")
LATEST = ("看最新結算", "cmd=settle")
OPEN_BUTTON = (JOINT_LABEL, f"cmd={OPEN}")


def ask_button(name: str, mid: int) -> tuple[str, str]:
    return _label("跟", name, JOINT_LABEL), f"cmd={ASK}&m={mid}"


def _list(names: list[str]) -> str:
    return "、".join(names)


def _unit_names(conn, ctx: Ctx, mid: int, names: dict) -> list[str]:
    """跟 mid 一起結算的所有人（含他自己）的名字；真人在前。"""
    return [names[m] for m in joint.unit_ids(joint.units(conn, ctx.group_id), mid)]


def _cared(conn, ctx: Ctx, me) -> list:
    """我負責的家人朋友（這一趟的）。"""
    return conn.execute("SELECT * FROM members WHERE group_id=? AND kind='virtual' AND registered=1 AND caretaker_id=? "
                        "ORDER BY member_id", (ctx.group_id, me["member_id"])).fetchall()


def _family_buttons(conn, ctx: Ctx, me) -> list[tuple[str, str]]:
    return [(off_button if r["settle_joint"] else on_button)(ledger.label(r), r["member_id"])
            for r in _cared(conn, ctx, me)]


def view_card(title: str, lines: list[str], actions: list, note: str | None, accent: str = "dark", primary: int = 0,
              per_row: int = 1) -> dict | None:
    """一張卡（樣張 card_samples.joint_cases 也用）。"""
    from .. import flex
    color = {"green": flex.GREEN, "orange": flex.ORANGE}.get(accent, flex.DARK)
    acts = [flex.postback_action(label, data, f"（{label}）") for label, data in actions]
    return flex.action_card(title, lines, acts, note, accent=color, primary=primary, per_row=per_row)


def _reply(settings: Settings, title: str, lines: list[str], actions: list, note: str | None, result: dict,
           accent: str = "dark", primary: int = 0, per_row: int = 1, mention: dict | None = None,
           mention_text: str = "") -> Reply:
    """一張卡（卡片關著 → 文字＋quick reply）。mention：前面多一則 @ 人的訊息（一定要讓對方知道，不看「結算後 @」的設定）；
    mention_text 是它的純文字版。"""
    from .. import flex
    acts = [flex.postback_action(label, data, f"（{label}）") for label, data in actions]
    text = "\n".join([title, *lines, *([note] if note else [])])
    reply = Reply([*([mention_text] if mention else []), text], result)
    if settings.settle_flex:
        card = view_card(title, lines, actions, note, accent, primary, per_row)
        if card is not None:
            reply.messages = [*([mention] if mention else []), card]
            return reply
    if mention:
        reply.messages = [mention, {"type": "text", "text": text}]
    reply.quick = acts or None
    return reply


def _error(cmd: str, text: str, code: str) -> Reply:
    return Reply([text], {"command": cmd, "error": code})


def _again(settings: Settings, cmd: str, text: str, code: str) -> Reply:
    """做不了，附〔一起結算〕重新來。"""
    return _reply(settings, text, [], [OPEN_BUTTON], None, {"command": cmd, "error": code}, "orange")


def _saved(conn, ctx: Ctx, before: dict, after: dict) -> None:
    ledger.audit(conn, ctx.group_id, ctx.event_id, "member", ctx.user_id or "", None, before, after)
    ledger.bump_version(conn, ctx.group_id)


def _mentions(conn, ctx: Ctx, names: dict):
    from .settle_fx import Mentions
    return Mentions(conn, ctx.group_id, names)


# ---- 卡片內容（純資料：(標題, 行, 按鈕, 小字)；樣張共用）----

def open_view(others: list[tuple[int, str]], unit: list[str], family: list[tuple[str, str]], grouped: bool) -> tuple:
    """others：可以邀請的 (編號, 名字)；unit：現在跟我一起結算的所有人（含我）；family：家人的按鈕；grouped：在真人的組裡。"""
    lines = [KEEP]
    if len(unit) > 1:
        lines.append(f"現在一起結算：{_list(unit)}")
    actions = [(_label("", name), f"cmd={ASK}&m={mid}") for mid, name in others] + family
    if grouped:
        actions.append(LEAVE_BUTTON)
    if not actions:
        return "👫 一起結算", ["現在沒有其他人可以選。等對方加入記帳，再打「一起結算」"], [], None
    return ("👫 你要跟誰一起結算？" if others else "👫 一起結算", lines, actions,
            "可以按好幾個人，各自同意才算" if others else None)


def ask_view(a: str, b: str, everyone: list[str], keys: str) -> tuple:
    """邀請卡：合併後組裡會有誰、只有被邀的人能按。"""
    return (f"👫 {a}想跟{b}一起結算", [f"同意後，{_list(everyone)}的帳會合成一筆算", KEEP],
            [("同意", f"cmd={YES}{keys}"), ("不要", f"cmd={NO}{keys}")], f"隨時可以分開。只有{b}能按")


def joined_view(unit: list[str]) -> tuple:
    return "✅ 之後一起結算", [_list(unit), KEEP, f"不想一起算，按〔{SPLIT_LABEL}〕"], [LATEST, LEAVE_BUTTON], None


# ---- 列出可以找誰 ----

def open_card(conn, settings: Settings, ctx: Ctx) -> Reply:
    """「一起結算」：其他啟用中、不同組的真人各一顆；自己負責的家人各一顆；已經在組裡的附〔分開算〕。唯讀。"""
    if not _sender_ok(conn, settings, ctx):
        return _error(OPEN, entries.NOT_REGISTERED, "not_registered")
    me = _me(conn, ctx)
    if me is None:
        return _error(OPEN, "要先加入記帳，才能跟別人一起結算", "not_member")
    names = ledger.all_names(conn, ctx.group_id)
    group = joint.group_ids(conn, ctx.group_id, me["member_id"])
    others = [r for r in ledger.active_roster(conn, ctx.group_id) if virtual.is_line(r) and r["member_id"] not in group]
    view = open_view([(r["member_id"], names[r["member_id"]]) for r in others],
                     _unit_names(conn, ctx, me["member_id"], names), _family_buttons(conn, ctx, me), len(group) > 1)
    return _reply(settings, *view, {"command": OPEN, "choices": [r["member_id"] for r in others]})


# ---- 真人：邀請、同意、不要 ----

def ask(conn, settings: Settings, ctx: Ctx, mid: int) -> Reply:
    """按了〔小美〕：@ 小美＋邀請卡（合併後有誰、只有小美能按）。還沒有改任何資料。"""
    me = _me(conn, ctx)
    if me is None:
        return _error(ASK, "要先加入記帳，才能跟別人一起結算", "not_member")
    row = _row(conn, ctx, mid)
    if not _usable(row):
        return _again(settings, ASK, GONE, "stale")
    names = ledger.all_names(conn, ctx.group_id)
    a, b = me["member_id"], mid
    if a == b:
        return _error(ASK, "不用跟自己一起結算", "self")
    if b in joint.group_ids(conn, ctx.group_id, a):
        return _error(ASK, f"你和{names[b]}已經一起結算了", "same")
    table = joint.units(conn, ctx.group_id)
    everyone = [*joint.unit_ids(table, a), *joint.unit_ids(table, b)]
    everyone.sort(key=lambda m: (not virtual.is_line(_row(conn, ctx, m)), m))
    m = _mentions(conn, ctx, names)
    text = f"{m.tag(b) or m.plain(b)} {m.plain(a)}想跟你一起結算"
    keys = f"&a={a}&b={b}&ra={me['settle_rev']}&rb={row['settle_rev']}"
    return _reply(settings, *ask_view(names[a], names[b], [names[x] for x in everyone], keys),
                  {"command": ASK, "from": a, "to": b, "together": everyone}, primary=1, per_row=2,
                  mention=m.message(text), mention_text=f"{names[b]} {names[a]}想跟你一起結算")


def _invite(conn, settings: Settings, ctx: Ctx, cmd: str, p: dict):
    """〔同意〕〔不要〕共用的重驗 → (a 列, b 列, None) 或 (None, None, 擋下的回覆)。
    順序：旅程記號（router）→ 只有被邀的本人 → 已經同一組（連按兩次）→ 任一人的組有人離開過、停用、不在名單 → 過期。"""
    a, b = _row(conn, ctx, p["a"]), _row(conn, ctx, p["b"])
    if a is None or b is None or a["member_id"] == b["member_id"]:
        return None, None, _again(settings, cmd, EXPIRED, "stale")
    if not virtual.is_line(b) or b["line_user_id"] != ctx.user_id:
        return None, None, _error(cmd, f"只有{ledger.label(b)}本人能按", "forbidden")
    if b["member_id"] in joint.group_ids(conn, ctx.group_id, a["member_id"]):
        return None, None, Reply([f"你和{ledger.label(a)}已經一起結算了；要分開就打「{SPLIT_LABEL}」"],
                                 {"command": cmd, "noop": True})
    if not (_usable(a) and _usable(b)) or (a["settle_rev"], b["settle_rev"]) != (p["ra"], p["rb"]):
        return None, None, _again(settings, cmd, EXPIRED, "stale")
    return a, b, None


def accept(conn, settings: Settings, ctx: Ctx, p: dict) -> Reply:
    a, b, err = _invite(conn, settings, ctx, YES, p)
    if err is not None:
        return err
    gid = ctx.group_id
    before = [joint.group_ids(conn, gid, r["member_id"]) for r in (a, b)]
    ids = joint.merge(conn, gid, a["member_id"], b["member_id"])
    _saved(conn, ctx, {"joint_groups": before}, {"joint_groups": [ids]})
    names = ledger.all_names(conn, gid)
    m = _mentions(conn, ctx, names)
    tagged = "＋".join(m.tag(i) or m.plain(i) for i in ids)
    unit = _unit_names(conn, ctx, b["member_id"], names)
    return _reply(settings, *joined_view(unit), {"command": YES, "group": ids}, "green", per_row=2,
                  mention=m.message(f"✅ {tagged} 之後一起結算"),
                  mention_text=f"✅ {'＋'.join(names[i] for i in ids)} 之後一起結算")


def decline(conn, settings: Settings, ctx: Ctx, p: dict) -> Reply:
    """〔不要〕：只有按的人 settle_rev +1，給他的邀請都失效；邀請的人發給別人的照樣有效。沒有改組。"""
    a, b, err = _invite(conn, settings, ctx, NO, p)
    if err is not None:
        return err
    joint.touch(conn, [b["member_id"]])
    _saved(conn, ctx, {"joint_invite": [a["member_id"], b["member_id"]]}, {"joint_invite": "declined"})
    return Reply([f"好，{ledger.label(a)}和{ledger.label(b)}照舊分開算"], {"command": NO})


# ---- 分開算 ----

def leave(conn, settings: Settings, ctx: Ctx) -> Reply:
    """〔分開算〕：本人離開他的組，立刻生效；他負責、跟他一起結算的家人跟他走。"""
    if not _sender_ok(conn, settings, ctx):
        return _error(LEAVE, entries.NOT_REGISTERED, "not_registered")
    me = _me(conn, ctx)
    if me is None:
        return _error(LEAVE, "要先加入記帳，才能設定一起結算", "not_member")
    gid, mid = ctx.group_id, me["member_id"]
    names = ledger.all_names(conn, gid)
    before = joint.group_ids(conn, gid, mid)
    if len(before) < 2:                                  # 沒有跟別的真人一起算：可能是想讓家人分開
        together = [off_button(ledger.label(r), r["member_id"]) for r in _cared(conn, ctx, me) if r["settle_joint"]]
        text = "你現在沒有跟別人一起結算" if not together else "你現在只跟你負責的家人一起結算，要跟誰分開？"
        return _reply(settings, text, [], together or [OPEN_BUTTON], None, {"command": LEAVE, "noop": True})
    rest = joint.leave(conn, gid, mid)
    _saved(conn, ctx, {"joint_groups": [before]}, {"joint_groups": [[mid], rest]})
    who = _list([names[i] for i in rest])
    lines = [f"你和{who}之間的帳會重新出現在結算"]
    if len(rest) > 1:
        lines.append(f"{who}還是一起結算")
    if family := [names[m] for m in joint.unit_ids(joint.units(conn, gid), mid) if m != mid]:
        lines.append(f"{_list(family)}還是跟你一起結算")
    return _reply(settings, f"✅ 你和{who}改回分開算", lines, [LATEST], None, {"command": LEAVE, "rest": rest}, "green")


# ---- 代加入的人 ----

def set_family(conn, settings: Settings, ctx: Ctx, mid: int, on: bool) -> Reply:
    """〔奶奶跟我一起結算〕：只有負責人，按了就生效，@ 同組的其他真人。〔奶奶分開算〕：負責人或管理員。"""
    from .member_card import is_caretaker
    cmd = ON if on else OFF
    row = _row(conn, ctx, mid)
    if row is None or not virtual.is_virtual(row) or not row["registered"]:
        return _error(cmd, "這顆按鈕已經失效了（這個人已經不在名單上）", "stale")
    name = ledger.label(row)
    c = virtual.current_caretaker(conn, row)
    if c is None:
        return _error(cmd, f"{name}目前沒有人負責，要先有人負責才能一起結算" if on else f"{name}本來就是分開算",
                      "unowned")
    if not (is_caretaker(conn, ctx, row) or (not on and _is_admin(settings, ctx))):
        return _error(cmd, f"只有負責{name}的人（{ledger.label(c)}）{'' if on else '或管理員'}可以按", "forbidden")
    if bool(row["settle_joint"]) == on:
        return Reply([f"{name}{'已經跟你一起結算了' if on else '本來就是分開算'}"], {"command": cmd, "noop": True})
    joint.set_cared(conn, row, on)
    _saved(conn, ctx, {"member_id": mid, "settle_joint": int(not on)}, {"member_id": mid, "settle_joint": int(on)})
    names = ledger.all_names(conn, ctx.group_id)
    result = {"command": cmd, "member_id": mid}
    if not on:
        return _reply(settings, f"✅ {name}改回分開算", [f"{name}的帳會自己列在結算"], [LATEST], None, result, "green")
    unit = _unit_names(conn, ctx, mid, names)
    others = [i for i in joint.group_ids(conn, ctx.group_id, c["member_id"]) if i != c["member_id"]]
    m = _mentions(conn, ctx, names)
    tagged = "、".join(m.tag(i) or m.plain(i) for i in others)
    return _reply(settings, f"✅ {name}之後跟你一起結算", [f"一起結算：{_list(unit)}", KEEP],
                  [LATEST, off_button(name, mid)], None, result, "green",
                  mention=m.message(f"{tagged} {m.plain(mid)}之後也跟你們一起結算") if others else None,
                  mention_text=f"{_list([names[i] for i in others])} {names[mid]}之後也跟你們一起結算")


# ---- 成員卡 ----

def card_line(conn, ctx: Ctx, row) -> str | None:
    """成員卡多一行「一起結算：阿明、小美、奶奶」；自己一個單位 → 不寫。"""
    unit = _unit_names(conn, ctx, row["member_id"], ledger.all_names(conn, ctx.group_id))
    return f"一起結算：{_list(unit)}" if len(unit) > 1 else None


def card_buttons(conn, settings: Settings, ctx: Ctx, row) -> list[tuple[str, str]]:
    """成員卡上跟一起結算有關的按鈕（沒有能做的 → 空）。"""
    from .member_card import can_manage, is_caretaker
    name, mid = ledger.label(row), row["member_id"]
    if virtual.is_virtual(row):
        if row["settle_joint"]:
            return [off_button(name, mid)] if can_manage(conn, settings, ctx, row) else []
        return [on_button(name, mid)] if is_caretaker(conn, ctx, row) else []
    me = _me(conn, ctx)
    if me is None or not _usable(row):
        return []
    group = joint.group_ids(conn, ctx.group_id, me["member_id"])
    if me["member_id"] == mid:
        return [LEAVE_BUTTON] if len(group) > 1 else [OPEN_BUTTON]
    return [] if mid in group else [ask_button(name, mid)]


# ---- 分派 ----

def typed(text: str) -> str | None:
    """整句就是「一起結算」「分開算」（可帶句尾標點）→ 對應的動作。"""
    word = text.strip("。.!！~～ ")
    return OPEN if word in OPEN_WORDS else LEAVE if word in LEAVE_WORDS else None


def press(conn, settings: Settings, ctx: Ctx, cmd: str, params: dict) -> Reply:
    if cmd == OPEN:
        return open_card(conn, settings, ctx)
    if cmd == ASK:
        return ask(conn, settings, ctx, params["m"])
    if cmd == YES:
        return accept(conn, settings, ctx, params)
    if cmd == NO:
        return decline(conn, settings, ctx, params)
    if cmd == LEAVE:
        return leave(conn, settings, ctx)
    return set_family(conn, settings, ctx, params["m"], cmd == ON)
