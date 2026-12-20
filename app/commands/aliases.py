"""別名（暱稱以外也認得的名字；整個群組不可重複）。"""

from __future__ import annotations

import re

from .. import entries, ledger, virtual
from ..config import Settings
from ..context import Ctx, Reply
from ..entries import Roster
from ..text_parser import PLACEHOLDER, norm_name, normalize

from .common import _is_admin, _sender_ok
from .members import _bad_nickname, _name_owner

MAX_ALIASES = 5
ALIAS_CURRENCY = {"rm", "myr", "twd", "nt", "ntd", "usd", "nt$"}
ALIAS_FORMAT = "格式：別名 R Re（幫自己加）／別名 刪 Re／別名（看自己的）；管理員：別名 帥哥馬克 馬克、別名 帥哥馬克 刪 馬克"


def _bad_alias(name: str) -> str | None:
    if err := _bad_nickname(name):
        return err.replace("暱稱", "別名").replace("我是 阿明", "別名 R")
    if norm_name(name) in ALIAS_CURRENCY:
        return f"「{name}」是幣別，不能當別名"
    return None


def alias_cmd(conn, settings: Settings, ctx: Ctx, arg: str) -> Reply:
    if not _sender_ok(conn, settings, ctx):
        return Reply([entries.NOT_REGISTERED], {"error": "not_registered"})
    roster = Roster(conn, ctx.group_id)
    me = roster.by_user.get(ctx.user_id or "")
    words = arg.split()
    target = me
    if (row := _alias_target(roster, ctx, words)) is not None:   # 第一個詞是某位成員 → 改那個人的
        if not may_edit(conn, settings, ctx, me, row):            # 別人的：管理員，或他的有效負責人
            return Reply([forbidden_text(row)], {"error": "forbidden"})
        target, words = row, words[1:]
    if target is None:
        return Reply([entries.NOT_REGISTERED], {"error": "not_registered"})
    current = entries.aliases_of(target)
    who = ledger.label(target)
    if not words:
        shown = "、".join(current) if current else "（還沒有）"
        return Reply([f"🏷 {who} 的別名：{shown}\n{ALIAS_FORMAT}"], {"command": "alias"})
    if words[0] == "刪":
        words = [words[0], *(w for w in (x.strip(_QUOTES) for x in words[1:]) if w)]
        gone = {norm_name(w) for w in words[1:]}
        if not gone:
            return Reply([ALIAS_FORMAT], {"error": "format"})
        kept = [a for a in current if norm_name(a) not in gone]
        if len(kept) == len(current):
            return Reply([f"{who} 沒有這個別名：{'、'.join(words[1:])}"], {"error": "alias_missing"})
        _save_aliases(conn, ctx, target, current, kept)
        return Reply([f"🏷 已刪除；{who} 的別名：{'、'.join(kept) or '（沒有了）'}"], {"command": "alias"})
    new = list(current)
    for w in _alias_args(" ".join(words)).split():     # 「別名 R，Re」也行（刪除不拆，舊的怪別名照樣刪得掉）
        if err := _bad_alias(w):
            return Reply([err], {"error": "alias_invalid"})
        norm = norm_name(w)
        if norm in {norm_name(a) for a in new}:
            continue                                      # 自己已經有：略過
        owner = _name_owner(conn, ctx.group_id, norm)
        if owner is not None:
            return Reply([f"「{w}」已經是 {ledger.label(owner)} 的暱稱或別名，請換一個"], {"error": "alias_taken"})
        new.append(w)
    if len(new) > MAX_ALIASES:
        return Reply([f"每人最多 {MAX_ALIASES} 個別名"], {"error": "alias_invalid"})
    _save_aliases(conn, ctx, target, current, new)
    return Reply([f"🏷 已設定；{who} 的別名：{'、'.join(new)}\n（記帳時「R付」「我跟R分」都認得）"],
                 {"command": "alias"})


ALIAS_FORBIDDEN = "只有管理員可以幫別人設別名；幫自己加請打：別名 R Re"


def may_edit(conn, settings: Settings, ctx: Ctx, me, row) -> bool:
    """可以改 row 的別名：自己、管理員，或 row 是代加入的人而發話者是他現在有效的負責人（virtual-members §5.13）。"""
    if me is not None and row["member_id"] == me["member_id"]:
        return True
    if _is_admin(settings, ctx):
        return True
    return (me is not None and virtual.is_virtual(row) and row["caretaker_id"] == me["member_id"]
            and virtual.valid_caretaker(conn, ctx.group_id, me["member_id"]))


def forbidden_text(row) -> str:
    if virtual.is_virtual(row):
        name = ledger.label(row)
        return f"只有負責{name}的人或管理員可以幫{name}設別名；幫自己加請打：別名 R Re"
    return ALIAS_FORBIDDEN


def _alias_target(roster: Roster, ctx: Ctx, words: list[str]):
    """「別名 <成員> …」的第一個詞是某位成員（名字、別名或 @mention）→ 那個人的 row；不是 → None。"""
    if not words or words[0] == "刪":
        return None
    if m := PLACEHOLDER.fullmatch(words[0]):
        uid = ctx.mentions[int(m[1])] if int(m[1]) < len(ctx.mentions) else None
        return roster.by_user.get(uid) if uid else None
    return roster.by_name.get(norm_name(words[0]))


def _alias_other(roster: Roster, ctx: Ctx, line: str):
    """這行「別名 …」改的是別人的別名 → 那個人的 row；改自己或不是別名指令 → None。"""
    if not line.startswith("別名 "):
        return None
    row = _alias_target(roster, ctx, line[3:].split())
    me = roster.by_user.get(ctx.user_id or "")
    return row if row is not None and (me is None or row["member_id"] != me["member_id"]) else None


def _save_aliases(conn, ctx: Ctx, row, before: list[str], after: list[str]) -> None:
    import json
    conn.execute("UPDATE members SET aliases=? WHERE member_id=?",
                 (json.dumps(after, ensure_ascii=False), row["member_id"]))
    ledger.audit(conn, ctx.group_id, ctx.event_id, "member", ctx.user_id, None,
                 {"member_id": row["member_id"], "aliases": before}, {"member_id": row["member_id"], "aliases": after})
    ledger.bump_version(conn, ctx.group_id)


_SEP = re.compile(r"\s+(?:和|跟|或|還有)\s+|[\s、,，/;；]+")   # 連接詞要前後有空白（「阿和」不拆）
_STRIP = ":：;；,，、.。!！?？「」『』\"'()（）[]【】"
_QUOTES = "「」『』\"'“”‘’"
# 使用者原話有刪／換的意思：就算 LLM 只回「加別名」也不直接跑，給確認卡讓他看清楚會發生什麼
_ALIAS_CHANGE_WORDS = re.compile(r"刪|移除|拿掉|去掉|不要|改成|改為|換成|取代|更正")


def _alias_args(rest: str) -> str:
    """「R，Re、阿R」→「R Re 阿R」：，,、；; 和空白都算分隔，每個詞去掉頭尾標點。
    「刪 X Y」不拆不去標點（舊的怪別名如「還有:R」照樣刪得掉），只去掉名字外圍的引號。"""
    parts = normalize(rest).split()
    if parts and parts[0] == "刪":
        return " ".join(["刪", *(w for w in (x.strip(_QUOTES) for x in parts[1:]) if w)])
    words = (w.strip(_STRIP) for w in _SEP.split(normalize(rest)))
    return " ".join(w for w in words if w)
