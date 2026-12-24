"""記帳當下發現名單上沒有這個人——模型路徑（virtual-members §5.4 A–E）與規則路徑（F；VM-08）。

- A：模型在 `new_people` 定義暫時代號（n1…），成員欄位與選項引用代號。`people()` 做語意檢查（代號定義一次、
  用到的都有定義、定義的都有用到、名字在原句、只在記帳與還款），不過就當沒給（代號留在欄位裡 → 現有的
  「不認識的成員 → 問」）。
- 順序：`route()` 在 `intent.commit` 一進來就呼叫（還款分支、多筆、選項卡、金額確認之前）。
- B／C：`render()` 出新增卡（題目 `vm_new`，只有發問的人能按）。哪幾個「誰分」的名單算「全部」在出題當下判斷並存進題目。
- D：`press()` 第一段（一個寫入交易）：建人（`family.add` 核心）或沿用別人剛加的、換代號、把按的人的選擇寫進輸出，
  題目換成「接著記這筆」（`vm_go`，記下是哪個按鈕事件做的）→ 回 `learn.Resolved` 讓 worker 走第二段
  （已知意圖那條路；`Ctx.resume` 讓寫帳與關掉題目在同一個交易）。`finish()` 照第二段的結果組回覆。
  按下的事件結束了、這筆沒記到（停太久過期、逾時、出錯；RD-06）：再按原本那張卡的加入＝按〔接著記這筆〕（照第一次按的那顆，
  不再加人）；按了別的意思的按鈕、那位已停用或改名 → 說明原因，題目留著（`go_press()`）。
- E：〔是名單上的某某〕換代號、不建人，同樣走第二段。
- F：規則路徑（模型不可用、引用收據、回找圖片、記最近 N 張）遇到 `UnknownMember` → `rule_card()` 出同一張卡
  （題目 kind 仍是 `member`，存原句、原句時間、出卡前選定的圖片訊息編號）。按加入 → `rule_press()` 建人、題目換成
  「接著記這筆」（`vm_go`，payload 標 `rule`）→ 回 `RuleRerun` 讓 worker 照一般路由重跑原句（`Ctx.resume`、
  `Ctx.images`）；`RULE_RESUME` 讓送出前照第二段的三種結果組回覆（`finish()`）。
  沒有加人的三種按鈕（是名單上的某某、不是，全部分、照現在的名單記這筆；RD-04）也換成 `vm_go`，存**換好名字的那句**，
  所以按下後重啟，同一個事件會接著記完。差別是 payload 帶 `asked`（原本那張卡）：回覆照一般記帳（不經 `RULE_RESUME`，
  不會說「已加入」，也不出〔接著記這筆〕）；這個事件一有結果就關題；事件沒有結果就結束（逾時、出錯）→ `reopened()`
  讓原本那張卡可以再按。
  「晚餐 400 奶奶 分」不確定奶奶是不是人名（`plan._ask_maybe`；RD-02）→ 同一種題目、另一個長相（`maybe_view()`），多一顆
  〔不是，全部分〕；按下哪一顆都只用規則重跑（`Ctx.rules_only`），跟卡片寫的「這筆由誰分」才會一致。
- G：模型出的卡（`MODEL_KINDS`：提問的答案、傳圖後直接打字、語義不明的選項；RD-05）跟加人無關，但按下後一樣換成 `vm_go`
  （`model_go()`；存原本那張卡＋按了哪一顆），重啟、逾時、出錯的處理同 F 沒有加人的按鈕。

對使用者不說「虛擬成員」「代加入」（§5.0）；不知道性別，句子用名字本身（同 VM-04）。
"""

from __future__ import annotations

import contextvars
import copy
import dataclasses
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from . import choices, ledger, virtual
from .config import Settings
from .context import RESUME_ASKED, RESUME_NEXT_CHOICE, Ctx, Reply, restart_resume
from .db import utc_iso
from .extractor.base import ALSO, MAX_NEW_PEOPLE, TEMP_KEY_RE
from .text_parser import norm_name, normalize

KIND = "vm_new"                 # pending_choices.kind：新增卡（含「一個一個問」的那張）
GO_KIND = "vm_go"               # pending_choices.kind：接著記這筆
MODEL_KINDS = ("ask", "recent_receipt", "options")     # 模型出的卡：按下後要離開交易接著做（RD-05）
ASKED_KIND = "asked_kind"       # 「接著記這筆」payload：原本是哪種模型卡（沒有＝規則卡片）
TEMP = re.compile(TEMP_KEY_RE)
OPT_ALL, OPT_NAMED, OPT_NEW, OPT_GO = "all", "named", "new", "go"
RULE_KIND = "member"            # pending_choices.kind：規則路徑的新增卡（沿用「你是指誰？」的題目種類）
OPT_NOT = "not"                 # 〔不是，全部分〕（「「奶奶」是一起分的人嗎？」；RD-02）
OPT_NOW = "now"                 # 〔照現在的名單記這筆〕（按下時名字已被別人先加）
GO_OPTIONS = [(OPT_GO, "接著記這筆"), ("cancel", "取消這筆")]
ONLY_ASKER = "只有記這筆的人能按（按的人會負責這位的帳款）"
DONE = "這題已經處理過了"
MAX_CANDIDATES = 3
FULL_HINT = "可以改用份數（例：阿明帶小孩算兩份），或請管理員停用沒同行的人"


# ---- 放成員 key 的欄位（付款人、分攤者、排除、這筆也算她、指定金額與份數、每一筆、選項答案；查詢對象不算）----

def _map_one(d: dict, fn) -> None:
    if isinstance(d.get("payer"), str):
        d["payer"] = fn(d["payer"])
    for k in ("participants", "exclude", ALSO):
        if isinstance(d.get(k), list):
            d[k] = [fn(x) if isinstance(x, str) else x for x in d[k]]
    groups = [p for p in d.get("portions") or [] if isinstance(p, dict)]
    if isinstance(d.get("rest"), dict):
        groups.append(d["rest"])
    for g in groups:
        if isinstance(g.get("members"), list):
            g["members"] = [fn(x) if isinstance(x, str) else x for x in g["members"]]
        for w in g.get("weights") or []:
            if isinstance(w, dict) and isinstance(w.get("member"), str):
                w["member"] = fn(w["member"])


def map_keys(obj: dict, fn) -> dict:
    """意圖物件（頂層、每一筆、每個選項的 resolved）裡每個成員 key 套 fn → 新的物件（不改原本的）。"""
    out = copy.deepcopy(obj)
    _map_one(out, fn)
    for it in out.get("items") or []:
        if isinstance(it, dict):
            _map_one(it, fn)
    for o in out.get("options") or []:
        if isinstance(o, dict) and isinstance(o.get("resolved"), dict):
            _map_one(o["resolved"], fn)
    return out


def keys_in(obj: dict) -> list[str]:
    seen: list[str] = []
    map_keys(obj, lambda k: seen.append(k) or k)
    return seen


def has_codes(obj: dict) -> bool:
    """意圖物件裡有沒有暫時代號（learn 不保存含代號的東西）。"""
    return any(TEMP.fullmatch(k) for k in keys_in(obj))


