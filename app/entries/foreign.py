"""幣別怎麼決定（多幣別 §5.5）、不支援幣別（OTHER 流程）與「哪個幣別？」按鈕的顯示文字與選項。"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .. import currency as cur
from .. import ledger

SUPPORTED = "這個幣別不在支援清單"
MAX_CURRENCY_BUTTONS = 4          # 「看不出幣別」卡：幣別按鈕最多 4 顆（＋取消）


@dataclass(frozen=True)
class Pick:
    """幣別決定的結果：code＝決定了；ask＝按鈕問這幾個（＋取消）；foreign＝走 OTHER 流程（不支援的代碼或 OTHER）。"""
    code: str | None = None
    ask: tuple[str, ...] = ()
    foreign: str | None = None


_YUAN = re.compile(r"[\d一二兩三四五六七八九十百千萬]\s*(?:元|塊)")


def pick_currency(parsed, default: str, model: str | None = None) -> Pick:
    """文字（含還款）的幣別（§5.5）。parsed＝規則解析（R＝別名表認得的；混幣已由 text_parser 設成 parsed.error，
    呼叫端先擋）；model＝模型回報的 ISO 碼（規則備援路徑沒有）。
    1. 規則碰到已知不支援的寫法（ZAR…）→ OTHER 流程；R 只有一種 → R（M 不同也以 R 為準）。
    2. R 沒有、M 有：原文的幣別記號只有單獨 $／¥／元／塊 → 不用 M（照第 3 點）；M 不支援 → OTHER；
       M＝預設幣別 → 用它；M 是其他支援幣別（程式核對不到原文）→ 按鈕問 M／預設幣別。
    3. 單獨 $：預設幣別本身用 $ → 預設；否則問 USD／預設。單獨 ¥：預設是 JPY／CNY → 預設；否則問 JPY／CNY。
       「元／塊」或沒寫 → 預設幣別。
    弱證據（幣別寫法沒貼著金額，例「小美元旦請客 100」）：M 是其中之一 → 用 M；否則按鈕問那個幣別／預設幣別。"""
    if parsed.foreign:
        return Pick(foreign=parsed.foreign)
    if parsed.currency:
        return Pick(code=parsed.currency)
    bare = list(getattr(parsed, "bare", []) or [])
    weak = list(getattr(parsed, "weak", []) or [])
    if weak and not bare:                         # 沒貼著金額的寫法（弱證據）：模型也這麼讀 → 用它；否則按鈕問
        if model in weak:
            return Pick(code=model)
        codes = tuple(dict.fromkeys([*weak, default]))
        return Pick(code=codes[0]) if len(codes) == 1 else Pick(ask=codes[:MAX_CURRENCY_BUTTONS])
    if model and not bare and not _YUAN.search(parsed.amount_pool or ""):
        if not cur.is_supported(model):
            return Pick(foreign=model)
        return Pick(code=default) if model == default else Pick(ask=(model, default))
    if "$" in bare:
        d = cur.get(default)
        return Pick(code=default) if d is not None and d.dollar else Pick(ask=("USD", default))
    if "¥" in bare:
        return Pick(code=default) if default in ("JPY", "CNY") else Pick(ask=("JPY", "CNY"))
    return Pick(code=default)


def unknown_choices(conn, settings, group_id: str) -> list[str]:
    """「看不出幣別」卡的按鈕（§5.5）：預設幣別、結算幣別（是幣別碼而且不同時）、這個群組用過的其他幣別，合計最多 4 個。"""
    out = [settings.default_currency]
    if cur.is_supported(settings.settle_currency):
        out.append(settings.settle_currency)
    out += ledger.used_currencies(conn, group_id)
    return list(dict.fromkeys(c for c in out if cur.is_supported(c)))[:MAX_CURRENCY_BUTTONS]


def foreign_label(code: str) -> str:
    return "支援清單以外的幣別" if code == "OTHER" else code


def _short(minor: int) -> str:
    """不支援幣別的金額（不知道有幾位小數）與按鈕：18.00 → 18；18.50 照舊；有千分位（§5.2）。"""
    return cur.format_amount(None, minor).removesuffix(".00")


def _foreign_money(code: str, minor: int) -> str:
    return f"{_short(minor)}（{foreign_label(code)}）" if code == "OTHER" else f"{code} {_short(minor)}"


def foreign_targets(default: str) -> list[str]:
    """不支援幣別要記成哪個（不換算）：預設幣別、TWD（預設就是 TWD 時只有一個）。"""
    return list(dict.fromkeys([default, "TWD"]))


def foreign_card(code: str, amounts: list[int], default: str = "TWD"
                 ) -> tuple[str, str, list[tuple[str, str]], str]:
    """(標題, 問題, 選項, 小字)。選項 id 跟一般幣別題一樣（幣別碼／cancel），選了照原金額記、不換算。
    按鈕：記成預設幣別／記成 TWD／取消（預設是 TWD 時兩顆）。"""
    total = sum(amounts)
    if code == "OTHER":
        what = f"這張收據的幣別不在支援清單（讀到 {_short(total)}）"
    else:
        what = f"這{'筆' if len(amounts) == 1 else f' {len(amounts)} 筆'} {code} {_short(total)} 的幣別不在支援清單"
    question = f"{what}，要怎麼記？"
    targets = foreign_targets(default)
    if len(amounts) == 1:
        options = [(c, f"記成 {c} {_short(total)}") for c in targets]
    else:
        options = [(c, f"全部記成 {c}") for c in targets]
    options = [(o, label if len(label) <= 20 else f"記成 {o}") for o, label in options] + [("cancel", "取消")]
    typed = "／".join(f"@我 {c}" for c in targets)
    hint = f"金額照寫的數字記、不會換算；要換算請先算好再記。也可以打：{typed}／@我 取消"
    return "💱 不支援的幣別", question, options, hint
