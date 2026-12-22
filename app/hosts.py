"""群組管理者（2026-12-16）：擁有者（ADMIN_USER_IDS）把 bot 借給朋友／家人用在他們自己的群組。

角色：
- 擁有者：ADMIN_USER_IDS。任何群組都是管理員；只有他能開後台、核准／拒絕／撤銷群組管理者、產生邀請連結、
  用除錯／示範指令。
- 群組管理者（host）：擁有者核准的人（hosts.status='approved'）。可以在未啟用的群組按〔✅ 啟用記帳〕，
  啟用的人記在 group_settings.owner_user_id；**只在他啟用的群組**擁有跟擁有者一樣的群組權限（設定精靈、名單、
  匯率、成員停用、共同管理員、停用記帳、退出群組、改刪別人的帳…；config.Settings.is_owner_admin）。
- 怎麼變成群組管理者：① 後台〔產生邀請連結〕→ 朋友在 LINE 點開（LIFF ID token 驗身分）→ 一次性、7 天；
  ② 朋友在群組按〔✅ 啟用記帳〕→ 待核准申請 → 擁有者在後台按〔核准〕→ 朋友再按一次〔✅ 啟用記帳〕。
- 撤銷：之後不能再啟用新群組，他名下（owner_user_id＝他）的群組全部停用（帳本保留）；重新核准後他可以再啟用。
- 群組數上限（v17）：每位群組管理者最多同時啟用 hosts.max_groups 個群組（1–10，預設 3；邀請連結產生時設定、
  從群組申請核准的用預設、後台可個別調整）。計數＝他是管理者（owner_user_id＝他）且啟用中的群組；停用一個就空出名額。
  調低到比目前少 → 既有群組不停用，只是不能再啟用（含重新啟用自己停用過的群組）。擁有者不受限。

擁有者暫停（擁有者後台規格 §5.4）：後台〔⏸ 暫停〕某一個群組（不撤銷那個人）→ group_settings.suspended_at、
suspend_prev_enabled（暫停當下的 enabled）、enabled=0。暫停中只有擁有者能在群組裡重新啟用（enable_check → suspended）；
後台〔▶️ 恢復〕回到暫停前的狀態（resume_group）。撤銷／恢復管理者不動暫停欄位。

所有變更寫 host_audit。這裡的函式都在呼叫端的交易裡跑（不連網）。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import time
from datetime import UTC, datetime

from . import liff
from .config import Settings
from .db import utc_iso

INVITE_TTL_SEC = 7 * 86400
MAX_PENDING = 20                 # 待核准申請總數上限（陌生人把 bot 拉進群組亂按，不會無限長）
MAX_ACTIVE_INVITES = 10          # 還沒用掉的邀請連結上限
MAX_NAME = 40
MAX_GROUP_NAME = 60
MAX_NOTE = 20
DEFAULT_MAX_GROUPS = 3           # 群組管理者同時啟用的群組數上限（預設）
MIN_MAX_GROUPS, MAX_MAX_GROUPS = 1, 10
ADMIN_WORDS = ("後台", "管理後台")
OWNER_ONLY = "只有擁有者可以用"
NO_NAME = "（還不知道名字）"


def now_ts() -> float:
    return time.time()


def _clean(text: str | None, limit: int) -> str:
    return " ".join(str(text or "").split())[:limit]


def log(conn: sqlite3.Connection, actor: str, action: str, host_id: int | None = None, **detail) -> None:
    conn.execute("INSERT INTO host_audit (at, actor, action, host_id, detail_json) VALUES (?,?,?,?,?)",
                 (utc_iso(), actor or "?", action, host_id,
                  json.dumps(detail, ensure_ascii=False) if detail else None))


# ---- 身分 ----

def host_row(conn: sqlite3.Connection, user_id: str | None) -> sqlite3.Row | None:
    if not user_id:
        return None
    return conn.execute("SELECT * FROM hosts WHERE line_user_id=?", (user_id,)).fetchone()


def is_approved(conn: sqlite3.Connection, settings: Settings, user_id: str | None) -> bool:
    """擁有者，或已核准的群組管理者。"""
    if settings.is_global_owner(user_id):
        return True
    row = host_row(conn, user_id)
    return row is not None and row["status"] == "approved"


def valid_max_groups(value) -> int | None:
    """API／CLI 輸入的上限：整數 1–10，否則 None。"""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if MIN_MAX_GROUPS <= value <= MAX_MAX_GROUPS else None


def active_groups(conn: sqlite3.Connection, user_id: str) -> int:
    """他是管理者且目前啟用中的群組數（上限的計數）。"""
    return conn.execute("SELECT COUNT(*) FROM group_settings WHERE owner_user_id=? AND enabled=1",
                        (user_id,)).fetchone()[0]


LIMIT_REACHED = ("你已經有 {n} 個群組在記帳，達到上限（{limit} 個），所以這個群組沒有啟用。\n"
                 "要再開新群組請聯絡擁有者調高上限，或先在不用的群組 @我 設定 →〔停用或刪除〕→〔停用記帳〕（帳本會保留），再回來按〔✅ 啟用記帳〕。")
# GROUP_DELETION=on：停用不再是永久保管，帳本照原本的刪除日刪（settlement-report §5.9、Q3）
KEEP_UNTIL_DUE = "（帳本會保留到原本的刪除日）"


def limit_message(conn: sqlite3.Connection, user_id: str, deletion: bool = False) -> str:
    """deletion：GROUP_DELETION=on → 「帳本會保留」改成「保留到原本的刪除日」。"""
    row = host_row(conn, user_id)
    limit = row["max_groups"] if row is not None else DEFAULT_MAX_GROUPS
    text = LIMIT_REACHED.format(n=active_groups(conn, user_id), limit=limit)
    return text.replace("（帳本會保留）", KEEP_UNTIL_DUE) if deletion else text


SUSPENDED = "這個群組的記帳已被擁有者暫停，帳本都還在。需要的話請聯絡擁有者。"


def suspended_text(keep: str) -> str:
    """keep：purge.keep_phrase 的結果（on＝「帳本保留到 M/D」；off／dry_run＝「帳本會保留」→ 原本的 SUSPENDED）。"""
    if keep.startswith("帳本保留到"):
        return f"這個群組的記帳已被擁有者暫停，{keep}。需要的話請聯絡擁有者。"
    return SUSPENDED


def enable_check(conn: sqlite3.Connection, settings: Settings, conf, user_id: str | None) -> str:
    """未啟用群組裡按〔✅ 啟用記帳〕：ok＝可以直接啟用；other＝這個群組是別的群組管理者的；apply＝要送申請；
    limit＝他啟用中的群組已達上限（limit_message 說明）；suspended＝擁有者暫停中（SUSPENDED 說明）。
    - 擁有者：任何群組都可以（群組原本的管理者不變），不受上限限制；暫停中也可以（＝清掉暫停）。
    - 擁有者暫停中的群組：其他人一律 suspended。
    - 已核准的群組管理者：自己的群組（owner＝他），或從來沒啟用過、也沒有管理者的新群組。
      舊群組（owner 是空的但啟用過＝擁有者的）、別人的群組 → other。
      啟用中的群組數（不含這個未啟用的群組）≥ 上限 → limit（重新啟用自己停用過的群組也算）。"""
    if not user_id:
        return "apply"
    if settings.is_global_owner(user_id):
        return "ok"
    if getattr(conf, "suspended_at", None):
        return "suspended"
    if not is_approved(conn, settings, user_id):
        return "apply"
    owner = conf.owner_user_id
    if not (owner == user_id or (not owner and not conf.enabled_at)):
        return "other"
    if active_groups(conn, user_id) >= host_row(conn, user_id)["max_groups"]:
        return "limit"
    return "ok"


def claim(conn: sqlite3.Connection, settings: Settings, conf, user_id: str, group_name: str | None = None) -> None:
    """啟用時記下群組管理者（還沒有的話）；群組名稱（LINE group summary）一併記下給後台看。"""
    from . import group_conf
    if not conf.owner_user_id:
        group_conf.update(conn, conf.group_id, owner_user_id=user_id)
    if group_name:
        conn.execute("UPDATE groups SET name=? WHERE group_id=?", (_clean(group_name, MAX_GROUP_NAME), conf.group_id))
    row = host_row(conn, user_id)
    log(conn, user_id, "enable", row["host_id"] if row else None, group=conf.group_id)


def refresh_group_name(conn: sqlite3.Connection, group_id: str, name: str | None) -> bool:
    """worker 背景向 LINE 查到的群組名稱 → groups.name（清洗規則同 claim；空的不寫、沒變不寫）。回傳有沒有寫。"""
    name = _clean(name, MAX_GROUP_NAME)
    if not name:
        return False
    return conn.execute("UPDATE groups SET name=? WHERE group_id=? AND name IS NOT ?",
                        (name, group_id, name)).rowcount > 0


def touch_name(conn: sqlite3.Connection, user_id: str, name: str | None) -> None:
    """群組管理者在群組裡按按鈕時取到的 LINE 顯示名稱 → 後台顯示用（邀請連結驗身分拿不到名字時靠這個補）。"""
    name = _clean(name, MAX_NAME)
    if name:
        conn.execute("UPDATE hosts SET display_name=?, updated_at=? WHERE line_user_id=? AND display_name<>?",
                     (name, utc_iso(), user_id, name))


def needs_names(conn: sqlite3.Connection, settings: Settings, group_id: str, user_id: str) -> bool:
    """按〔✅ 啟用記帳〕前要不要先向 LINE 取名字（送申請、或群組管理者第一次用）。
    已經有一筆待核准／被拒絕的申請 → 不再查（陌生人連按不會一直打 LINE API）。"""
    if settings.is_global_owner(user_id):
        return False
    host = host_row(conn, user_id)
    if host is not None and host["status"] == "approved":
        return True
    req = conn.execute("SELECT state FROM host_requests WHERE line_user_id=? AND group_id=?",
                       (user_id, group_id)).fetchone()
    return req is None or req["state"] == "approved"


# ---- 群組裡申請 ----

APPLY_SENT = ("📨 已送出申請{who}。\n這是私人記帳機器人，要擁有者核准才能用；核准後再按一次〔✅ 啟用記帳〕就能開始設定。")
APPLY_PENDING = "已經送出申請了，等擁有者核准後，再按一次〔✅ 啟用記帳〕"
APPLY_PENDING_ELSEWHERE = "你已經在另一個群組送出申請了；擁有者核准後，在任何群組按〔✅ 啟用記帳〕都可以"
APPLY_GROUP_TAKEN = "這個群組已經有人（{who}）送出申請了，等擁有者核准後請他按〔✅ 啟用記帳〕"
APPLY_REJECTED = "擁有者沒有核准這個申請；需要的話請直接聯絡擁有者"
APPLY_FULL = "目前待核准的申請太多了，請直接聯絡擁有者"
OTHER_OWNER = "這個群組由另一位群組管理者負責，請他按〔✅ 啟用記帳〕"


def apply(conn: sqlite3.Connection, group_id: str, user_id: str, display_name: str | None,
          group_name: str | None) -> tuple[str, str]:
    """沒核准的人按〔✅ 啟用記帳〕→ (結果代碼, 回覆文字)。同一人＋同一群組只有一列；同一人、同一群組各只有一筆待核准。"""
    name, gname = _clean(display_name, MAX_NAME), _clean(group_name, MAX_GROUP_NAME)
    row = conn.execute("SELECT * FROM host_requests WHERE line_user_id=? AND group_id=?",
                       (user_id, group_id)).fetchone()
    if row is not None and row["state"] == "pending":
        return "pending", APPLY_PENDING
    if row is not None and row["state"] == "rejected":
        return "rejected", APPLY_REJECTED
    if conn.execute("SELECT 1 FROM host_requests WHERE line_user_id=? AND state='pending'",
                    (user_id,)).fetchone():
        return "pending_elsewhere", APPLY_PENDING_ELSEWHERE
    other = conn.execute("SELECT display_name FROM host_requests WHERE group_id=? AND state='pending'",
                         (group_id,)).fetchone()
    if other is not None:
        return "group_taken", APPLY_GROUP_TAKEN.format(who=other["display_name"] or "別人")
    if conn.execute("SELECT COUNT(*) FROM host_requests WHERE state='pending'").fetchone()[0] >= MAX_PENDING:
        return "full", APPLY_FULL
    now = utc_iso()
    if row is None:
        conn.execute("INSERT INTO host_requests (line_user_id, display_name, group_id, group_name, state, created_at) "
                     "VALUES (?,?,?,?,'pending',?)", (user_id, name, group_id, gname, now))
    else:       # 之前核准過、後來被撤銷：重新申請
        conn.execute("UPDATE host_requests SET state='pending', display_name=?, group_name=?, created_at=?, "
                     "decided_at=NULL WHERE request_id=?", (name or row["display_name"], gname or row["group_name"],
                                                           now, row["request_id"]))
    log(conn, user_id, "request", None, group=group_id, name=name, group_name=gname)
    return "sent", APPLY_SENT.format(who=f"（{name}）" if name else "")


# ---- 後台資料與操作（呼叫端已驗證是擁有者）----

def admin_data(conn: sqlite3.Connection, settings: Settings, now: float | None = None) -> dict:
    """後台畫面要的資料。不回 LINE userId（用內部編號辨識）、不回 groupId。"""
    now = now_ts() if now is None else now
    requests = [{"id": r["request_id"], "name": r["display_name"] or NO_NAME, "group": r["group_name"] or "（群組名稱不明）",
                 "at": r["created_at"]}
                for r in conn.execute("SELECT * FROM host_requests WHERE state='pending' ORDER BY created_at DESC, "
                                      "request_id DESC LIMIT 50")]
    hosts = []
    for h in conn.execute("SELECT * FROM hosts ORDER BY status='revoked', updated_at DESC, host_id DESC LIMIT 100"):
        groups = [{"name": g["name"] or "（群組名稱不明）", "enabled": bool(g["enabled"]),
                   "suspended": g["suspended_at"] is not None} for g in conn.execute(
            "SELECT gs.enabled, gs.suspended_at, g.name FROM group_settings gs JOIN groups g ON g.group_id=gs.group_id "
            "WHERE gs.owner_user_id=? ORDER BY gs.enabled DESC, gs.enabled_at", (h["line_user_id"],))]
        hosts.append({"id": h["host_id"], "name": h["display_name"] or NO_NAME, "note": h["note"],
                      "status": h["status"], "since": h["updated_at"], "groups": groups,
                      "active": sum(g["enabled"] for g in groups), "max_groups": h["max_groups"]})
    invites = [{"id": i["invite_id"], "note": i["note"], "created": i["created_at"], "max_groups": i["max_groups"],
                "expires": datetime.fromtimestamp(i["expires_at"], UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                "url": invite_url(settings, i["nonce"], i["expires_at"])}
               for i in conn.execute("SELECT * FROM host_invites WHERE used_at IS NULL AND cancelled_at IS NULL "
                                     "AND expires_at>? ORDER BY invite_id DESC", (int(now),))]
    return {"requests": requests, "hosts": hosts, "invites": invites,
            "limits": {"invite_days": INVITE_TTL_SEC // 86400, "max_invites": MAX_ACTIVE_INVITES,
                       "max_note": MAX_NOTE, "max_groups_min": MIN_MAX_GROUPS, "max_groups_max": MAX_MAX_GROUPS,
                       "default_max_groups": DEFAULT_MAX_GROUPS}}


def _upsert_host(conn: sqlite3.Connection, user_id: str, name: str, note: str = "",
                 max_groups: int | None = None) -> int:
    """核准（新增或恢復）。max_groups：邀請帶的上限；None＝新人用預設、既有的人（之前被撤銷）保留原本的上限。"""
    now = utc_iso()
    row = host_row(conn, user_id)
    if row is None:
        return conn.execute("INSERT INTO hosts (line_user_id, display_name, note, status, max_groups, created_at, "
                            "updated_at) VALUES (?,?,?,'approved',?,?,?)",
                            (user_id, name, note, max_groups or DEFAULT_MAX_GROUPS, now, now)).lastrowid
    conn.execute("UPDATE hosts SET status='approved', display_name=CASE WHEN ?<>'' THEN ? ELSE display_name END, "
                 "note=CASE WHEN ?<>'' THEN ? ELSE note END, max_groups=COALESCE(?, max_groups), updated_at=? "
                 "WHERE host_id=?", (name, name, note, note, max_groups, now, row["host_id"]))
    return row["host_id"]


def approve_request(conn: sqlite3.Connection, request_id: int, actor: str) -> str:
    row = conn.execute("SELECT * FROM host_requests WHERE request_id=?", (request_id,)).fetchone()
    if row is None:
        return "找不到這筆申請"
    if row["state"] != "pending":
        return "這筆申請已經處理過了"
    now = utc_iso()
    hid = _upsert_host(conn, row["line_user_id"], row["display_name"])
    conn.execute("UPDATE host_requests SET state='approved', decided_at=? WHERE line_user_id=? AND state='pending'",
                 (now, row["line_user_id"]))
    limit = conn.execute("SELECT max_groups FROM hosts WHERE host_id=?", (hid,)).fetchone()[0]
    log(conn, actor, "approve", hid, request=request_id, group=row["group_id"], max_groups=limit)
    return (f"✅ 已核准 {row['display_name'] or NO_NAME}（最多 {limit} 個群組，可在下面調整）："
            "請他回群組再按一次〔✅ 啟用記帳〕")


def reject_request(conn: sqlite3.Connection, request_id: int, actor: str) -> str:
    row = conn.execute("SELECT * FROM host_requests WHERE request_id=?", (request_id,)).fetchone()
    if row is None:
        return "找不到這筆申請"
    if row["state"] != "pending":
        return "這筆申請已經處理過了"
    conn.execute("UPDATE host_requests SET state='rejected', decided_at=? WHERE request_id=?", (utc_iso(), request_id))
    log(conn, actor, "reject", None, request=request_id, group=row["group_id"])
    return f"已拒絕 {row['display_name'] or NO_NAME} 的申請"


def revoke_host(conn: sqlite3.Connection, host_id: int, actor: str, deletion: bool = False) -> str:
    """撤銷：之後不能再啟用；他名下啟用中的群組全部停用（帳本保留）。重複按不會多做事。"""
    row = conn.execute("SELECT * FROM hosts WHERE host_id=?", (host_id,)).fetchone()
    if row is None:
        return "找不到這位群組管理者"
    if row["status"] == "revoked":
        return "已經撤銷了"
    groups = [r["group_id"] for r in conn.execute(
        "SELECT group_id FROM group_settings WHERE owner_user_id=? AND enabled=1", (row["line_user_id"],))]
    now = utc_iso()
    for gid in groups:
        conn.execute("UPDATE group_settings SET enabled=0, updated_at=? WHERE group_id=?", (now, gid))
    conn.execute("UPDATE hosts SET status='revoked', updated_at=? WHERE host_id=?", (now, host_id))
    log(conn, actor, "revoke", host_id, disabled_groups=groups)
    keep = "（帳本保留到各自的刪除日）" if deletion else "（帳本保留）"
    return f"已撤銷 {row['display_name'] or NO_NAME}；停用了 {len(groups)} 個群組{keep}"


def restore_host(conn: sqlite3.Connection, host_id: int, actor: str) -> str:
    row = conn.execute("SELECT * FROM hosts WHERE host_id=?", (host_id,)).fetchone()
    if row is None:
        return "找不到這位群組管理者"
    if row["status"] == "approved":
        return "已經是群組管理者了"
    conn.execute("UPDATE hosts SET status='approved', updated_at=? WHERE host_id=?", (utc_iso(), host_id))
    log(conn, actor, "restore", host_id)
    return f"✅ 已重新核准 {row['display_name'] or NO_NAME}：他的群組要他回群組按〔✅ 啟用記帳〕才會恢復"


def set_max_groups(conn: sqlite3.Connection, host_id: int, max_groups: int, actor: str) -> tuple[bool, str]:
    """後台／CLI 改某位群組管理者的上限（呼叫端已驗 1–10）。同一個值重送＝不變、不寫紀錄。
    調低到比啟用中的群組少：既有群組不停用，只是不能再啟用新的。"""
    row = conn.execute("SELECT * FROM hosts WHERE host_id=?", (host_id,)).fetchone()
    if row is None:
        return False, "找不到這位群組管理者"
    name = row["display_name"] or NO_NAME
    active = active_groups(conn, row["line_user_id"])
    if row["max_groups"] != max_groups:
        conn.execute("UPDATE hosts SET max_groups=?, updated_at=? WHERE host_id=?", (max_groups, utc_iso(), host_id))
        log(conn, actor, "set_limit", host_id, before=row["max_groups"], after=max_groups)
        msg = f"已把 {name} 的上限改成 {max_groups} 個群組"
    else:
        msg = f"{name} 的上限本來就是 {max_groups} 個群組"
    if active > max_groups:
        msg += (f"\n他目前有 {active} 個群組啟用中，比上限多：這些群組照常使用、不會被停用，"
                f"但要等啟用中的少於 {max_groups} 個才能再啟用新群組。")
    return True, msg


# ---- 擁有者暫停／恢復單一群組（擁有者後台規格 §5.4）----

GROUP_REF_LEN = 12
GROUP_REF_RE = re.compile(r"[A-Z2-7]{%d}" % GROUP_REF_LEN)
GROUP_NOT_FOUND = "找不到這個群組，請重新整理"
NO_GROUP_NAME = "（群組名稱不明）"


def group_ref(settings: Settings, group_id: str) -> str:
    """後台的群組代號（gid）：群組 id 的 HMAC（專用 purpose key）→ base32 前 12 碼。
    不回 LINE groupId，也不用 rowid（VACUUM 之類可能改號）。"""
    sig = hmac.new(liff._key(settings, "admin_group"), group_id.encode(), hashlib.sha256).digest()
    return base64.b32encode(sig).decode()[:GROUP_REF_LEN]


def find_group(conn: sqlite3.Connection, settings: Settings, ref: str) -> str | None:
    """gid → group_id：對 group_settings 每一列算一次比對；找不到 → None。"""
    if not isinstance(ref, str) or not GROUP_REF_RE.fullmatch(ref):
        return None
    for row in conn.execute("SELECT group_id FROM group_settings"):
        if hmac.compare_digest(group_ref(settings, row["group_id"]), ref):
            return row["group_id"]
    return None


def _group_name(conn: sqlite3.Connection, group_id: str) -> str:
    row = conn.execute("SELECT name FROM groups WHERE group_id=?", (group_id,)).fetchone()
    return (row["name"] if row is not None else None) or NO_GROUP_NAME


def suspend_group(conn: sqlite3.Connection, settings: Settings, ref: str, actor: str) -> tuple[bool, str]:
    """暫停：記下暫停前的 enabled、暫停時間，enabled=0（同一個交易）。帳本、管理者、成員全部保留。
    未啟用的群組也能暫停（擋住朋友自己再開）。已經暫停 → 不動。"""
    gid = find_group(conn, settings, ref)
    if gid is None:
        return False, GROUP_NOT_FOUND
    row = conn.execute("SELECT enabled, suspended_at FROM group_settings WHERE group_id=?", (gid,)).fetchone()
    name = _group_name(conn, gid)
    if row["suspended_at"] is not None:
        log(conn, actor, "group_suspend", None, group=gid, result="already")
        return True, f"「{name}」已經暫停了"
    now = utc_iso()
    conn.execute("UPDATE group_settings SET suspend_prev_enabled=?, suspended_at=?, enabled=0, updated_at=? "
                 "WHERE group_id=?", (1 if row["enabled"] else 0, now, now, gid))
    log(conn, actor, "group_suspend", None, group=gid, result="suspended", prev_enabled=bool(row["enabled"]))
    from . import group_conf, purge
    keep = purge.keep_phrase(settings, group_conf.load(conn, gid, settings))
    keep = keep if keep.startswith("帳本保留到") else "帳本保留"
    return True, f"⏸ 已暫停「{name}」：群組裡不能記帳、朋友不能自己重新啟用；{keep}"


RESUME_PREV_OFF = "暫停前就是停用的，所以只解除暫停、沒有啟用；要用請群組管理者在群組按〔✅ 啟用記帳〕"
RESUME_LEFT = "機器人已經離開這個群組，所以只解除暫停；要用請朋友重新邀請"
RESUME_REVOKED = "管理者已撤銷，所以只解除暫停；恢復他之後由他按〔✅ 啟用記帳〕"


def resume_group(conn: sqlite3.Connection, settings: Settings, ref: str, actor: str) -> tuple[bool, str]:
    """恢復（Q2=(a)）：沒有暫停 → 什麼都不改（延遲或重送的恢復不會把朋友之後自己停掉的群組又打開）。
    否則清掉暫停欄位，回到暫停前的狀態：暫停前是啟用的、bot 沒離開、管理者是擁有者／NULL 或仍 approved → 啟用；
    其他只解除暫停。不重設 enabled_at、setup_step、retention_until（不重跑精靈），不受群組數上限限制。"""
    gid = find_group(conn, settings, ref)
    if gid is None:
        return False, GROUP_NOT_FOUND
    row = conn.execute("SELECT * FROM group_settings WHERE group_id=?", (gid,)).fetchone()
    name = _group_name(conn, gid)
    if row["suspended_at"] is None:
        log(conn, actor, "group_resume", None, group=gid, result="not_suspended")
        return True, f"「{name}」沒有暫停"
    owner = row["owner_user_id"]
    if row["setup_step"] == "left":
        enable, why, result = False, RESUME_LEFT, "left"
    elif row["suspend_prev_enabled"] != 1:
        enable, why, result = False, RESUME_PREV_OFF, "prev_disabled"
    elif owner and not settings.is_global_owner(owner) and not is_approved(conn, settings, owner):
        enable, why, result = False, RESUME_REVOKED, "host_revoked"
    else:
        enable, why, result = True, "", "enabled"
    conn.execute("UPDATE group_settings SET suspended_at=NULL, suspend_prev_enabled=NULL, "
                 "enabled=CASE WHEN ? THEN 1 ELSE enabled END, updated_at=? WHERE group_id=?",
                 (1 if enable else 0, utc_iso(), gid))
    log(conn, actor, "group_resume", None, group=gid, result=result)
    if enable:
        return True, f"▶️ 已恢復「{name}」，可以照常記帳了"
    return True, f"已解除「{name}」的暫停。{why}"


# ---- 邀請連結 ----

def invite_token(settings: Settings, nonce: str, exp: int) -> str:
    return liff.sign_token(settings, nonce, exp, purpose="invite")


def invite_url(settings: Settings, nonce: str, exp: int) -> str | None:
    """https://liff.line.me/{LIFF_LEDGER_ID}/invite?i=…（帳本 LIFF app 的子路徑；不用另建 LIFF app）。"""
    if not settings.liff_ledger_id:
        return None
    return f"https://liff.line.me/{settings.liff_ledger_id}/invite?i={invite_token(settings, nonce, exp)}"


