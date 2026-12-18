"""文字寬度估算（tests/test_card_widths.py 的切字檢查用同一套）。"""

from __future__ import annotations

import unicodedata

FONT_PX = {"xxs": 11, "xs": 13, "sm": 14, "md": 16, "lg": 19, "xl": 22, "xxl": 29, "3xl": 35, "4xl": 48, "5xl": 74}
SAFETY = 1.10           # 估算多留 10%
PHONE_GIGA_PX = 330     # giga 在手機上被螢幕寬卡住
PHONE_MEGA_PX = 300


def char_em(ch: str) -> float:
    """全形／中日韓／emoji＝1 em；其餘（數字、英文、符號）＝0.6 em。"""
    if ch in "\ufe0f\u200d":
        return 0.0
    if unicodedata.east_asian_width(ch) in ("W", "F") or ord(ch) >= 0x1F000:
        return 1.0
    return 0.6


def text_px(text: str, size: str = "md", bold: bool = False) -> float:
    return sum(char_em(c) for c in text) * FONT_PX.get(size, 16) * (1.1 if bold else 1.0)


def fits(text: str, width: float, size: str = "xs", bold: bool = False) -> bool:
    return text_px(text, size, bold) * SAFETY <= width


def cell_name(name: str, width: float, size: str = "xs", fallback: str | None = None) -> str:
    """窄欄位裡的名字：放得下就原名；放不下改用放得下的最長別名（ledger.Name.aliases）；
    都放不下就回 fallback（沒給就原名，交給換行／縮字）。只影響顯示，不動資料。"""
    if fits(name, width, size):
        return name
    ok = [a for a in getattr(name, "aliases", ()) if a and fits(a, width, size)]
    if ok:
        return max(ok, key=lambda a: (text_px(a, size), a))
    return name if fallback is None else fallback
