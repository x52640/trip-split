"""加入網頁（2026-12-16，SPEC §7.1「加入網頁」）：〔🙋 我要加入記帳〕開 LIFF 頁，自己填暱稱＋別名再加入。

- 開頁：POST /liff/api/join（main.py）→ join_data：已加入／被停用／建議暱稱／群組裡已被用的名字／規則（唯讀）。
- 送出：網頁以本人名義在群組發「🙋 加入：Remus｜別名：R、林林」（格式在 app/liff.py）→ 機器人免 @ 辨識 →
  liff_join：身分是 webhook 的發訊者；規則同打字「我是」＋「別名」，暱稱和別名同一個交易一起寫。
  錯誤一律附〔🙋 我要加入記帳〕（開回網頁），不再叫人打 @我 我是 暱稱（打字仍可用）。
"""

from __future__ import annotations

import re

from .. import entries, ledger, liff
from ..config import Settings
from ..context import Ctx, Reply
from ..text_parser import norm_name, normalize

from .aliases import ALIAS_CURRENCY, MAX_ALIASES, _bad_alias, _save_aliases
from .members import (JOIN_LABEL, NAME_BAD_CHARS, RESERVED_NAMES, _bad_nickname, _name_owner, _name_taken,
                      join_action_pair, join_web_action, register)
from .onboarding import already_joined, join_card

MAX_NAME = 20


def suggest_nickname(display: str) -> str:
    """LINE 顯示名稱 → 建議暱稱：能直接用就用；不能用就取第一段（「Remy Hsiung」→「Remy」），
    再不行就拿掉不能用的字（空白、數字、符號）。都不行 → 空字串（讓本人自己填）。"""
    name = normalize(display or "")
    if not name:
        return ""
    if not _bad_nickname(name):
        return name
    for cand in (name.split()[0], name):
        cand = re.sub(r"\d", "", NAME_BAD_CHARS.sub("", cand))[:MAX_NAME]
        if cand and not _bad_nickname(cand):
            return cand
    return ""


def _taken_names(conn, group_id: str, user_id: str) -> list[str]:
    """群組裡別人已在用的暱稱與別名（給網頁即時提示；不含 userId）。"""
    out: dict[str, str] = {}
    for r in conn.execute("SELECT * FROM members WHERE group_id=? AND line_user_id<>? ORDER BY member_id",
                          (group_id, user_id)):
        names = ([r["nickname"]] if r["nickname"] and r["nickname_norm"] and r["registered"] else []) \
            + (entries.aliases_of(r) if r["registered"] else [])
        for n in names:
            out.setdefault(norm_name(n), n)
    return list(out.values())


def join_data(db, group_id: str, user_id: str, line_name: str | None) -> dict | None:
    """加入網頁開頁時的資料（唯讀）。line_name：向 LINE 取到的群組成員顯示名稱（取不到 None）。
    不在這個群組（沒出現過、LINE 也查不到）→ None。"""
    with db.read() as conn:
        row = ledger.member_by_user(conn, group_id, user_id)
        if row is None and not line_name:
            return None
        if row is not None and row["registered"]:
            return {"status": "joined" if row["active"] else "inactive", "name": ledger.label(row),
                    "aliases": entries.aliases_of(row)}
        taken = _taken_names(conn, group_id, user_id)
    # 上一趟的成員（〔結束這趟〕後設回未加入、暱稱保留；settlement-report §5.7 Q13）→ 預填舊暱稱
    old = normalize(row["nickname"] or "") if row is not None and row["nickname"] else ""
    display = old or normalize(line_name or (row["display_name"] if row is not None else "") or "")
    return {
        "status": "new",
        "lineName": display,
        "suggest": suggest_nickname(display),
        "taken": taken,
        "rules": {"maxName": MAX_NAME, "maxAliases": MAX_ALIASES, "reserved": sorted(RESERVED_NAMES),
                  "currency": sorted(ALIAS_CURRENCY)},
    }


