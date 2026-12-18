"""收據驗算（SPEC §8.3）。"""

from __future__ import annotations

from decimal import Decimal

from .models import Receipt


def arithmetic_check(r: Receipt) -> tuple[str | None, str | None]:
    """驗算防 AI 編數字（SPEC §8.3；scripts/bench_extract.py 直接用這個函式）。

    回傳 (結果, 採用的替代算法)：結果為 ok / ok_alt / mismatch；subtotal 為 null 時 (None, None) 不驗算。
    主算法：subtotal − discount + service_charge + rounding（tax_included 不是 true 時再加 tax）。
    不符時試其他 {discount 扣/不扣} × {tax 加/不加} 組合：no_discount、flip_tax、no_discount+flip_tax。
    """
    if r.subtotal is None:
        return None, None
    if r.total is None:
        return "mismatch", None

    def amt(v: str | None) -> Decimal:
        return Decimal(v) if v is not None else Decimal(0)

    core = amt(r.subtotal) + amt(r.service_charge) + amt(r.rounding)
    disc, tax, total = abs(amt(r.discount)), amt(r.tax), Decimal(r.total)
    rule_add_tax = r.tax_included is not True

    def calc(sub_disc: bool, add_tax: bool) -> Decimal:
        return core - (disc if sub_disc else 0) + (tax if add_tax else 0)

    if calc(True, rule_add_tax) == total:
        return "ok", None
    for name, sub_disc, add_tax in (("no_discount", False, rule_add_tax),
                                    ("flip_tax", True, not rule_add_tax),
                                    ("no_discount+flip_tax", False, not rule_add_tax)):
        if calc(sub_disc, add_tax) == total:
            return "ok_alt", name
    return "mismatch", None