def _replace(obj: dict, mapping: dict[str, str]) -> dict:
    return map_keys(obj, lambda k: mapping.get(k, k))


# ---- A：語意檢查 ----

def _valid_intent(raw: dict) -> bool:
    """只在記帳與還款（含「可能是還款也可能是記帳」的選項）有效。"""
    intent = raw.get("intent")
    if intent in ("expense", "repay"):
        return True
    return intent == "unclear" and any(isinstance(o, dict) and isinstance(o.get("resolved"), dict)
                                       and o["resolved"].get("intent") == "repay" for o in raw.get("options") or [])


def people(ti, plan) -> list[dict] | None:
    """通過 → 名單上沒有的人（照定義順序，maybe 只留啟用成員）；沒有代號也沒有定義 → []；不過 → None（當成沒給）。"""
    raw = ti.raw or {}
    used = {k for k in keys_in(raw) if TEMP.fullmatch(k)}
    defs = ti.new_people
    if not used and not defs:
        return []
    if not _valid_intent(raw) or not defs or len(defs) > MAX_NEW_PEOPLE:
        return None
    keys = [p["key"] for p in defs]
    if any(not isinstance(k, str) or not TEMP.fullmatch(k) for k in keys) or len(set(keys)) != len(keys) \
            or set(keys) != used:
        return None
    text = norm_name(plan.user_text)
    members = {m.key for m in plan.members}
    out = []
    for p in defs:
        name = norm_name(p["name"])
        if not name or name not in text:
            return None
        out.append({**p, "maybe": [k for k in dict.fromkeys(p["maybe"]) if k in members]})
    return out


# ---- 順序：intent.commit 一進來 ----

def route(db, settings: Settings, ctx: Ctx, plan, ti):
    """有暫時代號的輸出 → 新增卡（Reply）；停用的人（還款）換掉代號後沒有新的人了 → 換好的 TextIntent；
    發話者沒加入 → 「請先加入」；不出卡（檢查不過、模型自己另有沒有選項的提問）→ None（照現有流程）。"""
    from . import commands, entries
    from .commands.members import _name_owner
    from .context import respond
    from .extractor.base import parse_text_intent
    if plan.sender_id is None:
        return respond(db, settings, ctx, Reply([entries.NOT_REGISTERED], {"error": "not_registered"}))
    if ti.needs_clarification and not ti.options:
        return None                     # 先問那一題；回答後模型重新理解還有代號才出卡
    found = people(ti, plan)
    if not found:
        return None
    out = copy.deepcopy(ti.raw)
    stopped = []
    with db.read() as conn:
        for p in list(found):
            row = _name_owner(conn, ctx.group_id, norm_name(p["name"]))
            if row is None or row["active"] or virtual.is_void(row):
                continue
            if ti.intent == "expense":          # 停用的人：新的帳不能算
                stopped.append(ledger.label(row))
            else:                               # 還款（含還款還是記帳）：換成那位往下走（§5.9）
                out = _replace(out, {p["key"]: f"m{row['member_id']}"})
                found.remove(p)
    if stopped:
        return commands.write(db, settings, ctx, lambda conn: _stopped(conn, settings, ctx, stopped))
    out["new_people"] = found
    if not found:
        return parse_text_intent(out)
    # 原句時間：已知意圖那條路（按了題目答案、〔不是，另外記〕）的 ctx.said_at 是原句那則訊息的時間，
    # ctx.event_at 是按鈕時間（跨午夜會換掉「今天」；virtual-members §5.4-D 1）
    base = {"output": out, "people": found, "text": ctx.text, "mentions": list(ctx.mentions),
            "said_at": ctx.said_at or ctx.event_at, "llm_text": plan.user_text, "sender": plan.sender_id, "decided": [], "named": []}
    return commands.write(db, settings, ctx, lambda conn: render(conn, settings, ctx, base))


def _stopped(conn, settings: Settings, ctx: Ctx, names: list[str]) -> Reply:
    who = "、".join(names)
    text = f"{who}已停用，新的帳不能算{who}，請管理員啟用"
    if settings.is_admin(ctx.user_id) and len(names) == 1:       # 管理員：〔✅ 執行〕成員啟用（確認卡）
        from .commands.command_lines import command_card
        return command_card(conn, settings, ctx, [f"成員啟用 {names[0]}"], title=text)
    return Reply([text], {"intent": "expense", "error": "inactive_member"})


# ---- B／C：新增卡 ----

def _who_lists(out: dict) -> tuple[list[tuple[tuple, list]], list[tuple]]:
    """（「誰分」的名單 [(路徑, keys)], 「誰分」是空的地方 [路徑]）。路徑：() ＝頂層，("items", i)＝第 i 筆。"""
    lists: list[tuple[tuple, list]] = []
    empties: list[tuple] = []
    items = [it for it in out.get("items") or [] if isinstance(it, dict)]
    if len(items) >= 2:
        top = out.get("participants") or None
        if top:
            lists.append((("participants",), top))
        for i, it in enumerate(items):
            if it.get("participants"):
                lists.append((("items", i, "participants"), it["participants"]))
            elif not top:
                empties.append(("items", i))
    elif out.get("portions") or (out.get("rest") or {}).get("weights"):
        for j, p in enumerate(out.get("portions") or []):
            lists.append((("portions", j, "members"), p.get("members") or []))
        if (out.get("rest") or {}).get("members"):
            lists.append((("rest", "members"), out["rest"]["members"]))
    elif out.get("participants"):
        lists.append((("participants",), out["participants"]))
    else:
        empties.append(())
    return lists, empties


def _excluded(out: dict) -> set[str]:
    keys = set(out.get("exclude") or [])
    for it in out.get("items") or []:
        if isinstance(it, dict):
            keys |= set(it.get("exclude") or [])
    return keys


def _rows(out: dict, codes: list[str], default: list[str]) -> tuple[dict[str, int], list, list]:
    """§5.4-B 的五列（每個代號一列）＋出題當下算「全部」的名單路徑與「誰分」是空的地方。"""
    lists, empties = _who_lists(out)
    full = [path for path, keys in lists if len(default) >= 2 and set(default) <= set(keys)]
    asking = out.get("intent") in ("repay", "unclear") or (out.get("needs_clarification") and out.get("options"))
    excl = _excluded(out)
    rows = {}
    for c in codes:
        if asking:
            rows[c] = 1
        elif any(c in keys for _, keys in lists):
            rows[c] = 2
        elif c in excl:
            rows[c] = 3
        elif empties or full:
            rows[c] = 4
        else:
            rows[c] = 5
    return rows, [list(p) for p in full], [list(p) for p in empties]


def _fit(label: str, short: str) -> str:
    return label if len(label) <= 20 else short[:20]


