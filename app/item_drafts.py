"""逐項分網頁按〔完成〕時的選擇：先存在伺服器，群組裡的訊息只有給人看的字（沒有代碼）。

放在 pending_choices（不改資料庫結構），但它不是問題：
- 一存就是 state='done'，所以「最新一題未決問題」、打字回答、作廢舊題（都只看 state='open'）碰不到它；也不走
  choices.create，不會作廢使用者正在答的題。choice_id 不給任何人，沒有按鈕會對到它。
- 還沒用過＝resolved_at 是空的；用過就填時間。30 分鐘過期，下次有人存草稿時清掉；結束這趟、整群刪除跟著 group_id 刪。
存的是 liff.items_code（帶代碼的格式）：找到之後跟舊訊息走同一段解析、檢查與寫入（commands/liff_items.py）。這裡不改帳。
"""

from __future__ import annotations

import json
import re
import secrets
from datetime import UTC, datetime, timedelta

from . import group_conf, item_split, liff
from .choices import EXPIRE_MIN
from .db import Database, utc_iso

KIND = "items_draft"
_ITEM_NO = re.compile(r"[1-9][0-9]{0,2}")
_SAME = "group_id=? AND kind=? AND json_extract(payload, '$.text')=?"


def _clean(text: str) -> str:
    """群組收到的字 → 拿來比對的：頭尾空白、換行的寫法（自己貼上時可能變 \\r\\n）不算。"""
    return text.replace("\r\n", "\n").strip()


def read_picks(raw, data: dict) -> dict[int, list[int]] | None:
    """網頁送來的 {"品項編號": [成員編號]} → 整理過的（剛好等於「大家」的收掉）；有一個不對就整份不收（None）。
    data＝liff.items_data 的 ready 資料。"""
    if not isinstance(raw, dict):
        return None
    items, members = {it["i"] for it in data["items"]}, {m["id"] for m in data["members"]}
    out: dict[int, list[int]] = {}
    for key, who in raw.items():
        if not _ITEM_NO.fullmatch(key) or int(key) not in items or not isinstance(who, list):
            return None
        if any(type(m) is not int or m not in members for m in who) or len(set(who)) != len(who):
            return None
        if kept := item_split.normalize_picks(who, data["pool"]):
            out[int(key)] = kept
    return out


def save(db: Database, group_id: str, user_id: str, data: dict, picks: dict[int, list[int]]) -> str | None:
    """存一份草稿 → 要送進群組的文字；群組剛被停用、結束這趟（旅程記號變了）→ None，不存。
    同一個人同樣文字的舊草稿刪掉（按了兩次、改了沒列出來的品項）：同一段文字只會對到最後存的那份。"""
    text = liff.format_items(data, picks)
    now = datetime.now(UTC)
    with db.write() as conn:
        if not group_conf.is_enabled(conn, group_id) or not group_conf.trip_matches(conn, group_id, data["tr"]):
            return None
        conn.execute("DELETE FROM pending_choices WHERE kind=? AND expires_at<=?", (KIND, utc_iso(now)))
        conn.execute(f"DELETE FROM pending_choices WHERE {_SAME} AND user_id=?", (group_id, KIND, text, user_id))
        conn.execute(
            "INSERT INTO pending_choices (choice_id, group_id, user_id, kind, payload, state, created_at, expires_at) "
            "VALUES (?,?,?,?,?,'done',?,?)",
            (secrets.token_urlsafe(16), group_id, user_id, KIND,
             json.dumps({"text": text, "seq": data["seq"], "tr": data["tr"], "code": liff.items_code(data, picks)},
                        ensure_ascii=False),
             utc_iso(now), utc_iso(now + timedelta(minutes=EXPIRE_MIN))))
    return text


def take(conn, group_id: str, user_id: str | None, text: str) -> str | None:
    """發訊者自己存的、文字完全相同、沒過期、沒用過的最新草稿 → 帶代碼的格式，並標成用過；沒有 → None。
    呼叫端持有寫入交易，改帳與結束事件也在同一個交易：中途重啟就整個退回，草稿還沒用過，同一事件重跑照樣找得到；
    交易成功了事件也已經結束，不會再跑一次。"""
    row = conn.execute(
        f"SELECT choice_id, payload FROM pending_choices WHERE {_SAME} AND user_id=? AND resolved_at IS NULL "
        "AND expires_at>? ORDER BY created_at DESC, rowid DESC LIMIT 1",
        (group_id, KIND, _clean(text), user_id or "", utc_iso())).fetchone()
    if row is None:
        return None
    conn.execute("UPDATE pending_choices SET resolved_at=? WHERE choice_id=?", (utc_iso(), row["choice_id"]))
    return json.loads(row["payload"])["code"]


def reopen_seq(conn, group_id: str, text: str) -> int | None:
    """用過、過期、別人的草稿：知道是哪一趟的第幾筆，而且就是現在這一趟 → 帳號碼（可以給重新開啟的連結）。
    完全沒有草稿 → None：不知道是哪一趟的，連結可能打開新旅程同編號的另一筆。"""
    row = conn.execute(f"SELECT payload FROM pending_choices WHERE {_SAME} LIMIT 1",
                       (group_id, KIND, _clean(text))).fetchone()
    if row is None:
        return None
    draft = json.loads(row["payload"])
    return draft["seq"] if group_conf.trip_matches(conn, group_id, draft["tr"]) else None
