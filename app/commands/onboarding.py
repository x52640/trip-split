"""第一次設定自己帶路（2026-12-16，SPEC §7.1「加入卡」、§16-8）：

- 加入卡「🙋 誰要一起記帳？」＋〔🙋 我要加入記帳〕（cmd=join）：任何人按 → 用他的 LINE 顯示名稱登記；
  每按一次回新的進度卡（LINE 卡片不能原地更新）。設定精靈最後一步、`@我 加入`、中途接回都出這張。
- 人到齊自動確認名單（members.auto_confirm）；確認的那一刻附開始使用卡（members.confirmed_reply）。
- 中途接回（nudge）：精靈沒做完 → 管理員看到「還差 N 步」＋那一步的卡（有設定網頁時改〔⚙️ 開始設定〕卡）；
  名單沒確認 → 加入卡。
  只在 `@我`（空白）、說明、設定這類字，以及 LLM 判斷是閒聊時附上；記帳、查詢等明確的話不攔。
- 沒登記的人被擋（「請先登記」）或閒聊提示：送出前補〔🙋 我要加入記帳〕quick reply（join_gate）。
- 有加入網頁（LIFF，2026-12-16）：上面這些〔🙋 我要加入記帳〕都改成開網頁（members.join_web_action），
  在網頁填名字＋別名、以本人名義送出「🙋 加入：…」→ liff_join.liff_join 登記。沒設定 LIFF → 照舊一鍵加入。
"""

from __future__ import annotations

from .. import group_conf, ledger, virtual
from ..config import Settings
from ..context import Ctx, Reply
from ..text_parser import normalize

from .common import _is_admin, combine
from .readd import entry_pair as readd_pair, stale_count
from .members import (FAMILY_DATA, JOIN_LABEL, NAMED_ONLY, TYPE_NAME, WEB_NOTE, _bad_nickname, _name_taken, family_pair,
                      family_web_action, join_action_pair, join_web_action, over_limit, register, roster_action)

JOIN_WORDS = {"加入", "我要加入", "加入記帳"}       # 整句只有這個字才算；口語（「我也要一起記帳」）由 LLM 對應到「加入」
JOIN_TITLE = "🙋 誰要一起記帳？"
JOIN_HOW = f"要一起分帳的人，各按一下〔{JOIN_LABEL}〕，用你的 LINE 名稱加入"
JOIN_HOW_WEB = f"要一起分帳的人，各按一下〔{JOIN_LABEL}〕，填你的名字和別名就能加入"
WIZARD_STEPS = {"country": 3, "dates": 2, "members": 1}   # setup_step → 還差幾步（精靈：國家→日期→人數）
TYPE_FALLBACK = "請改打：@我 我是 暱稱"


def join_view(names: list[str], expected: int | None, ready: bool, shrink: bool,
              web: bool = False, over: bool = False, named: list[str] | None = None,
              readd: int = 0) -> tuple[str, list[str], list, str]:
    """加入卡（純函式；flex_preview 也用）。names：預設名單（算進全部分的人；人數設定比的是這份）；
    expected None＝精靈還沒設人數。over：啟用成員超過 12 人（名單不能確認，不給名單按鈕）。
    shrink：人數不足時給〔不等了，就這 N 人〕（管理員主動看的卡才給；有人剛加入的回覆不給，同 2026-12-11 決定）。
    web：有加入網頁 → 說明改成「填名字和別名」（按鈕仍回 (字, "cmd=join")，由 join_card 換成開網頁）。
    named：已加入、但只在指定時才算的人（不算進進度；另列一行，自己切出去的人也看得到自己的名字）。
    readd：上一趟、還沒加回的家人朋友人數 → 〔加回上次的 N 位家人朋友〕（0 不出；virtual-members §5.12）。
    回傳 (title, lines, actions〔(字, data)〕, note)。"""
    count = len(names)
    total = f"{count}／{expected}" if expected else f"{count} 人"
    progress = f"已加入 {count}／{expected} 人" if expected else f"已加入 {count} 人"
    if expected and count < expected:
        progress += f"，還差 {expected - count} 人"
    lines = [JOIN_HOW_WEB if web else JOIN_HOW,
             f"{progress}：{'、'.join(names)}" if names else f"還沒有人加入（{total}）"]
    if named:
        lines.append(f"{NAMED_ONLY}：{'、'.join(named)}")
    actions = [join_action_pair(), family_pair()]       # 〔👪 幫家人或朋友加入〕：沒進群組的人（virtual-members §5.5 文案）
    if (back := readd_pair(readd)) is not None:
        actions.append(back)
    action = None if ready or expected is None else roster_action(count, expected, allow_shrink=shrink, over=over)
    if ready:
        lines.append("・名單已確認，可以開始記帳；之後才來的新朋友也按這顆加入")
    elif expected is None:
        lines.append("・管理員設好人數後，人到齊會自動確認名單")
    elif over:
        lines.append(f"・超過 {group_conf.MAX_MEMBERS} 人上限：請管理員停用不一起分帳的成員")
    elif count < expected:
        lines.append(f"・人到齊（{expected} 人）會自動確認名單，就能開始記帳")
        lines.append(f"・有人不來了：管理員按〔{action[0]}〕" if action else "・有人不來了：管理員 @我 一下，會給〔不等了〕按鈕")
    elif count > expected:
        lines.append(f"・比人數設定多 {count - expected} 人：管理員按〔{action[0]}〕" if action
                     else f"・超過 {group_conf.MAX_MEMBERS} 人上限：請管理員停用不一起分帳的成員")
    elif action:
        lines.append(f"・人到齊了：管理員按〔{action[0]}〕就能開始")
    if action:
        actions.append(action)
    note = (WEB_NOTE if web else TYPE_NAME) + ("｜名單按鈕只有管理員或共同管理員按才有效" if action else "")
    return JOIN_TITLE, lines, actions, note


