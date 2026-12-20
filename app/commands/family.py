"""幫家人或朋友加入（內部代號：虛擬成員；virtual-members 規格 §5.3 核心＋入口一、§5.13「加成員」）。

- 核心 `add()`：一個函式，打字入口（這裡）、之後的網頁入口（VM-06）與記帳當下入口（VM-07）共用。
  權限、名字規則、12 人上限全部先驗，全部通過才寫；寫入（`virtual.insert`＋audit）、名單與人數（`members.roster_changed`）
  都在呼叫端的同一個交易內。回傳 `Added`（成功的人、名單變動、可帶回別名的舊列），回覆由各入口自己組（`added_reply`）。
- 入口一：`@我 加成員 奶奶 小宇` → 新增卡（題目 `vm_add`，存名字；只有發的人能按）→ 按下時照現況重驗再加。
- 〔👪 幫家人或朋友加入〕：有 LIFF 開家人朋友網頁（VM-06，liff_family.py）；沒有 → postback cmd=family_add 回打字說明。
- 〔就是上次那位，帶回別名：…〕（cmd=vm_alias&m=新列&o=作廢列）：不是題目，負責人按才有效，被別人用掉的別名不搬。

對使用者不說「虛擬成員」「無 LINE」「代加入」（§5.0）。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

from .. import entries, group_conf, ledger, virtual
from ..config import Settings
from ..context import Ctx, Reply
from ..text_parser import norm_name, normalize

from .members import (FAMILY_DATA, FAMILY_LABEL, NAMED_ONLY, RosterChange, _bad_nickname, _low_line, _name_owner,  # noqa: F401
                      _release_name, confirmed_line, confirmed_reply, family_action, family_pair, join_action_pair,
                      join_web_action, roster_action, roster_changed, roster_sets, with_action)

ONE_MORE_LABEL = "👪 再加一個人"
TYPE_HINT = "請打：@我 加成員 名字（可以一次寫多個）"
FORMAT = "加成員 奶奶 小宇"
MAX_BATCH = 4                                     # 一次最多加幾個人（§5.3）
JOIN_FIRST = "先加入記帳才能幫別人加入"
ASK_KIND = "vm_add"                               # pending_choices.kind：打字新增的卡（存要加的名字）
OPT_ALL, OPT_NAMED = "all", "named"
ASK_OPTIONS = [(OPT_ALL, "加入（之後全部分也算）"), (OPT_NAMED, f"加入（{NAMED_ONLY}）"), ("cancel", "取消")]
ONLY_SENDER = "只有打這個指令的人能按（按的人會負責他們的帳款）；要自己加請打：@我 加成員 名字"
MEMBERS_BUTTON = ("👥 看成員名單", "cmd=members")
RECLAIM_CMD = "vm_alias"
COMMAND = "add_virtual"                           # Reply.result["command"]
NAME_SPLIT = re.compile(r"[\s、,，]+")             # 空白或頓號（逗號也拆：名字本來就不能有逗號）
ADD_RE = re.compile(r"加成員\s*(.+)", re.S)        # 後面有名字才是新增；只有「加成員」＝加人步驟卡（ADD_MEMBER_WORDS）


WEB_HINT = "按下面〔{label}〕打開網頁，填名字就能加入（也可以打：@我 加成員 名字）"


def hint_reply(settings: Settings | None = None, group_id: str | None = None) -> Reply:
    """〔👪 幫家人或朋友加入〕／〔👪 再加一個人〕的 postback（cmd=family_add）按下去（誰按都可以，唯讀）：
    沒有 LIFF → 打字說明。有 LIFF（只剩舊卡片上的 postback 會被按到）→ 一顆開家人朋友頁的按鈕＋打字說明。"""
    from .members import family_web_action
    act = family_web_action(settings, group_id) if settings is not None else None
    if act is None:
        return Reply([TYPE_HINT], {"command": "family_hint"})
    return with_action(settings, Reply([WEB_HINT.format(label=FAMILY_LABEL)], {"command": "family_hint", "web": True}),
                       act, "green")


def split_names(args: str) -> list[str]:
    return [normalize(w) for w in NAME_SPLIT.split(normalize(args or "")) if w]


# ---- 核心 ----

@dataclass
class Added:
    """add() 的結果。error 不是 None＝整批沒做（回覆就是它）。"""
    error: Reply | None = None
    people: list[tuple[int, str]] = field(default_factory=list)            # (member_id, 名字)，照輸入順序
    in_default: bool = True
    change: RosterChange | None = None
    reclaim: list[tuple[int, int, list[str]]] = field(default_factory=list)   # (新列, 作廢的舊列, 舊別名)
    old_entries: int = 0                                                   # 加之前這一趟有幾筆帳


def _fail(text: str, error: str) -> Reply:
    return Reply([text], {"command": COMMAND, "error": error})


def who_can(conn, settings: Settings, ctx: Ctx, command: str = "") -> Reply | None:
    """「誰可以加」（§5.3 核心表第一列）：已加入、啟用中的真人；不限管理員。可以 → None；不行 → 回覆（沒加入附加入按鈕）。
    新增核心與新旅程加回（readd.py，§5.12）共用。command：錯誤回覆的 result["command"]（預設＝新增）。"""
    me = ledger.member_by_user(conn, ctx.group_id, ctx.user_id or "")      # 只認真人（kind='line'）
    if me is None or not me["registered"]:
        # 管理員自己沒加入也不行：加的人會成為負責人
        action = join_web_action(settings, ctx.group_id) or join_action_pair()
        reply = _fail(JOIN_FIRST, "not_registered")
        reply.result["command"] = command or COMMAND
        return with_action(settings, reply, action, "orange")
    if not me["active"]:
        name = ledger.label(me)
        reply = _fail(f"你（{name}）被管理員停用了，不能幫別人加入；要恢復請管理員打 @我 成員啟用 {name}", "inactive")
        reply.result["command"] = command or COMMAND
        return reply
    return None


def full_reply(settings: Settings, n: int, adding: int, command: str = "") -> Reply:
    """12 人上限的句子＋〔👥 看成員名單〕（新增核心與新旅程加回共用）。n：現在的啟用成員數。"""
    head = (f"已有 {n} 人，不能再加。" if n >= group_conf.MAX_MEMBERS
            else f"已有 {n} 人，再加 {adding} 位會超過 {group_conf.MAX_MEMBERS} 人，不能加。")
    reply = _fail(head + "可以改用份數（例：阿明帶小孩算兩份），或請管理員停用沒同行的人", "roster_full")
    reply.result["command"] = command or COMMAND
    return with_action(settings, reply, MEMBERS_BUTTON)


def check(conn, settings: Settings, ctx: Ctx, names: list[str]) -> Reply | None:
    """誰可以加、名字規則、12 人上限（§5.3 核心表）。全部通過 → None；否則回「哪一個、為什麼」，整批不做。
    出卡時與按下時各驗一次（按下時照當下的名單）。不寫任何東西。"""
    if (err := who_can(conn, settings, ctx)) is not None:
        return err
    if not names:
        return _fail(f"要加誰？請打：@我 {FORMAT}（名字用空白或頓號隔開）", "format")
    if len(names) > MAX_BATCH:
        return _fail(f"一次最多加 {MAX_BATCH} 個人（這次寫了 {len(names)} 個），請分次加；這次都沒有加入", "too_many")
    seen: set[str] = set()
    for name in names:
        if err := _bad_nickname(name):
            return _fail(f"「{name}」不能用：{err.replace('暱稱', '名字')}\n這次都沒有加入，改好再打一次：@我 {FORMAT}",
                         "name")
        norm = norm_name(name)
        if norm in seen:
            return _fail(f"「{name}」寫了兩次；這次都沒有加入", "duplicate")
        seen.add(norm)
        if (owner := _name_owner(conn, ctx.group_id, norm)) is not None:
            whose = (f"名單上已經有「{ledger.label(owner)}」了" if owner["nickname_norm"] == norm
                     else f"「{name}」已經是 {ledger.label(owner)} 的別名")
            return _fail(f"{whose}，請換一個名字（例：阿明的{name}）；這次都沒有加入", "name_taken")
    n = ledger.active_count(conn, ctx.group_id)
    if n + len(names) > group_conf.MAX_MEMBERS:
        return full_reply(settings, n, len(names))
    return None


def _stale_rows(conn, group_id: str, norm: str) -> list:
    """「上一趟、還沒加回」的同名列（kind='virtual' AND registered=0）。nickname_norm 可能已被讓出，所以比 nickname。"""
    return [r for r in conn.execute("SELECT * FROM members WHERE group_id=? AND kind=? AND registered=0 "
                                    "ORDER BY member_id", (group_id, virtual.VIRTUAL))
            if norm_name(r["nickname"] or "") == norm]


def add(conn, settings: Settings, ctx: Ctx, names: list[str], in_default: bool) -> Added:
    """核心：把 names 加成由發話者負責的成員（每個名字一列 kind='virtual'）。先 check()，全部通過才寫。
    名字跟上一趟還沒加回的人相同 → 另建新列、舊列當下作廢（別名留在作廢列，由〔帶回別名〕決定要不要搬）。
    名單與人數照名單變動表（members.roster_changed）。呼叫端持有交易（全部在同一個交易內）。"""
    names = [normalize(x) for x in names]
    if (err := check(conn, settings, ctx, names)) is not None:
        return Added(error=err)
    gid = ctx.group_id
    me = ledger.member_by_user(conn, gid, ctx.user_id or "")
    before = roster_sets(conn, gid)
    old_entries = conn.execute("SELECT COUNT(*) FROM expenses WHERE group_id=? AND status='active'",
                               (gid,)).fetchone()[0]
    people, reclaim = [], []
    for name in names:
        norm = norm_name(name)
        stale = _stale_rows(conn, gid, norm)
        for old in stale:
            virtual.void(conn, old["member_id"])
            ledger.audit(conn, gid, ctx.event_id, "member", ctx.user_id or "", None,
                         {"member_id": old["member_id"], "kind": virtual.VIRTUAL, "registered": 0},
                         {"member_id": old["member_id"], "kind": virtual.VOID})
        _release_name(conn, gid, ctx.user_id or "", norm)       # 同名的未登記真人先讓出名字
        mid = virtual.insert(conn, gid, name, caretaker_id=me["member_id"], in_default=in_default)
        ledger.audit(conn, gid, ctx.event_id, "member", ctx.user_id or "", None, None,
                     {"member_id": mid, "kind": virtual.VIRTUAL, "nickname": name, "in_default": int(in_default),
                      "caretaker_id": me["member_id"]})
        people.append((mid, name))
        old_aliases = list(dict.fromkeys(a for old in stale for a in entries.aliases_of(old)))
        if old_aliases:
            reclaim.append((mid, stale[-1]["member_id"], old_aliases))
    ledger.bump_version(conn, gid)
    change = roster_changed(conn, settings, ctx, before, roster_sets(conn, gid))
    return Added(people=people, in_default=in_default, change=change, reclaim=reclaim, old_entries=old_entries)


def added_reply(conn, settings: Settings, ctx: Ctx, added: Added) -> Reply:
    """新增成功的回覆（一則；§5.3「回覆」列＋名單變動表的句子）＋每人一顆〔○○的設定〕。第一期不放〔跟我一起結算〕。"""
    names = [n for _, n in added.people]
    one = len(names) == 1
    who = names[0] if one else "、".join(names)
    them = names[0] if one else "他們"
    lines = [f"✅ {who}已加入，由你負責（幫{them}處理帳款，不代表替{them}付錢）"]
    named = None if added.in_default else f"只在指定{them}時才算，「全部分」的名單不變"
    result = {"command": COMMAND, "added": [m for m, _ in added.people], "in_default": added.in_default}
    extra = []
    for mid, old, aliases in added.reclaim:
        label = f"就是上次那位，帶回別名：{'、'.join(aliases)}"
        extra.append((label if len(label) <= 20 else label[:19] + "…", f"cmd={RECLAIM_CMD}&m={mid}&o={old}"))
    return people_reply(conn, settings, ctx, lines, added.people, added.change, added.old_entries, named, extra,
                        result)


def people_reply(conn, settings: Settings, ctx: Ctx, lines: list[str], people: list[tuple[int, str]],
                 ch: RosterChange, old_entries: int, named: str | None, extra: list, result: dict) -> Reply:
    """新增成功／新旅程加回成功的回覆（一則）：lines（開頭幾句）＋名單變動表的句子＋「之前的 N 筆帳不變」
    ＋（預設名單 0／1 人）說明與〔👪 再加一個人〕＋每人〔○○的設定〕＋extra 按鈕。named 不是 None＝這次的人都
    只在指定時才算（寫這一句，不寫名單變動）。名單剛好自動確認 → ＋開始使用卡。"""
    lines = list(lines)
    actions: list = []
    auto = None
    if named is not None:
        lines.append(named)
    elif ch.auto is not None:                                   # 名單未確認、加完人數剛好對上 → 自動確認
        auto = ch.auto
        lines.append(confirmed_line(auto, auto=True))
    elif ch.confirmed:                                          # 已確認：人數改成新的人數、維持已確認
        lines += ch.lines
    elif ch.count >= group_conf.MIN_MEMBERS:                    # 未確認、人數沒對上：照舊提示
        if ch.count < ch.expected:
            lines.append(f"目前 {ch.count}／{ch.expected} 人，還有 {ch.expected - ch.count} 人沒加入；人到齊會自動確認名單")
            actions.append(join_web_action(settings, ctx.group_id) or join_action_pair())
        elif ch.count > ch.expected and (act := roster_action(ch.count, ch.expected)):
            lines.append(f"人數設定是 {ch.expected} 人；管理員按下面的按鈕改成 {ch.count} 人並確認名單")
            actions.append(act)
    if old_entries:
        lines.append(f"之前的 {old_entries} 筆帳不變")
    default = ledger.default_ids(conn, ctx.group_id)
    if len(default) < group_conf.MIN_MEMBERS:                   # 預設名單 0 或 1 人：說明＋〔👪 再加一個人〕
        names_all = ledger.all_names(conn, ctx.group_id)
        sets = roster_sets(conn, ctx.group_id)
        lines.append(_low_line(names_all, sets, sets))
        actions.append(family_action(settings, ctx.group_id, label=ONE_MORE_LABEL))
    from .member_card import _settings_button
    actions += [_settings_button(n, m) for m, n in people]           # 〔奶奶的設定〕：開成員卡（§5.10）
    actions += extra
    reply = with_action(settings, Reply(["\n".join(lines)], result), actions, "green")
    if auto is None:
        return reply
    out = confirmed_reply(settings, ctx, reply)       # ＋開始使用卡；combine 只留最後一段的 quick reply
    if reply.quick:                                   # 純文字模式：新增回覆自己的按鈕排前面，不被蓋掉
        out.quick = [*reply.quick, *(out.quick or [])][:13]
    return out


# ---- 入口一：打字 ----

def ask_card(conn, settings: Settings, ctx: Ctx, args: str, raw: bool = True) -> Reply:
    """`加成員 奶奶 小宇` → 新增卡（題目）：〔加入（之後全部分也算）〕〔加入（只在指定時才算）〕〔取消〕。
    出卡前先驗一次（不能加的現在就說）；按下時再照現況驗（press）。
    raw：args 是使用者打的原文（規則路徑、批次的一行）→ 像一句話就不猜名字；False＝模型已抽好的名字，只照名字規則驗。"""
    from .. import choices
    from ..flex import choice_message, choice_quick
    from .natural import defers_to_llm
    if raw and defers_to_llm(f"加成員 {args}"):
        # 參數像一句話（連接詞、標點、太長）：平常已交給模型抓名字；走到這裡＝模型不可用（規則備援）或模型給的
        # 參數本身就不乾淨 → 不猜名字、不出卡，請他只寫名字
        return _fail(f"看不懂要加誰，請只寫名字：@我 {FORMAT}（名字用空白或頓號隔開）", "format")
    names = split_names(args)
    if (err := check(conn, settings, ctx, names)) is not None:
        return err
    token = choices.create(conn, ctx, ASK_KIND, {"names": names}, ASK_OPTIONS)
    title, read, question, note = ask_view(names)
    reply = Reply(["\n".join([title, *read, question])], {"command": COMMAND, "choice": ASK_KIND, "choice_id": token,
                                                           "names": names},
                  quick=choice_quick(token, ASK_OPTIONS))
    if settings.settle_flex and (msg := choice_message(title, read, question, ASK_OPTIONS, token, note=note)):
        reply.messages = [msg]
    return reply


def ask_view(names: list[str]) -> tuple[str, list[str], str, str]:
    """新增卡的字（純函式；card_samples 也用）：(標題, 內容, 問題, 小字)。"""
    them = names[0] if len(names) == 1 else "他們"
    return ("👪 幫家人或朋友加入",
            [f"要加入：{'、'.join(names)}", f"加入後由你負責（幫{them}處理帳款，不代表替{them}付錢）"],
            f"之後「全部分」也要算{them}嗎？", "只有打這個指令的人能按")


def press(conn, settings: Settings, ctx: Ctx, payload: dict, opt: str) -> Reply:
    """新增卡的〔加入…〕（choice_resolve 已確認是發的人、題目還開著）：照現況重驗＋加入。"""
    added = add(conn, settings, ctx, payload["names"], opt == OPT_ALL)
    if added.error is not None:
        return added.error
    return added_reply(conn, settings, ctx, added)


# ---- 〔就是上次那位，帶回別名：…〕 ----

def reclaim(conn, settings: Settings, ctx: Ctx, new_id: int, old_id: int) -> Reply:
    """把作廢的舊列的別名搬到新列：只有新列現在的負責人能按；已被別人（任何已登記成員的名字或別名）用掉的不搬；
    新列別名最多 MAX_ALIASES 個。搬過的從舊列拿掉（再按一次不會重複）。"""
    from .aliases import MAX_ALIASES
    gid = ctx.group_id

    def row(mid):
        return conn.execute("SELECT * FROM members WHERE group_id=? AND member_id=?", (gid, mid)).fetchone()
    new, old = row(new_id), row(old_id)
    if new is None or not virtual.is_virtual(new) or not new["registered"] or old is None or not virtual.is_void(old):
        return Reply(["這顆按鈕已經失效了"], {"command": "alias", "error": "stale"})
    name = ledger.label(new)
    me = ledger.member_by_user(conn, gid, ctx.user_id or "")
    if me is None or not virtual.valid_caretaker(conn, gid, me["member_id"]) or new["caretaker_id"] != me["member_id"]:
        return Reply([f"只有負責 {name} 的人可以按"], {"command": "alias", "error": "forbidden"})
    moving = entries.aliases_of(old)
    if not moving:
        return Reply(["沒有可以帶回的別名（可能已經帶回來了）"], {"command": "alias", "error": "noop"})
    owners: dict[str, str] = {}                        # 別人（已登記）的名字與別名 → 是誰的
    for r in conn.execute("SELECT * FROM members WHERE group_id=? AND registered=1 AND member_id<>?", (gid, new_id)):
        for n in [r["nickname_norm"], *(norm_name(a) for a in entries.aliases_of(r))]:
            owners.setdefault(n, ledger.label(r))
    mine = entries.aliases_of(new)
    have = {norm_name(a) for a in mine} | {new["nickname_norm"]}
    moved, taken = [], []
    for a in moving:
        n = norm_name(a)
        if n in owners:
            taken.append(f"{a}（已經是 {owners[n]} 的名字或別名）")
        elif n not in have and len(mine) + len(moved) < MAX_ALIASES:
            moved.append(a)
            have.add(n)
    if moved:
        after = mine + moved
        conn.execute("UPDATE members SET aliases=? WHERE member_id=?", (json.dumps(after, ensure_ascii=False), new_id))
        ledger.audit(conn, gid, ctx.event_id, "member", ctx.user_id or "", None,
                     {"member_id": new_id, "aliases": mine}, {"member_id": new_id, "aliases": after})
        rest = [a for a in moving if a not in moved]
        conn.execute("UPDATE members SET aliases=? WHERE member_id=?", (json.dumps(rest, ensure_ascii=False), old_id))
        ledger.audit(conn, gid, ctx.event_id, "member", ctx.user_id or "", None,
                     {"member_id": old_id, "aliases": moving}, {"member_id": old_id, "aliases": rest})
        ledger.bump_version(conn, gid)
    lines = [f"✅ {name} 的別名：{'、'.join(mine + moved)}" if moved else "沒有帶回任何別名"]
    if taken:
        lines.append("沒帶回：" + "、".join(taken))
    return Reply(["\n".join(lines)], {"command": "alias", **({} if moved else {"error": "noop"})})
