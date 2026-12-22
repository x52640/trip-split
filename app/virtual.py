"""代加入成員（內部代號：虛擬成員）的資料層：kind 判斷、合成 userId、建立一列、作廢一列、有效的負責人。

只有資料動作（virtual-members 規格 §5.2）；流程、權限、回覆、名字規則、名單與人數的連動都在呼叫端。
這裡的寫入函式都由呼叫端持有交易。
"""

from __future__ import annotations

import secrets
import sqlite3

from .text_parser import norm_name

LINE, VIRTUAL, VOID = "line", "virtual", "void"       # members.kind（db.SCHEMA_V22）


def is_line(row) -> bool:
    """真人（有 LINE 帳號）。「是不是真人」只看 kind，不看 line_user_id 長什麼樣（鐵則 1）。"""
    return row["kind"] == LINE


def is_virtual(row) -> bool:
    return row["kind"] == VIRTUAL


def is_void(row) -> bool:
    return row["kind"] == VOID


def _token() -> str:
    return secrets.token_hex(8)


def new_user_id(conn: sqlite3.Connection, group_id: str, kind: str) -> str:
    """合成 userId「virtual:<隨機碼>」／「void:<隨機碼>」：只為了滿足 line_user_id 的 NOT NULL＋UNIQUE，
    不給使用者、模型、報告看。同群組已有同一個值就重產。有冒號，不會符合 LINE 的 userId 格式。"""
    assert kind in (VIRTUAL, VOID)
    while True:
        uid = f"{kind}:{_token()}"
        if conn.execute("SELECT 1 FROM members WHERE group_id=? AND line_user_id=?",
                        (group_id, uid)).fetchone() is None:
            return uid


def insert(conn: sqlite3.Connection, group_id: str, name: str, caretaker_id: int | None = None,
           in_default: bool = True, active: bool = True) -> int:
    """插入一列代加入的成員，回傳 member_id。name：已照暱稱規則正規化、檢查過的名字（這裡不驗，撞名會撞 UNIQUE）；
    nickname_norm 的算法跟 commands.members.register 一樣（norm_name）。display_name 留空字串。
    caretaker_id 有給就必須是有效的負責人（鐵則 3；外鍵擋不了別的群組、代加入的人、作廢列），不是就丟 ValueError。"""
    if caretaker_id is not None and not valid_caretaker(conn, group_id, caretaker_id):
        raise ValueError(f"caretaker {caretaker_id} 不是群組 {group_id} 有效的負責人")
    return conn.execute(
        "INSERT INTO members (group_id, line_user_id, display_name, nickname, nickname_norm, registered, active, "
        "kind, in_default, caretaker_id) VALUES (?,?,'',?,?,1,?,?,?,?)",
        (group_id, new_user_id(conn, group_id, VIRTUAL), name, norm_name(name), int(active), VIRTUAL,
         int(in_default), caretaker_id)).lastrowid


def void(conn: sqlite3.Connection, member_id: int) -> None:
    """把一列改成作廢（鐵則 2）：成員列不個別刪除，編號才不會被重用、舊帳才查得到名字。
    未登記、停用、名字讓出（nickname_norm＝NULL，不再佔 UNIQUE）、換成 void: 合成 userId、清掉負責人／一起結算／
    接手快照；nickname 與 aliases 的文字留著（舊資料顯示、帶回別名用）。"""
    from . import joint
    row = conn.execute("SELECT * FROM members WHERE member_id=?", (member_id,)).fetchone()
    joint.touch_caretakers(conn, row["group_id"], [row])       # 他原本跟著負責人一起結算 → 那組的內容變了
    conn.execute(
        "UPDATE members SET kind=?, registered=0, active=0, nickname_norm=NULL, line_user_id=?, "
        "caretaker_id=NULL, settle_joint=0, claim_info=NULL WHERE member_id=?",
        (VOID, new_user_id(conn, row["group_id"], VOID), member_id))