def join_card(conn, settings: Settings, ctx: Ctx, prefix: str | None = None, shrink: bool = True,
              result: dict | None = None, title: str | None = None, head: list[str] | None = None) -> Reply:
    """加入卡（讀資料庫：目前名單、人數設定、精靈做到哪）。卡片關著 → 文字＋quick reply。
    title／head：換標題、在說明前面多放幾行（設定網頁送出後的「設定好了」卡：設定摘要＋加入進度一張卡）。"""
    from .. import flex
    conf = group_conf.load(conn, ctx.group_id, settings)
    labels = virtual.labels(conn, ctx.group_id)                                     # 「奶奶（阿明負責）」
    names = [labels[r["member_id"]] for r in ledger.default_roster(conn, ctx.group_id)]     # 進度比的是預設名單
    named = [labels[r["member_id"]] for r in ledger.active_roster(conn, ctx.group_id) if not r["in_default"]]
    expected = None if conf.setup_step in WIZARD_STEPS else conf.expected_members
    web = join_web_action(settings, ctx.group_id)
    default_title, lines, pairs, note = join_view(names, expected, ledger.roster_ready(conn, ctx.group_id), shrink,
                                                  web=web is not None, over=over_limit(conn, ctx.group_id),
                                                  named=named, readd=stale_count(conn, ctx.group_id))
    title = title or default_title
    lines = ([prefix] if prefix else []) + (head or []) + lines
    family = family_web_action(settings, ctx.group_id)                              # 有 LIFF：開家人朋友頁
    acts = [web if web is not None and data == "cmd=join" else family if family is not None and data == FAMILY_DATA
            else flex.postback_action(label, data, f"（{label}）") for label, data in pairs]
    msg = flex.action_card(title, lines, acts, note, accent=flex.GREEN, primary=1) if settings.settle_flex else None
    return Reply(["\n".join([title, *lines, note])], {"command": "join_card", **(result or {})},
                 messages=[msg] if msg else None, quick=None if msg else acts)


def join_press(conn, settings: Settings, ctx: Ctx) -> Reply:
    """〔🙋 我要加入記帳〕（cmd=join）：任何人按 → 用他的 LINE 名稱登記（名稱由 worker 先向 LINE 取、存進
    display_name）。已加入 → 說已加入＋進度；名稱不能用／重複／取不到 → 說明＋請他打 @我 我是 暱稱（唯一的打字退路）。
    成功 → 人到齊就自動確認＋開始使用卡，否則新的進度卡（不給縮小人數按鈕）。
    有加入網頁（LIFF）時，這顆 postback 只剩舊卡片上的會被按到 → 不一鍵登記，回加入卡（按鈕開網頁填名字）。"""
    if not ctx.user_id:
        return Reply(["無法辨識你的 LINE 身分，請稍後再試"], {"command": "join", "error": "no_user_id"})
    row = ledger.member_by_user(conn, ctx.group_id, ctx.user_id)
    if row is not None and row["registered"]:
        return already_joined(conn, settings, ctx, row, "join")
    if join_web_action(settings, ctx.group_id) is not None:
        return join_card(conn, settings, ctx, f"按下面〔{JOIN_LABEL}〕，填你的名字和別名就能加入", shrink=False,
                         result={"command": "join", "web": True})
    # 上一趟的成員（〔結束這趟〕後設回未加入、暱稱保留；settlement-report §5.7 Q13）→ 用舊暱稱；否則 LINE 名稱
    name = normalize((row["nickname"] or row["display_name"]) if row is not None else "")
    if not name:
        return Reply([f"取不到你的 LINE 名稱。{TYPE_FALLBACK}"], {"command": "join", "error": "no_name"})
    if reason := _bad_nickname(name):
        return Reply([f"你的 LINE 名稱「{name}」不能直接當暱稱（{reason}）。{TYPE_FALLBACK}"],
                     {"command": "join", "error": "nickname"})
    if _name_taken(conn, ctx.group_id, ctx.user_id, name):
        return Reply([f"「{name}」這個名字已經有人用了。{TYPE_FALLBACK}（換個名字）"],
                     {"command": "join", "error": "nickname_taken"})
    reply = register(conn, settings, ctx, name)
    if "error" in reply.result:                                    # 理論上上面都擋掉了；保險
        reply.texts = [f"{reply.texts[0]}\n{TYPE_FALLBACK}"]
        reply.result["command"] = "join"
        return reply
    if reply.result.get("roster_confirmed"):                       # 最後一位：自動確認＋開始使用卡
        reply.result["command"] = "join"
        return reply
    return join_card(conn, settings, ctx, f"✅ {name} 加入了！", shrink=False,
                     result={"command": "join", "new": True})