def _person(conn, roster, sender, p: dict, n_people: int) -> dict:
    """一位新的人：要用哪個名字加入、第一行、候選、不能加的原因。"""
    from .commands.members import _bad_nickname, _name_owner
    gid = sender["group_id"]
    name = p["name"]
    owner = _name_owner(conn, gid, norm_name(name))
    same = owner if owner is not None and owner["active"] and not virtual.is_void(owner) else None
    label, label_owner = p.get("label"), None
    label_ok = False
    if label and norm_name(label) != norm_name(name):
        label_owner = _name_owner(conn, gid, norm_name(label))
        label_ok = (_bad_nickname(label) is None and label_owner is None
                    and norm_name(label).startswith(norm_name(ledger.label(sender))))
    target = label if label_ok else name
    reason = None
    if same is not None and not label_ok:
        reason = f"名單上已經有「{ledger.label(same)}」，不能再用「{name}」加入新的人"
    elif bad := _bad_nickname(target):
        reason = f"「{target}」不能當名字：{bad.replace('暱稱', '名字')}"
    if same is not None:
        by = virtual.caretaker_row(same, roster.active)
        whose = (f"{ledger.label(by)}負責的那位" if by is not None else "沒有人負責的那位") \
            if virtual.is_virtual(same) else "群組裡的那位"
        first = f"名單上的「{name}」是{whose}，你說的是同一位嗎？"
    elif label_ok:
        first = f"名單上沒有「{name}」，會用「{label}」加入，之後可以改名"
    else:
        first = f"名單上沒有「{name}」"
    from .entries import similar_members
    cands = [same] if same is not None else []
    cands += [roster.by_id[int(k[1:])] for k in p.get("maybe") or [] if int(k[1:]) in roster.by_id]
    cands += similar_members(roster, name)
    if label_owner is not None:
        cands.append(label_owner)
    active = {r["member_id"] for r in roster.active}
    picked: list = []
    for r in cands:
        if r["member_id"] in active and r["member_id"] not in {x["member_id"] for x in picked}:
            picked.append(r)
    return {"key": p["key"], "name": name, "target": target, "first": first, "reason": reason,
            "label_line": f"要加新的人，會用「{label}」加入" if same is not None and label_ok else None,
            "cands": [(r["member_id"], ledger.label(r)) for r in picked[:MAX_CANDIDATES]]}


def render(conn, settings: Settings, ctx: Ctx, base: dict) -> Reply:
    """新增卡（§5.4-B、C）：兩個以上的人有候選 → 先一個一個問；否則加入卡。呼叫端持有交易。"""
    from .entries import Roster
    roster = Roster(conn, ctx.group_id)
    sender = roster.by_id[base["sender"]]
    infos = [_person(conn, roster, sender, p, len(base["people"])) for p in base["people"]]
    open_ = [i for i in infos if i["cands"] and i["key"] not in base["decided"]]
    if len(open_) >= 2 or (open_ and base.get("one_by_one")):   # 兩個以上有候選：一個一個問完，再出加入卡
        return _who_card(conn, settings, ctx, {**base, "one_by_one": True}, open_[0])
    return _join_card(conn, settings, ctx, roster, sender, base, infos, open_[0] if open_ else None)


def _said(base: dict) -> str:
    return f"你說：{base['llm_text'][:60]}"


def _who_card(conn, settings: Settings, ctx: Ctx, base: dict, info: dict) -> Reply:
    options = [(f"is{mid}", _fit(f"是名單上的「{n}」", f"是「{n}」")) for mid, n in info["cands"]]
    options += [(OPT_NEW, "不是，是新的人"), ("cancel", "取消")]
    payload = {**base, "ask": info["key"], "cands": {f"is{mid}": mid for mid, _ in info["cands"]}}
    return _card(conn, settings, ctx, payload, info["first"], [_said(base)], f"「{info['name']}」是名單上的人嗎？",
                 options, "只有記這筆的人能按")


def _row_line(row: int, info: dict, names_of, lists_names: list[str], multi: bool) -> str | None:
    n = info["target"]
    if row == 2:
        return f"這筆{n}有分（照你寫的）。"
    if row == 3:
        return f"這筆{n}不分（照你寫的）。"
    if row == 4:
        return (f"這筆寫的是全部分：選「之後全部分也算」＝{n}這筆也一起分，選「只在指定時才算」＝{n}這筆只付錢"
                if multi else f"這筆寫的是全部分。{n}也一起分嗎？")
    if row == 5:
        return f"這筆{n}不分，分的人照你寫的：{'、'.join(lists_names)}。"
    return None


def _join_card(conn, settings: Settings, ctx: Ctx, roster, sender, base: dict, infos: list[dict],
               asking: dict | None) -> Reply:
    from .commands.members import family_action, with_action
    from .commands.family import MEMBERS_BUTTON
    out = base["output"]
    default = [f"m{r['member_id']}" for r in roster.default]
    codes = [i["key"] for i in infos]
    rows, alls, empties = _rows(out, codes, default)
    targets = {i["key"]: i["target"] for i in infos}
    multi = len(infos) > 1

    def names_of(k: str) -> str:
        if k == f"m{base['sender']}":
            return "你"
        if k in targets:
            return targets[k]
        return roster.label(int(k[1:])) if k[1:].isdigit() and int(k[1:]) in roster.by_id else k
    lists, _ = _who_lists(out)
    shown = [names_of(k) for k in dict.fromkeys(k for _, keys in lists for k in keys)]
    reasons = [i["reason"] for i in infos if i["reason"]]
    seen: set[str] = set()
    for i in infos:
        if norm_name(i["target"]) in seen:
            reasons.append(f"「{i['target']}」寫了兩次")
        seen.add(norm_name(i["target"]))
    from . import group_conf
    n_active = len(roster.active)
    full = n_active + len(infos) > group_conf.MAX_MEMBERS
    if full:
        reasons.append(f"已有 {n_active} 人，不能再加。{FULL_HINT}")
    them = infos[0]["target"] if not multi else "他們"
    title = infos[0]["first"] if not multi else "名單上沒有" + "、".join(f"「{i['name']}」" for i in infos)
    read = [_said(base)]
    if multi:
        read += [i["first"] for i in infos if i["first"] != f"名單上沒有「{i['name']}」"]
    read += [i["label_line"] for i in infos if i["label_line"]]
    lines = [x for i in infos if (x := _row_line(rows[i["key"]], i, names_of,
                                                   [s for s in shown if s != i["target"]], multi))]
    if multi or reasons:
        read += lines
        question = "要加入他們嗎？" if multi else f"要加入{them}嗎？"
    else:
        question = lines[0] if lines else f"要加入{them}嗎？"
    read += reasons
    options: list[tuple[str, str]] = []
    if not reasons:
        if multi:
            options += [(OPT_ALL, "全部加入（之後全部分也算）"), (OPT_NAMED, "全部加入（只在指定時才算）")]
        elif rows[infos[0]["key"]] == 4:
            options += [(OPT_ALL, _fit(f"一起分（之後全部分也算{them}）", "一起分（之後全部分也算）")),
                        (OPT_NAMED, _fit(f"只付錢（之後指定{them}才算）", "只付錢（之後指定才算）"))]
        else:
            options += [(OPT_ALL, _fit(f"加入{them}（之後全部分也算）", "加入（之後全部分也算）")),
                        (OPT_NAMED, _fit(f"加入{them}（只在指定時才算）", "加入（只在指定時才算）"))]
    cands: dict[str, int] = {}
    if asking is not None:
        others = "、".join(i["target"] for i in infos if i["key"] != asking["key"])
        for mid, n in asking["cands"]:
            label = (_fit(f"「{asking['name']}」就是{n}，只加{others}", f"「{asking['name']}」就是{n}") if multi
                     else _fit(f"是名單上的「{n}」", f"是「{n}」"))
            options.append((f"is{mid}", label))
            cands[f"is{mid}"] = mid
    note = f"只有記這筆的人能按；加入後由你負責（幫{them}處理帳款，不代表替{them}付錢）"
    if not options:                     # 不能加、也沒有候選：不出題目，講原因＋按鈕
        actions = [MEMBERS_BUTTON] if full else [family_action(settings, ctx.group_id)]
        return with_action(settings, Reply(["\n".join([title, *read])], {"intent": "expense", "error": "cannot_add"}),
                           actions, "orange")
    options.append(("cancel", "取消"))
    payload = {**base, "rows": rows, "alls": alls, "empties": empties, "targets": targets,
               "ask": asking["key"] if asking else None, "cands": cands}
    reply = _card(conn, settings, ctx, payload, title, read, question, options, note)
    if reasons:                         # 不能加但有候選：卡片之外再附一顆按鈕（名字問題／12 人滿了）
        extra = with_action(settings, Reply(["要加新的人：" + ("先看成員名單" if full else "換一個名字")], {}),
                            [MEMBERS_BUTTON] if full else [family_action(settings, ctx.group_id)])
        if reply.messages and extra.messages:
            reply.messages = [*reply.messages, *extra.messages]
        elif extra.quick:
            reply.quick = [*(reply.quick or []), *extra.quick][:13]
    return reply


