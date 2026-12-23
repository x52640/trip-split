"""語義不明 → 給選項 → 記住選擇（learned_phrases），之後同樣說法直接回答、類似說法當 few-shot。

- 只有唯讀的理解（查帳、結算、牌價、改帳格式說明）會被「直接執行」；指令類只記意圖種類，永遠不直接執行。
- 說法正規化：NFKC、casefold、去標點、空白合一、數字 → <n>、成員名字／別名 → <member>。
- 「不是這個／不對」（引用那則回覆，或 2 分鐘內）→ 停用該說法並重新給選項。
- 審查紀錄 logs/learning.jsonl（不含 userId，5 MB 輪替）供人工把好例子升級進 prompt。
"""

from __future__ import annotations

import dataclasses
import json
import logging
import re
import unicodedata
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from .config import Settings
from .context import Ctx
from .db import utc_iso
from .extractor.base import RESOLVED_KEYS, resolved_intent

log = logging.getLogger(__name__)

REJECT_RE = re.compile(r"^(?:不是這個|不是這樣|不是這個意思|不是這個啦|不對|錯了|搞錯了)[。.!！~～]*$")
DIRECT_NOTE = "（依之前的選擇理解，不對請說『不是這個』）"
REJECT_WINDOW_SEC = 120
SIMILAR_MIN = 0.5
TOP_K = 5
READ_ONLY_INTENTS = ("query", "settle", "fx_quote", "edit")
LOG_MAX_BYTES = 5 * 1024 * 1024
MAX_LIST = 20
_PUNCT = re.compile(r"[\s,，。.!！?？~～、:：;；\"'「」『』()（）\[\]【】…-]+")
_NUM = re.compile(r"\d+(?:[.,]\d+)*")
_LATIN = re.compile(r"[a-z0-9]")


@dataclass
class Resolved:
    """要用「已知的意圖」跑一般意圖路徑（不再問 LLM）。"""
    ctx: Ctx
    obj: dict                      # 完整意圖物件（已驗證）
    note: str | None = None        # 回覆最後加的小字
    learned_id: int | None = None  # 依學到的說法直接回答時
    amount_confirmed: bool = False  # 按的是程式出的〔✅ 是，記 N〕（ask 題目 payload 的 confirmed 清單）
    # 記帳當下加人的第二段（virtual-members §5.4-D；app/inline_add.py）：resume＝「接著記這筆」的題目編號；
    # said_at＝原句那則訊息的時間（「今天」照它算）；named＝視同句子有寫到的成員；added＝加入通知（第一次才有）
    resume: str | None = None
    said_at: str | None = None
    named: tuple[int, ...] = ()
    added: dict | None = None
    answer: str = ""               # 按下的按鈕字（IntentPlan.answer）


# ---- 正規化與相似度 ----

def member_names(conn, group_id: str) -> list[tuple[int, str]]:
    """不含作廢列與還沒加回這一趟的代加入成員（virtual-members §5.2 鐵則 6）；未加入的真人照舊算。"""
    out = []
    for r in conn.execute("SELECT member_id, nickname, aliases FROM members WHERE group_id=? AND kind<>'void' "
                          "AND NOT (kind='virtual' AND registered=0)", (group_id,)):
        for n in [r["nickname"], *json.loads(r["aliases"] or "[]")]:
            if n:
                out.append((r["member_id"], unicodedata.normalize("NFKC", n).casefold()))
    return out


def normalize(text: str, names: list[tuple[int, str]]) -> tuple[str, list[int]]:
    """→（正規化說法, 依出現順序的成員 id）。"""
    t = unicodedata.normalize("NFKC", text or "").casefold().replace("@", " ")
    ids: list[int] = []
    pats = []
    for mid, n in sorted(names, key=lambda x: -len(x[1])):
        p = re.escape(n)
        if _LATIN.match(n[0]):
            p = r"(?<![a-z0-9])" + p
        if _LATIN.match(n[-1]):
            p += r"(?![a-z0-9])"
        pats.append((mid, p))
    if pats:
        big = re.compile("|".join(f"(?P<m{i}>{p})" for i, (_, p) in enumerate(pats)))

        def sub(m: re.Match) -> str:
            ids.append(pats[int(m.lastgroup[1:])][0])
            return "\x00"
        t = big.sub(sub, t)
    t = _NUM.sub("\x01", t)
    t = " ".join(_PUNCT.sub(" ", t).split())
    t = re.sub(r"(?<=[^\x00-\x7f]) | (?=[^\x00-\x7f])", "", t)    # 中文旁邊的空白不算
    return t.replace("\x00", "<member>").replace("\x01", "<n>"), ids


def bigrams(s: str) -> set[str]:
    s = s.replace(" ", "")
    return {s[i:i + 2] for i in range(len(s) - 1)} or {s}


def jaccard(a: str, b: str) -> float:
    x, y = bigrams(a), bigrams(b)
    return len(x & y) / len(x | y) if x | y else 0.0


# ---- 一般化（存）與具體化（用）----

