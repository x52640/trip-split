"""成員：登記暱稱、名單、確認、停用／啟用；付款人／分攤者解析。"""

from __future__ import annotations

import re

from .. import entries, group_conf, ledger
from ..config import Settings
from ..context import Ctx, Reply
from ..entries import Roster
from ..text_parser import PLACEHOLDER, norm_name, normalize

from .common import _is_admin

ADD_MEMBER_WORDS = {"加人", "新增成員", "加成員"}   # 加人步驟卡；口語問法（「新朋友怎麼加入」）由 LLM 對應到「加人」
WELCOME_MAX = 12                                      # 一次加入多人：一張卡最多幾顆登記按鈕
ROSTER_GATE = "名單尚未確認"                          # 「全部分」被擋的錯誤訊息開頭（delivery 補按鈕）
NOT_ADMIN_PRESS = "請管理員按（只有管理員或共同管理員可以改人數、確認名單）"
TYPE_NAME = "想用別的名字：@我 我是 暱稱"
WEB_NOTE = "按了會開一個小網頁：填你的名字（和別名）按送出就加入"   # 有加入網頁（LIFF）時取代 TYPE_NAME

RESERVED_NAMES = {"我", "我們", "全部", "大家", "全員", "所有人", "自己", "管理員", "機器人"}


# 名字裡不能有的字：空白／換行、# @、標點分隔符（, 、 ; : |——會破壞 LIFF 固定格式與指令解析）、問號
NAME_BAD_CHARS = re.compile(r"[\s#@⟦⟧,，、;；:：|｜?？]")

def _bad_nickname(name: str) -> str | None:
    if not name:
        return "請寫暱稱，例：我是 阿明"
    if len(name) > 20:
        return "暱稱最多 20 字"
    if NAME_BAD_CHARS.search(name) or re.search(r"\d", name) or PLACEHOLDER.search(name):
        return "暱稱不可含空白、數字或 # @ , 、 : ; | 等符號"
    if name in RESERVED_NAMES or name.endswith(("付", "分")) or name.startswith("除了"):
        return f"「{name}」不能當暱稱，請換一個"
    return None


def _name_owner(conn, group_id: str, norm: str):
    """norm（已正規化）是誰的暱稱或別名；沒有 → None。"""
    for r in conn.execute("SELECT * FROM members WHERE group_id=? AND registered=1", (group_id,)):
        if r["nickname_norm"] == norm or norm in {norm_name(a) for a in entries.aliases_of(r)}:
            return r
    return None


def _release_name(conn, group_id: str, user_id: str, norm: str) -> None:
    """未加入的人（例：〔結束這趟〕後沒再加入的舊成員）不佔暱稱：別人要用同名時，讓出對方的 nickname_norm
    （設 NULL；UNIQUE(group_id, nickname_norm) 允許多個 NULL），nickname 文字保留當重新加入時的預填。
    對方之後重新加入照一般撞名檢查（舊名被用走了 → 請他換一個）。"""
    conn.execute("UPDATE members SET nickname_norm=NULL WHERE group_id=? AND nickname_norm=? AND registered=0 "
                 "AND line_user_id<>?", (group_id, norm, user_id))


def _drop_taken_aliases(conn, ctx: Ctx, row) -> None:
    """重新加入（例：〔結束這趟〕後設回未加入、別名保留）：保留的別名裡，已被其他「已加入」成員拿去當暱稱或別名的
    丟掉，不帶回來 —— 否則同一個名字對到兩個人，Roster.by_name 會默默對錯人。
    （不改 _name_owner 讓未加入的人繼續佔著別名：離開很久的人會一直擋住新成員。）"""
    import json
    mine = entries.aliases_of(row)
    if not mine:
        return
    taken: set[str] = set()
    for r in conn.execute("SELECT * FROM members WHERE group_id=? AND registered=1 AND member_id<>?",
                          (ctx.group_id, row["member_id"])):
        taken.add(r["nickname_norm"])
        taken.update(norm_name(a) for a in entries.aliases_of(r))
    keep = [a for a in mine if norm_name(a) not in taken]
    if keep != mine:
        conn.execute("UPDATE members SET aliases=? WHERE member_id=?",
                     (json.dumps(keep, ensure_ascii=False), row["member_id"]))
        ledger.audit(conn, ctx.group_id, ctx.event_id, "member", ctx.user_id, None,
                     {"member_id": row["member_id"], "aliases": mine}, {"member_id": row["member_id"], "aliases": keep})