def _card(conn, settings: Settings, ctx: Ctx, payload: dict, title: str, read: list[str], question: str,
          options: list[tuple[str, str]], note: str | None) -> Reply:
    from .flex import choice_message, choice_quick
    token = choices.create(conn, ctx, KIND, payload, options)
    text = "\n".join([title, *read, question, *[f"・{label}" for opt, label in options if opt != "cancel"]])
    reply = Reply([text], {"intent": "expense", "choice": KIND, "choice_id": token,
                           "new_people": [p["name"] for p in payload["people"]]},
                  quick=choice_quick(token, options))
    if settings.settle_flex and (msg := choice_message(title, read, question, options, token, note=note)):
        reply.messages = [msg]
    return reply


# ---- D／E：按下 ----

def _container(out: dict, path: list):
    node = out
    for step in path:
        node = node[step]
    return node


def _inherit_top(out: dict, d: dict) -> None:
    """多筆裡沒寫自己分法的那一筆（沒有分攤者、排除、這筆也算她）沿用頂層的排除／這筆也算她；一寫進自己的
    排除或這筆也算她就不再沿用（intent._multi）→ 先把頂層的抄進這筆，頂層排除的人才不會被算進去。"""
    if d is out or d.get("participants") or d.get("exclude") or d.get(ALSO):
        return
    if out.get("exclude"):
        d["exclude"] = list(out["exclude"])
    if out.get(ALSO):
        d[ALSO] = list(out[ALSO])


def _apply_choice(out: dict, key: str, together: bool, alls: list, empties: list) -> None:
    """第 4 列的按鈕對「這筆」的決定寫進這筆（§5.4-B）：〔一起分〕→ 算「全部」的名單把她加進去、「誰分」是空的地方記
    「這筆也算她」；〔只付錢〕→「誰分」是空的地方把她放進排除（明列的名單本來就沒有她）。
    多筆時寫進那一筆之前先帶上它原本沿用的頂層排除（_inherit_top）。"""
    if together:
        for path in alls:
            lst = _container(out, path)
            if key not in lst:
                lst.append(key)
        for path in empties:
            d = _container(out, path)
            _inherit_top(out, d)
            d[ALSO] = [*(d.get(ALSO) or []), key]
    else:
        for path in empties:
            d = _container(out, path)
            _inherit_top(out, d)
            if key not in (d.get("exclude") or []):
                d["exclude"] = [*(d.get("exclude") or []), key]


def press(conn, settings: Settings, ctx: Ctx, row, payload: dict, opt: str):
    """新增卡按下（choice_resolve 已確認是發問的人、題目開著、選項存在）。回 Reply（呼叫端結束事件）或
    learn.Resolved（第二段）。"""
    from .entries import Roster
    if opt.startswith("is") or opt == OPT_NEW:
        code = payload.get("ask")
        if opt == OPT_NEW:
            choices.close(conn, row, "done")
            return render(conn, settings, ctx, {**_base(payload), "decided": [*payload.get("decided", []), code]})
        mid = (payload.get("cands") or {}).get(opt)
        roster = Roster(conn, ctx.group_id)
        if mid is None or mid not in {r["member_id"] for r in roster.active}:
            choices.close(conn, row, "done")
            return Reply(["這位已經不在名單上了，請重新記一次"], {"intent": "expense", "error": "choice"})
        left = [p for p in payload["people"] if p["key"] != code]
        out = _replace(payload["output"], {code: f"m{mid}"})
        out["new_people"] = left
        base = {**_base(payload), "output": out, "people": left, "named": [*payload.get("named", []), mid],
                "decided": [k for k in payload.get("decided", []) if k != code]}
        if left:
            choices.close(conn, row, "done")
            return render(conn, settings, ctx, base)
        return _to_go(conn, row, ctx, base, out, None, _picked(payload, opt))
    return _join(conn, settings, ctx, row, payload, opt == OPT_ALL)


def _base(payload: dict) -> dict:
    keys = ("output", "people", "text", "mentions", "said_at", "llm_text", "sender", "decided", "named", "one_by_one")
    return {k: payload.get(k) for k in keys}


def _join(conn, settings: Settings, ctx: Ctx, row, payload: dict, together: bool):
    """第一段（§5.4-D 1）：重驗、建人（或沿用別人剛加的）、名單與人數、換代號並寫進選擇、題目換成「接著記這筆」。"""
    from .commands import family
    from .commands.members import _name_owner
    gid = ctx.group_id
    people_ = payload["people"]
    mapping: dict[str, str] = {}
    reused: list[tuple[str, object]] = []
    create: list[tuple[str, str]] = []
    for p in people_:
        target = payload["targets"][p["key"]]
        owner = _name_owner(conn, gid, norm_name(target))
        if owner is None:
            create.append((p["key"], target))
        elif virtual.is_virtual(owner) and owner["active"]:     # 剛剛已經被別人加進來：用那一位，不改她的設定
            mapping[p["key"]] = f"m{owner['member_id']}"
            reused.append((p["key"], owner))
        else:
            choices.close(conn, row, "done")
            return Reply([f"「{target}」這個名字剛剛有人用了，這筆沒有記；請重新記一次"],
                         {"intent": "expense", "error": "name_taken"})
    added = None
    if create:
        added = family.add(conn, settings, ctx, [t for _, t in create], together)
        if added.error is not None:
            choices.close(conn, row, "done")
            return added.error
        for (key, _), (mid, _) in zip(create, added.people):
            mapping[key] = f"m{mid}"
    out = _replace(payload["output"], mapping)
    for p in people_:
        if payload["rows"].get(p["key"]) == 4:
            _apply_choice(out, mapping[p["key"]], together, payload.get("alls") or [], payload.get("empties") or [])
    out.pop("new_people", None)
    named = [*payload.get("named", []), *(int(mapping[p["key"]][1:]) for p in people_)]
    info = _notice(conn, gid, added, reused, together, payload["rows"])
    return _to_go(conn, row, ctx, {**_base(payload), "named": named}, out, info,
                  _picked(payload, OPT_ALL if together else OPT_NAMED))


