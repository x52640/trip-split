"""成員：登記暱稱、名單、確認、停用／啟用；付款人／分攤者解析。"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .. import currency, entries, group_conf, joint, ledger, settle, virtual
from ..config import Settings
from ..context import Ctx, Reply
from ..entries import Roster
from ..text_parser import PLACEHOLDER, norm_name, normalize

from .common import _is_admin
from .settle_fx import compute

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
    # 新登記一律算進「全部分」（in_default 設回 1；virtual-members §5.5）：上一趟被切出去的人，這一趟重新加入就從頭算
    conn.execute(
        "UPDATE members SET nickname=?, nickname_norm=?, registered=1, active=CASE WHEN ? THEN 1 ELSE active END, "
        "in_default=CASE WHEN ? THEN 1 ELSE in_default END "
        "WHERE member_id=?", (name, norm, int(new), int(new), before["member_id"]))
    if new:  # 預設名單變動 → 撤銷名單確認
        conn.execute("UPDATE groups SET roster_ready=0 WHERE group_id=?", (ctx.group_id,))
        _drop_taken_aliases(conn, ctx, before)
    ledger.audit(conn, ctx.group_id, ctx.event_id, "member", ctx.user_id, None,
                 {"nickname": before["nickname"], "registered": before["registered"]},
                 {"nickname": name, "registered": 1})
    ledger.bump_version(conn, ctx.group_id)
    count = len(ledger.default_roster(conn, ctx.group_id))       # 人數＝預設名單（算進全部分的人）
    if not new:
        return Reply([f"✅ 暱稱已改為：{name}"], {"command": "register", "new": False})
    expected = settings.expected_member_count
    msg = f"✅ 已登記：{name}{note}（目前 {count}／{expected} 人）"
    if (active := auto_confirm(conn, settings, ctx)) is not None:     # 人到齊：自動確認名單＋開始使用卡
        return confirmed_reply(settings, ctx, Reply(
            [f"{msg}\n{confirmed_line(active, auto=True)}"], {"command": "register", "new": True}))
    over = over_limit(conn, ctx.group_id)
    action = roster_action(count, expected, over=over)  # 人數不足 → None：還有人沒登記時不主動推「縮小人數」
    if over or (count > expected and not action):
        msg += f"\n超過 {group_conf.MAX_MEMBERS} 人上限；請管理員停用不一起分帳的成員（成員停用 暱稱）"
    elif count > expected:
        msg += f"\n人數設定是 {expected} 人；管理員按下面的按鈕改成 {count} 人並確認名單"
    elif count < expected:
        msg += f"\n還有 {expected - count} 人沒加入：請他們按下面〔{JOIN_LABEL}〕，人到齊會自動確認名單"
        action = [join_web_action(settings, ctx.group_id) or join_action_pair(), family_action(settings, ctx.group_id)]
    elif action:                                    # 人數相符但沒自動確認（不在 2–12 人）：照舊給確認按鈕
        msg += "\n人到齊了！請管理員按「確認名單」"
    return with_action(settings, Reply([msg], {"command": "register", "new": True}), action, flex_accent="green")


def list_members(conn, settings: Settings, ctx: Ctx) -> Reply:
    roster = Roster(conn, ctx.group_id)
    status = "已確認" if roster.ready else "未確認"
    lines = [f"👥 成員（全部分 {len(roster.default)} 人／設定 {settings.expected_member_count} 人，名單{status}）"]
    labels = virtual.labels(conn, ctx.group_id)          # 代加入的人：「奶奶（阿明負責）」（virtual-members §5.7）

    def detail(r) -> str:
        al = entries.aliases_of(r)
        return (f"（別名：{'、'.join(al)}）" if al else "") + ("" if r["active"] else "（停用）")
    # 編號的名單＝算進「全部分」的人（含停用中的）；只在指定時才算的人另列一段（virtual-members §5.5）
    listed = [r for r in roster.registered if r["in_default"]]
    named = [r for r in roster.registered if not r["in_default"]]
    for i, r in enumerate(listed, 1):
        lines.append(f"{i}. {labels[r['member_id']]}{detail(r)}")
    footer, named_line = [], []
    if named:
        named_line = [NAMED_ONLY + "：" + "、".join(labels[r["member_id"]] + detail(r) for r in named)]
    # 「未登記，請按加入」只列真人：作廢列與代加入的人不會自己按（virtual-members §5.2 鐵則 6）
    unregistered = [r for r in roster.by_id.values() if not r["registered"] and virtual.is_line(r)]
    if unregistered:
        names = "、".join(r["display_name"] or "（未知）" for r in unregistered)
        footer.append(f"未登記：{names}（請按〔{JOIN_LABEL}〕；@我 加入 叫出按鈕）")
    if not roster.registered:
        footer.append(f"還沒有人加入；請每位旅伴按〔{JOIN_LABEL}〕（@我 加入 叫出按鈕）")
    text = "\n".join(lines + named_line + footer + [CARD_HINT] * bool(roster.registered))
    from .. import flex
    from .member_card import with_unowned
    family_btn = family_button(settings, ctx.group_id)          # 〔👪 幫家人或朋友加入〕（有 LIFF 開網頁）
    buttons = [family_btn]
    from .readd import entry_pair, stale_count                  # 〔加回上次的 N 位家人朋友〕（N＝0 不出；§5.12）
    if (back := entry_pair(stale_count(conn, ctx.group_id))) is not None:
        buttons.append(flex.postback_action(back[0], back[1], f"（{back[0]}）"))
    reply = Reply([text], {"command": "members"})
    if settings.settle_flex:
        # 每一列都可以點：開那個人的成員卡（cmd=vm_card；virtual-members §5.10）
        def item(r) -> dict:
            return {"name": labels[r["member_id"]], "aliases": entries.aliases_of(r), "active": bool(r["active"]),
                    "data": f"cmd=vm_card&m={r['member_id']}"}
        msg = flex.members_message(lines[0], [item(r) for r in listed], footer + [CARD_HINT_FLEX] * bool(roster.registered),
                                   text, buttons, named=[item(r) for r in named], named_title=NAMED_ONLY)
        if msg is not None:
            reply.messages = [msg]
            return with_unowned(conn, settings, ctx, reply)
    reply.quick = buttons
    return with_unowned(conn, settings, ctx, reply)


CARD_HINT = "看某個人的設定：@我 成員 名字"              # 成員卡（改名、別名、算不算進全部分）
CARD_HINT_FLEX = "點名字可以看那個人的設定（改名、別名、算不算進全部分）"


def over_limit(conn, group_id: str) -> bool:
    """啟用成員超過 12 人：這段期間名單不能確認（自動確認、〔確認名單〕、〔人數改成 N 並確認名單〕都一樣），
    才能維持「名單已確認時，啟用成員與預設名單都不超過 12 人」（virtual-members §5.5）。
    預設名單沒超過 12 人、但加上只在指定時才算的人超過了，也算。"""
    return ledger.active_count(conn, group_id) > group_conf.MAX_MEMBERS


def roster_action(count: int, expected: int, allow_shrink: bool = False, over: bool = False
                  ) -> tuple[str, str] | None:
    """名單按鈕 (字, postback data)：人數＝設定 →「確認名單」；多於設定 →「人數改成 N 並確認名單」（N＝預設名單人數）；
    少於設定 → 只有 allow_shrink（管理員主動操作：名單確認、全部分被擋、加人步驟卡、加入卡）才給「不等了，就這 N 人」，
    否則 None（新人登記後的回覆：還有人沒登記，不主動推縮小人數）。N 不在 2–12（設定精靈能設的範圍）→ None。
    count：預設名單人數。over：啟用成員超過 12 人（over_limit）→ None（名單不能確認）。"""
    if over or not group_conf.MIN_MEMBERS <= count <= group_conf.MAX_MEMBERS:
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


NAMED_ONLY = "只在指定時才算"           # 不在預設名單的人（in_default=0）對使用者的說法（virtual-members §5.0）
JOIN_LABEL = "🙋 我要加入記帳"          # 加入卡的按鈕（cmd=join）；任何人按 → 用他的 LINE 名稱登記
FAMILY_LABEL = "👪 幫家人或朋友加入"    # 幫沒進群組的人加入（cmd=family_add；virtual-members §5.3，回覆在 family.py）
FAMILY_DATA = "cmd=family_add"


def join_action_pair() -> tuple[str, str]:
    return JOIN_LABEL, "cmd=join"


def family_pair() -> tuple[str, str]:
    """〔👪 幫家人或朋友加入〕的 postback（字, data）：沒有 LIFF 時按下去回打字說明（family.hint_reply）。
    純函式的卡（join_view）用它佔位，讀資料庫的呼叫端再換成 family_action（有 LIFF 開網頁）。"""
    return FAMILY_LABEL, FAMILY_DATA


def family_action(settings: Settings, group_id: str | None, member_id: int | None = None,
                  label: str = FAMILY_LABEL) -> dict | tuple[str, str]:
    """〔👪 幫家人或朋友加入〕（或〔👪 再加一個人〕等同一頁的按鈕）：有 LIFF → uri action 開家人朋友頁
    （member_id：直接打開那個人的設定）；沒有 → (label, FAMILY_DATA)（按下去回打字說明）。VM-06。"""
    from .. import liff
    url = liff.family_url(settings, group_id, member_id) if group_id else None
    return {"type": "uri", "label": label, "uri": url} if url else (label, FAMILY_DATA)


def family_web_action(settings: Settings, group_id: str | None, member_id: int | None = None,
                      label: str = FAMILY_LABEL) -> dict | None:
    """有 LIFF → 開家人朋友頁的 uri action；沒有 → None。"""
    act = family_action(settings, group_id, member_id, label)
    return act if isinstance(act, dict) else None


def family_button(settings: Settings, group_id: str | None) -> dict:
    """〔👪 幫家人或朋友加入〕的 action dict（uri 或 postback）。"""
    from .. import flex
    act = family_action(settings, group_id)
    return act if isinstance(act, dict) else flex.postback_action(act[0], act[1], f"（{act[0]}）")


def join_web_action(settings: Settings, group_id: str | None) -> dict | None:
    """有加入網頁（LIFF，2026-12-16）→〔🙋 我要加入記帳〕的 uri action（開網頁填名字＋別名）；沒有 → None
    （呼叫端照舊用 postback cmd=join 一鍵加入）。"""
    from .. import liff
    url = liff.join_url(settings, group_id) if group_id else None
    return {"type": "uri", "label": JOIN_LABEL, "uri": url} if url else None


# ---- 自動確認名單（2026-12-16）----

def auto_confirm(conn, settings: Settings, ctx: Ctx) -> list | None:
    """名單還沒確認、而且預設名單人數＝群組人數設定（2–12）、啟用成員沒超過 12 人 → 直接確認名單（audit 註明 auto），
    回傳預設名單；否則 None。人數設定從資料庫讀（設定精靈剛改過時 settings 還是舊值）。
    呼叫點（都是會回覆、能告訴大家的時候）：新登記、成員停用／啟用、設定人數。離群（memberLeft）沒有回覆機會，
    只撤銷確認、不自動確認。"""
    if ledger.roster_ready(conn, ctx.group_id):
        return None
    expected = group_conf.load(conn, ctx.group_id, settings).expected_members
    active = ledger.default_roster(conn, ctx.group_id)
    if not group_conf.MIN_MEMBERS <= len(active) == expected <= group_conf.MAX_MEMBERS:
        return None
    if over_limit(conn, ctx.group_id):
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
    """預設名單人數 ≠ 群組人數設定：說清楚差在哪，附「人數改成 N 並確認名單」按鈕。"""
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
    if (blocked := _over_reply(conn, ctx.group_id)) is not None:
        return blocked
    active = ledger.default_roster(conn, ctx.group_id)
    if len(active) != settings.expected_member_count:
        return _count_mismatch(settings, len(active), settings.expected_member_count, group_id=ctx.group_id)
    return _confirm(conn, settings, ctx, active)


def _over_reply(conn, group_id: str, prefix: str = "") -> Reply | None:
    """預設名單沒超過 12 人、但啟用成員超過了（多的是只在指定時才算的人）→ 名單不能確認，請管理員停用沒同行的人。
    預設名單自己就超過 12 人 → None：照舊走 _count_mismatch（那裡本來就會說「最多 12 人」、不給按鈕）。"""
    active, default = ledger.active_count(conn, group_id), len(ledger.default_ids(conn, group_id))
    if active <= group_conf.MAX_MEMBERS or default > group_conf.MAX_MEMBERS:
        return None
    return Reply([f"{prefix}名單上有 {active} 人（{default} 人算進全部分、{active - default} 人{NAMED_ONLY}）"
                  f"\n最多 {group_conf.MAX_MEMBERS} 人；請先停用不一起分帳的成員（成員停用 暱稱）"],
                 {"command": "roster", "error": "roster_count"})


def fix_roster(conn, settings: Settings, ctx: Ctx, n: int) -> Reply:
    """按鈕「人數改成 N 並確認名單」／「確認名單」（cmd=roster_fix&n=N）：管理員／共同管理員才有效。
    群組人數設定改成 N（同 §16-8 設定卡的寫法＋audit）→ 名單確認。按之前名單又變了 → 不動，給新的按鈕。"""
    if not _is_admin(settings, ctx):
        return Reply([NOT_ADMIN_PRESS], {"command": "roster", "error": "forbidden"})
    if (blocked := _over_reply(conn, ctx.group_id)) is not None:
        return blocked
    active = ledger.default_roster(conn, ctx.group_id)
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
        prefix = f"✅ 人數：{n} 人（每筆最多 {group_conf.max_split(conn, settings, ctx.group_id)} 人分）\n"
    return _confirm(conn, settings, ctx, active, prefix)


def roster_gate(conn, settings: Settings, group_id: str, reply: Reply) -> Reply:
    """「全部分」因名單未確認被擋（錯誤訊息以 ROSTER_GATE 開頭）：補一句＋名單按鈕（管理員按才有效）。
    在送出前（delivery）套用，所以記帳、改帳、表單各條路的同一句錯誤都會帶按鈕。"""
    if reply.messages or not reply.texts or not reply.texts[0].startswith(ROSTER_GATE):
        return reply
    action = roster_action(len(ledger.default_roster(conn, group_id)), settings.expected_member_count,
                           allow_shrink=True, over=over_limit(conn, group_id))
    if action is None:
        return reply
    reply.texts = [f"{reply.texts[0]}\n管理員按下面的按鈕確認名單後，再重記這筆", *reply.texts[1:]]
    return with_action(settings, reply, action, "orange")


# ---- 名單變動表（virtual-members §5.5）----

@dataclass(frozen=True)
class RosterSets:
    """某一刻的兩個集合（成員編號）：啟用成員、預設名單。"""
    active: frozenset[int]
    default: frozenset[int]


def roster_sets(conn, group_id: str) -> RosterSets:
    return RosterSets(frozenset(ledger.active_ids(conn, group_id)), frozenset(ledger.default_ids(conn, group_id)))


@dataclass
class RosterChange:
    kind: str                       # more（變多）／fewer（變少，還有 2 人以上）／low（變少到 1 或 0 人）／same（人數沒變）
    confirmed: bool                 # 處理完之後名單是不是已確認
    expected: int                   # 處理完之後的人數設定
    count: int                      # 處理完之後預設名單幾個人
    lines: list[str] = field(default_factory=list)   # 要寫進回覆的句子（新名單／只剩 1 人／沒有人）
    auto: list | None = None        # 這次自動確認了 → 預設名單（給 confirmed_line(auto=True)、confirmed_reply 用）


def roster_changed(conn, settings: Settings, ctx: Ctx, before: RosterSets, after: RosterSets) -> RosterChange:
    """名單動過之後（呼叫端已經寫完成員列）照「預設名單人數的變化」處理人數設定與名單確認——不看是哪個動作：

    | 預設名單 | 名單已確認 | 名單未確認 |
    | 變多；變少但還有 2 人以上 | 人數設定改成新人數、維持已確認（audit：setting＋roster）、回新名單 | 人數對上就自動確認 |
    | 變少到 1 人或 0 人 | 人數設定不動（最低 2）、改成未確認；回「只有○○／沒有人算進全部分」 | 都不動；回同一句 |
    | 人數沒變 | 都不動；人換了才回新名單 | 同左 |

    只回句子，不組按鈕（〔👪 再加一個人〕〔把○○算回去〕由有入口的呼叫端自己加）。呼叫端持有交易。
    適用：代加入、成員卡切換、撤銷建立、新旅程加回，以及管理員停用／啟用不在預設名單的人。
    真人加入／離群、管理員停用／啟用預設名單裡的人不走這裡（照舊撤銷確認）。"""
    gid = ctx.group_id
    ready = ledger.roster_ready(conn, gid)
    expected = group_conf.stored_expected(conn, gid) or settings.base.expected_member_count
    names = ledger.all_names(conn, gid)
    order = sorted(after.default)
    n0, n1 = len(before.default), len(order)
    new_list = f"之後「全部分」是這 {n1} 人：{'、'.join(names[i] for i in order)}"
    if n1 == n0:
        return RosterChange("same", ready, expected, n1, [new_list] if after.default != before.default else [])
    if n1 < n0 and n1 < group_conf.MIN_MEMBERS:
        if ready:
            conn.execute("UPDATE groups SET roster_ready=0 WHERE group_id=?", (gid,))
            ledger.bump_version(conn, gid)
        return RosterChange("low", False, expected, n1, [_low_line(names, before, after)])
    kind = "more" if n1 > n0 else "fewer"
    if not ready:
        auto = auto_confirm(conn, settings, ctx)
        return RosterChange(kind, auto is not None, expected, n1, [], auto)
    if len(after.active) > group_conf.MAX_MEMBERS:
        # 保險：會讓名單超過 12 人的動作，呼叫端本來就該先擋。真的發生了就撤銷確認，不把人數設定寫成超過 12
        conn.execute("UPDATE groups SET roster_ready=0 WHERE group_id=?", (gid,))
        ledger.bump_version(conn, gid)
        return RosterChange(kind, False, expected, n1)
    if n1 != expected:
        group_conf.update(conn, gid, expected_members=n1)
        ledger.audit(conn, gid, ctx.event_id, "setting", ctx.user_id or "", None,
                     {"expected_members": expected}, {"expected_members": n1})
    ledger.audit(conn, gid, ctx.event_id, "roster", ctx.user_id or "", None, None, {"members": order})
    ledger.bump_version(conn, gid)
    return RosterChange(kind, True, n1, n1, [new_list])


def _low_line(names: dict, before: RosterSets, after: RosterSets) -> str:
    """預設名單剩 1 人或 0 人時的那一句。剩 1 人：點名剛被移出、但還在名單上的人（他照樣能付錢、分指定的帳）。"""
    if not after.default:
        return "現在沒有人算進全部分。" + ("大家照樣可以付錢、分指定的帳。" if after.active else "")
    only = names[next(iter(after.default))]
    moved = sorted((before.default - after.default) & after.active)
    others = "、".join(names[i] for i in moved) or ("其他人" if len(after.active) > 1 else "")
    return f"現在只有{only}一個人算進全部分。" + (f"{others}仍然可以付錢、分指定的帳。" if others else "")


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

def add_guide_view(count: int, expected: int, ready: bool, join: dict | None = None, over: bool = False,
                   family: dict | None = None) -> tuple[str, list[str], list[dict], str]:
    """(title, lines, actions, note)；純函式（flex_preview 也用）。名單沒確認或人數對不上 → 附名單按鈕。
    join：加入網頁的 uri action（有 LIFF）→ 按鈕開網頁、說明改成填名字和別名。
    family：家人朋友網頁的 uri action（有 LIFF，VM-06）；None → postback（按下去回打字說明）。"""
    from .. import flex
    first = (f"① 新朋友按下面〔{JOIN_LABEL}〕，填名字和別名就加入" if join is not None
             else f"① 新朋友按下面〔{JOIN_LABEL}〕（或歡迎卡上的登記按鈕）")
    lines = [first,
             "② 管理員按「人數改成 N 並確認名單」（N＝加入後的人數；新人加入後我會給這顆按鈕）",
             "③ 舊帳不變，新人只分加入之後的帳",
             "・加入前就有他的份 → 改那筆：@我 改 #N 分 全部 平分（名單確認後）",
             f"・目前：全部分 {count} 人，人數設定 {expected} 人，名單{'已確認' if ready else '未確認'}"]
    actions = [join if join is not None else flex.postback_action(*flex._menu_pb("join")),
               family if family is not None else flex.postback_action(FAMILY_LABEL, FAMILY_DATA, f"（{FAMILY_LABEL}）")]
    note = WEB_NOTE if join is not None else TYPE_NAME
    if not ready or count != expected:
        if action := roster_action(count, expected, allow_shrink=True, over=over):
            actions.append(flex.postback_action(action[0], action[1], f"（{action[0]}）"))
            note += "｜名單按鈕只有管理員或共同管理員按才有效"
    return "👥 加新朋友（3 步）", lines, actions, note


def add_guide(conn, settings: Settings, ctx: Ctx) -> Reply:
    """唯讀，沒登記也能看。"""
    from .. import flex
    count = len(ledger.default_roster(conn, ctx.group_id))
    title, lines, actions, note = add_guide_view(count, settings.expected_member_count,
                                                 ledger.roster_ready(conn, ctx.group_id),
                                                 join_web_action(settings, ctx.group_id),
                                                 over=over_limit(conn, ctx.group_id),
                                                 family=family_web_action(settings, ctx.group_id))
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
    name = ledger.label(row)
    if bool(row["active"]) == active:
        return Reply([f"{name} 已是{word}狀態"], {"command": "member"})
    # 12 人上限（virtual-members §5.5）：啟用會讓啟用成員超過 12 人 → 不做。預設名單是啟用成員的一部分，
    # 所以擋住啟用成員就同時擋住預設名單；真人自己加入不走這裡（照舊不擋，只是名單無法確認）。
    if active and (n := ledger.active_count(conn, ctx.group_id)) >= group_conf.MAX_MEMBERS:
        return Reply([f"名單上已經有 {n} 人，最多 {group_conf.MAX_MEMBERS} 人，不能再啟用 {name}"
                      f"\n請先停用沒同行的人（成員停用 暱稱），再啟用 {name}"],
                     {"command": "member", "error": "roster_full"})
    before = roster_sets(conn, ctx.group_id)
    conn.execute("UPDATE members SET active=? WHERE member_id=?", (int(active), row["member_id"]))
    ledger.audit(conn, ctx.group_id, ctx.event_id, "member", ctx.user_id, None,
                 {"member_id": row["member_id"], "active": int(not active)},
                 {"member_id": row["member_id"], "active": int(active)})
    ledger.bump_version(conn, ctx.group_id)
    done = f"✅ 已{word} {name}；舊帳不變。"
    if not active:
        released = release_caretaker(conn, ctx, row["member_id"])         # 鐵則 4：停用當下解除負責關係
        # 還有沒有錢要收付看一起結算的單位（joint-settlement §5.2）；組不會因為停用而解散
        units = joint.units(conn, ctx.group_id)
        derivs, *_ = compute(conn, settings, ctx.group_id, ledger.settle_expenses(conn, ctx.group_id))
        amounts = [f"{currency.format_money(d.currency, abs(net))} {'應收' if net > 0 else '應付'}"
                   for d in derivs if (net := settle.unit_pay(d, units, row["member_id"]))]
        if amounts:
            who = joint.short_names(conn, ctx.group_id, units).get(row["member_id"], name)
            done += f"\n{who}還有 {'、'.join(amounts)}；停用後不分新帳，舊的錢照樣可以登記還款"
        if released:
            done += f"\n{name}負責的{'、'.join(ledger.label(r) for r in released)}現在沒有人負責"
    if not row["in_default"]:
        # 只在指定時才算的人：預設名單沒動 → 照名單變動表，不撤銷確認、不動人數設定（以前一律撤銷）
        roster_changed(conn, settings, ctx, before, roster_sets(conn, ctx.group_id))
        return Reply([f"{done}\n{name} 本來就{NAMED_ONLY}，「全部分」的名單不變"], {"command": "member"})
    conn.execute("UPDATE groups SET roster_ready=0 WHERE group_id=?", (ctx.group_id,))   # 預設名單裡的人：照舊撤銷
    if (now := auto_confirm(conn, settings, ctx)) is not None:   # 剛好跟人數設定一樣：自動確認
        return confirmed_reply(settings, ctx, Reply([f"{done}\n{confirmed_line(now, auto=True)}"],
                                                     {"command": "member"}))
    count = len(ledger.default_roster(conn, ctx.group_id))
    action = roster_action(count, settings.expected_member_count, allow_shrink=True,
                           over=over_limit(conn, ctx.group_id))
    tail = f"按〔{action[0]}〕確認名單" if action else "名單需重新確認（人數對上會自動確認）"
    return with_action(settings, Reply([f"{done}\n目前 {count} 人，人數設定 {settings.expected_member_count} 人；{tail}"],
                                       {"command": "member"}), action)


def release_caretaker(conn, ctx: Ctx, caretaker_id: int) -> list:
    """負責人不再有效（被停用）的當下：他負責的人 caretaker_id 清成 NULL、settle_joint 設回 0（virtual-members
    §5.2 鐵則 4），每位寫一筆 audit。回傳被解除的列。重新啟用不會自己恢復。"""
    released = virtual.release_cared(conn, ctx.group_id, [caretaker_id])
    for r in released:
        ledger.audit(conn, ctx.group_id, ctx.event_id, "member", ctx.user_id or "", None,
                     {"member_id": r["member_id"], "caretaker_id": r["caretaker_id"], "settle_joint": r["settle_joint"]},
                     {"member_id": r["member_id"], "caretaker_id": None, "settle_joint": 0})
    return released


def _members(conn, ctx: Ctx, words: list[str], *, repayment: bool = False) -> list[int] | str:
    """付款人／分攤者：暱稱、@mention、我、全部（已確認名單）。錯誤回字串。"""
    roster = Roster(conn, ctx.group_id)
    ids: list[int] = []
    for w in words:
        if w in ("全部", "大家", "全員"):
            if not roster.ready:
                return "名單尚未確認，請直接寫出分攤者姓名"
            ids += [r["member_id"] for r in roster.default]     # 「全部」＝預設名單（virtual-members §5.5）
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
        if row is None or not row["registered"] or virtual.is_void(row) or (not repayment and not row["active"]):
            eligible = "已登記" if repayment else "已登記、啟用中"
            return f"找不到{eligible}的成員「{w}」"
        ids.append(row["member_id"])
    if len(set(ids)) != len(ids):
        return "成員重複了"
    return ids
