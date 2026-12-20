"""成員解析：名單、把「我／@某人／名字」對到成員、分攤者。"""

from __future__ import annotations

import json

from .. import group_conf, ledger, virtual
from ..context import Ctx
from ..extractor import MemberRef
from ..text_parser import Parsed, Who, norm_name
from .model import ROSTER_NOT_READY, EntryError, UnknownMember

# ---- 成員解析 ----

class Roster:
    def __init__(self, conn, group_id: str):
        rows = conn.execute("SELECT * FROM members WHERE group_id=? ORDER BY member_id",
                            (group_id,)).fetchall()
        self.by_id = {r["member_id"]: r for r in rows}          # 含作廢列：只給「用編號查舊名字」
        # 用 userId 認人只認真人（virtual-members §5.2 鐵則 5）；代加入與作廢列的合成 userId 不進來
        self.by_user = {r["line_user_id"]: r for r in rows if virtual.is_line(r)}
        # 作廢列一律不進名單（鐵則 6）；正常資料的作廢列本來就未登記，這裡不靠那個旗標
        self.registered = [r for r in rows if r["registered"] and not virtual.is_void(r)]
        # 兩個集合（virtual-members §5.5）：active＝啟用成員（可以付錢、被指定分攤、選單、給模型的名單）；
        # default＝預設名單（啟用而且 in_default=1：「全部分／沒寫誰分／N 人分／除了某某」展開成的人）
        self.active = [r for r in self.registered if r["active"]]
        self.default = [r for r in self.active if r["in_default"]]
        self.by_name: dict[str, object] = {}
        for r in self.registered:
            for n in [r["nickname_norm"], *json.loads(r["aliases"] or "[]")]:
                if n:
                    self.by_name[norm_name(n)] = r
        self.ready = ledger.roster_ready(conn, group_id)
        self._expected = group_conf.stored_expected(conn, group_id)

    def max_split(self, settings) -> int:
        """每筆分攤上限，照這份名單載入當下的資料庫算（同 group_conf.max_split；不用 settings.max_split 的舊值）。"""
        return group_conf.split_limit(self._expected or settings.base.expected_member_count,
                                      len(self.active) - len(self.default))

    def names(self) -> list[str]:
        return list(self.by_name)

    def label(self, member_id: int) -> str:
        return ledger.label(self.by_id[member_id])


def who(roster: Roster, ctx: Ctx, sender, ref: Who):
    """把一個人的指稱解析成本群組已登記、啟用中的成員列。"""
    if ref.kind == "me":
        return sender
    if ref.kind == "mention":
        idx = int(ref.value)
        uid = ctx.mentions[idx] if idx < len(ctx.mentions) else None
        row = roster.by_user.get(uid) if uid else None
        if row is None or not row["registered"]:
            raise EntryError("被 @ 的人還沒登記（請對方 @我 我是 暱稱）")
    else:
        row = roster.by_name.get(norm_name(ref.value))
        if row is None:
            raise UnknownMember(f"找不到成員「{ref.value}」（@我 成員 可查名單）", ref.value,
                                similar_members(roster, ref.value))
    if not row["active"]:
        raise EntryError(f"「{ledger.label(row)}」已停用")
    return row


def aliases_of(row) -> list[str]:
    return list(json.loads(row["aliases"] or "[]"))


def llm_name(row) -> str:
    """給 LLM 的成員名：「Remus（別名：R、Re）」。"""
    al = aliases_of(row)
    return ledger.label(row) + (f"（別名：{'、'.join(al)}）" if al else "")


def member_refs(roster: Roster) -> list[MemberRef]:
    """給模型的名單（virtual-members §5.6）：全部啟用成員。代加入的人多 cared_by（有效負責人的 key）；
    不在預設名單的人 in_all=False。四條路（一般文字、圖片、回答提問、回覆記帳卡）都用這一份；不含任何 userId。"""
    out = []
    for r in roster.active:
        by = virtual.caretaker_row(r, roster.active)
        out.append(MemberRef(f"m{r['member_id']}", llm_name(r), f"m{by['member_id']}" if by is not None else None,
                             bool(r["in_default"])))
    return out


def similar_members(roster: Roster, name: str, limit: int = 4) -> list:
    """打錯字的名字 → 相近的啟用成員（最多 4 位）。"""
    from difflib import SequenceMatcher
    q = norm_name(name)
    scored = []
    for r in roster.active:
        best = 0.0
        for n in [norm_name(r["nickname"] or ""), *(norm_name(a) for a in aliases_of(r))]:
            if not n:
                continue
            ratio = SequenceMatcher(None, q, n).ratio()
            if (len(n) > 1 and len(q) > 1 and (q in n or n in q)) or ratio >= 0.5:
                best = max(best, ratio, 0.5)
        if best:
            scored.append((-best, r["member_id"], r))
    return [r for _, _, r in sorted(scored, key=lambda x: (x[0], x[1]))[:limit]]


def resolve_split(roster: Roster, ctx: Ctx, sender, parsed: Parsed,
                  max_split: int = ledger.MAX_SPLIT) -> tuple[int, list[int]]:
    payer = who(roster, ctx, sender, parsed.payer) if parsed.payer else sender
    split = parsed.split
    default_ids = [r["member_id"] for r in roster.default]     # 「全部」＝預設名單，不是所有啟用成員
    if split is None or split.kind in ("default", "all", "count", "exclude"):
        if not roster.ready:
            raise EntryError(ROSTER_NOT_READY)
    if split is None or split.kind in ("default", "all"):
        ids = default_ids
    elif split.kind == "count":
        if split.count != len(default_ids):
            raise EntryError(f"名單目前 {len(default_ids)} 人，「{split.count}人分」對不上，請直接寫名字")
        ids = default_ids
    elif split.kind == "exclude":
        excluded = [who(roster, ctx, sender, w)["member_id"] for w in split.people]
        ids = [i for i in default_ids if i not in excluded]
        if not ids:
            raise EntryError("排除後沒有分攤者")
    else:
        ids = [who(roster, ctx, sender, w)["member_id"] for w in split.people]
        dup = {i for i in ids if ids.count(i) > 1}
        if dup:
            raise EntryError("分攤者重複：" + "、".join(roster.label(i) for i in dup))
    if not ids:
        raise EntryError("沒有分攤者")
    if len(ids) > max_split:
        raise EntryError(f"每筆最多 {max_split} 人平分")
    return payer["member_id"], ids