def _notice(conn, gid: str, added, reused: list, together: bool, rows: dict) -> dict:
    """加入通知（§5.4-D 3）：head＝記不成時的開頭；notice＝卡片備註行；buttons＝〔○○的設定〕。"""
    from .commands.member_card import _settings_button
    heads, notes = [], []
    buttons, explain, names = [], None, []
    if added is not None and added.people:
        names = [n for _, n in added.people]
        who = "、".join(names)
        them = names[0] if len(names) == 1 else "他們"
        heads.append(f"{who}已加入")
        if added.in_default:
            tail = f"之後全部分是 {len(ledger.default_ids(conn, gid))} 人"
        else:
            tail = f"只在指定{them}時才算"
        if added.change is not None and added.change.auto is not None:
            tail += "，名單已確認"
        notes.append(f"👪 {who}已加入，由你負責；{tail}")
        buttons = [_settings_button(n, m) for m, n in added.people]
        explain = f"由你負責＝幫{them}處理帳款，不代表替{them}付錢"
    for key, owner in reused:
        name = ledger.label(owner)
        by = conn.execute("SELECT * FROM members WHERE member_id=?", (owner["caretaker_id"],)).fetchone() \
            if owner["caretaker_id"] is not None else None
        who = ledger.label(by) if by is not None else "別人"
        heads.append(f"{name}剛剛已經由{who}加入")
        line = f"👪 {name}剛剛已經由{who}加入，之後全部分{'算' if owner['in_default'] else '不算'}{name}"
        if rows.get(key) == 4:
            line += f"；這筆照你選的：{name}{'一起分' if together else '只付錢'}"
        notes.append(line)
    return {"head": "；".join(heads) or None, "notice": "\n".join(notes) or None, "buttons": buttons,
            "explain": explain, "names": names}


def _picked(payload: dict, opt: str) -> dict:
    """「接著記這筆」記著第一次按的是哪一顆：這筆沒記到、又按原本那張卡時比對（go_press）。"""
    return {"opt": opt, "picked": dict(payload["options"])[opt]}


def _to_go(conn, row, ctx: Ctx, base: dict, out: dict, info: dict | None, picked: dict):
    """題目換成「接著記這筆」（同一列、同一個編號；記下是哪個按鈕事件做的）→ 第二段。"""
    go = {"output": out, "text": base["text"], "mentions": base["mentions"], "said_at": base["said_at"],
          "named": base.get("named") or [], "by_event": ctx.event_id, "added": info, "options": GO_OPTIONS,
          **picked}
    _set_go(conn, row, go)
    return resumed(ctx, row["choice_id"], row["user_id"], go, first=True)


def _set_go(conn, row, go: dict) -> None:
    """題目原地換成「接著記這筆」。"""
    now = datetime.now(UTC)
    hit = conn.execute("UPDATE pending_choices SET kind=?, payload=?, expires_at=? WHERE choice_id=? AND state='open'",
                       (GO_KIND, json.dumps(go, ensure_ascii=False), utc_iso(now + timedelta(minutes=choices.EXPIRE_MIN)),
                        row["choice_id"])).rowcount
    if hit != 1:
        raise _Gone()


class _Gone(Exception):
    """題目在這個交易裡已經不是開著的（不會發生：choice_resolve 已在同一個交易驗過）。"""


def resumed(ctx: Ctx, token: str, user_id: str, go: dict, first: bool):
    """「接著記這筆」的題目 → 第二段要跑的已知意圖。first：第一段剛做完（或重啟後同一個按鈕事件）→ 帶加入通知；
    之後按〔接著記這筆〕只帶 head（記不成時的開頭）。"""
    from . import learn
    info = go.get("added") or {}
    added = info if first else ({"head": info.get("head")} if info.get("head") else None)
    return learn.Resolved(learn.resolved_ctx(ctx, go["text"], user_id, go["mentions"]), go["output"],
                          resume=token, said_at=go.get("said_at"), named=tuple(go.get("named") or []),
                          added=added or None)


def go_press(conn, settings: Settings, ctx: Ctx, row, opt: str):
    """「接著記這筆」題目被按（含：第一段做完就重啟，同一個按鈕事件重新排到）。回 Reply（呼叫端結束事件）、
    Resolved（模型路徑）、RuleRerun（規則路徑：重跑原句）或 UseReceipt（〔用剛才的收據〕）。"""
    payload = json.loads(row["payload"])
    again = rule_rerun if payload.get("rule") else resumed
    if (kind := payload.get(ASKED_KIND)) is not None:               # 模型出的卡
        if row["state"] == "open" and payload["by_event"] == ctx.event_id:
            restart_resume(conn, row["choice_id"], ctx.event_id)    # 重啟前出了但沒送出的下一題作廢
            return _model_next(ctx, row, payload)
        return Reply([DONE], {"choice": kind, "error": "choice"})
    if row["state"] == "open" and payload.get("by_event") == ctx.event_id:      # 不回「已經處理過了」
        return again(ctx, row["choice_id"], row["user_id"], payload, first=payload.get("first", True))
    if row["user_id"] != (ctx.user_id or ""):
        return Reply([ONLY_ASKER], {"choice": GO_KIND, "error": "choice"})
    if RESUME_ASKED in payload or (opt != "cancel" and row["state"] == "open" and _running(conn, payload["by_event"])):
        return Reply([DONE], {"choice": GO_KIND, "error": "choice"})            # 上一次按下的還在記
    if err := choices.check(row, settings, ctx, OPT_GO):
        return Reply([err], {"choice": GO_KIND, "error": "choice"})
    if opt == "cancel":
        choices.close(conn, row, "cancelled")
        drop_next(conn, payload)
        head = (payload.get("added") or {}).get("head")
        return Reply(["好，這筆不記了" + (f"（{head}，名單上照樣有）" if head else "")], {"choice": GO_KIND, "opt": opt})
    # 按下的事件結束了、這筆沒記到：按〔接著記這筆〕，或再按原本那張卡（停太久沒收到回覆；RD-06）→ 接著記，不再加人
    picked, first = payload.get("opt"), opt != OPT_GO
    why = _changed(conn, ctx.group_id, payload)
    if first and opt != picked and not {opt, picked} <= {OPT_ALL, OPT_NAMED}:   # 按了別的意思的按鈕：不猜，讓他選
        why = f"剛才按的是「{payload.get('picked', '加入')}」，要照那樣記請按〔接著記這筆〕；不是就取消，再重新打一次"
    if why:
        return finish(settings, Reply([why], {"choice": GO_KIND, "error": "choice"}),
                      again(ctx, row["choice_id"], row["user_id"], payload, first=False))
    if first and opt != picked:
        line = f"這筆照你第一次按的「{payload['picked']}」記"
        if line not in payload["added"]["notice"]:
            payload["added"]["notice"] += "\n" + line
    payload.update(by_event=ctx.event_id, first=first)              # 換成這個事件在記：又重啟、同時又出題都算它的
    _set_go(conn, row, payload)
    return again(ctx, row["choice_id"], row["user_id"], payload, first=first)