def register(conn, settings: Settings, ctx: Ctx, name: str, note: str = "") -> Reply:
    """登記／改暱稱。note：接在「✅ 已登記：名字」後面的一段（加入網頁一起設的別名，例「（別名：R）」）。"""
    if not ctx.user_id:
        return Reply(["無法辨識你的 LINE 身分，請稍後再試"], {"error": "no_user_id"})
    name = normalize(name)
    if err := _bad_nickname(name):
        return Reply([err], {"error": "nickname"})
    norm = norm_name(name)
    taken = conn.execute(
        "SELECT line_user_id FROM members WHERE group_id=? AND nickname_norm=? AND registered=1", (ctx.group_id, norm)
    ).fetchone()
    if taken and taken["line_user_id"] != ctx.user_id:
        return Reply([f"暱稱「{name}」已被使用，請換一個"], {"error": "nickname_taken"})
    owner = _name_owner(conn, ctx.group_id, norm)
    if owner is not None and owner["line_user_id"] != ctx.user_id:
        return Reply([f"「{name}」已是 {ledger.label(owner)} 的別名，請換一個"], {"error": "nickname_taken"})
    conn.execute(
        "INSERT INTO members (group_id, line_user_id, display_name) VALUES (?,?,'') "
        "ON CONFLICT (group_id, line_user_id) DO NOTHING", (ctx.group_id, ctx.user_id))
    before = ledger.member_by_user(conn, ctx.group_id, ctx.user_id)
    new = not before["registered"]
    _release_name(conn, ctx.group_id, ctx.user_id, norm)
    conn.execute(
        "UPDATE members SET nickname=?, nickname_norm=?, registered=1, active=CASE WHEN ? THEN 1 ELSE active END "
        "WHERE member_id=?", (name, norm, int(new), before["member_id"]))
    if new:  # 預設名單變動 → 撤銷名單確認
        conn.execute("UPDATE groups SET roster_ready=0 WHERE group_id=?", (ctx.group_id,))
        _drop_taken_aliases(conn, ctx, before)
    ledger.audit(conn, ctx.group_id, ctx.event_id, "member", ctx.user_id, None,
                 {"nickname": before["nickname"], "registered": before["registered"]},
                 {"nickname": name, "registered": 1})
    ledger.bump_version(conn, ctx.group_id)
    count = len(ledger.active_roster(conn, ctx.group_id))
    if not new:
        return Reply([f"✅ 暱稱已改為：{name}"], {"command": "register", "new": False})
    expected = settings.expected_member_count
    msg = f"✅ 已登記：{name}{note}（目前 {count}／{expected} 人）"
    if (active := auto_confirm(conn, settings, ctx)) is not None:     # 人到齊：自動確認名單＋開始使用卡
        return confirmed_reply(settings, ctx, Reply(
            [f"{msg}\n{confirmed_line(active, auto=True)}"], {"command": "register", "new": True}))
    action = roster_action(count, expected)  # 人數不足 → None：還有人沒登記時不主動推「縮小人數」
    if count > expected:
        msg += f"\n人數設定是 {expected} 人；管理員按下面的按鈕改成 {count} 人並確認名單" if action \
            else f"\n超過 {group_conf.MAX_MEMBERS} 人上限；請管理員停用不一起分帳的成員（成員停用 暱稱）"
    elif count < expected:
        msg += f"\n還有 {expected - count} 人沒加入：請他們按下面〔{JOIN_LABEL}〕，人到齊會自動確認名單"
        action = join_web_action(settings, ctx.group_id) or join_action_pair()
    elif action:                                    # 人數相符但沒自動確認（不在 2–12 人）：照舊給確認按鈕
        msg += "\n人到齊了！請管理員按「確認名單」"
    return with_action(settings, Reply([msg], {"command": "register", "new": True}), action, flex_accent="green")