def valid_caretaker(conn: sqlite3.Connection, group_id: str, member_id: int | None) -> bool:
    """「有效的負責人」（鐵則 3）：同群組、真人、已登記、啟用中。"""
    if member_id is None:
        return False
    return conn.execute(
        "SELECT 1 FROM members WHERE group_id=? AND member_id=? AND kind=? AND registered=1 AND active=1",
        (group_id, member_id, LINE)).fetchone() is not None


def caretaker_row(row, active):
    """row 現在有效的負責人列（鐵則 3）；沒有 → None。active＝同群組的啟用成員列（ledger.active_roster／Roster.active：
    已登記、啟用、不含作廢列），所以只要再看是不是真人。給「名單上要寫誰負責」的地方用（表單選單、給模型的名單）。"""
    if not is_virtual(row) or row["caretaker_id"] is None:
        return None
    return next((r for r in active if r["member_id"] == row["caretaker_id"] and is_line(r)), None)


def release_cared(conn: sqlite3.Connection, group_id: str, caretaker_ids) -> list:
    """負責人不再有效（離開 LINE 群組、被停用）的當下解除負責關係（鐵則 4：沒有「暫停」）：他負責的人
    caretaker_id 清成 NULL、settle_joint 設回 0。回傳被解除的那些列（解除前的樣子，照成員編號排）。
    他回來或被重新啟用不會自己恢復。呼叫端持有交易；結束這趟的清除不在這裡（VM-10）。"""
    from . import joint
    ids = sorted({int(i) for i in caretaker_ids})
    if not ids:
        return []
    marks = ",".join("?" * len(ids))
    rows = conn.execute(f"SELECT * FROM members WHERE group_id=? AND kind=? AND caretaker_id IN ({marks}) "
                        "ORDER BY member_id", (group_id, VIRTUAL, *ids)).fetchall()
    if rows:
        conn.execute(f"UPDATE members SET caretaker_id=NULL, settle_joint=0 WHERE group_id=? AND kind=? "
                     f"AND caretaker_id IN ({marks})", (group_id, VIRTUAL, *ids))
        joint.touch_caretakers(conn, group_id, rows)
    return rows


def current_caretaker(conn: sqlite3.Connection, row):
    """row（代加入的人）現在有效的負責人列；沒有（沒填、或填的人已不是有效負責人）→ None。"""
    if not is_virtual(row) or row["caretaker_id"] is None:
        return None
    if not valid_caretaker(conn, row["group_id"], row["caretaker_id"]):
        return None
    return conn.execute("SELECT * FROM members WHERE member_id=?", (row["caretaker_id"],)).fetchone()


def unowned(conn: sqlite3.Connection, group_id: str) -> list:
    """這一趟（已登記）、啟用中、沒有有效負責人的代加入者（「沒有人負責」小卡要列的人），照成員編號排。"""
    return [r for r in conn.execute("SELECT * FROM members WHERE group_id=? AND kind=? AND registered=1 AND active=1 "
                                    "ORDER BY member_id", (group_id, VIRTUAL))
            if current_caretaker(conn, r) is None]


def labels(conn: sqlite3.Connection, group_id: str) -> dict:
    """成員編號 → 名單／結算上要寫的名字：這一趟的代加入者寫「奶奶（阿明負責）」，沒有有效負責人寫
    「奶奶（沒有人負責）」；其他人（真人、上一趟還沒加回的、作廢列）照 ledger.all_names。（§5.0、§5.7）"""
    from . import ledger
    names = ledger.all_names(conn, group_id)
    rows = {r["member_id"]: r for r in conn.execute("SELECT * FROM members WHERE group_id=?", (group_id,))}
    out = dict(names)
    for mid, r in rows.items():
        if is_virtual(r) and r["registered"]:
            out[mid] = f"{names[mid]}（{caretaker_note(rows, r, names)}）"
    return out


def caretaker_note(rows: dict, row, names: dict) -> str:
    """「阿明負責」／「沒有人負責」。rows：同群組 member_id → 列。"""
    c = rows.get(row["caretaker_id"]) if row["caretaker_id"] is not None else None
    if c is not None and is_line(c) and c["registered"] and c["active"]:
        return f"{names[c['member_id']]}負責"
    return "沒有人負責"