def _changed(conn, gid: str, go: dict) -> str | None:
    """第一次按下之後，加的（或選的）人停用、不在了、改名了 → 為什麼不能接著記；沒變 → None。
    模型路徑記成員編號，改名還是同一位；規則路徑重跑原句，要那個名字還是他（可能已經換別人叫這個名字）。"""
    from .commands.members import _name_owner
    for mid, name in go.get("people") or [(m, None) for m in go.get("named") or []]:
        row = conn.execute("SELECT * FROM members WHERE member_id=?", (mid,)).fetchone()
        if row is None or virtual.is_void(row):
            return "剛才選的人已經不在名單上，請取消後重新打一次"
        if not row["active"]:
            return f"「{ledger.label(row)}」已停用，請管理員啟用後再按〔接著記這筆〕"
        if name and ((owner := _name_owner(conn, gid, norm_name(name))) is None or owner["member_id"] != mid):
            return f"「{name}」已經改名，請取消後重新打一次"
    return None


def _running(conn, event_id: str) -> bool:
    job = conn.execute("SELECT state FROM event_jobs WHERE webhook_event_id=?", (event_id,)).fetchone()
    return job is not None and job["state"] in ("queued", "processing")


def drop_next(conn, go: dict) -> None:
    """第二段出了但沒送出的下一題（「接著記這筆」還開著＝沒送出）→ 作廢，不然打字回答還會對到它、再記一筆。"""
    if nxt := go.get(RESUME_NEXT_CHOICE):
        conn.execute("UPDATE pending_choices SET state='cancelled', resolved_at=? WHERE choice_id=? AND state='open'",
                     (choices.now_iso(), nxt))


# ---- G：模型出的卡（RD-05）----

def model_go(conn, ctx: Ctx, row, payload: dict, opt: str):
    """MODEL_KINDS 的卡按下（choice_resolve 已確認能按）：題目換成「接著記這筆」→ 要接著做的事。"""
    go = {RESUME_ASKED: payload, ASKED_KIND: row["kind"], "opt": opt, "by_event": ctx.event_id, "options": []}
    _set_go(conn, row, go)
    return _model_next(ctx, row, go)


def _model_next(ctx: Ctx, row, go: dict):
    """照原本那張卡與按下的那一顆 → UseReceipt 或 learn.Resolved（用發問者身分）。
    Ctx.resume：寫帳與關題同一個交易。"""
    from . import learn
    from .entries import recent_receipt
    payload, opt, kind = go[RESUME_ASKED], go["opt"], go[ASKED_KIND]
    ctx = dataclasses.replace(ctx, resume=row["choice_id"])
    if kind == recent_receipt.KIND:               # 傳完圖直接打字的卡（Q5）：引用那張圖重跑原句，或照文字意圖記
        return recent_receipt.press(ctx, row, payload, opt)
    return learn.Resolved(learn.resolved_ctx(ctx, payload["text"], row["user_id"], payload["mentions"]),
                          payload["resolved"][opt], amount_confirmed=opt in (payload.get("confirmed") or []),
                          said_at=payload.get("said_at"),
                          answer=dict(payload["options"])[opt] if kind == "ask" else "")


# ---- F：規則路徑 ----

def _rule_line(info: dict, name: str) -> str:
    row = info.get("row", 4)
    if row == "same":
        return f"這筆是現在這 {info['n']} 人分，{name}不分"
    if row == "plus":
        return f"這筆 {info['count']} 人分，含{name}"
    if row == 2:
        return f"這筆{name}有分（照你寫的）。"
    if row == 3:
        return f"這筆{name}不分（照你寫的）。"
    if row == 5:
        return f"這筆{name}不分，分的人照你寫的：{'、'.join(info.get('names') or [])}。"
    return f"這筆寫的是全部分。{name}也一起分嗎？"


def _maybe(pl: dict) -> dict | None:
    """「「奶奶」是一起分的人嗎？」這種題目（plan._ask_maybe）的資料；一般的新增卡 → None。"""
    info = pl.get("split") or {}
    return info if info.get("row") == "maybe" else None


def maybe_view(name: str, shown: str, n: int, cands: list[tuple[int, str]], reasons: list[str]):
    """「晚餐 400 奶奶 分」的卡（RD-02）→（標題, 內文, 問句, 按鈕, 說明）。reasons：不能加入的原因（有就不出加入按鈕）；
    〔不是，全部分〕一定在：名單滿了、名字不能用時，這個詞本來就可能只是說明。"""
    options: list[tuple[str, str]] = []
    if not reasons:
        options += [(OPT_ALL, _fit(f"是，加入{name}（之後全部分也算）", "是，加入（之後全部分也算）")),
                    (OPT_NAMED, _fit(f"是，加入{name}（只在指定時才算）", "是，加入（只在指定時才算）"))]
    read = [f"你說：{shown}", *reasons]
    if options:
        read.append(f"選「是」＝這筆只有{name}分")
    if cands:
        read.append("選「是名單上的…」＝這筆只有那位分")
    read.append(f"選「不是」＝這筆全部分（現在 {n} 人），「{name}」當說明")
    options += [(f"m{mid}", _fit(f"是名單上的「{c}」", f"是「{c}」")) for mid, c in cands]
    options += [(OPT_NOT, "不是，全部分"), ("cancel", "取消")]
    note = "只有記這筆的人能按"
    if not reasons:
        note += f"；加入後由你負責（幫{name}處理帳款，不代表替{name}付錢）"
    return f"「{name}」是一起分的人嗎？", read, "這筆要怎麼分？", options, note