def list_members(conn, settings: Settings, ctx: Ctx) -> Reply:
    roster = Roster(conn, ctx.group_id)
    status = "已確認" if roster.ready else "未確認"
    lines = [f"👥 成員（啟用 {len(roster.active)}／預期 {settings.expected_member_count}，名單{status}）"]
    for i, r in enumerate(roster.registered, 1):
        al = entries.aliases_of(r)
        lines.append(f"{i}. {ledger.label(r)}" + (f"（別名：{'、'.join(al)}）" if al else "")
                     + ("" if r["active"] else "（停用）"))
    footer = []
    unregistered = [r for r in roster.by_id.values() if not r["registered"]]
    if unregistered:
        names = "、".join(r["display_name"] or "（未知）" for r in unregistered)
        footer.append(f"未登記：{names}（請按〔{JOIN_LABEL}〕；@我 加入 叫出按鈕）")
    if not roster.registered:
        footer.append(f"還沒有人加入；請每位旅伴按〔{JOIN_LABEL}〕（@我 加入 叫出按鈕）")
    text = "\n".join(lines + footer)
    reply = Reply([text], {"command": "members"})
    if settings.settle_flex:
        from .. import flex
        members = [{"name": ledger.label(r), "aliases": entries.aliases_of(r), "active": bool(r["active"])}
                   for r in roster.registered]
        if (msg := flex.members_message(lines[0], members, footer, text)) is not None:
            reply.messages = [msg]
    return reply


def roster_action(count: int, expected: int, allow_shrink: bool = False) -> tuple[str, str] | None:
    """名單按鈕 (字, postback data)：人數＝設定 →「確認名單」；多於設定 →「人數改成 N 並確認名單」（N＝目前啟用人數）；
    少於設定 → 只有 allow_shrink（管理員主動操作：名單確認、全部分被擋、加人步驟卡、加入卡）才給「不等了，就這 N 人」，
    否則 None（新人登記後的回覆：還有人沒登記，不主動推縮小人數）。N 不在 2–12（設定精靈能設的範圍）→ None。"""
    if not group_conf.MIN_MEMBERS <= count <= group_conf.MAX_MEMBERS:
        return None
    if count < expected and not allow_shrink:
        return None
    label = ("✅ 確認名單" if count == expected else f"人數改成 {count} 並確認名單" if count > expected
             else f"不等了，就這 {count} 人")
    return label, f"cmd=roster_fix&n={count}"


def with_action(settings: Settings, reply: Reply, action, flex_accent: str = "dark") -> Reply:
    """回覆加按鈕（一顆或幾顆 (字, data)，或已組好的 action dict，例：加入網頁的 uri action）：
    卡片開著 → 文字卡（第一行當標題）＋按鈕（第一顆主色）；關著 → quick reply。沒有按鈕 → 原樣。"""
    pairs = [a for a in (action if isinstance(action, list) else [action]) if a is not None]
    if not pairs:
        return reply
    from .. import flex
    acts = [a if isinstance(a, dict) else flex.postback_action(a[0], a[1], f"（{a[0]}）") for a in pairs]
    if settings.settle_flex:
        accent = {"green": flex.GREEN, "orange": flex.ORANGE}.get(flex_accent, flex.DARK)
        text = "\n".join(reply.texts)
        msg = flex.action_card(text.split("\n")[0], text.split("\n")[1:], acts, accent=accent, primary=1)
        if msg is not None:
            reply.messages = [msg]
            return reply
    reply.quick = acts
    return reply


JOIN_LABEL = "🙋 我要加入記帳"          # 加入卡的按鈕（cmd=join）；任何人按 → 用他的 LINE 名稱登記


def join_action_pair() -> tuple[str, str]:
    return JOIN_LABEL, "cmd=join"


def join_web_action(settings: Settings, group_id: str | None) -> dict | None:
    """有加入網頁（LIFF，2026-12-16）→〔🙋 我要加入記帳〕的 uri action（開網頁填名字＋別名）；沒有 → None
    （呼叫端照舊用 postback cmd=join 一鍵加入）。"""
    from .. import liff
    url = liff.join_url(settings, group_id) if group_id else None
    return {"type": "uri", "label": JOIN_LABEL, "uri": url} if url else None


# ---- 自動確認名單（2026-12-16）----