def generalize(obj: dict, sender_key: str | None, ids: list[int]) -> dict | None:
    """唯讀的理解 → 可重用的形狀；成員改成 $sender／$memberN；有寫死日期 → None（不可直接重用）。"""
    if obj.get("intent") not in READ_ONLY_INTENTS:
        return None
    scope = obj.get("date_scope")
    if scope not in (None, "all", "today", "yesterday"):
        return None
    gen = {k: obj.get(k) for k in RESOLVED_KEYS if k != "commands"}
    person = obj.get("person")
    if person is not None:
        if person == sender_key:
            gen["person"] = "$sender"
        elif person in [f"m{i}" for i in ids]:
            gen["person"] = f"$member{[f'm{i}' for i in ids].index(person)}"
        else:
            return None
    return gen


def specialize(gen: dict, sender_key: str | None, ids: list[int], member_keys: set[str]) -> dict | None:
    person = gen.get("person")
    out = dict(gen)
    if person == "$sender":
        out["person"] = sender_key
    elif isinstance(person, str) and (m := re.fullmatch(r"\$member(\d+)", person)):
        i = int(m[1])
        out["person"] = f"m{ids[i]}" if i < len(ids) else None
        if out["person"] is None:
            return None
    if out.get("person") is not None and out["person"] not in member_keys:
        return None
    return resolved_intent(out)


# ---- 資料表 ----

def learn(conn, settings: Settings, ctx: Ctx, llm_text: str, sender_key: str | None, obj: dict,
          options: list) -> int | None:
    """發問者按了選項 → 記住（唯讀才可直接執行；指令類只記意圖種類）。"""
    from .inline_add import has_codes
    if has_codes(obj) or any(isinstance(o, dict) and has_codes(o) for o in _option_objs(options)):
        return None                       # 含暫時代號（n1）的理解不保存（virtual-members §5.4-A）
    norm, ids = normalize(llm_text, member_names(conn, ctx.group_id))
    if not norm:
        return None
    gen = generalize(obj, sender_key, ids)
    stored = gen if gen is not None else {"intent": obj.get("intent")}
    now = utc_iso()
    conn.execute(
        "INSERT INTO learned_phrases (group_id, phrase_norm, example_text, resolved_json, options_json, executable, "
        "hits, created_by, created_at, last_used_at, disabled) VALUES (?,?,?,?,?,?,1,?,?,NULL,0) "
        "ON CONFLICT (group_id, phrase_norm) DO UPDATE SET example_text=excluded.example_text, "
        "resolved_json=excluded.resolved_json, options_json=excluded.options_json, executable=excluded.executable, "
        "hits=1, disabled=0",
        (ctx.group_id, norm, llm_text[:200], json.dumps(stored, ensure_ascii=False),
         json.dumps(options, ensure_ascii=False), int(gen is not None), ctx.user_id or "", now))
    row = conn.execute("SELECT id FROM learned_phrases WHERE group_id=? AND phrase_norm=?",
                       (ctx.group_id, norm)).fetchone()
    return row["id"]


def _option_objs(options) -> list:
    """options_json 的內容（[(label, resolved)] 或其他形狀）裡的意圖物件。"""
    out = []
    for o in options or []:
        if isinstance(o, (list, tuple)):
            out += [x for x in o if isinstance(x, dict)]
        elif isinstance(o, dict):
            out.append(o.get("resolved") if isinstance(o.get("resolved"), dict) else o)
    return out


def match(conn, ctx: Ctx, llm_text: str, sender_key: str | None, member_keys: set[str]):
    """完全相同的（正規化後）說法、可直接執行、沒停用 →（row, 完整意圖物件）；否則 None。"""
    norm, ids = normalize(llm_text, member_names(conn, ctx.group_id))
    row = conn.execute("SELECT * FROM learned_phrases WHERE group_id=? AND phrase_norm=? AND disabled=0 "
                       "AND executable=1 AND hits>=1", (ctx.group_id, norm)).fetchone()
    if row is None:
        return None
    full = specialize(json.loads(row["resolved_json"]), sender_key, ids, member_keys)
    return (row, full) if full is not None else None


def used(conn, row, user_id: str | None) -> None:
    conn.execute("UPDATE learned_phrases SET hits=hits+1, last_used_at=?, last_used_by=? WHERE id=?",
                 (utc_iso(), user_id or "", row["id"]))


def similar(conn, group_id: str, llm_text: str) -> list[dict]:
    """類似說法（bigram Jaccard ≥ 0.5，最多 5 個）→ 給 LLM 當參考例子（標明是資料）。"""
    norm, _ = normalize(llm_text, member_names(conn, group_id))
    scored = []
    for r in conn.execute("SELECT phrase_norm, example_text, resolved_json FROM learned_phrases "
                          "WHERE group_id=? AND disabled=0", (group_id,)):
        score = jaccard(norm, r["phrase_norm"])
        if score >= SIMILAR_MIN:
            scored.append((score, {"text": r["example_text"] or r["phrase_norm"],
                                   "understood_as": json.loads(r["resolved_json"])}))
    scored.sort(key=lambda x: -x[0])
    return [x for _, x in scored[:TOP_K]]