def rule_card(conn, settings: Settings, ctx: Ctx, pl: dict) -> Reply:
    """規則路徑的新增卡（§5.4-F；同模型路徑那張卡的長相）。分法對到 B 表的列（plan.split_info）決定第三行與加入按鈕：
    N 人分只出人數對得上的那一顆，對不上就不出加入按鈕（有相近名字照舊只問「你是指誰？」，沒有回「對不上」那句）。
    名字不能用、12 人滿了 → 不出加入按鈕、講原因（有候選仍出候選）。呼叫端持有交易。"""
    from . import group_conf
    from .commands.family import MEMBERS_BUTTON
    from .commands.members import _bad_nickname, family_action, with_action
    from .entries import Roster
    from .flex import choice_message, choice_quick
    name, info = pl["name"], pl.get("split") or {"row": 4}
    row = info.get("row", 4)
    cands = [(c["id"], c["name"]) for c in pl["candidates"]]
    if row == "off":                    # N 人分對不上：不出加入按鈕
        if not cands:
            return Reply([f"名單目前 {info['n']} 人，「{info['count']}人分」對不上，請直接寫名字"], {"error": "entry"})
        title, read, question = f"👤 找不到成員「{name}」", [f"你剛剛說：{pl['shown']}"], "你是指誰？"
        options = [(f"m{mid}", n) for mid, n in cands] + [("cancel", "取消")]
        note = "只有記這筆的人能按；也可以直接打名字，例：@我 " + cands[0][1]
        token = choices.create(conn, ctx, RULE_KIND, pl, options)
        reply = Reply(["\n".join([title, *read, question, note])], {"choice": RULE_KIND, "choice_id": token},
                      quick=choice_quick(token, options))
        if settings.settle_flex and (msg := choice_message(title, read, question, options, token, note=note)):
            reply.messages = [msg]
        return reply
    maybe = _maybe(pl) is not None
    roster = Roster(conn, ctx.group_id)
    reasons = []
    if bad := _bad_nickname(name):
        reasons.append(f"「{name}」不能當名字：{bad.replace('暱稱', '名字')}")
    n_active = len(roster.active)
    full = n_active + 1 > group_conf.MAX_MEMBERS
    if full:
        reasons.append(f"已有 {n_active} 人，不能再加。{FULL_HINT}")
    title = f"名單上沒有「{name}」"
    line = _rule_line(info, name)
    read = [f"你說：{pl['shown']}"]
    options: list[tuple[str, str]] = []
    if not reasons:
        if row == 4:
            options += [(OPT_ALL, _fit(f"一起分（之後全部分也算{name}）", "一起分（之後全部分也算）")),
                        (OPT_NAMED, _fit(f"只付錢（之後指定{name}才算）", "只付錢（之後指定才算）"))]
        else:
            if row != "same":
                options.append((OPT_ALL, _fit(f"加入{name}（之後全部分也算）", "加入（之後全部分也算）")))
            if row != "plus":
                options.append((OPT_NAMED, _fit(f"加入{name}（只在指定時才算）", "加入（只在指定時才算）")))
        question = line
        note = f"只有記這筆的人能按；加入後由你負責（幫{name}處理帳款，不代表替{name}付錢）"
    else:
        read += [line, *reasons]
        question = "你是指名單上的人嗎？"
        note = "只有記這筆的人能按"
    options += [(f"m{mid}", _fit(f"是名單上的「{n}」", f"是「{n}」")) for mid, n in cands]
    if maybe:
        title, read, question, options, note = maybe_view(name, pl["shown"], info["n"], cands, reasons)
    elif not options:                   # 不能加、也沒有候選：不出題目，講原因＋按鈕
        actions = [MEMBERS_BUTTON] if full else [family_action(settings, ctx.group_id)]
        return with_action(settings, Reply(["\n".join([title, *read])], {"intent": "expense", "error": "cannot_add"}),
                           actions, "orange")
    else:
        options.append(("cancel", "取消"))
    token = choices.create(conn, ctx, RULE_KIND, pl, options)
    text = "\n".join([title, *read, question, *[f"・{label}" for opt, label in options if opt != "cancel"]])
    reply = Reply([text], {"choice": RULE_KIND, "choice_id": token, "new_people": [name]},
                  quick=choice_quick(token, options))
    if settings.settle_flex and (msg := choice_message(title, read, question, options, token, note=note,
                                                       stack=maybe)):
        reply.messages = [msg]
    if reasons:                         # 不能加但有候選：卡片之外再附一顆按鈕（名字問題／12 人滿了）
        extra = with_action(settings, Reply(["要加新的人：" + ("先看成員名單" if full else "換一個名字")], {}),
                            [MEMBERS_BUTTON] if full else [family_action(settings, ctx.group_id)])
        if reply.messages and extra.messages:
            reply.messages = [*reply.messages, *extra.messages]
        elif extra.quick:
            reply.quick = [*(reply.quick or []), *extra.quick][:13]
    return reply


@dataclass
class RuleRerun:
    """規則路徑按下後要重跑的原句（worker 照一般路由跑 ctx）。resume＝「接著記這筆」題目編號；
    added＝加入通知（finish() 用；第一次才有完整的，之後只有記不成時的開頭）；None＝沒有加人，回覆照一般記帳。"""
    ctx: Ctx
    resume: str | None = None
    added: dict | None = None


# 規則路徑加人之後的第二段（重跑原句）進行中：worker 送出回覆前照第二段的三種結果組回覆（delivery._deliver → finish）
RULE_RESUME: contextvars.ContextVar[RuleRerun | None] = contextvars.ContextVar("rule_resume", default=None)


def _rerun_ctx(ctx: Ctx, user_id: str, pl: dict, text: str, resume: str | None = None) -> Ctx:
    """原句（或換好名字的原句）用發問者身分重跑：「今天」照原句時間、只用題目存的圖片；
    打字回答時引用的記帳卡（quoted_seqs）跟這句無關，不帶過去。"""
    said = pl.get("said_at")
    images = pl.get("images")
    return dataclasses.replace(ctx, text=text, user_id=user_id, mentions=list(pl["mentions"]), quoted_id=pl["quoted"],
                               quoted_seqs=(), images=tuple(images) if images is not None else None, resume=resume,
                               rules_only=_maybe(pl) is not None,
                               **({"event_at": said, "said_at": said} if said else {}))


def rule_rerun(ctx: Ctx, token: str, user_id: str, go: dict, first: bool) -> RuleRerun:
    info = go.get("added") or {}
    added = info if first else ({"head": info.get("head")} if info.get("head") else None)
    return RuleRerun(_rerun_ctx(ctx, user_id, go, go["text"], resume=token), token, added or None)


def rule_press(conn, settings: Settings, ctx: Ctx, row, payload: dict, opt: str):
    """規則路徑的新增卡按下（choice_resolve 已確認是發問的人、題目開著、選項存在）。
    加入 → 第一段（建人、題目換成「接著記這筆」）→ RuleRerun；是名單上的某某／照現在的名單記這筆／不是，全部分 → 不建人，
    其他一樣（存換好名字的那句）。名字已被別人先加 → 不套用、不重跑，改出〔照現在的名單記這筆〕〔取消〕。回 Reply 時呼叫端結束事件。"""
    if opt in (OPT_ALL, OPT_NAMED):
        return _rule_join(conn, settings, ctx, row, payload, opt == OPT_ALL)
    text = payload["text"]
    if opt == OPT_NOT:
        text = _maybe(payload)["no_text"]
    elif opt != OPT_NOW and (maybe := _maybe(payload)):     # 只換緊貼「分」的那一處（說明裡可能有同一個詞）
        name = next(c["name"] for c in payload["candidates"] if f"m{c['id']}" == opt)
        words = normalize(text).split(" ")
        words[maybe["at"]] = words[maybe["at"]].replace(payload["name"], name, 1)
        text = " ".join(words)
    elif opt != OPT_NOW:
        name = next(c["name"] for c in payload["candidates"] if f"m{c['id']}" == opt)
        text = text.replace(payload["name"], name, 1)
    return _rule_go(conn, ctx, row, payload, text, {RESUME_ASKED: payload, "options": []})