def auto_confirm(conn, settings: Settings, ctx: Ctx) -> list | None:
    """名單還沒確認、而且啟用中的已登記人數＝群組人數設定（2–12）→ 直接確認名單（audit 註明 auto），回傳名單；
    否則 None。人數設定從資料庫讀（設定精靈剛改過時 settings 還是舊值）。
    呼叫點（都是會回覆、能告訴大家的時候）：新登記、成員停用／啟用、設定人數。離群（memberLeft）沒有回覆機會，
    只撤銷確認、不自動確認。"""
    if ledger.roster_ready(conn, ctx.group_id):
        return None
    expected = group_conf.load(conn, ctx.group_id, settings).expected_members
    active = ledger.active_roster(conn, ctx.group_id)
    if not group_conf.MIN_MEMBERS <= len(active) == expected <= group_conf.MAX_MEMBERS:
        return None
    conn.execute("UPDATE groups SET roster_ready=1 WHERE group_id=?", (ctx.group_id,))
    ledger.audit(conn, ctx.group_id, ctx.event_id, "roster", ctx.user_id or "", None, None,
                 {"members": [r["member_id"] for r in active], "auto": True})
    ledger.bump_version(conn, ctx.group_id)
    return active


def confirmed_line(active: list, auto: bool = False) -> str:
    names = "、".join(ledger.label(r) for r in active)
    head = "✅ 人到齊，名單已自動確認" if auto else "✅ 名單已確認"
    return f"{head}：{names}\n之後「全部分」或不指定分攤者時由這 {len(active)} 人平分"


def confirmed_reply(settings: Settings, ctx: Ctx, reply: Reply) -> Reply:
    """名單確認完成的那一刻（自動或按鈕）：回覆後面接開始使用卡（共 2 則）。"""
    from .common import combine
    from .help_menu import start_reply
    reply.result["roster_confirmed"] = True
    return combine(settings, reply, start_reply(settings, ctx.group_id))


def _count_mismatch(settings: Settings, count: int, expected: int, prefix: str = "",
                    group_id: str | None = None) -> Reply:
    """啟用人數 ≠ 群組人數設定：說清楚差在哪，附「人數改成 N 並確認名單」按鈕。"""
    action = roster_action(count, expected, allow_shrink=True)
    if count > expected:
        text = f"{prefix}目前 {count} 人，人數設定是 {expected} 人"
        text += (f"\n確定是這 {count} 人的話，按下面的按鈕改人數並確認名單" if action
                 else f"\n最多 {group_conf.MAX_MEMBERS} 人；請先停用不一起分帳的成員（成員停用 暱稱）")
    else:
        text = f"{prefix}還有 {expected - count} 人沒加入：請他們按〔{JOIN_LABEL}〕（目前 {count}／{expected} 人）"
        if action:
            text += f"\n有人不來了的話，按〔{action[0]}〕改成 {count} 人並確認名單"
        action = [join_web_action(settings, group_id) or join_action_pair(), action]
    return with_action(settings, Reply([text], {"command": "roster", "error": "roster_count"}), action, "orange")


def _confirm(conn, settings: Settings, ctx: Ctx, active: list, prefix: str = "") -> Reply:
    names = "、".join(ledger.label(r) for r in active)
    if ledger.roster_ready(conn, ctx.group_id):
        return Reply([f"{prefix}名單早已確認：{names}"], {"command": "roster"})
    conn.execute("UPDATE groups SET roster_ready=1 WHERE group_id=?", (ctx.group_id,))
    ledger.audit(conn, ctx.group_id, ctx.event_id, "roster", ctx.user_id, None, None,
                 {"members": [r["member_id"] for r in active]})
    ledger.bump_version(conn, ctx.group_id)
    return confirmed_reply(settings, ctx, Reply([f"{prefix}{confirmed_line(active)}"], {"command": "roster"}))


def confirm_roster(conn, settings: Settings, ctx: Ctx) -> Reply:
    if not _is_admin(settings, ctx):
        return Reply(["只有管理員可以確認名單"], {"error": "forbidden"})
    active = ledger.active_roster(conn, ctx.group_id)
    if len(active) != settings.expected_member_count:
        return _count_mismatch(settings, len(active), settings.expected_member_count, group_id=ctx.group_id)
    return _confirm(conn, settings, ctx, active)