def remember_message(conn, group_id: str, message_id: str, learned_id: int) -> None:
    conn.execute("INSERT OR REPLACE INTO learned_messages (group_id, message_id, learned_id, at) VALUES (?,?,?,?)",
                 (group_id, message_id, learned_id, utc_iso()))
    conn.execute("DELETE FROM learned_messages WHERE at<?", (utc_iso(datetime.now(UTC) - timedelta(days=30)),))


def quoted_learned(conn, group_id: str, message_id: str | None):
    if not message_id:
        return None
    return conn.execute("SELECT p.* FROM learned_messages m JOIN learned_phrases p ON p.id=m.learned_id "
                        "WHERE m.group_id=? AND m.message_id=?", (group_id, message_id)).fetchone()


def reject(conn, settings: Settings, ctx: Ctx):
    """「不是這個」：引用的那則，或同一人（管理員不限）2 分鐘內剛用過的說法 → 停用並回傳；沒有 → None。"""
    row = quoted_learned(conn, ctx.group_id, ctx.quoted_id)
    if row is None:
        since = utc_iso(datetime.now(UTC) - timedelta(seconds=REJECT_WINDOW_SEC))
        admin = settings.is_admin(ctx.user_id)
        row = conn.execute(
            "SELECT * FROM learned_phrases WHERE group_id=? AND disabled=0 AND last_used_at>=? "
            + ("" if admin else "AND last_used_by=? ") + "ORDER BY last_used_at DESC LIMIT 1",
            (ctx.group_id, since) + (() if admin else (ctx.user_id or "",))).fetchone()
    if row is None or row["disabled"]:
        return None
    conn.execute("UPDATE learned_phrases SET disabled=1 WHERE id=?", (row["id"],))
    return row


def rows(conn, group_id: str) -> list:
    return conn.execute("SELECT * FROM learned_phrases WHERE group_id=? ORDER BY disabled, hits DESC, id",
                        (group_id,)).fetchall()


def forget(conn, group_id: str, learned_id: int) -> bool:
    conn.execute("DELETE FROM learned_messages WHERE group_id=? AND learned_id=?", (group_id, learned_id))
    return conn.execute("DELETE FROM learned_phrases WHERE group_id=? AND id=?",
                        (group_id, learned_id)).rowcount > 0


def describe(obj: dict) -> str:
    """意圖物件 → 簡短中文（給清單、紀錄看）。"""
    view = {"list": "明細", "spending": "花了多少", "personal": "個人收付", "pending": "待確認"}
    intent = obj.get("intent")
    if intent == "query":
        out = view.get(obj.get("view") or "list", "查帳")
        extra = [x for x in (obj.get("date_scope"), obj.get("category"),
                             (obj.get("person") or "").replace("$sender", "自己").replace("$member0", "提到的人")
                             or None) if x and x != "all"]
        return out + (f"（{'・'.join(extra)}）" if extra else "")
    return {"settle": "結算", "fx_quote": "查牌價", "edit": "改帳說明", "command": "指令（要確認）",
            "repay": "還款（要確認）", "expense": "記帳"}.get(intent, intent)


# ---- 審查紀錄（不含 userId）----

def log_event(settings: Settings, event: str, **fields) -> None:
    path = settings.learning_log
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size > LOG_MAX_BYTES:
            path.replace(path.with_name(path.name + ".1"))
        rec = {"at": utc_iso(), "event": event, **fields}
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError:
        log.exception("寫 learning log 失敗")


def purge(settings: Settings, conn, group_ids: list[str] | None = None) -> dict:
    """清空例句：學到的說法只留正規化說法＋理解＋次數（group_ids＝只清這些群組；None＝全部）；審查紀錄刪掉。"""
    if group_ids is None:
        blanked = conn.execute("UPDATE learned_phrases SET example_text='' WHERE example_text<>''").rowcount
    else:
        marks = ",".join("?" * len(group_ids))
        blanked = conn.execute(f"UPDATE learned_phrases SET example_text='' WHERE example_text<>'' "
                               f"AND group_id IN ({marks})", group_ids).rowcount
    files = 0
    for p in (settings.learning_log, settings.learning_log.with_name(settings.learning_log.name + ".1")):
        if p.exists():
            p.unlink()
            files += 1
    return {"learned_examples": blanked, "learning_logs": files}


def with_note(reply, note: str):
    """回覆最後加一行灰色小字（文字與卡片都加）。"""
    from . import flex
    reply.texts = [*reply.texts[:-1], reply.texts[-1] + "\n" + note] if reply.texts else [note]
    if reply.messages:
        msgs = list(reply.messages)
        msgs[-1] = flex.add_note(msgs[-1], note)
        reply.messages = msgs
    return reply


def resolved_ctx(ctx: Ctx, text: str, user_id: str, mentions: list) -> Ctx:
    return dataclasses.replace(ctx, text=text, user_id=user_id, mentions=mentions, quoted_id=None)
