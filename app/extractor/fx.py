"""換匯收據：schema、型別與驗證。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from .. import currency
from .parse import _bad

# 印出匯率的方向（§5.7）：1 from = ? to／1 to = ? from／每 100；舊的三個值（MYR、TWD 專用）照舊接受並對應
FX_DIRECTIONS = ("to_per_from", "from_per_to", "to_per_100from", "from_per_100to", "other",
                 "TWD_per_MYR", "MYR_per_TWD", "MYR_per_100TWD")
_DIGITS = {"anyOf": [{"type": "string", "pattern": r"^\d+(\.\d+)?$"}, {"type": "null"}]}
FX_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["is_exchange_receipt", "from_currency", "from_amount", "to_currency", "to_amount",
                 "printed_rate", "printed_rate_direction", "fee", "date", "merchant", "confidence"],
    "properties": {
        "is_exchange_receipt": {"type": "boolean"},
        "from_currency": {"type": ["string", "null"]},
        "from_amount": _DIGITS,
        "to_currency": {"type": ["string", "null"]},
        "to_amount": _DIGITS,
        "printed_rate": _DIGITS,
        "printed_rate_direction": {"enum": [*FX_DIRECTIONS, None]},
        "fee": _DIGITS,
        "date": {"type": ["string", "null"]},
        "merchant": {"type": ["string", "null"]},
        "confidence": {"enum": ["high", "medium", "low"]},
    },
}


@dataclass(frozen=True)
class FxReceipt:
    is_exchange_receipt: bool
    from_currency: str | None
    from_amount: Decimal | None
    to_currency: str | None
    to_amount: Decimal | None
    printed_rate: Decimal | None
    printed_rate_direction: str | None
    fee: Decimal | None
    date: str | None
    merchant: str | None
    confidence: str


def parse_fx_result(obj: Any) -> FxReceipt:
    """驗證換匯收據輸出；不合法 → ExtractorError("schema")。"""
    if not isinstance(obj, dict):
        raise _bad("輸出不是物件")
    for k in FX_SCHEMA["required"]:
        if k not in obj:
            raise _bad("缺少 " + k)
    if not isinstance(obj["is_exchange_receipt"], bool):
        raise _bad("is_exchange_receipt 不是布林")
    if obj["printed_rate_direction"] not in (*FX_DIRECTIONS, None):
        raise _bad("printed_rate_direction 不合法")
    if obj["confidence"] not in ("high", "medium", "low"):
        raise _bad("confidence 不合法")

    def dec(k):
        v = obj[k]
        if v is None:
            return None
        if not (isinstance(v, str) and re.fullmatch(r"\d+(\.\d+)?", v)):
            raise _bad(f"{k} 不是數字字串")
        d = Decimal(v)
        return d if d > 0 else None

    def cur(k):
        v = obj[k]
        if v is None:
            return None
        if not isinstance(v, str):
            raise _bad(f"{k} 不是字串")
        v = v.strip()
        return (currency.from_alias(v) or v.upper())[:8] or None

    def text(k, n):
        v = obj[k]
        if v is not None and not isinstance(v, str):
            raise _bad(f"{k} 不是字串")
        return (v or "").strip()[:n] or None
    return FxReceipt(obj["is_exchange_receipt"], cur("from_currency"), dec("from_amount"), cur("to_currency"),
                     dec("to_amount"), dec("printed_rate"), obj["printed_rate_direction"], dec("fee"),
                     text("date", 10), text("merchant", 40), obj["confidence"])