def fix_roster(conn, settings: Settings, ctx: Ctx, n: int) -> Reply:
    """按鈕「人數改成 N 並確認名單」／「確認名單」（cmd=roster_fix&n=N）：管理員／共同管理員才有效。
    群組人數設定改成 N（同 §16-8 設定卡的寫法＋audit）→ 名單確認。按之前名單又變了 → 不動，給新的按鈕。"""
    if not _is_admin(settings, ctx):
        return Reply([NOT_ADMIN_PRESS], {"command": "roster", "error": "forbidden"})
    active = ledger.active_roster(conn, ctx.group_id)
    expected = settings.expected_member_count
    if len(active) != n:
        if len(active) == expected:
            return _confirm(conn, settings, ctx, active, f"名單剛剛變了（現在 {len(active)} 人，跟人數設定一樣）\n")
        return _count_mismatch(settings, len(active), expected, f"名單剛剛變了（現在 {len(active)} 人）\n",
                               group_id=ctx.group_id)
    prefix = ""
    if n != expected:
        group_conf.update(conn, ctx.group_id, expected_members=n)
        ledger.audit(conn, ctx.group_id, ctx.event_id, "setting", ctx.user_id or "", None,
                     {"expected_members": expected}, {"expected_members": n})
        prefix = f"✅ 人數：{n} 人（每筆最多 {group_conf.split_limit(n)} 人分）\n"
    return _confirm(conn, settings, ctx, active, prefix)


def roster_gate(conn, settings: Settings, group_id: str, reply: Reply) -> Reply:
    """「全部分」因名單未確認被擋（錯誤訊息以 ROSTER_GATE 開頭）：補一句＋名單按鈕（管理員按才有效）。
    在送出前（delivery）套用，所以記帳、改帳、表單各條路的同一句錯誤都會帶按鈕。"""
    if reply.messages or not reply.texts or not reply.texts[0].startswith(ROSTER_GATE):
        return reply
    action = roster_action(len(ledger.active_roster(conn, group_id)), settings.expected_member_count,
                           allow_shrink=True)
    if action is None:
        return reply
    reply.texts = [f"{reply.texts[0]}\n管理員按下面的按鈕確認名單後，再重記這筆", *reply.texts[1:]]
    return with_action(settings, reply, action, "orange")


# ---- 新朋友入群（memberJoined）----

def welcome_view(bot_name: str, people: list[dict], join: dict | None = None
                 ) -> tuple[str, list[str], list[dict], str] | None:
    """歡迎卡（純函式；flex_preview 也用）。people：{uid, name（None＝取不到）, state}；
    state＝ok（給「用「名字」登記」按鈕）／bad（名字不能當暱稱，原因在 reason）／taken（名字被用了）／unknown（取不到名字）。
    join：加入網頁的 uri action（有 LIFF，2026-12-16）→ 全卡只有一顆共用的〔🙋 我要加入記帳〕（誰打開網頁就是誰，
    名字合不合法在網頁上檢查），不分每人一顆、也不列名字不能用的原因。
    回傳 (title, lines, actions, note)。"""
    from .. import flex
    if not people:
        return None
    shown = [p["name"] or "新朋友" for p in people]
    who = "、".join(dict.fromkeys(shown)) if len(shown) <= 3 else f"{shown[0]} 等 {len(shown)} 位新朋友"
    if join is not None:
        how = "每個人各按一次下面" if len(people) > 1 else "按下面"
        return (f"👋 歡迎 {who}！", [f"我是{bot_name}，{how}〔{JOIN_LABEL}〕，填你的名字和別名就能一起記帳"],
                [join], WEB_NOTE)
    lines = [f"我是{bot_name}，按下面登記就能一起記帳" if any(p["state"] == "ok" for p in people)
             else f"我是{bot_name}，請 @我 我是 暱稱 登記，就能一起記帳"]
    actions = []
    for p in people:
        if p["state"] == "ok":
            short = p["name"] if len(p["name"]) <= 12 else p["name"][:11] + "…"
            actions.append(flex.postback_action(f"用「{short}」登記", f"cmd=welcome&u={p['uid']}",
                                                f"（用「{short}」登記）"))
        elif p["state"] == "bad":
            lines.append(f"・{p['name']}：LINE 名稱不能直接當暱稱（{p['reason']}），請打 @我 我是 暱稱")
        elif p["state"] == "taken":
            lines.append(f"・{p['name']}：這個名字已經有人用了，請打 @我 我是 暱稱")
    return f"👋 歡迎 {who}！", lines, actions, TYPE_NAME