def _error(settings: Settings, ctx: Ctx, text: str, code: str) -> Reply:
    """加入失敗：原因＋〔🙋 我要加入記帳〕（開回網頁重填）。卡片關著 → 文字＋quick reply。"""
    from .. import flex
    act = join_web_action(settings, ctx.group_id)
    if act is None:                                  # LIFF 剛被關掉：退回一鍵加入的按鈕
        label, data = join_action_pair()
        act = flex.postback_action(label, data, f"（{label}）")
    text = f"{text}\n按下面〔{JOIN_LABEL}〕重新填"
    msg = flex.text_card(text, [{"type": "button", "style": "primary", "height": "sm", "flex": 1, "action": act}],
                         flex.RED) if settings.settle_flex else None
    return Reply([text], {"command": "liff_join", "error": code}, messages=[msg] if msg else None,
                 quick=None if msg else [act])


def _check_aliases(conn, ctx: Ctx, name: str, raw: tuple[str, ...]) -> list[str] | str:
    """別名：去重（跟暱稱一樣的略過）、每個照打字「別名」的規則檢查、不能是別人的名字。錯誤回字串。"""
    own = norm_name(name)
    out: list[str] = []
    for a in raw:
        a = normalize(a)
        if norm_name(a) == own or norm_name(a) in {norm_name(x) for x in out}:
            continue
        if err := _bad_alias(a):
            return f"別名「{a}」不能用：{err}"
        owner = _name_owner(conn, ctx.group_id, norm_name(a))
        if owner is not None and owner["line_user_id"] != ctx.user_id:
            return f"別名「{a}」已經是 {ledger.label(owner)} 的名字或別名，請換一個"
        out.append(a)
    if len(out) > MAX_ALIASES:
        return f"別名最多 {MAX_ALIASES} 個"
    return out


def liff_join(conn, settings: Settings, ctx: Ctx, raw: str) -> Reply:
    """群組裡收到「🙋 加入：…」（不用 @；只在有 LIFF 時辨識）。結果同〔🙋 我要加入記帳〕：登記＋別名，
    人到齊自動確認＋開始使用卡，否則新的進度卡「✅ X 加入了！」。"""
    try:
        e = liff.parse_join(raw)
    except liff.FormatError as exc:
        return _error(settings, ctx, str(exc), "liff_format")
    if not ctx.user_id:
        return Reply(["無法辨識你的 LINE 身分，請稍後再試"], {"command": "liff_join", "error": "no_user_id"})
    row = ledger.member_by_user(conn, ctx.group_id, ctx.user_id)
    if row is not None and row["registered"]:
        return already_joined(conn, settings, ctx, row, "liff_join")
    name = normalize(e.name)
    if reason := _bad_nickname(name):
        return _error(settings, ctx, f"名字「{name}」不能用：{reason}", "nickname")
    if _name_taken(conn, ctx.group_id, ctx.user_id, name):
        return _error(settings, ctx, f"「{name}」這個名字已經有人用了，請換一個", "nickname_taken")
    aliases = _check_aliases(conn, ctx, name, e.aliases)
    if isinstance(aliases, str):
        return _error(settings, ctx, aliases, "alias")
    note = f"（別名：{'、'.join(aliases)}）" if aliases else ""
    reply = register(conn, settings, ctx, name, note)
    if "error" in reply.result:                                    # 理論上上面都擋掉了；保險
        return _error(settings, ctx, reply.texts[0], reply.result["error"])
    if aliases:
        me = ledger.member_by_user(conn, ctx.group_id, ctx.user_id)
        _save_aliases(conn, ctx, me, entries.aliases_of(me), aliases)
    if reply.result.get("roster_confirmed"):                       # 最後一位：自動確認＋開始使用卡
        reply.result["command"] = "liff_join"
        return reply
    return join_card(conn, settings, ctx, f"✅ {name} 加入了！{note}", shrink=False,
                     result={"command": "liff_join", "new": True, "aliases": len(aliases)})