def admin_url(settings: Settings) -> str | None:
    return f"https://liff.line.me/{settings.liff_ledger_id}/admin" if settings.ledger_enabled else None


def create_invite(conn: sqlite3.Connection, settings: Settings, actor: str, note: str = "", req: str | None = None,
                  now: float | None = None, max_groups: int = DEFAULT_MAX_GROUPS) -> tuple[dict | None, str]:
    """新邀請（一次性、7 天）。req＝頁面每次按鈕產生的亂數：同一個 req 重送只會拿到同一條（防重放、防連點）。
    max_groups＝朋友兌換後的群組數上限（呼叫端已驗 1–10）。"""
    now = now_ts() if now is None else now
    if req:
        row = conn.execute("SELECT * FROM host_invites WHERE client_req=?", (req,)).fetchone()
        if row is not None:
            return {"id": row["invite_id"], "url": invite_url(settings, row["nonce"], row["expires_at"])}, "已產生"
    active = conn.execute("SELECT COUNT(*) FROM host_invites WHERE used_at IS NULL AND cancelled_at IS NULL "
                          "AND expires_at>?", (int(now),)).fetchone()[0]
    if active >= MAX_ACTIVE_INVITES:
        return None, f"還沒用掉的邀請連結已經有 {active} 條，請先作廢不用的"
    nonce, exp = secrets.token_urlsafe(16), int(now) + INVITE_TTL_SEC
    iid = conn.execute("INSERT INTO host_invites (nonce, note, client_req, created_at, expires_at, max_groups) "
                       "VALUES (?,?,?,?,?,?)", (nonce, _clean(note, MAX_NOTE), req, utc_iso(), exp, max_groups)).lastrowid
    log(conn, actor, "invite", None, invite=iid, note=_clean(note, MAX_NOTE), max_groups=max_groups)
    return ({"id": iid, "url": invite_url(settings, nonce, exp)},
            f"已產生邀請連結（最多 {max_groups} 個群組；7 天內有效、用一次就失效）")