def welcome(conn, settings: Settings, ctx: Ctx, joined: list[tuple[str, str | None]]) -> Reply:
    """memberJoined：還沒登記的人 → 歡迎卡（每人一顆登記按鈕，最多 12 顆）；已登記（回來的）不另外歡迎。"""
    from .. import flex
    people = []
    for uid, name in joined[:WELCOME_MAX]:
        row = ledger.member_by_user(conn, ctx.group_id, uid)
        if row is not None and row["registered"]:
            continue
        name = normalize(name or "") or None
        state, reason = "unknown", None
        if name:
            reason = _bad_nickname(name)
            state = "bad" if reason else "taken" if _name_taken(conn, ctx.group_id, uid, name) else "ok"
        people.append({"uid": uid, "name": name, "state": state, "reason": reason})
    view = welcome_view(settings.bot_name or flex.BOT_NAME, people, join_web_action(settings, ctx.group_id))
    if view is None:
        return Reply([], {"command": "welcome", "joined": len(joined), "skipped": "registered"})
    title, lines, actions, note = view
    result = {"command": "welcome", "joined": len(joined), "buttons": len(actions)}
    msg = flex.action_card(title, lines, actions, note, accent=flex.GREEN, primary=len(actions)) \
        if settings.settle_flex else None
    text = "\n".join([title, *lines, note])
    return Reply([text], result, messages=[msg] if msg else None, quick=None if msg else (actions or None))


def _name_taken(conn, group_id: str, user_id: str, name: str) -> bool:
    norm = norm_name(name)
    taken = conn.execute("SELECT line_user_id FROM members WHERE group_id=? AND nickname_norm=? AND registered=1",
                         (group_id, norm)).fetchone()
    owner = _name_owner(conn, group_id, norm)
    return bool(taken and taken["line_user_id"] != user_id) or (owner is not None and owner["line_user_id"] != user_id)


def welcome_register(conn, settings: Settings, ctx: Ctx, target: str) -> Reply:
    """歡迎卡的「用「名字」登記」按鈕（cmd=welcome&u=…）：只有那位新朋友本人按才算；用他的 LINE 名稱登記。
    名稱不能用（不合法、重複）→ 請他打字。"""
    row = ledger.member_by_user(conn, ctx.group_id, target)
    if ctx.user_id != target:
        name = (row["display_name"] if row is not None else "") or "新朋友"
        return Reply([f"這顆按鈕是給 {name} 的；你要登記請 @我 我是 暱稱"],
                     {"command": "register", "error": "not_you"})
    if row is not None and row["registered"]:
        return Reply([f"你已經登記為 {ledger.label(row)} 了；要改名：@我 我是 新暱稱"],
                     {"command": "register", "error": "already"})
    name = normalize(row["display_name"] if row is not None else "")
    if not name:
        return Reply(["取不到你的 LINE 名稱；請打 @我 我是 暱稱 登記"], {"command": "register", "error": "no_name"})
    reply = register(conn, settings, ctx, name)
    if "error" in reply.result:
        reply.texts = [f"{reply.texts[0]}\n請改打：@我 我是 暱稱"]
    return reply


# ---- 加人步驟卡（@我 加人／口語「新朋友怎麼加入」）----

def add_guide_view(count: int, expected: int, ready: bool, join: dict | None = None
                   ) -> tuple[str, list[str], list[dict], str]:
    """(title, lines, actions, note)；純函式（flex_preview 也用）。名單沒確認或人數對不上 → 附名單按鈕。
    join：加入網頁的 uri action（有 LIFF）→ 按鈕開網頁、說明改成填名字和別名。"""
    from .. import flex
    first = (f"① 新朋友按下面〔{JOIN_LABEL}〕，填名字和別名就加入" if join is not None
             else f"① 新朋友按下面〔{JOIN_LABEL}〕（或歡迎卡上的登記按鈕）")
    lines = [first,
             "② 管理員按「人數改成 N 並確認名單」（N＝加入後的人數；新人加入後我會給這顆按鈕）",
             "③ 舊帳不變，新人只分加入之後的帳",
             "・加入前就有他的份 → 改那筆：@我 改 #N 分 全部 平分（名單確認後）",
             f"・目前：已登記 {count} 人，人數設定 {expected} 人，名單{'已確認' if ready else '未確認'}"]
    actions = [join if join is not None else flex.postback_action(*flex._menu_pb("join"))]
    note = WEB_NOTE if join is not None else TYPE_NAME
    if not ready or count != expected:
        if action := roster_action(count, expected, allow_shrink=True):
            actions.append(flex.postback_action(action[0], action[1], f"（{action[0]}）"))
            note += "｜名單按鈕只有管理員或共同管理員按才有效"
    return "👥 加新朋友（3 步）", lines, actions, note