def already_joined(conn, settings: Settings, ctx: Ctx, row, command: str) -> Reply:
    """已登記的人又按加入／送出加入：停用 → 請管理員啟用；否則「你已經加入了」＋進度卡。"""
    if not row["active"]:
        return Reply([f"你（{ledger.label(row)}）被管理員停用了；要恢復請管理員打 @我 成員啟用 {ledger.label(row)}"],
                     {"command": command, "error": "inactive"})
    return join_card(conn, settings, ctx, f"你已經加入了（{ledger.label(row)}）", shrink=False,
                     result={"command": command, "already": True})


def nudge(conn, settings: Settings, ctx: Ctx) -> Reply | None:
    """設定中途接回：精靈沒做完 → 管理員：「還差 N 步」＋那一步的卡（精靈模式，做完接下一步）；
    其他人：加入卡（可以先加入）。精靈做完但名單沒確認 → 加入卡。都好了 → None。"""
    from .. import setup
    conf = group_conf.load(conn, ctx.group_id, settings)
    if not conf.enabled:
        return None
    if conf.setup_step in WIZARD_STEPS:
        if setup._can_edit(settings, conf, ctx.user_id):
            if setup.web_action(settings, ctx.group_id) is not None:   # 有設定網頁：〔⚙️ 開始設定〕卡（標題已說沒做完）
                return setup.resume(conn, settings, ctx, conf, None)
            return setup.resume(conn, settings, ctx, conf,
                                f"⏳ 設定還差 {WIZARD_STEPS[conf.setup_step]} 步，從這裡接著做（之後大家按按鈕加入就能記帳）")
        return join_card(conn, settings, ctx, "管理員還在設定（國家、日期、人數）；要一起記帳的人可以先加入",
                         result={"nudge": "wizard"})
    if ledger.roster_ready(conn, ctx.group_id):
        return None
    return join_card(conn, settings, ctx, "⏳ 還差一步：大家加入記帳，人到齊就能開始",
                     result={"nudge": "roster"})


def with_nudge(conn, settings: Settings, ctx: Ctx, reply: Reply, bare: bool = False) -> Reply:
    """在回覆後面接「還差這一步」（沒有就原樣）。bare：`@我` 後面沒寫字 → 只回「還差這一步」。"""
    extra = nudge(conn, settings, ctx)
    if extra is None:
        return reply
    if bare:
        return extra
    return combine(settings, reply, extra)


def chat_nudge(conn, settings: Settings, ctx: Ctx, reply: Reply, registered: bool) -> Reply:
    """LLM 判斷是閒聊：管理員（設定沒做完／名單沒確認）或還沒登記的人 → 後面接「還差這一步」。
    已登記的一般成員不接（避免每句閒聊都貼卡）。"""
    if registered and not _is_admin(settings, ctx):
        return reply
    return with_nudge(conn, settings, ctx, reply)


def join_gate(reply: Reply, settings: Settings | None = None, group_id: str | None = None) -> Reply:
    """送出前：「請先登記」（error=not_registered）或閒聊的登記提示（register_hint）→ 補〔🙋 我要加入記帳〕
    quick reply（文字不變成卡片，各條路的同一句都會帶）。已經有卡片或 quick reply → 不動。
    settings＋group_id 給了而且有加入網頁 → 按鈕開網頁、句子改成「填名字就能加入」。"""
    from .. import flex
    result = reply.result or {}
    if reply.messages or reply.quick or not reply.texts:
        return reply
    web = join_web_action(settings, group_id) if settings is not None else None
    if result.get("error") == "not_registered":
        how = "填名字就能加入" if web is not None else "用 LINE 名稱加入"
        reply.texts = [f"{reply.texts[0]}\n或按下面〔{JOIN_LABEL}〕，{how}", *reply.texts[1:]]
    elif not result.get("register_hint"):
        return reply
    reply.quick = [web if web is not None else flex.postback_action(*flex._menu_pb("join"))]
    return reply