def cancel_invite(conn: sqlite3.Connection, invite_id: int, actor: str) -> str:
    row = conn.execute("SELECT * FROM host_invites WHERE invite_id=?", (invite_id,)).fetchone()
    if row is None:
        return "找不到這條邀請"
    if row["used_at"] or row["cancelled_at"]:
        return "這條邀請已經用掉或作廢了"
    conn.execute("UPDATE host_invites SET cancelled_at=? WHERE invite_id=?", (utc_iso(), invite_id))
    log(conn, actor, "invite_cancel", None, invite=invite_id)
    return "已作廢這條邀請連結"


INVITE_BAD = "這個邀請連結無效或已過期，請跟擁有者要一條新的"
INVITE_USED = "這個邀請連結已經用過了，請跟擁有者要一條新的"


def redeem_invite(conn: sqlite3.Connection, settings: Settings, token: str, user_id: str, name: str | None,
                  now: float | None = None) -> tuple[str, str]:
    """朋友點開邀請連結（已驗 ID token）→ (結果, 說明)。結果：approved／already／owner／invalid／used。
    已是群組管理者或擁有者打開 → 不用掉這條連結（可以再轉給真正要的人）。"""
    now = now_ts() if now is None else now
    nonce = liff.check_token(settings, token, now=now, purpose="invite")
    row = conn.execute("SELECT * FROM host_invites WHERE nonce=?", (nonce,)).fetchone() if nonce else None
    if row is None or row["cancelled_at"] or row["expires_at"] < now:
        return "invalid", INVITE_BAD
    if settings.is_global_owner(user_id):
        return "owner", "你是擁有者，不需要邀請；這條連結沒有被用掉，可以傳給朋友"
    host = host_row(conn, user_id)
    if host is not None and host["status"] == "approved":
        touch_name(conn, user_id, name)
        return "already", "你已經是群組管理者了（這條連結沒有被用掉）"
    if row["used_at"]:
        return "used", INVITE_USED
    hid = _upsert_host(conn, user_id, _clean(name, MAX_NAME), row["note"], row["max_groups"])
    took = conn.execute("UPDATE host_invites SET used_at=?, used_by=? WHERE invite_id=? AND used_at IS NULL",
                        (utc_iso(), hid, row["invite_id"])).rowcount
    if not took:                     # 同一交易內不會發生；保險
        raise sqlite3.IntegrityError("invite already used")
    log(conn, user_id, "invite_accept", hid, invite=row["invite_id"], max_groups=row["max_groups"])
    return "approved", f"✅ 完成！你可以在自己的群組用記帳機器人了（最多同時 {row['max_groups']} 個群組）"