def add_guide(conn, settings: Settings, ctx: Ctx) -> Reply:
    """唯讀，沒登記也能看。"""
    from .. import flex
    count = len(ledger.active_roster(conn, ctx.group_id))
    title, lines, actions, note = add_guide_view(count, settings.expected_member_count,
                                                 ledger.roster_ready(conn, ctx.group_id),
                                                 join_web_action(settings, ctx.group_id))
    msg = flex.action_card(title, lines, actions, note, primary=1) if settings.settle_flex else None
    return Reply(["\n".join([title, *lines, note])],
                 {"command": "add_member_guide", "buttons": len(actions)},
                 messages=[msg] if msg else None, quick=None if msg else (actions or None))


def set_active(conn, settings: Settings, ctx: Ctx, active: bool, target: str) -> Reply:
    if not _is_admin(settings, ctx):
        return Reply(["只有管理員可以停用／啟用成員"], {"error": "forbidden"})
    target = target.strip()
    roster = Roster(conn, ctx.group_id)
    row = None
    if m := PLACEHOLDER.fullmatch(target):
        idx = int(m[1])
        uid = ctx.mentions[idx] if idx < len(ctx.mentions) else None
        row = roster.by_user.get(uid) if uid else None
        row = row if row is not None and row["registered"] else None
    elif target:
        row = roster.by_name.get(norm_name(target))
    if row is None:
        return Reply([f"找不到已登記的成員「{target or '?'}」；格式：成員停用 阿明"], {"error": "member"})
    word = "啟用" if active else "停用"
    if bool(row["active"]) == active:
        return Reply([f"{ledger.label(row)} 已是{word}狀態"], {"command": "member"})
    conn.execute("UPDATE members SET active=? WHERE member_id=?", (int(active), row["member_id"]))
    conn.execute("UPDATE groups SET roster_ready=0 WHERE group_id=?", (ctx.group_id,))
    ledger.audit(conn, ctx.group_id, ctx.event_id, "member", ctx.user_id, None,
                 {"member_id": row["member_id"], "active": int(not active)},
                 {"member_id": row["member_id"], "active": int(active)})
    ledger.bump_version(conn, ctx.group_id)
    done = f"✅ 已{word} {ledger.label(row)}；舊帳不變。"
    if (now := auto_confirm(conn, settings, ctx)) is not None:   # 剛好跟人數設定一樣：自動確認
        return confirmed_reply(settings, ctx, Reply([f"{done}\n{confirmed_line(now, auto=True)}"],
                                                     {"command": "member"}))
    count = len(ledger.active_roster(conn, ctx.group_id))
    action = roster_action(count, settings.expected_member_count, allow_shrink=True)
    tail = f"按〔{action[0]}〕確認名單" if action else "名單需重新確認（人數對上會自動確認）"
    return with_action(settings, Reply([f"{done}\n目前 {count} 人，人數設定 {settings.expected_member_count} 人；{tail}"],
                                       {"command": "member"}), action)


def _members(conn, ctx: Ctx, words: list[str]) -> list[int] | str:
    """付款人／分攤者：暱稱、@mention、我、全部（已確認名單）。錯誤回字串。"""
    roster = Roster(conn, ctx.group_id)
    ids: list[int] = []
    for w in words:
        if w in ("全部", "大家", "全員"):
            if not roster.ready:
                return "名單尚未確認，請直接寫出分攤者姓名"
            ids += [r["member_id"] for r in roster.active]
            continue
        row = None
        if w == "我":
            row = roster.by_user.get(ctx.user_id or "")
        elif mm := PLACEHOLDER.fullmatch(w):
            idx = int(mm[1])
            uid = ctx.mentions[idx] if idx < len(ctx.mentions) else None
            row = roster.by_user.get(uid) if uid else None
        else:
            row = roster.by_name.get(norm_name(w))
        if row is None or not row["registered"] or not row["active"]:
            return f"找不到已登記、啟用中的成員「{w}」"
        ids.append(row["member_id"])
    if len(set(ids)) != len(ids):
        return "成員重複了"
    return ids
