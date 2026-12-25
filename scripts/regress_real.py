#!/usr/bin/env python3
"""真實句子回歸測試（SPEC 待辦 8）：把測試群組真的打過的句子，用真模型跑完整條文字流程，跟預期比。
有任何一句 FAIL → exit 1 → 不要部署。

    .venv/bin/python scripts/regress_real.py --env-file .env            # 讀 .env 的 CLAUDE_* 設定
    .venv/bin/python scripts/regress_real.py --only fruit-299-paid-by-mention --only lunch-120
    .venv/bin/python scripts/regress_real.py --jobs 3 --json /tmp/regress.json
    .venv/bin/python scripts/regress_real.py --fixture tests/fixtures/stress_8p.json --json /tmp/stress.json

模型設定（優先序：參數 > 環境變數 > --env-file）：CLAUDE_BIN、CLAUDE_CODE_OAUTH_TOKEN_FILE、
CLAUDE_TEXT_MODEL（空白＝CLAUDE_MODEL，再空白＝sonnet）、EXTRACT_TEXT_TIMEOUT_SEC、COMMAND_BUDGET_SEC。
--offline：不呼叫模型（等同 LLM 不可用、走規則備援），只用來檢查本腳本；結果不能當部署依據。

每一句：新的暫存 SQLite（不碰 data/ledger.db）→ 用固定格式指令登記 case 的 roster（沒寫＝Remus（R，管理員）、
帥哥馬克（M）；"eight"＝前 8 人、"twelve"＝全部 12 人，見 MEMBERS／ROSTERS；登記順序固定＝SEED_ORDER，member_id 由小到大，零頭照這個順序）、
名單確認、群組 TWD（case 可寫 "currency": "MYR" 換群組預設幣別；結算幣別一律台幣）／Asia/Kuala_Lumpur／人數＝roster 人數 → 組一個跟 LINE 一樣的 webhook 事件
（@Splitty 與 @成員 的 mention 位置都照 LINE 格式）→ persist_events() 寫入 event_jobs → Worker.drain()
跑完整條路（指令分派、LLM 意圖、護欄、寫帳、回覆）→ 從 event_jobs.result_json、expenses、pending_choices
判斷結果。LINE 是假的（httpx.MockTransport；push 類 API 一律擋下並判 FAIL），匯率一律回 503。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
import tempfile
import time
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

FIXTURE = ROOT / "tests" / "fixtures" / "real_sentences.json"
GROUP = "Cregress-test-group"
BOT_NAME = "Splitty"
PLACEHOLDER = re.compile(r"⟦(\d+)⟧")


@dataclass(frozen=True)
class Member:
    name: str          # 登記的暱稱（帳上顯示的名字）
    user_id: str       # 假的 LINE userId
    display: str       # LINE 顯示名稱（@ 時出現在原文）
    alias: str | None  # 只設一個別名；None＝不設


MEMBERS = {
    "Remus": Member("Remus", "Uregress0remus", "Remy Hsiung", "R"),
    "帥哥馬克": Member("帥哥馬克", "Uregress0mark", "Mark", "M"),
    "阿明": Member("阿明", "Uregress0aming", "Ming Chen", None),
    "小明": Member("小明", "Uregress0xming", "Xiao Ming Lee", None),
    "小王": Member("小王", "Uregress0wang", "Wang Jr", None),
    "王小美": Member("王小美", "Uregress0mei", "Mei Wang", "小美"),
    "阿傑": Member("阿傑", "Uregress0jay", "Jay Tsai", "傑哥"),
    "Kevin": Member("Kevin", "Uregress0kevin", "Kevin Lin", "K"),
    # 9–12 號（2026-12-17，人數上限 12）：故意跟前面的人像——明明／阿明、小明；Ken（肯）／Kevin（K）；大王（王哥）／小王
    "明明": Member("明明", "Uregress0mingming", "Mingming Wu", None),
    "Ken": Member("Ken", "Uregress0ken", "Ken Huang", "肯"),
    "大王": Member("大王", "Uregress0dawang", "Da Wang", "王哥"),
    "Jessica": Member("Jessica", "Uregress0jessica", "Jessica Yeh", "潔西"),
}
ADMIN = "Remus"
SEED_ORDER = list(MEMBERS)               # 登記順序（member_id 由小到大；roster 是子集時照這個相對順序）
DEFAULT_ROSTER = ["Remus", "帥哥馬克"]
ROSTERS = {"eight": SEED_ORDER[:8], "twelve": SEED_ORDER[:12]}   # 具名的 roster（eight 維持原本 8 人，舊 fixture 不變）
KINDS = {"expense", "expense_preview", "repay", "command", "command_card", "query", "settle", "chat",
         "clarify", "unclear", "error", "ignored", "other", "new_person"}
CASE_KEYS = {"id", "text", "sender", "quoted", "expect", "note", "mentions", "to_bot", "seed", "skip", "roster",
             "category", "whole_payer_ok", "currency"}
# 多人一起付的句子（id 是 mp- 開頭）：反問的選項不能把總額整筆算給一個人付——按了一定記錯（MP-03）。
# whole_payer_ok＝這句裡由他付整筆也說得通的人（例「租車 6000 阿明跟小王各付一半」的傳訊者先付）
MULTI_PAYER_ID = "mp-"
EXPECT_KEYS = {"kind", "amount", "currency", "payer", "participants", "description_contains", "count",
               "payee", "committed", "command", "error", "choice", "view", "intent", "shares", "items", "date",
               "args", "lines", "reply", "option_amounts", "option_members", "option_any", "option_full", "option_distinct",
               "new_people"}
# expect.new_people（記帳當下的新增卡，virtual-members §5.4-A）：每位 {name: 正規式（整個名字）, label: 正規式或 null,
# roles: 這個人在輸出裡的角色（不多不少）, maybe: 成員名字（至少包含這些）}；人數不多不少
NEW_PERSON_KEYS = {"name", "label", "roles", "maybe"}
ROLES = {"payer", "payee", "share", "exclude"}
ITEM_KEYS = {"amount", "currency", "payer", "participants", "shares", "description_contains", "date"}
TZ = "Asia/Kuala_Lumpur"                 # 群組時區（make_settings 的 tz_display）；expect.date 的「今天」照這個算
DATE_RE = re.compile(r"today(-\d{1,2})?|\d{4}-\d{2}-\d{2}")
SEED_KEYS = {"unregistered", "no_alias", "roster_confirmed", "cared"}
CARED_KEYS = {"name", "by", "in_all"}    # seed.cared：由真人代加入的成員（沒有 LINE 帳號）；by＝負責人，in_all＝算不算進「全部分」


def roster_of(case: dict) -> list[str]:
    """case 的成員（照 SEED_ORDER）；沒寫＝Remus、帥哥馬克；"eight"＝前 8 人；"twelve"＝全部 12 人。"""
    r = case.get("roster")
    if r is None:
        names = DEFAULT_ROSTER
    elif isinstance(r, str) and r in ROSTERS:
        names = ROSTERS[r]
    else:
        names = r
    return [n for n in SEED_ORDER if n in names]


# ---------------------------------------------------------------- fixture

def load_cases(path: Path = FIXTURE) -> list[dict]:
    cases = json.loads(path.read_text(encoding="utf-8"))
    errors = [f"{c.get('id', i)}: {e}" for i, c in enumerate(cases) for e in validate_case(c)]
    ids = [c.get("id") for c in cases]
    errors += [f"重複的 id：{i}" for i in sorted({i for i in ids if ids.count(i) > 1})]
    if errors:
        raise ValueError("fixture 格式錯誤：\n" + "\n".join(errors))
    return cases


def _str_or_list(v) -> bool:
    return isinstance(v, str) or (isinstance(v, list) and v and all(isinstance(x, str) for x in v))


def _check_shares(shares, where: str, names) -> list[str]:
    if not (isinstance(shares, dict) and shares and all(k in names for k in shares)):
        return [f"{where}.shares 要是 {{成員名字: 金額}}（成員要在 roster 裡）"]
    err = []
    for v in shares.values():
        try:
            Decimal(str(v))
        except InvalidOperation:
            err.append(f"{where}.shares 的 {v} 不是數字")
    return err


def _check_fields(exp: dict, where: str, names) -> list[str]:
    """金額、付款人、分攤者、份額（頂層 expect 與 expect.items 共用）。"""
    err: list[str] = []
    if "amount" in exp:
        try:
            Decimal(str(exp["amount"]))
        except InvalidOperation:
            err.append(f"{where}.amount 不是數字")
    for k in ("payer", "payee"):
        if k in exp and exp[k] not in names:
            err.append(f"{where}.{k} 要是成員名字")
    parts = exp.get("participants")
    if parts is not None and parts != "all" and not (isinstance(parts, list) and all(p in names for p in parts)):
        err.append(f'{where}.participants 要是 "all" 或成員名字清單')
    if "shares" in exp:          # 每人份額 {成員名字: 金額}（指定金額分攤，§8.4a）
        err += _check_shares(exp["shares"], where, names)
    for k in ("currency", "description_contains"):
        if k in exp and not _str_or_list(exp[k]):
            err.append(f"{where}.{k} 要是字串或字串清單")
    if "date" in exp and not (isinstance(exp["date"], str) and DATE_RE.fullmatch(exp["date"])):
        err.append(f'{where}.date 要是 "today"、"today-N"（N 天前）或 YYYY-MM-DD')
    return err


def _check_cared(cared, registered: set, no_alias: set) -> list[str]:
    """seed.cared：[{"name": 名字, "by": 負責人（會登記的 roster 成員）, "in_all": true/false（可省略，預設 true）}]。"""
    if not (isinstance(cared, list) and all(isinstance(c, dict) and not set(c) - CARED_KEYS for c in cared)):
        return [f"seed.cared 要是物件清單，欄位只能有 {sorted(CARED_KEYS)}"]
    err = []
    from app.commands.members import _bad_nickname   # 名字規則、撞名都照正式功能（暱稱規則＋nickname_norm 比對）
    from app.text_parser import norm_name, normalize
    # 撞名只看這一題實際會登記的人；no_alias 的人沒有別名
    taken = {norm_name(n) for r in registered for n in (MEMBERS[r].name, None if r in no_alias else MEMBERS[r].alias)
             if n}
    seen: set = set()
    for c in cared:
        name = c.get("name")
        if (not isinstance(name, str) or normalize(name) != name or _bad_nickname(name)
                or norm_name(name) in taken | seen):
            err.append(f"seed.cared 的 name 要是合規則、沒人用的名字：{name!r}")
            continue
        seen.add(norm_name(name))
        if not isinstance(c.get("by"), str) or c["by"] not in registered:
            err.append(f"seed.cared 的 by 要是會登記的 roster 成員：{c.get('by')!r}")
        if not isinstance(c.get("in_all", True), bool):
            err.append("seed.cared 的 in_all 要是 true/false")
    return err


def validate_case(c: dict) -> list[str]:
    err: list[str] = []
    if not isinstance(c, dict):
        return ["不是物件"]
    if extra := set(c) - CASE_KEYS:
        err.append(f"不認得的欄位 {sorted(extra)}")
    if not (isinstance(c.get("id"), str) and re.fullmatch(r"[a-z0-9][a-z0-9-]*", c["id"])):
        err.append("id 要是小寫英數與 -")
    if not (isinstance(c.get("text"), str) and c["text"].strip()):
        err.append("text 不能空白")
    r = c.get("roster")
    if r is not None and not (isinstance(r, str) and r in ROSTERS) and not (
            isinstance(r, list) and r and all(m in MEMBERS for m in r) and len(set(r)) == len(r)):
        err.append(f'roster 要是 {"／".join(map(repr, ROSTERS))} 或成員名字清單（{"、".join(MEMBERS)}）')
        names = set(MEMBERS)
    else:
        names = set(roster_of(c))
    if "category" in c and not isinstance(c["category"], (str, int)):
        err.append("category 要是字串")
    if c.get("sender") not in names:
        err.append(f"sender 要是 roster 成員之一：{sorted(names)}")
    if c.get("quoted") is not None:
        err.append("quoted 目前只支援 null（引用回覆的情境重現不了）")
    if re.search(r"U[0-9a-f]{32}", json.dumps(c, ensure_ascii=False)):
        err.append("不得含 LINE userId")
    mentions = c.get("mentions", [])
    if not (isinstance(mentions, list) and all(m in names for m in mentions)):
        err.append("mentions 要是 roster 成員名字清單")
    elif isinstance(c.get("text"), str):
        used = {int(k) for k in PLACEHOLDER.findall(c["text"])}
        if used != set(range(len(mentions))):
            err.append("text 的 ⟦k⟧ 要剛好對應 mentions[k]")
    ok = c.get("whole_payer_ok", [])
    if not (isinstance(ok, list) and all(m in names for m in ok)):
        err.append("whole_payer_ok 要是 roster 成員名字清單")
    if "currency" in c:                     # 群組預設幣別（沒寫＝TWD）
        from app import currency
        if not (isinstance(c["currency"], str) and currency.is_supported(c["currency"])):
            err.append("currency 要是支援的幣別代碼")
    if "to_bot" in c and not isinstance(c["to_bot"], bool):
        err.append("to_bot 要是 true/false")
    seed = c.get("seed", {})
    if not isinstance(seed, dict) or set(seed) - SEED_KEYS:
        err.append(f"seed 只能有 {sorted(SEED_KEYS)}")
    else:
        for k in ("unregistered", "no_alias"):
            if not (isinstance(seed.get(k, []), list) and all(m in names for m in seed.get(k, []))):
                err.append(f"seed.{k} 要是成員名字清單")
        if not isinstance(seed.get("roster_confirmed", True), bool):
            err.append("seed.roster_confirmed 要是 true/false")
        cared = seed.get("cared", [])
        listed = lambda k: {m for m in seed.get(k, []) if isinstance(m, str)} if isinstance(seed.get(k, []), list) \
            else set()                                                              # noqa: E731
        bad = _check_cared(cared, {n for n in names if n in MEMBERS} - listed("unregistered"), listed("no_alias"))
        err += bad
        if not bad:                     # expect 的付款人／分攤者可以寫代加入的人（sender、mentions 只能是真人，上面已驗）
            names = names | {c["name"] for c in cared}
    if "skip" in c and not (isinstance(c["skip"], str) and c["skip"].strip()):
        err.append("skip 要寫原因")
    exp = c.get("expect")
    if isinstance(exp, list) and exp and all(isinstance(e, dict) for e in exp):   # 幾種可接受的結果，任一個符合就 PASS
        for n, e in enumerate(exp):
            err += [x.replace("expect", f"expect[{n}]", 1) for x in _check_expect(e, names)]
        return err
    if not isinstance(exp, dict):
        return err + ["expect 要是物件，或物件清單（幾種可接受的結果）"]
    return err + _check_expect(exp, names)


def _check_expect(exp: dict, names) -> list[str]:
    err: list[str] = []
    if extra := set(exp) - EXPECT_KEYS:
        err.append(f"expect 不認得的欄位 {sorted(extra)}")
    kinds = exp.get("kind")
    if not _str_or_list(kinds) or not set([kinds] if isinstance(kinds, str) else kinds) <= KINDS:
        err.append(f"expect.kind 要是 {sorted(KINDS)} 之一（或清單）")
    err += _check_fields(exp, "expect", names)
    for k in ("command", "error", "choice", "view", "intent"):
        if k in exp and not _str_or_list(exp[k]):
            err.append(f"expect.{k} 要是字串或字串清單")
    for k in ("args", "reply"):  # args：確認卡上指令的整行（含參數）；reply：回覆全文（例：問的是什麼）。正規式
        if k not in exp:
            continue
        if not _str_or_list(exp[k]):
            err.append(f"expect.{k} 要是正規式字串或清單")
        else:
            for pat in _as_list(exp[k]):
                try:
                    re.compile(pat)
                except re.error:
                    err.append(f"expect.{k} 的 {pat} 不是正規式")
    if "option_amounts" in exp:  # 按鈕選項：每個選項至少一人份額剛好 N（{成員名字: 金額}，任一個）
        err += [x.replace(".shares", ".option_amounts") for x in _check_shares(exp["option_amounts"], "expect", names)]
    if "option_full" in exp:  # 按鈕選項：至少一個選項的付款人＋每個人的份額完全相同（不多不少）；清單＝任一種都算
        fulls = exp["option_full"] if isinstance(exp["option_full"], list) else [exp["option_full"]]
        for full in fulls or [None]:
            if not (isinstance(full, dict) and set(full) == {"payer", "shares"} and full.get("payer") in names):
                err.append("expect.option_full 要是 {payer: 成員名字, shares: {成員名字: 金額}}（或這種的清單）")
            else:
                err += [x.replace(".shares", ".option_full.shares")
                        for x in _check_shares(full["shares"], "expect", names)]
    if "option_any" in exp:  # 按鈕選項：至少一個選項同時符合這些份額（{成員名字: 金額}，全部）
        err += [x.replace(".shares", ".option_any") for x in _check_shares(exp["option_any"], "expect", names)]
    if "lines" in exp and not (isinstance(exp["lines"], list) and exp["lines"]
                               and all(isinstance(x, str) and x for x in exp["lines"])):
        err.append("expect.lines 要是非空的字串清單（卡上的行，順序不拘、不多不少）")
    if "new_people" in exp:
        people = exp["new_people"]
        if not (isinstance(people, list) and people and all(isinstance(p, dict) for p in people)):
            err.append("expect.new_people 要是非空的物件清單")
        else:
            for n, p in enumerate(people):
                where = f"expect.new_people[{n}]"
                if extra := set(p) - NEW_PERSON_KEYS:
                    err.append(f"{where} 不認得的欄位 {sorted(extra)}")
                for k in ("name", "label"):
                    if k not in p or (k == "label" and p[k] is None):
                        continue
                    try:
                        ok = isinstance(p[k], str) and re.compile(p[k]) is not None
                    except re.error:
                        ok = False
                    if not ok:
                        err.append(f"{where}.{k} 要是正規式" + ("或 null" if k == "label" else ""))
                if "name" not in p:
                    err.append(f"{where} 要有 name")
                if "roles" in p and not (isinstance(p["roles"], list) and set(p["roles"]) <= ROLES):
                    err.append(f"{where}.roles 要是 {sorted(ROLES)} 的清單")
                if "maybe" in p and not (isinstance(p["maybe"], list) and all(m in names for m in p["maybe"])):
                    err.append(f"{where}.maybe 要是成員名字清單")
    if "option_distinct" in exp and exp["option_distinct"] is not True:
        err.append("expect.option_distinct 只能是 true（選項算出來的份額至少要有兩種不同的結果）")
    if "option_members" in exp and not (isinstance(exp["option_members"], list) and exp["option_members"]
                                        and all(m in names for m in exp["option_members"])):
        err.append("expect.option_members 要是 roster 成員名字清單（每個選項這些人都要分到錢）")
    if "committed" in exp and not isinstance(exp["committed"], bool):
        err.append("expect.committed 要是 true/false")
    if "count" in exp and not (isinstance(exp["count"], int) and exp["count"] >= 1):
        err.append("expect.count 要是正整數")
    if "items" in exp:           # 一句多筆：逐筆比對（以金額配對，順序不拘）
        items = exp["items"]
        if not (isinstance(items, list) and len(items) >= 2 and all(isinstance(i, dict) for i in items)):
            err.append("expect.items 要是至少 2 筆的物件清單")
        else:
            for n, it in enumerate(items):
                if extra := set(it) - ITEM_KEYS:
                    err.append(f"expect.items[{n}] 不認得的欄位 {sorted(extra)}")
                if "amount" not in it:
                    err.append(f"expect.items[{n}] 要有 amount（用來配對）")
                err += _check_fields(it, f"expect.items[{n}]", names)
            if "count" in exp and exp["count"] != len(items):
                err.append("expect.count 跟 items 筆數不同")
    return err


# ---------------------------------------------------------------- 事件

def message_text(case: dict) -> tuple[str, dict]:
    """fixture 的 text（機器人看到的樣子）→ LINE 原文與 mention 物件（index/length 以字元計）。"""
    raw = ""
    mentionees = []
    if case.get("to_bot", True):
        tag = "@" + BOT_NAME
        mentionees.append({"index": 0, "length": len(tag), "type": "user", "isSelf": True})
        raw = tag + " "
    pos = 0
    names = case.get("mentions", [])
    for m in PLACEHOLDER.finditer(case["text"]):
        raw += case["text"][pos:m.start()]
        member = MEMBERS[names[int(m[1])]]
        tag = "@" + member.display
        mentionees.append({"index": len(raw), "length": len(tag), "type": "user", "userId": member.user_id})
        raw += tag
        pos = m.end()
    raw += case["text"][pos:]
    return raw, {"mentionees": mentionees}


def text_event(eid: str, user_id: str, raw: str, mention: dict, ts_ms: int) -> dict:
    msg: dict = {"type": "text", "id": "m-" + eid, "text": raw}
    if mention["mentionees"]:
        msg["mention"] = mention
    return {"type": "message", "mode": "active", "timestamp": ts_ms, "webhookEventId": eid,
            "deliveryContext": {"isRedelivery": False}, "replyToken": "rt-" + eid,
            "source": {"type": "group", "groupId": GROUP, "userId": user_id}, "message": msg}


def case_event(case: dict, eid: str | None = None) -> dict:
    raw, mention = message_text(case)
    return text_event(eid or f"R-{case['id']}", MEMBERS[case["sender"]].user_id, raw, mention,
                      int(time.time() * 1000))


# ---------------------------------------------------------------- 假 LINE

class FakeLine:
    """攔截所有 LINE HTTP 呼叫：回覆記下來、成員名稱回 LINE 顯示名稱、push 類一律擋。"""

    def __init__(self):
        self.replies: list[dict] = []
        self.forbidden: list[str] = []
        self.names = {m.user_id: m.display for m in MEMBERS.values()}

    def handler(self, request):
        import httpx
        path = request.url.path
        if re.search(r"/message/(push|multicast|broadcast|narrowcast)", path) or path.endswith("/leave"):
            self.forbidden.append(path)
            return httpx.Response(403)
        if path == "/v2/bot/message/reply":
            body = json.loads(request.content)
            self.replies.append(body)
            n = len(self.replies)
            return httpx.Response(200, json={"sentMessages": [{"id": f"bot{n}-{i}", "quoteToken": f"qt{n}-{i}"}
                                                              for i in range(len(body["messages"]))]})
        if m := re.fullmatch(r"/v2/bot/group/[^/]+/member/([^/]+)", path):
            name = self.names.get(m[1])
            return httpx.Response(200, json={"displayName": name}) if name else httpx.Response(404)
        return httpx.Response(404)


def reply_text(body: dict) -> str:
    out = []
    for m in body.get("messages", []):
        out.append(m.get("text") if m.get("type") in ("text", "textV2") else f"[{m.get('type')}] {m.get('altText', '')}")
    return " / ".join(" ".join(str(t).split()) for t in out)


def _unavailable(request):
    import httpx
    return httpx.Response(503)


# ---------------------------------------------------------------- 設定與模型

@dataclass
class Config:
    claude_bin: str = ""
    token_file: str = ""
    model: str = "sonnet"
    text_timeout: float = 25
    budget: float = 40
    offline: bool = False


def load_config(args) -> Config:
    from app.config import _parse_env_file
    file_env = _parse_env_file(Path(args.env_file)) if args.env_file else {}
    env = {**file_env, **os.environ}

    def pick(cli, key, default=""):
        return cli if cli else (env.get(key, "").strip() or default)
    cfg = Config(offline=args.offline)
    cfg.claude_bin = pick(args.claude, "CLAUDE_BIN")
    cfg.token_file = pick(args.token_file, "CLAUDE_CODE_OAUTH_TOKEN_FILE")
    cfg.model = pick(args.model, "CLAUDE_TEXT_MODEL") or env.get("CLAUDE_MODEL", "").strip() or "sonnet"
    cfg.text_timeout = float(pick(None, "EXTRACT_TEXT_TIMEOUT_SEC", "25"))
    cfg.budget = float(pick(None, "COMMAND_BUDGET_SEC", "40"))
    return cfg


def build_extractor(cfg: Config, sandbox: Path, image_model: str | None = None):
    """image_model：讀圖用的模型（沒給＝跟文字同一個；這支只跑文字）。"""
    if cfg.offline:
        return None
    from app.extractor.claude_cli import ClaudeCliExtractor
    claude = os.path.abspath(os.path.expanduser(cfg.claude_bin))
    token = os.path.abspath(os.path.expanduser(cfg.token_file))
    return ClaudeCliExtractor(claude, token, image_model or cfg.model, sandbox, text_model=cfg.model)


def make_settings(tmp: Path, cfg: Config, members: int = len(DEFAULT_ROSTER), currency: str = "TWD"):
    from app.config import Settings
    return Settings(
        line_channel_secret="regress-secret", line_channel_access_token="regress-token",
        allowed_group_ids=frozenset({GROUP}), data_dir=tmp / "data",
        admin_user_ids=frozenset({MEMBERS[ADMIN].user_id}),
        expected_member_count=members, default_currency=currency, tz_display=TZ,
        command_budget_sec=cfg.budget, extract_text_timeout_sec=cfg.text_timeout,
        claude_bin=cfg.claude_bin, claude_token_file=cfg.token_file, claude_model=cfg.model,
        claude_text_model=cfg.model, sandbox_dir=tmp / "sandbox",
        liff_id="2000000000-regress", line_login_channel_id="2000000000",   # 線上有開 LIFF（選單、表單卡）
    )


# ---------------------------------------------------------------- 執行一句

class Env:
    """一個暫存群組：Settings、DB、Worker、假 LINE。"""

    def __init__(self, tmp: Path, cfg: Config, extractor, roster: list[str] | None = None,
                 currency: str = "TWD"):
        import httpx
        from app import group_conf
        from app.db import Database, migrate
        from app.fx_rates import FxClient
        from app.line_client import LineClient
        from app.worker import Worker
        self.roster = roster or list(DEFAULT_ROSTER)
        self.settings = make_settings(tmp, cfg, len(self.roster), currency)
        migrate(self.settings.db_path)
        self.db = Database(self.settings.db_path)
        group_conf.bootstrap(self.db, self.settings)
        self.fake = FakeLine()
        self.line = LineClient("regress-token", transport=httpx.MockTransport(self.fake.handler))
        self.fx = FxClient(transport=httpx.MockTransport(_unavailable))
        self.worker = Worker(self.settings, self.db, self.line, extractor, self.fx)
        self.n = 0

    async def send(self, event: dict) -> None:
        from app.main import persist_events
        await asyncio.to_thread(persist_events, self.db, self.settings, [event])
        await self.worker.drain()

    async def say(self, member: str, text: str) -> dict:
        """固定格式指令（登記用）；回傳 event_jobs.result_json。"""
        self.n += 1
        eid = f"seed-{self.n}"
        raw, mention = message_text({"text": text})
        await self.send(text_event(eid, MEMBERS[member].user_id, raw, mention, int(time.time() * 1000)))
        with self.db.read() as conn:
            row = conn.execute("SELECT result_json FROM event_jobs WHERE webhook_event_id=?", (eid,)).fetchone()
        return json.loads(row["result_json"] or "{}") if row else {}

    async def seed(self, seed: dict) -> None:
        """登記、別名、名單確認：一律走固定指令（不叫模型），結果不對就丟例外。
        seed.cared（由真人代加入的成員）在最後直接寫資料列；算進「全部分」的（in_all）也算進人數設定
        （人數設定＋幾位，名單確認狀態不動）：已確認的名單仍然是「預設名單人數＝人數設定」，五人分的句子不會被
        每筆上限擋；roster_confirmed: false 的題目照舊未確認。"""
        unreg = set(seed.get("unregistered", []))
        no_alias = set(seed.get("no_alias", []))
        saved, self.worker.extractor = self.worker.extractor, None
        try:
            for name in SEED_ORDER:
                if name in unreg or name not in self.roster:
                    continue
                r = await self.say(name, f"我是 {name}")
                if r.get("command") != "register":
                    raise RuntimeError(f"登記 {name} 失敗：{r}")
                if name not in no_alias and MEMBERS[name].alias:
                    r = await self.say(name, f"別名 {MEMBERS[name].alias}")
                    if r.get("command") != "alias":
                        raise RuntimeError(f"設定 {name} 別名失敗：{r}")
            if seed.get("roster_confirmed", True) and not unreg:
                r = await self.say(ADMIN, "名單確認")
                if r.get("command") != "roster":
                    raise RuntimeError(f"名單確認失敗：{r}")
            elif not seed.get("roster_confirmed", True):
                # 人數＝設定時最後一位登記會自動確認名單（2026-12-16）；這題要的是「還沒確認」→ 撤銷
                with self.db.write() as conn:
                    conn.execute("UPDATE groups SET roster_ready=0 WHERE group_id=?", (GROUP,))
            if seed.get("cared"):
                from app import group_conf, ledger, virtual
                with self.db.write() as conn:
                    for c in seed["cared"]:
                        by = ledger.member_by_user(conn, GROUP, MEMBERS[c["by"]].user_id)
                        virtual.insert(conn, GROUP, c["name"], caretaker_id=by["member_id"],
                                       in_default=c.get("in_all", True))
                    in_all = sum(1 for c in seed["cared"] if c.get("in_all", True))
                    expected = group_conf.load(conn, GROUP, self.settings).expected_members + in_all
                    if len(ledger.active_ids(conn, GROUP)) > group_conf.MAX_MEMBERS or expected > group_conf.MAX_MEMBERS:
                        raise RuntimeError(f"seed 的名單超過 {group_conf.MAX_MEMBERS} 人")
                    if in_all:
                        group_conf.update(conn, GROUP, expected_members=expected)
        finally:
            self.worker.extractor = saved

    async def aclose(self) -> None:
        await self.line.aclose()
        await self.fx.aclose()


def _money(minor: int) -> str:
    return str(Decimal(minor) / 100)


def observe(db, eid: str, replies: list[dict]) -> dict:
    """事件結束後的狀態：event_jobs、這個事件寫的帳、建立的待選問題、回覆文字。"""
    with db.read() as conn:
        job = conn.execute("SELECT state, result_json, error_code, reply_status FROM event_jobs "
                           "WHERE webhook_event_id=?", (eid,)).fetchone()
        names = {r["member_id"]: r["nickname"] or r["display_name"]
                 for r in conn.execute("SELECT member_id, nickname, display_name FROM members")}
        # expect 的 participants "all"、選項沒寫誰分時的預設 ＝ 預設名單（算進「全部分」的人），不是所有啟用成員
        active = sorted(names[r["member_id"]] for r in conn.execute(
            "SELECT member_id FROM members WHERE registered=1 AND active=1 AND in_default=1 AND kind<>'void'"))
        rows = conn.execute("SELECT * FROM expenses WHERE source_event_id=? AND status='active' "
                            "ORDER BY source_item_index", (eid,)).fetchall()
        entries = []
        for r in rows:
            shares = conn.execute("SELECT member_id, share_minor FROM expense_shares WHERE expense_id=?",
                                  (r["expense_id"],)).fetchall()
            entries.append({"kind": r["kind"], "amount": _money(r["amount_minor"]),
                            "currency": r["currency"], "payer": names.get(r["payer_member_id"]),
                            "participants": sorted(names.get(s["member_id"]) for s in shares),
                            "shares": {names.get(s["member_id"]): _money(s["share_minor"]) for s in shares},
                            "description": r["description"] or r["merchant"] or "", "date": r["occurred_on"]})
        result = json.loads(job["result_json"] or "null") if job else None
        choice = None
        if isinstance(result, dict) and result.get("choice_id"):
            row = conn.execute("SELECT kind, payload FROM pending_choices WHERE choice_id=?",
                               (result["choice_id"],)).fetchone()
            if row:
                choice = {"kind": row["kind"], "payload": json.loads(row["payload"])}
    return {"state": job["state"] if job else None, "error_code": job["error_code"] if job else None,
            "result": result or {}, "entries": entries, "choice": choice, "active": active,
            "names": names, "replies": [reply_text(b) for b in replies]}


def preview_items(payload: dict, names: dict) -> list[dict]:
    """一句多筆的預覽卡（choice multi）→ 每筆金額、付款人、每人份額（還沒決定誰分的筆 → shares 空）。"""
    from app import choices, ledger
    out = []
    for d in payload.get("items") or []:
        it, _ = choices.item_from(d)
        shares = {}
        if it.participant_ids:
            try:
                shares = {names.get(m): _money(v) for m, v in ledger.item_shares(it)}
            except ledger.LedgerError:
                shares = {}
        out.append({"kind": "expense", "amount": _money(it.amount_minor), "currency": it.currency,
                    "payer": names.get(it.payer_member_id), "participants": sorted(shares),
                    "shares": shares, "description": it.description or "",
                    "date": str(it.occurred_on) if getattr(it, "occurred_on", None) else None})
    return out


def classify(obs: dict) -> dict:
    """observe() → {kind, …細節}。kind 見 KINDS。"""
    res, entries, choice = obs["result"], obs["entries"], obs["choice"]
    names = obs.get("names", {})
    reply = " | ".join(obs.get("replies", []))[:160]
    act: dict = {"reply": reply, "reply_all": " | ".join(obs.get("replies", []))}
    if obs["state"] not in ("completed",):
        return {**act, "kind": "error", "error": f"{obs['state']}:{obs.get('error_code')}"}
    exp = [e for e in entries if e["kind"] == "expense"]
    rep = [e for e in entries if e["kind"] == "repayment"]
    if exp:
        return {**act, "kind": "expense", "items": exp}
    if rep:
        r = rep[0]
        return {**act, "kind": "repay", "committed": True, "payer": r["payer"],
                "payee": r["participants"][0] if r["participants"] else None, "amount": r["amount"],
                "currency": r["currency"]}
    ck = res.get("choice")
    if ck == "repay" and choice:
        p = choice["payload"]
        return {**act, "kind": "repay", "committed": False, "payer": names.get(p.get("payer")),
                "payee": names.get(p.get("payee")), "amount": str(Decimal(p.get("amount_minor") or 0) / 100),
                "currency": p.get("currency"), "choice": ck}
    if ck == "multi":
        out = {**act, "kind": "expense_preview", "choice": ck}
        if choice:
            out["items"] = preview_items(choice["payload"], names)
        return out
    if ck == "vm_new":                  # 記帳當下的新增卡（名單上沒有的人）：每位的名字、label、maybe、角色
        return {**act, "kind": "new_person", "choice": ck,
                "people": new_people_of((choice or {}).get("payload") or {}, names)}
    if ck == "vm_add":                  # 幫家人或朋友加入的新增卡（加成員）：lines＝要加的名字
        names = (choice or {}).get("payload", {}).get("names") or res.get("names") or []
        return {**act, "kind": "command", "command": "add_virtual", "choice": ck, "lines": [str(n) for n in names]}
    if ck == "command":
        cmds, lines = [], []
        if choice:
            for line in choice["payload"].get("lines") or choice["payload"].get("commands") or []:
                word = line if isinstance(line, str) else " ".join(str(x) for x in line if x)
                lines.append(str(word))
                cmds.append(str(word).split()[0] if str(word).split() else "")
        return {**act, "kind": "command_card", "choice": ck, "command": _card_commands(cmds), "lines": lines}
    if ck:
        out = {**act, "kind": "clarify", "choice": ck}
        if choice:
            p = choice["payload"]
            out["options"] = [{"label": label, "resolved": (p.get("resolved") or {}).get(opt)}
                              for opt, label in p.get("options") or [] if opt != "cancel"]
            out["member_keys"] = {f"m{i}": n for i, n in names.items()}   # 選項裡的 m1、m2… → 成員名字
            out["active_keys"] = [f"m{i}" for i, n in names.items() if n in obs.get("active", [])]
        return out
    if res.get("clarify"):              # 只有文字的提問（§7.5：問題＋長按回覆，沒有按鈕）
        return {**act, "kind": "clarify", "clarify": res["clarify"]}
    if "error" in res:
        return {**act, "kind": "error", "error": res["error"], "intent": res.get("intent")}
    cmd = res.get("command")
    if cmd in ("settle", "settle_detail"):          # currency：結算幣別（幣別碼或 original）
        out = {**act, "kind": "settle"} if cmd == "settle" else {**act, "kind": "command", "command": cmd}
        if res.get("currency"):
            out["currency"] = res["currency"]
        return out
    if cmd in ("query_view", "details"):
        return {**act, "kind": "query", "command": cmd, "view": res.get("view") or "details"}
    if cmd:
        return {**act, "kind": "command", "command": cmd}
    it = res.get("intent")
    if it == "chat":                    # 跟帳無關（閒聊、旅遊、天氣…）：固定一句，沒有記帳
        return {**act, "kind": "chat", "intent": it}
    if it == "unclear":
        return {**act, "kind": "unclear", "intent": it}
    if not res and not obs.get("replies"):
        return {**act, "kind": "ignored"}
    return {**act, "kind": "other", "intent": it, "result": res}


def new_people_of(payload: dict, names: dict) -> list[dict]:
    """新增卡題目存的完整輸出 → [{name, label, maybe: [成員名字], roles: [角色]}]（照模型定義的順序）。"""
    out_ = payload.get("output") or {}
    roles: dict[str, set] = {}

    def mark(keys, role):
        for k in keys or []:
            if isinstance(k, str):
                roles.setdefault(k, set()).add(role)

    def walk(d: dict, repay: bool) -> None:
        mark([d.get("payer")], "payer")
        mark(d.get("participants"), "payee" if repay else "share")
        mark(d.get("exclude"), "exclude")
        for p in d.get("portions") or []:
            mark(p.get("members"), "share")
        mark((d.get("rest") or {}).get("members"), "share")
    walk(out_, out_.get("intent") == "repay")
    for it in out_.get("items") or []:
        walk(it, False)
    for o in out_.get("options") or []:
        r = (o or {}).get("resolved") or {}
        walk(r, r.get("intent") == "repay")
    people = []
    for p in payload.get("people") or []:
        maybe = [names.get(int(k[1:])) for k in p.get("maybe") or [] if str(k)[1:].isdigit()]
        people.append({"name": p.get("name"), "label": p.get("label"), "maybe": [m for m in maybe if m],
                       "roles": sorted(roles.get(p.get("key"), set()))})
    return people


def _people_problems(want: list[dict], got: list[dict]) -> list[str]:
    """新的人：人數不多不少；每位預期配一位實際的（name 整個符合）、label／roles／maybe 照有寫的比。"""
    if len(got) != len(want):
        return [f"新的人 {len(got)} 位（{'、'.join(str(g.get('name')) for g in got) or '無'}）≠ {len(want)} 位"]
    bad, left = [], list(got)
    for w in want:
        hit = next((g for g in left if isinstance(g.get("name"), str) and re.fullmatch(w["name"], g["name"])), None)
        if hit is None:
            bad.append(f"沒有名字符合 {w['name']} 的新的人")
            continue
        left.remove(hit)
        if "label" in w:
            if w["label"] is None and hit.get("label") is not None:
                bad.append(f"{hit['name']} 的 label 應是 null，實際 {hit['label']}")
            elif w["label"] is not None and not (isinstance(hit.get("label"), str) and re.search(w["label"], hit["label"])):
                bad.append(f"{hit['name']} 的 label {hit.get('label')} 不符 {w['label']}")
        if "roles" in w and sorted(set(w["roles"])) != hit["roles"]:
            bad.append(f"{hit['name']} 的角色 {','.join(hit['roles']) or '無'} ≠ {','.join(sorted(set(w['roles'])))}")
        if "maybe" in w and not set(w["maybe"]) <= set(hit.get("maybe") or []):
            bad.append(f"{hit['name']} 的 maybe {','.join(hit.get('maybe') or []) or '無'} 沒有 {','.join(w['maybe'])}")
    return bad


_CARD_WORDS = {"我是": "register", "別名": "alias", "成員": "members", "結算": "settle", "還款": "repay",
               "名單確認": "roster", "說明": "help", "選單": "menu", "介紹": "intro"}


def _card_commands(words: list[str]) -> list[str]:
    return [_CARD_WORDS.get(w, w) for w in words if w]


# ---------------------------------------------------------------- 比對

def _as_list(v) -> list:
    return v if isinstance(v, list) else [v]


def _num(v) -> Decimal | None:
    try:
        return Decimal(str(v))
    except (InvalidOperation, TypeError):
        return None


def _item_problems(want: dict, it: dict, active: list[str], tag: str = "") -> list[str]:
    """一筆帳跟預期比（只比 want 裡有寫的欄位）。"""
    bad = []
    if "amount" in want and _num(it["amount"]) != _num(want["amount"]):
        bad.append(f"{tag}金額 {it['amount']} ≠ {want['amount']}")
    if "currency" in want and it["currency"] not in _as_list(want["currency"]):
        bad.append(f"{tag}幣別 {it['currency']} ≠ {want['currency']}")
    if "payer" in want and it["payer"] != want["payer"]:
        bad.append(f"{tag}付款人 {it['payer']} ≠ {want['payer']}")
    if "participants" in want:
        exp = active if want["participants"] == "all" else sorted(want["participants"])
        if sorted(it["participants"]) != exp:
            bad.append(f"{tag}分攤 {','.join(it['participants'])} ≠ {','.join(exp)}")
    if "shares" in want:
        got = {k: _num(v) for k, v in (it.get("shares") or {}).items()}
        exp_s = {k: _num(v) for k, v in want["shares"].items()}
        if got != exp_s:
            bad.append(f"{tag}份額 " + _shares_text(it.get("shares") or {}) + " ≠ " + _shares_text(want["shares"]))
    if "date" in want and it.get("date") != (day := want_date(want["date"])):
        bad.append(f"{tag}日期 {it.get('date')} ≠ {day}")
    if "description_contains" in want:
        words = _as_list(want["description_contains"])
        if not any(w in (it["description"] or "") for w in words):
            bad.append(f"{tag}描述「{it['description']}」不含 {'/'.join(words)}")
    return bad


def want_date(spec: str, today=None) -> str:
    """expect.date → YYYY-MM-DD："today"／"today-N"＝群組時區（TZ）的今天往前 N 天。"""
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    if not spec.startswith("today"):
        return spec
    today = today or datetime.now(ZoneInfo(TZ)).date()
    return (today - timedelta(days=int(spec[6:] or 0))).isoformat()


def _sum_shares(dicts: list[dict]) -> dict:
    out: dict = {}
    for d in dicts:
        for k, v in d.items():
            out[k] = out.get(k, Decimal(0)) + _num(v)
    return {k: v for k, v in out.items() if v}


def _same_total(wants: list[dict], items: list[dict]) -> bool:
    """一筆／多筆等價：金額加總、付款人（有寫的）、每人份額加總（有寫的）都一樣。"""
    if any("amount" not in w for w in wants) or \
            sum(_num(w["amount"]) for w in wants) != sum(_num(i["amount"]) for i in items):
        return False
    payers = {w["payer"] for w in wants if "payer" in w}
    if payers and (len(payers) != 1 or {i["payer"] for i in items} != payers):
        return False
    if any("shares" in w for w in wants):
        if not all("shares" in w for w in wants):
            return False
        if _sum_shares([w["shares"] for w in wants]) != _sum_shares([i.get("shares") or {} for i in items]):
            return False
    return True


def _compare_items(expect: dict, items: list[dict], active: list[str]) -> tuple[list[str], str | None]:
    """（問題, 等價方式）；等價方式 merged＝預期多筆、實際記成一筆；split＝預期一筆、實際拆成多筆。"""
    top = {k: expect[k] for k in ("currency", "payer") if k in expect}
    if "items" in expect:
        wants = [{**top, **w} for w in expect["items"]]
        if len(items) != len(wants):
            if len(items) == 1 and _same_total(wants, items):
                return [], "merged"
            return [f"筆數 {len(items)} ≠ {len(wants)}"], None
        bad, left = [], list(items)
        for w in wants:
            hit = next((i for i in left if _num(i["amount"]) == _num(w["amount"])), None)
            if hit is None:
                bad.append(f"沒有金額 {w['amount']} 的那筆")
                continue
            left.remove(hit)
            bad += _item_problems(w, hit, active, f"[{str(w['amount']).removesuffix('.00')}] ")
        return bad, None
    want_n = expect.get("count", 1)
    if len(items) != want_n:
        if want_n == 1 and len(items) > 1 and _same_total([expect], items):
            return [], "split"
        bad = [f"筆數 {len(items)} ≠ {want_n}"]
    else:
        bad = []
    if items:
        bad += _item_problems(expect, items[0], active)
    return bad, None


def compare(expect: dict | list[dict], actual: dict, active: list[str] | None = None) -> list[str]:
    """回傳不符的地方（空清單＝PASS）。只檢查 expect 裡有寫的欄位。
    expect 是清單＝幾種可接受的結果：任一個完全符合就 PASS；都不符 → 列最接近（問題最少）的那個的原因。
    一筆／多筆等價（見 _compare_items）也算 PASS，並在 actual["equiv"] 標 merged／split。"""
    if isinstance(expect, list):
        tries = []
        for e in expect:
            trial = dict(actual)
            bad = _compare_one(e, trial, active)
            if not bad:
                actual.update(trial)
                return []
            tries.append(bad)
        best = min(tries, key=lambda b: (b[0].startswith("kind "), len(b)))
        return best if len(expect) == 1 else [f"（{len(expect)} 種可接受結果都不符，最接近的）"] + best
    return _compare_one(expect, actual, active)


def _compare_one(expect: dict, actual: dict, active: list[str] | None = None) -> list[str]:
    active = sorted(active if active is not None else DEFAULT_ROSTER)
    bad: list[str] = []
    kinds = _as_list(expect["kind"])
    if actual.get("kind") not in kinds:
        return [f"kind {actual.get('kind')} ≠ {'/'.join(kinds)}"]
    kind = actual["kind"]
    if kind == "expense" or (kind == "expense_preview" and actual.get("items") is not None
                             and any(k in expect for k in ("items", "amount", "payer", "shares", "count"))):
        bad, equiv = _compare_items(expect, actual.get("items") or [], active)
        if equiv:
            actual["equiv"] = equiv
    if kind == "repay":
        for k, label in (("payer", "還錢的人"), ("payee", "收錢的人")):
            if k in expect and actual.get(k) != expect[k]:
                bad.append(f"{label} {actual.get(k)} ≠ {expect[k]}")
        if "amount" in expect and _num(actual.get("amount")) != _num(expect["amount"]):
            bad.append(f"金額 {actual.get('amount')} ≠ {expect['amount']}")
        if "committed" in expect and actual.get("committed") != expect["committed"]:
            bad.append("應直接登記" if expect["committed"] else "應先給確認卡")
    if kind in ("repay", "settle", "command") and "currency" in expect \
            and actual.get("currency") not in _as_list(expect["currency"]):     # 還款幣別、結算幣別
        bad.append(f"幣別 {actual.get('currency')} ≠ {'/'.join(_as_list(expect['currency']))}")
    for k in ("command", "error", "choice", "view", "intent"):
        if k not in expect:
            continue
        got = actual.get(k)
        want = _as_list(expect[k])
        if isinstance(got, list):          # 確認卡上可能有好幾個指令：至少一個符合
            ok = any(g in want for g in got)
        else:
            ok = got in want
        if not ok:
            bad.append(f"{k} {got} ≠ {'/'.join(want)}")
    if "args" in expect:                    # 確認卡的指令行（例：匯率方向 1 TWD = 33 KRW）
        lines = actual.get("lines") or []
        if not any(re.search(p, line) for p in _as_list(expect["args"]) for line in lines):
            bad.append(f"指令 {' ／ '.join(lines) or '（看不到確認卡）'} 不符 {' 或 '.join(_as_list(expect['args']))}")
    if "lines" in expect and sorted(actual.get("lines") or []) != sorted(expect["lines"]):   # 例：新增卡的名字，不多不少
        bad.append(f"行 {' ／ '.join(actual.get('lines') or []) or '（沒有）'} ≠ {' ／ '.join(expect['lines'])}")
    if any(k in expect for k in ("option_amounts", "option_members", "option_any", "option_full", "option_distinct")):
        bad += _option_problems(expect, actual)
    if "new_people" in expect:
        bad += _people_problems(expect["new_people"], actual.get("people") or [])
    if "reply" in expect:                   # 回覆全文（提問問的是什麼、按鈕文字）：任一個正規式對到就算
        text = actual.get("reply_all") or actual.get("reply") or ""
        if not any(re.search(p, text) for p in _as_list(expect["reply"])):
            bad.append(f"回覆 {text[:80]} 不符 {' 或 '.join(_as_list(expect['reply']))}")
    return bad


def _option_shares(resolved: dict, actual: dict) -> dict[str, Decimal]:
    """按鈕選項的 resolved → 每人實際份額 {名字: 金額}，用 bot 入帳同一套 ledger.make_split／compute_shares。
    分不出來（金額不合、加總不對、人不在名單…）→ ValueError（訊息直接給報告用）。"""
    from app import ledger
    keys = actual.get("member_keys") or {}

    def mid(k) -> int:
        if k not in keys:
            raise ValueError(f"不認得的成員 {k}")
        return int(str(k)[1:])

    def weights(ws) -> dict[int, int]:
        return {mid(w.get("member")): w.get("weight") for w in ws or [] if isinstance(w, dict)}

    r = resolved or {}
    try:
        amount = ledger.parse_amount_minor(str(r.get("amount") or ""))
        portions = []
        for p in r.get("portions") or []:
            ms = [mid(k) for k in p.get("members") or []]
            portions.append((ledger.parse_amount_minor(str(p.get("amount") or "")), ms, bool(p.get("per_member")),
                             weights(p.get("weights"))))
        rest_obj = r.get("rest") or {}
        rest = [mid(k) for k in rest_obj.get("members") or []]
        split = ledger.make_split(portions, rest, weights(rest_obj.get("weights")))
        if split:
            ids = sorted(ledger.split_members(split))
        else:
            parts = r.get("participants") or actual.get("active_keys") or list(keys)
            ids = sorted(mid(k) for k in parts)
        payer = mid(r["payer"]) if r.get("payer") else ids[0]
        shares = ledger.compute_shares(amount, ids, payer, split, r.get("currency") or None)
    except (ledger.LedgerError, ledger.AmountError, IndexError) as e:
        raise ValueError(str(e) or type(e).__name__) from None
    names = {int(str(k)[1:]): n for k, n in keys.items()}
    return {names[m]: Decimal(v) / 100 for m, v in shares}


def _option_problems(expect: dict, actual: dict) -> list[str]:
    """expect.option_amounts／option_members：每個按鈕選項照 bot 的算法算出每人份額後，
    option_amounts＝至少一個列出的人份額剛好是那個金額（任一個就好：「M 600、R 剩下的」也是對的讀法）；
    option_members＝列出的人份額都 > 0（沒被整個拿掉）；option_any＝至少一個選項同時符合全部列出的份額。
    分不出來的選項也算問題（只有數量確認卡的〔✏️ 不是〕不算；但至少要有一個算得出來的選項）。"""
    options = actual.get("options") or []
    if not options:
        return ["沒有按鈕選項（要檢查每個選項的分攤）"]
    want_amt = {k: _num(v) for k, v in (expect.get("option_amounts") or {}).items()}
    want_mem = expect.get("option_members") or []
    want_any = {k: _num(v) for k, v in (expect.get("option_any") or {}).items()}
    full = expect.get("option_full")
    fulls = (full if isinstance(full, list) else [full]) if full else []
    want_fulls = [(f["payer"], {k: _num(v) for k, v in f["shares"].items()}) for f in fulls]
    bad, found, found_full, outcomes = [], False, False, set()
    if all(_qty_reject(o) for o in options):
        return ["沒有算得出份額的按鈕選項（只有〔✏️ 不是〕）"]
    for n, opt in enumerate(options, 1):
        tag = f"選項{n}「{(opt or {}).get('label', '')}」"
        if _qty_reject(opt):
            continue                       # 數量確認卡的〔✏️ 不是〕：金額留空讓使用者再說，沒有份額可比
        try:
            shares = _option_shares((opt or {}).get("resolved"), actual)
        except ValueError as e:
            bad.append(f"{tag}分不出來：{e}")
            continue
        got = _shares_text({k: str(v).removesuffix(".00") for k, v in shares.items()})
        outcomes.add(frozenset((k, v) for k, v in shares.items() if v))
        if want_amt and not any(shares.get(k) == v for k, v in want_amt.items()):
            bad.append(f"{tag}{got}，沒有任何一人是 " + " 或 ".join(f"{k} {v}" for k, v in want_amt.items()))
        if missing := [m for m in want_mem if not shares.get(m)]:
            bad.append(f"{tag}{got}，{'、'.join(missing)} 沒分到")
        found = found or (bool(want_any) and all(shares.get(k) == v for k, v in want_any.items()))
        if (shares, _option_payer((opt or {}).get("resolved"), actual)) in [(w, p) for p, w in want_fulls]:
            found_full = True
    if fulls and not found_full:
        bad.append("沒有任何選項是 " + " 或 ".join(f"付款人 {f['payer']}、{_shares_text(f['shares'])}" for f in fulls)
                   + "（全部份額完全相同）")
    if expect.get("option_distinct") and len(outcomes) < 2:     # 兩顆按鈕算出來一樣＝沒有真的給兩種算法
        bad.append("選項算出來的份額都一樣（要有兩種不同的算法）")
    if want_any and not found:
        bad.append("沒有任何選項同時是 " + "、".join(f"{k} {v}" for k, v in want_any.items()))
    return bad


def whole_payer_problems(case: dict, actual: dict) -> list[str]:
    """多人一起付（mp-*）反問的選項：金額＝句子裡最大的數字（總額）、付款人是一個人 → 按了會記錯，算失敗。"""
    if not case["id"].startswith(MULTI_PAYER_ID):
        return []
    total = max((Decimal(n) for n in re.findall(r"\d+(?:\.\d+)?", case["text"])), default=None)
    bad = []
    for opt in actual.get("options") or []:
        resolved = (opt or {}).get("resolved") or {}
        payer = _option_payer(resolved, {**actual, "sender": case["sender"]})
        if total is not None and _num(resolved.get("amount")) == total and payer not in case.get("whole_payer_ok", []):
            bad.append(f"選項「{opt.get('label', '')}」把 {total} 整筆算給 {payer} 付")
    return bad


def _option_payer(resolved: dict | None, actual: dict) -> str | None:
    """選項的付款人名字：resolved 有寫 → 那個成員；沒寫 → 發話者（bot 入帳也是這樣）。"""
    key = (resolved or {}).get("payer")
    if key:
        return (actual.get("member_keys") or {}).get(key)
    return actual.get("sender")


def _qty_reject(opt) -> bool:
    """數量確認卡（intent.ASK_AMOUNT_QTY）的〔✏️ 不是〕：按鈕字正好是 QTY_NO、而且金額是空的。"""
    from app.intent import QTY_NO
    opt = opt or {}
    return opt.get("label") == QTY_NO and (opt.get("resolved") or {}).get("amount") is None


def _shares_text(shares: dict) -> str:
    return "、".join(f"{k} {str(v).removesuffix('.00')}" for k, v in sorted(shares.items())) or "（無）"


def describe_expect(e: dict | list[dict]) -> str:
    if isinstance(e, list):
        return " 或 ".join(describe_expect(x) for x in e)
    return _describe({**e, "kind": "/".join(_as_list(e["kind"]))}, expect=True)


def describe_actual(a: dict) -> str:
    return _describe(a)


def _describe(d: dict, expect: bool = False) -> str:
    kind = d.get("kind")
    parts = [str(kind)]
    src = d
    if d.get("items") and (expect or kind in ("expense", "expense_preview")):
        if len(d["items"]) > 1:
            each = [_describe({k: v for k, v in it.items() if k != "kind"}, expect) for it in d["items"]]
            return " ".join(parts + [f"×{len(d['items'])}"] + [f"[{e.strip()}]" for e in each]
                            + ([f"({d['equiv']})"] if d.get("equiv") else []))
        src = d["items"][0]
    if "amount" in src:
        parts.append(str(src["amount"]).removesuffix(".00"))
    if src.get("currency"):
        parts.append("/".join(_as_list(src["currency"])))
    if src.get("payer"):
        parts.append(f"付{src['payer']}")
    if src.get("payee"):
        parts.append(f"→{src['payee']}")
    if "participants" in src:
        p = src["participants"]
        parts.append("分" + (p if isinstance(p, str) else ",".join(p)))
    if "shares" in src and (expect or len(set(src["shares"].values())) > 1):   # 平分的帳不列份額
        parts.append("份額" + _shares_text(src["shares"]))
    if expect and src.get("date"):
        parts.append(f"日期{src['date']}")
    if src.get("description_contains"):
        parts.append("含" + "/".join(_as_list(src["description_contains"])))
    elif src.get("description") and not expect:
        parts.append(f"「{src['description']}」")
    if d.get("equiv"):
        parts.append(f"({d['equiv']})")
    for p in (d.get("new_people") if expect else d.get("people")) or []:
        bits = [str(p.get("name"))] + ([f"label={p['label']}"] if p.get("label") else []) \
            + ([f"角色={','.join(p['roles'])}"] if p.get("roles") else []) \
            + ([f"maybe={','.join(p['maybe'])}"] if p.get("maybe") else [])
        parts.append("新的人[" + " ".join(bits) + "]")
    for k in ("committed", "command", "error", "choice", "view", "intent"):
        if d.get(k) not in (None, "") and not (k == "intent" and kind != "chat" and kind != "error"):
            v = d[k]
            parts.append(f"{k}={'/'.join(map(str, _as_list(v)))}")
    return " ".join(parts)


# ---------------------------------------------------------------- 主程式

class Recorder:
    """包住真的 extractor：記下這一句模型的原始意圖 JSON（含 understanding），其他呼叫照轉。"""

    def __init__(self, inner):
        self.inner = inner
        self.intents: list[dict] = []

    async def extract_text(self, *args, **kwargs):
        ti = await self.inner.extract_text(*args, **kwargs)
        self.intents.append(getattr(ti, "raw", None) or {})
        return ti

    def __getattr__(self, name):
        return getattr(self.inner, name)


def summary_of(actual: dict) -> dict:
    """--json 用的實際結果：kind、每筆金額／付款人／每人份額、提問文字與 options。"""
    out = {"kind": actual.get("kind")}
    if actual.get("items") is not None:
        out["items"] = [{k: it.get(k) for k in ("amount", "currency", "payer", "shares", "description", "date")}
                        for it in actual["items"]]
    for k in ("payer", "payee", "amount", "currency", "committed", "command", "error", "choice", "view", "intent",
              "clarify", "equiv"):
        if actual.get(k) not in (None, ""):
            out[k] = actual[k]
    if actual.get("kind") in ("clarify", "unclear", "error", "other", "crash"):
        out["question"] = actual.get("reply", "")
    if actual.get("options"):
        out["options"] = actual["options"]
    if actual.get("people"):
        out["new_people"] = actual["people"]
    return out


async def run_case(case: dict, cfg: Config, extractor) -> dict:
    t0 = time.monotonic()
    rec = Recorder(extractor) if extractor is not None else None
    secs = 0.0
    with tempfile.TemporaryDirectory(prefix="regress-") as tmp:
        env = Env(Path(tmp), cfg, rec, roster_of(case), case.get("currency", "TWD"))
        try:
            await env.seed(case.get("seed", {}))
            before = len(env.fake.replies)
            ev = case_event(case)
            t1 = time.monotonic()
            await env.send(ev)
            secs = time.monotonic() - t1
            obs = observe(env.db, ev["webhookEventId"], env.fake.replies[before:])
            actual = classify(obs)
            actual["sender"] = case["sender"]        # 選項沒寫付款人＝發話者（option_full 比對付款人用）
            bad = compare(case["expect"], actual, obs["active"]) + whole_payer_problems(case, actual)
            if env.fake.forbidden:
                bad.append(f"呼叫了禁止的 LINE API：{env.fake.forbidden}")
        except Exception as exc:     # 腳本或流程本身出錯：當 FAIL
            actual, bad, secs = {"kind": "crash", "reply": f"{type(exc).__name__}: {exc}"}, ["執行失敗"], \
                time.monotonic() - t0
        finally:
            await env.aclose()
    intents = rec.intents if rec else []
    return {"id": case["id"], "category": case.get("category"), "status": "FAIL" if bad else "PASS",
            "problems": bad, "expected": describe_expect(case["expect"]), "actual": describe_actual(actual),
            "reply": actual.get("reply", ""), "seconds": round(secs, 1), "text": case["text"], "raw": actual,
            "result": summary_of(actual),
            "understanding": next((i.get("understanding") for i in intents if i.get("understanding")), None),
            "model_intent": intents[0] if len(intents) == 1 else (intents or None)}


async def run_all(cases: list[dict], cfg: Config, jobs: int) -> list[dict]:
    sem = asyncio.Semaphore(max(1, jobs))
    with tempfile.TemporaryDirectory(prefix="regress-sandbox-") as sandbox:
        extractor = build_extractor(cfg, Path(sandbox))

        async def one(c):
            async with sem:
                r = await run_case(c, cfg, extractor)
                print_row(r)
                return r
        return await asyncio.gather(*(one(c) for c in cases))


def stats(results: list[dict]) -> dict:
    """總通過率、平均／P90 秒數（P90＝排序後第 ceil(0.9n) 個）、各類別通過數。"""
    import math
    secs = sorted(r["seconds"] for r in results)
    n = len(results)
    passed = sum(r["status"] == "PASS" for r in results)
    cats: dict = {}
    for r in results:
        c = cats.setdefault(str(r.get("category")), {"pass": 0, "total": 0})
        c["total"] += 1
        c["pass"] += r["status"] == "PASS"
    return {"total": n, "pass": passed, "pass_rate": round(passed / n, 3) if n else None,
            "avg_seconds": round(sum(secs) / n, 1) if n else None,
            "p90_seconds": secs[max(0, math.ceil(0.9 * n) - 1)] if n else None,
            "by_category": cats if any(r.get("category") is not None for r in results) else {}}


def _w(s: str, n: int) -> str:
    """依顯示寬度（中日文算 2）截斷並補空白。"""
    import unicodedata
    out, width = "", 0
    for ch in s:
        cw = 2 if unicodedata.east_asian_width(ch) in "WF" else 1
        if width + cw > n:
            break
        out, width = out + ch, width + cw
    return out + " " * (n - width)


def print_row(r: dict) -> None:
    print(f"{_w(r['id'], 28)} {r['status']:<4} {r['seconds']:5.1f}s  預期 {r['expected']}", flush=True)
    if r["status"] != "PASS":
        print(f"{'':28} {'':4} {'':6}  實際 {r['actual']}", flush=True)
        print(f"{'':28} {'':4} {'':6}  問題 {'；'.join(r['problems'])}", flush=True)
        if r.get("reply"):
            print(f"{'':28} {'':4} {'':6}  回覆 {r['reply']}", flush=True)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="真實句子回歸測試（真模型、完整文字流程）")
    ap.add_argument("--only", action="append", default=[], metavar="ID", help="只跑這幾句（可重複）")
    ap.add_argument("--jobs", type=int, default=3, help="同時跑幾句（預設 3，同 LLM_SLOTS）")
    ap.add_argument("--json", metavar="OUT", help="結果另存 JSON")
    ap.add_argument("--fixture", default=str(FIXTURE), metavar="PATH",
                    help="要跑的 fixture（預設 tests/fixtures/real_sentences.json）")
    ap.add_argument("--env-file", default=str(ROOT / ".env") if (ROOT / ".env").is_file() else "",
                    help="讀 CLAUDE_* 設定的 .env（預設專案根目錄的 .env，有的話）")
    ap.add_argument("--claude", default="")
    ap.add_argument("--token-file", default="")
    ap.add_argument("--model", default="")
    ap.add_argument("--offline", action="store_true", help="不呼叫模型（只檢查腳本；不能當部署依據）")
    a = ap.parse_args(argv)
    cfg = load_config(a)
    if not cfg.offline and not (cfg.claude_bin and cfg.token_file):
        print("需要 CLAUDE_BIN 與 CLAUDE_CODE_OAUTH_TOKEN_FILE（環境變數、--env-file 或 --claude/--token-file）",
              file=sys.stderr)
        return 2
    cases = load_cases(Path(a.fixture))
    if a.only:
        unknown = set(a.only) - {c["id"] for c in cases}
        if unknown:
            print(f"沒有這些 id：{sorted(unknown)}", file=sys.stderr)
            return 2
        cases = [c for c in cases if c["id"] in a.only]
    skipped = [c for c in cases if c.get("skip")]
    cases = [c for c in cases if not c.get("skip")]
    import logging
    logging.disable(logging.WARNING)       # 流程本身的 log 不印（結果看表格）
    mode = "OFFLINE（規則備援，不能當部署依據）" if cfg.offline else f"model {cfg.model}"
    print(f"{len(cases)} 句｜{mode}｜jobs {a.jobs}｜略過 {len(skipped)} 句", flush=True)
    t0 = time.monotonic()
    results = asyncio.run(run_all(cases, cfg, a.jobs))
    fails = [r for r in results if r["status"] != "PASS"]
    for c in skipped:
        print(f"{_w(c['id'], 28)} SKIP        {c['skip']}")
    st = stats(results)
    print(f"\n{len(results) - len(fails)} PASS／{len(fails)} FAIL／{len(skipped)} SKIP，"
          f"共 {time.monotonic() - t0:.0f}s" + (f"\nFAIL：{', '.join(r['id'] for r in fails)}" if fails else ""))
    if results:
        print(f"通過率 {st['pass_rate']:.1%}｜平均 {st['avg_seconds']}s｜P90 {st['p90_seconds']}s")
        for cat, c in sorted(st["by_category"].items()):
            print(f"  類別 {cat}：{c['pass']}/{c['total']}")
    if a.json:
        out = [{"id": r["id"], "category": r["category"], "status": r["status"], "problems": r["problems"],
                "text": r["text"], "expected": r["expected"], "actual": r["result"], "reply": r["reply"],
                "understanding": r["understanding"], "model_intent": r["model_intent"], "seconds": r["seconds"]}
               for r in results]
        Path(a.json).write_text(json.dumps({"model": None if cfg.offline else cfg.model, "offline": cfg.offline,
                                            "fixture": str(a.fixture), "summary": st, "results": out,
                                            "skipped": [{"id": c["id"], "reason": c["skip"]} for c in skipped]},
                                           ensure_ascii=False, indent=2), encoding="utf-8")
    if cfg.offline:
        return 3                          # 離線結果不算數：永遠不回 0，避免被誤當成部署通過
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