def _rule_join(conn, settings: Settings, ctx: Ctx, row, payload: dict, together: bool):
    from .commands import family
    from .commands.members import _name_owner
    gid = ctx.group_id
    name = payload["name"]
    owner = _name_owner(conn, gid, norm_name(name))
    if owner is not None:
        choices.close(conn, row, "done")
        if virtual.is_virtual(owner) and owner["active"]:
            return _taken_card(conn, settings, ctx, payload, owner)
        return Reply([f"「{name}」這個名字剛剛有人用了，這筆沒有記；請重新記一次"],
                     {"intent": "expense", "error": "name_taken"})
    added = family.add(conn, settings, ctx, [name], together)
    if added.error is not None:
        choices.close(conn, row, "done")
        return added.error
    return _rule_go(conn, ctx, row, payload, payload["text"],
                    {"added": _notice(conn, gid, added, [], together, {}), "options": GO_OPTIONS,
                     "people": added.people, **_picked(payload, OPT_ALL if together else OPT_NAMED)})


def _rule_go(conn, ctx: Ctx, row, payload: dict, text: str, extra: dict) -> RuleRerun:
    """題目換成「接著記這筆」（同 _to_go，但存的是要重跑的那句）→ 第二段。"""
    go = {"rule": True, "text": text, "mentions": payload["mentions"], "quoted": payload["quoted"],
          "said_at": payload.get("said_at"), "images": payload.get("images"), "by_event": ctx.event_id,
          "split": payload.get("split"), **extra}
    _set_go(conn, row, go)
    return rule_rerun(ctx, row["choice_id"], row["user_id"], go, first=True)


def interrupted(conn, ctx: Ctx) -> str | None:
    """這個事件上次做完第一段就重啟 → 它的「接著記這筆」題目編號（打字回答「阿明」重新排到時用；按鈕自己帶編號）。"""
    row = conn.execute("SELECT choice_id FROM pending_choices WHERE group_id=? AND kind=? AND state='open' "
                       "AND json_extract(payload, '$.by_event')=?", (ctx.group_id, GO_KIND, ctx.event_id)).fetchone()
    return row["choice_id"] if row is not None else None


def reopened(conn, row):
    """沒有加人的「接著記這筆」（規則卡片、模型出的卡），按下的那個事件已經結束、題目卻沒有關成 done＝這筆沒記到
    （重啟太久而過期、逾時、出錯）→ 當成原本那張卡（還開著就每顆按鈕照舊能按），不回「已經處理過了」。其他（含那個事件還在處理、就是這個事件）→ 原樣。"""
    if row is None or row["kind"] != GO_KIND or row["state"] == "done":
        return row
    go = json.loads(row["payload"])
    if RESUME_ASKED not in go:
        return row
    if _running(conn, go["by_event"]):
        return row
    return {**dict(row), "kind": go.get(ASKED_KIND, RULE_KIND), "payload": json.dumps(go[RESUME_ASKED], ensure_ascii=False)}


def _taken_card(conn, settings: Settings, ctx: Ctx, payload: dict, owner) -> Reply:
    """按下時名字已被別人先加（§5.4-F）：這條路「這筆分不分」靠在不在預設名單決定 → 不套用原本的選擇、不重跑。"""
    from .flex import choice_message, choice_quick
    name = ledger.label(owner)
    by = conn.execute("SELECT * FROM members WHERE member_id=?", (owner["caretaker_id"],)).fetchone() \
        if owner["caretaker_id"] is not None else None
    who = ledger.label(by) if by is not None else "別人"
    title = f"{name}剛剛已經由{who}加入（之後全部分{'算' if owner['in_default'] else '不算'}{name}）。"
    read = [f"你說：{payload['shown']}"]
    if _maybe(payload):                 # 這種題目問的是「這筆誰分」：重跑原句＝只有他，跟算不算進全部分無關
        read.append(f"照現在的名單記＝這筆只有{payload['name']}分")
    question = "這筆要照現在的名單記嗎？"
    options = [(OPT_NOW, "照現在的名單記這筆"), ("cancel", "取消")]
    token = choices.create(conn, ctx, RULE_KIND, {**payload, "taken": owner["member_id"]}, options)
    reply = Reply(["\n".join([title, *read, question])], {"intent": "expense", "choice": RULE_KIND, "choice_id": token,
                                                           "taken": True},
                  quick=choice_quick(token, options))
    if settings.settle_flex and (msg := choice_message(title, read, question, options, token,
                                                       note="只有記這筆的人能按")):
        reply.messages = [msg]
    return reply


# ---- 第二段的三種結果（§5.4-D 3）----

def settle(db, settings: Settings, reply: Reply, res) -> Reply:
    """第二段（模型路徑 Resolved、規則路徑 RuleRerun）的回覆照事實組：「接著記這筆」已被這個事件關掉
    （close_job 確認入帳了或出了下一題）→ 加入通知寫進那張卡；還開著（記不成、一筆都沒記、逾時、出錯）→
    「奶奶已加入；這筆還沒記：原因」＋〔接著記這筆〕〔取消這筆〕；已經失效（別的事件處理掉、過期）→ 原樣。"""
    from .worker.events import card_messages
    with db.read() as conn:
        go = conn.execute("SELECT state, expires_at FROM pending_choices WHERE choice_id=?", (res.resume,)).fetchone()
    alive = go is not None and go["state"] == "open" and go["expires_at"] > utc_iso()
    result = dict(reply.result or {})
    if alive:
        reply.result = {**result, "error": result.get("error") or "not_recorded"}
        return finish(settings, reply, res)
    if "error" in result:
        return reply
    if settings.settle_flex and not reply.messages:
        reply.messages = card_messages(reply)
    return finish(settings, reply, res)

def finish(settings: Settings, reply: Reply, res) -> Reply:
    """入帳了 → 記帳卡第一則、備註行寫加入通知、後面一則〔○○的設定〕小卡；有下一題 → 那張卡的說明行寫加入通知；
    記不成（沒有下一題）→「奶奶已加入；這筆還沒記：原因」＋〔接著記這筆〕〔取消這筆〕（題目留著）。"""
    from . import flex
    info = res.added or {}
    result = reply.result or {}
    if "error" in result:
        reason = " ".join(" ".join(reply.texts).split()) or "請再試一次"
        head = info.get("head")
        text = f"{head}；這筆還沒記：{reason}" if head else f"這筆還沒記：{reason}"
        out = Reply([text], dict(result), closed=True, quick=flex.choice_quick(res.resume, GO_OPTIONS))
        if settings.settle_flex:
            msg = flex.choice_message(f"👪 {head}" if head else "這筆還沒記", [f"這筆還沒記：{reason}"],
                                      "處理好之後按〔接著記這筆〕（30 分鐘內）", GO_OPTIONS, res.resume)
            if msg is not None:
                out.messages = [msg]
        return out
    notice = info.get("notice")
    if notice:
        if reply.texts:
            reply.texts = [reply.texts[0] + "\n" + notice, *reply.texts[1:]]
        if reply.messages:
            reply.messages = [flex.add_note(reply.messages[0], notice), *reply.messages[1:]]
    if result.get("seq_nos") and info.get("buttons"):
        acts = [flex.postback_action(label, data, f"（{label}）") for label, data in info["buttons"]]
        title = "👪 " + "、".join(info.get("names") or [])
        if reply.messages and settings.settle_flex:
            card = flex.action_card(title, [info.get("explain") or ""], acts, accent=flex.GREEN)
            if card is not None and len(reply.messages) < 5:
                reply.messages = [*reply.messages, card]
        else:
            reply.quick = [*(reply.quick or []), *acts][:13]
    return reply
