"""收據品項（逐項分帳）：schema、型別、驗證與驗算。模型只照抄收據，對不對得上由程式算（全用 Decimal）。"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from .. import currency as cur
from .parse import _bad

MAX_ITEMS = 60
MAX_NAME = 20
TOLERANCE = Decimal("0.05")              # 加總跟總額的容許差（收據自己的捨入）；沒有小數的幣別要剛好
_AMOUNT = {"type": ["string", "null"]}
ITEMS_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["is_receipt", "total", "subtotal", "discount", "service_charge", "tax", "tax_included", "rounding",
                 "items"],
    "properties": {
        "is_receipt": {"type": "boolean"},
        "total": _AMOUNT,
        "subtotal": _AMOUNT,
        "discount": _AMOUNT,
        "service_charge": _AMOUNT,
        "tax": _AMOUNT,
        "tax_included": {"type": ["boolean", "null"]},
        "rounding": _AMOUNT,
        "items": {"type": "array", "maxItems": MAX_ITEMS, "items": {
            "type": "object", "additionalProperties": False, "required": ["name", "amount"],
            "properties": {"name": {"type": "string"}, "amount": {"type": "string"}}}},
    },
}
_NUMBER = re.compile(r"-?[0-9]{1,12}(?:\.[0-9]{1,6})?")
_BAD_NAME = re.compile(r"[｜、：]")                   # 會破壞「🧾 逐項分」訊息與說明文字的格式（換行由 split() 收掉）
_QTY = re.compile(r" [xX×][0-9]{1,4}$")              # 品名尾巴的份數「白飯 x4」


@dataclass(frozen=True)
class ItemsReceipt:
    """金額都是收據上的十進位字串；items＝[(品名, 該列總價)]。"""
    is_receipt: bool
    total: str | None
    subtotal: str | None
    discount: str | None
    service_charge: str | None
    tax: str | None
    tax_included: bool | None
    rounding: str | None
    items: tuple[tuple[str, str], ...]

    def as_dict(self) -> dict[str, Any]:
        return {**self.__dict__, "items": [{"name": n, "amount": a} for n, a in self.items]}


def clean_name(text: str, index: int) -> str:
    """品名：拿掉會破壞格式的字、空白收成一格、最多 MAX_NAME 字（太長截前面，尾巴的份數留著）；空的 → 「品項3」。"""
    name = " ".join(_BAD_NAME.sub(" ", text).split())
    if len(name) > MAX_NAME:
        tail = m[0] if (m := _QTY.search(name)) else ""
        name = name[:MAX_NAME - len(tail)].rstrip() + tail
    return name or f"品項{index}"


def parse_items_result(obj: Any) -> ItemsReceipt:
    """驗證模型輸出（存起來的 items_read 也走這裡讀回來）；不合法 → ExtractorError("schema")。"""
    if not isinstance(obj, dict):
        raise _bad("輸出不是物件")
    for k in ITEMS_SCHEMA["required"]:
        if k not in obj:
            raise _bad("缺少 " + k)
    if not isinstance(obj["is_receipt"], bool):
        raise _bad("is_receipt 不是布林")
    if not (obj["tax_included"] is None or isinstance(obj["tax_included"], bool)):
        raise _bad("tax_included 不是布林")

    def amount(v: Any, what: str) -> str:
        if not isinstance(v, str) or not _NUMBER.fullmatch(v.strip()):
            raise _bad(f"{what} 不是數字字串")
        return v.strip()

    def optional(k: str) -> str | None:
        v = obj[k]
        return None if v is None or v == "" else amount(v, k)

    rows = obj["items"]
    if not isinstance(rows, list) or len(rows) > MAX_ITEMS:
        raise _bad(f"items 不是清單或超過 {MAX_ITEMS} 列")
    items = []
    for i, r in enumerate(rows, 1):
        if not isinstance(r, dict) or not isinstance(r.get("name"), str):
            raise _bad("items 的品名不是字串")
        items.append((clean_name(r["name"], i), amount(r.get("amount"), "items 的金額")))
    return ItemsReceipt(obj["is_receipt"], optional("total"), optional("subtotal"), optional("discount"),
                        optional("service_charge"), optional("tax"), obj["tax_included"], optional("rounding"),
                        tuple(items))


def _minor(value: str) -> int | None:
    """十進位字串 → ×100 的整數；超過兩位小數 → None。"""
    v = Decimal(value) * 100
    return int(v) if v == v.to_integral_value() else None


def _dec(value: str | None) -> Decimal:
    return Decimal(value) if value is not None else Decimal(0)


def _core(read: ItemsReceipt) -> Decimal:
    """品項＋服務費＋尾數調整−折扣（還沒算稅）。"""
    return (sum(Decimal(a) for _, a in read.items) + _dec(read.service_charge) + _dec(read.rounding)
            - _dec(read.discount))


def _tolerance(currency: str | None) -> Decimal:
    return Decimal(0) if cur.unit(currency) == 100 else TOLERANCE


def sum_items(read: ItemsReceipt, currency: str | None) -> str | None:
    """圖上沒印總額 → 用品項加出總額（十進位字串）；有一點沒把握 → None（照舊請使用者補金額）。
    這次讀到總額而且對得上（容許差內）→ 用印的那個。"""
    if not read.is_receipt or not read.items or len(read.items) >= MAX_ITEMS:      # 剛好 60 列：後面可能被截掉
        return None
    if any((m := _minor(a)) is None or m <= 0 for _, a in read.items):
        return None
    # 折扣、服務費、稅照 prompt 都是正數；讀成負的不知道該加該扣
    if any(_dec(v) < 0 for v in (read.discount, read.service_charge, read.tax)):
        return None
    if _dec(read.tax) and read.tax_included is None:         # 印了稅，看不出品項含不含
        return None
    tolerance = _tolerance(currency)
    if read.subtotal is not None and abs(sum(Decimal(a) for _, a in read.items) - Decimal(read.subtotal)) > tolerance:
        return None
    total = _core(read) + (_dec(read.tax) if read.tax_included is False else 0)
    if read.total is not None:
        if abs(total - Decimal(read.total)) > tolerance:
            return None
        total = Decimal(read.total)
    minor = _minor(str(total))
    return f"{total:.2f}" if minor is not None and minor > 0 else None


def verify_items(read: ItemsReceipt, first_total: str | None, expense_amount: int | None, currency: str | None) -> bool:
    """品項能不能拿來分帳：品項加總＋服務費＋尾數調整−折扣（＋稅，內含就不加）要接到收據總額，而且總額要等於
    第一次讀圖的總額（first_total）或這筆帳現在的總額（expense_amount，×100 的整數）。
    只對得上小計不算：小計可能是模型自己加的，漏一列也會對。
    這次沒讀到總額（圖上沒印）→ 加總直接跟那兩個總額比，容許差一樣；兩個都沒有或對不上 → 不行。"""
    if not read.is_receipt or len(read.items) < 2:
        return False
    if any(not (m := _minor(a)) or m < 0 for _, a in read.items):
        return False
    core, tolerance = _core(read), _tolerance(currency)
    sums = {True: [core], False: [core + _dec(read.tax)], None: [core, core + _dec(read.tax)]}[read.tax_included]
    if read.total is None:
        known = [Decimal(first_total)] if first_total is not None else []
        if expense_amount is not None:
            known.append(Decimal(expense_amount) / 100)
        return any(abs(s - k) <= tolerance for s in sums for k in known)
    if _minor(read.total) is None:
        return False
    total = Decimal(read.total)
    if not any(abs(s - total) <= tolerance for s in sums):
        return False
    return ((first_total is not None and Decimal(first_total) == total)
            or (expense_amount is not None and total * 100 == expense_amount))


def raw_dict(raw_extraction: str | None) -> dict:
    """expenses.raw_extraction → dict（沒有或不是物件 → 空的）。"""
    raw = json.loads(raw_extraction) if raw_extraction else None
    return raw if isinstance(raw, dict) else {}


def check_read(raw: dict, read: ItemsReceipt, amount_minor: int, currency: str) -> bool:
    """用這筆帳的第一次讀圖總額與現在的總額驗算。"""
    receipt = raw.get("receipt")
    return verify_items(read, receipt.get("total") if isinstance(receipt, dict) else None, amount_minor, currency)


def load_items(expense) -> tuple[ItemsReceipt, bool] | None:
    """這筆帳存起來的品項 →（品項, 能不能逐項分）；還沒讀過 → None。
    能不能分＝存檔當下驗過（之後改總額仍能分），或照現在的總額重驗成立（改對總額後能分）。"""
    raw = raw_dict(expense["raw_extraction"])
    stored = raw.get("items_read")
    if not stored:
        return None
    read = parse_items_result(stored)
    return read, stored.get("ok") is True or check_read(raw, read, expense["amount_minor"], expense["currency"])


def item_rows(read: ItemsReceipt) -> list[tuple[str, int]]:
    """驗算過的品項 → [(品名, ×100 的整數)]。"""
    return [(n, _minor(a)) for n, a in read.items]


def fee_minor(value: str | None) -> int | None:
    """服務費、稅…顯示用的 ×100 整數；沒有或是 0 → None。"""
    return int((Decimal(value or 0) * 100).to_integral_value(ROUND_HALF_UP)) or None
