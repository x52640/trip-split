"""收款帳號（remittance-info；RI-01）：每個人自己在網頁填的銀行與帳號（members.remit_bank／remit_account）。

這裡只有資料動作：清理、儲存、「一個收款單位可以顯示誰的帳號」、「誰看得到」。畫面資料在 commands/liff_repay.py。
帳號是敏感資料：只給登記還款網頁裡要付錢的人，以及本人；不進聊天訊息、模型輸入、log、audit、報告、網頁帳本。
"""

from __future__ import annotations

import logging
import unicodedata
from dataclasses import dataclass

from . import group_conf, ledger, virtual

log = logging.getLogger(__name__)

BANK_MAX, ACCOUNT_MAX = 30, 60


class RemitError(ValueError):
    """填的內容不能存；訊息直接給使用者看，不含他填的內容。"""


def clean(value, what: str, limit: int) -> str:
    """單行：換行與 tab 當空白，控制字元、零寬與雙向控制字元（Cc／Cf）、壞掉的代理字元去掉，再去頭尾空白。
    太長就擋下，不截斷（帳號少一碼會轉錯）。"""
    if not isinstance(value, str):
        raise RemitError("格式不對，請關掉網頁重新開啟")
    text = "".join(" " if c in "\t\n\v\f\r\x85\u2028\u2029" else c for c in value)
    text = "".join(c for c in text if unicodedata.category(c) not in ("Cc", "Cf", "Cs")).strip()
    if len(text) > limit:
        raise RemitError(f"{what}最多 {limit} 個字")
    return text


def save(db, group_id: str, user_id: str, bank, account) -> str | None:
    """只更新 user_id 這位成員自己的兩欄；兩欄都空＝清除。回傳 "saved"／"cleared"；群組沒啟用 → "disabled"；
    不是這一趟已登記的成員 → None。停用的本人只能清除。資格在寫入交易裡查，不信開頁時的狀態。"""
    bank, account = clean(bank, "銀行或付款方式", BANK_MAX), clean(account, "帳號", ACCOUNT_MAX)
    if bank and not account:
        raise RemitError("請填帳號")
    with db.write() as conn:
        if not group_conf.is_enabled(conn, group_id):
            return "disabled"
        row = ledger.member_by_user(conn, group_id, user_id)
        if row is None or not row["registered"]:
            return None
        if account and not row["active"]:
            raise RemitError("你目前已停用，只能清除，不能修改")
        conn.execute("UPDATE members SET remit_bank=?, remit_account=? WHERE member_id=?",
                     (bank or None, account or None, row["member_id"]))
    log.info("收款帳號已更新" if account else "收款帳號已清除")
    return "saved" if account else "cleared"


@dataclass(frozen=True)
class Holder:
    """單位裡可以拿出帳號的一位真人；cared＝他是替這位代加入的人收款（None＝他自己就在單位裡）。"""
    row: object
    cared: object = None

    @property
    def filled(self) -> bool:
        return bool(self.row["remit_account"])


def rows_of(conn, group_id: str) -> dict:
    return {r["member_id"]: r for r in conn.execute("SELECT * FROM members WHERE group_id=?", (group_id,))}


def holders(rows: dict, ids) -> list[Holder]:
    """單位 ids 裡的真人（停用、離開的也算：欠他錢的人這時最需要），加上代加入的人現在有效的負責人；同一人只列一次。"""
    active = [r for r in rows.values() if r["registered"] and r["active"]]
    out = {i: Holder(rows[i]) for i in ids if i in rows and virtual.is_line(rows[i])}
    for i in ids:
        if i in rows and (c := virtual.caretaker_row(rows[i], active)) is not None:
            out.setdefault(c["member_id"], Holder(c, rows[i]))
    return list(out.values())


def shown(rows: dict, ids) -> list[Holder]:
    """收款單位 ids 可以顯示的帳號。還款網頁與結算卡小字都用這一個。"""
    return [h for h in holders(rows, ids) if h.filled]


def any_missing(conn, group_id: str, payees) -> bool:
    """payees（每個收款單位的成員編號）裡，有沒有哪一方連一個可顯示的帳號都沒有。"""
    rows = rows_of(conn, group_id)
    return any(not shown(rows, ids) for ids in payees)


def can_see(rows: dict, me: int | None, payer_ids, payee_ids) -> bool:
    """me 看不看得到收款方的帳號：啟用中的成員，而且在付款單位裡、或是付款單位代加入者的有效負責人。
    不能用 liff_repay.role()：OTHER 混了管理員與收款方的負責人。自己就在收款單位裡的人不用看。"""
    row = rows.get(me)
    return (row is not None and bool(row["registered"] and row["active"]) and me not in payee_ids
            and any(h.row["member_id"] == me for h in holders(rows, payer_ids)))
