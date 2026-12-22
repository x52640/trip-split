"""幣別表（多幣別規格 §5.1）：支援哪些幣別、怎麼寫、幾位小數、每筆上限、兆豐代碼與合理範圍。

單一來源：ledger.CURRENCIES、config.DEFAULT_CURRENCY、辨識（text_parser、choices、repayment、改帳）、
讀圖 schema、換匯收據、兆豐牌價都讀這張表。

- 金額內部一律存「×100 的整數」（amount_minor），所有幣別一樣（D4）；零小數幣別（JPY KRW IDR VND）
  只是輸入、分攤、顯示規則不同：amount_minor 必須是 100 的倍數，分攤零頭以 100 為單位（unit）。
- 別名：規則辨識與按鈕／打字回答用（大小寫不分；比對前呼叫端自己做 NFKC）。單獨的「$」「¥」「元」「塊」
  不是別名（有歧義，見規格 §5.5），所以不在表裡。
- 兆豐合理範圍：1 外幣 = ? TWD 的大約值 ×0.5～×2，只用來發現兆豐回應格式變動，不是匯率檢查。
- 沒有兆豐牌價的幣別（印度盧比等，no_mega）：能記帳，結算經美金換算（當地幣 → 美金 → 結算幣別），不能當結算幣別。
  「1 USD = ? 當地幣」的寬鬆範圍（usd_range，2026-12 匯率約 ×0.5～×2）用來核對換匯收據與打字設定的匯率。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction

DEFAULT_MAX_MINOR = 100_000_000      # 2 位小數幣別每筆上限（主單位 1,000,000.00；可由 MAX_AMOUNT_MINOR 改）


@dataclass(frozen=True)
class Currency:
    code: str                         # ISO 4217
    name: str                         # 中文名（顯示用）
    aliases: tuple[str, ...]          # 寫法（含代碼本身）；大小寫不分
    decimals: int                     # 0 或 2
    max_major: int | None             # 每筆上限（主單位）；None＝用 2 位小數幣別的上限（MAX_AMOUNT_MINOR）
    mega_code: str | None             # 兆豐牌價的代碼；None＝不在兆豐清單（TWD）
    mega_range: tuple[Decimal, Decimal] | None   # 兆豐現鈔牌價合理範圍（1 外幣 = ? TWD）
    dollar: bool = False              # 這個幣別本身用「$」（單獨 $ 時可當預設幣別，§5.5）
    usd_range: tuple[Decimal, Decimal] | None = None   # 1 USD = ? 的合理範圍；有值＝沒有兆豐牌價（TWD 沒有 mega_code 但不算）
    usd_example: str = ""             # 提示裡「匯率 1 USD = 83 INR」的範例數字

    @property
    def unit(self) -> int:
        """分攤、金額的最小單位（minor）：零小數 100、其他 1。"""
        return 100 if self.decimals == 0 else 1


def _r(lo: str, hi: str) -> tuple[Decimal, Decimal]:
    return Decimal(lo), Decimal(hi)


# 順序：MYR、TWD 在最前（原本只有這兩種）；其餘照兆豐牌價表順序。LIFF 記帳表單的下拉另外排序（liff.form_currencies）。
_TABLE = (
    Currency("MYR", "令吉", ("MYR", "RM", "RM$", "馬幣", "令吉", "马币", "馬來西亞令吉"), 2, None, "MYR", _r("3", "15")),
    Currency("TWD", "台幣", ("TWD", "NTD", "NT$", "NT", "台幣", "臺幣", "台币", "新台幣", "新臺幣", "新台币"),
             2, None, None, None, dollar=True),
    Currency("USD", "美金", ("USD", "US$", "U.S.$", "美金", "美元", "美幣", "美币", "鎂"), 2, None, "USD",
             _r("20", "45"), dollar=True),
    Currency("HKD", "港幣", ("HKD", "HK$", "港幣", "港币", "港元", "港紙"), 2, None, "HKD", _r("2", "8"), dollar=True),
    Currency("GBP", "英鎊", ("GBP", "£", "英鎊", "英镑"), 2, None, "GBP", _r("20", "80")),
    Currency("JPY", "日圓", ("JPY", "円", "日圓", "日元", "日幣", "日币", "日円"), 0, 100_000_000, "JPY",
             _r("0.1", "0.45")),
    Currency("AUD", "澳幣", ("AUD", "A$", "AU$", "澳幣", "澳币", "澳元"), 2, None, "AUD", _r("10", "42"), dollar=True),
    Currency("CAD", "加幣", ("CAD", "C$", "CA$", "加幣", "加币", "加元", "加拿大幣"), 2, None, "CAD", _r("11", "45"),
             dollar=True),
    Currency("SGD", "新加坡幣", ("SGD", "S$", "新幣", "新币", "新加坡幣", "新加坡币", "新元"), 2, None, "SGD",
             _r("12", "48"), dollar=True),
    Currency("CHF", "瑞士法郎", ("CHF", "瑞士法郎", "瑞郎"), 2, None, "CHF", _r("18", "72")),
    Currency("THB", "泰銖", ("THB", "฿", "泰銖", "泰铢", "泰幣", "泰币"), 2, None, "THB", _r("0.45", "2")),
    Currency("NZD", "紐幣", ("NZD", "NZ$", "紐幣", "纽币", "紐元", "紐西蘭幣"), 2, None, "NZD", _r("9", "38"),
             dollar=True),
    Currency("EUR", "歐元", ("EUR", "€", "歐元", "欧元"), 2, None, "EUR", _r("17", "70")),
    Currency("KRW", "韓元", ("KRW", "₩", "韓元", "韩元", "韓幣", "韩币", "韓圜"), 0, 1_000_000_000, "KRW",
             _r("0.012", "0.05")),
    Currency("IDR", "印尼盾", ("IDR", "Rp", "印尼盾", "印尼幣"), 0, 1_000_000_000, "IDR", _r("0.0009", "0.0036")),
    Currency("PHP", "菲律賓披索", ("PHP", "₱", "披索", "菲律賓披索", "菲律宾比索"), 2, None, "PHP",
             _r("0.26", "1.1")),
    Currency("MOP", "澳門幣", ("MOP", "MOP$", "澳門幣", "澳门币", "澳門元", "葡幣"), 2, None, "MOP", _r("1.9", "8"),
             dollar=True),
    Currency("VND", "越南盾", ("VND", "₫", "越南盾", "越南幣"), 0, 1_000_000_000, "VND", _r("0.0005", "0.0025")),
    Currency("CNY", "人民幣", ("CNY", "RMB", "人民幣", "人民币"), 2, None, "CNY", _r("2.2", "9")),
    # 以下兆豐沒有牌價
    Currency("INR", "印度盧比", ("INR", "₹", "印度盧比", "印度卢比", "盧比"), 2, None, None, None,
             usd_range=_r("45", "185"), usd_example="83"),
    Currency("ZAR", "南非幣", ("ZAR", "南非幣", "南非币", "蘭特", "兰特", "南非蘭特"), 2, None, None, None,
             usd_range=_r("9", "36"), usd_example="18"),
    Currency("SEK", "瑞典克朗", ("SEK", "瑞典克朗", "瑞典幣"), 2, None, None, None,
             usd_range=_r("5", "21"), usd_example="10"),
    Currency("NOK", "挪威克朗", ("NOK", "挪威克朗"), 2, None, None, None, usd_range=_r("5", "20"), usd_example="10"),
    Currency("DKK", "丹麥克朗", ("DKK", "丹麥克朗", "丹麦克朗"), 2, None, None, None,
             usd_range=_r("3.5", "14"), usd_example="7"),
    Currency("AED", "迪拉姆", ("AED", "迪拉姆"), 2, None, None, None, usd_range=_r("1.8", "7.4"), usd_example="3.67"),
    Currency("TRY", "土耳其里拉", ("土耳其里拉",), 2, None, None, None,   # 不收代碼 TRY（英文 try）
             usd_range=_r("25", "105"), usd_example="50"),
    Currency("RUB", "盧布", ("RUB", "₽", "盧布", "卢布"), 2, None, None, None,
             usd_range=_r("40", "170"), usd_example="80"),
)

TABLE: dict[str, Currency] = {c.code: c for c in _TABLE}
CODES: tuple[str, ...] = tuple(c.code for c in _TABLE)
SETTLE_CODES: tuple[str, ...] = tuple(c.code for c in _TABLE if c.usd_range is None)   # 能當結算幣別的
NO_SETTLE = "{code} 沒有兆豐牌價，不能當結算幣別"

# 已知「不支援」的寫法：規則路徑碰到 → OTHER 流程（§5.5）；不是幣別表的一部分。目前沒有（2026-12-22 起全部支援）。
UNSUPPORTED: dict[str, tuple[str, ...]] = {}


def get(code: str | None) -> Currency | None:
    return TABLE.get(code) if code else None


def is_supported(code: str | None) -> bool:
    return bool(code) and code in TABLE


def no_mega(code: str | None) -> bool:
    """支援、但沒有兆豐牌價的幣別（印度盧比等）：結算要經美金換算。"""
    c = get(code)
    return c is not None and c.usd_range is not None


def can_settle(code: str | None) -> bool:
    """能當結算幣別的幣別碼。"""
    return code in SETTLE_CODES


def usd_pair(code: str, base: str) -> bool:
    """(沒有兆豐牌價的幣別, USD) 這一對：用 usd_range 核對；不是管理員也能提、管理員確認後生效。"""
    return base == "USD" and no_mega(code)


def usd_ok(code: str, per_usd: Fraction) -> bool:
    """1 USD = per_usd code 在合理範圍內（code 是沒有兆豐牌價的幣別）。"""
    lo, hi = TABLE[code].usd_range
    return Fraction(lo) <= per_usd <= Fraction(hi)


def usd_range_text(code: str) -> str:
    lo, hi = TABLE[code].usd_range
    return f"1 USD = {lo}～{hi} {code}"


def typed(code: str) -> str:
    """叫人照著打的指令裡用的寫法：代碼本身認得就用代碼；土耳其里拉不收 TRY → 中文名。"""
    return code if from_alias(code) else name(code)


def name(code: str) -> str:
    c = TABLE.get(code)
    return c.name if c else code


def unit(code: str | None) -> int:
    """分攤零頭單位（minor）：零小數幣別 100、其他（含未知）1。"""
    c = TABLE.get(code) if code else None
    return c.unit if c else 1


def max_minor(code: str | None, two_decimal_max: int = DEFAULT_MAX_MINOR) -> int:
    """每筆上限（minor）。code=None（幣別未知，之後才由按鈕決定）→ 所有支援幣別裡最寬的，寫入時再依幣別驗（§5.2）。"""
    if code is None:
        return max(max_minor(c, two_decimal_max) for c in CODES)
    c = TABLE.get(code)
    if c is None or c.max_major is None:
        return two_decimal_max
    return c.max_major * 100


_ALIASES: dict[str, str] = {a.upper(): c.code for c in _TABLE for a in c.aliases}
_UNSUPPORTED_ALIASES: dict[str, str] = {a.upper(): code for code, al in UNSUPPORTED.items() for a in al}


def from_alias(word: str | None) -> str | None:
    """寫法 → 支援的幣別代碼；不認得 → None。"""
    return _ALIASES.get(word.strip().upper()) if word else None


def unsupported_alias(word: str | None) -> str | None:
    """寫法 → 已知不支援的幣別代碼；不是 → None。"""
    return _UNSUPPORTED_ALIASES.get(word.strip().upper()) if word else None


# ---- 顯示（§5.2：零小數不顯示小數、≥1,000 千分位；只用於顯示，不用於解析）----

def format_amount(code: str | None, minor: int) -> str:
    """金額數字（不含代碼）：TWD 1234.5 → "1,234.50"；JPY 120000（=1,200）→ "1,200"。
    零小數幣別遇到不是 100 倍數的值（不該發生）照實顯示兩位小數，不默默捨入。"""
    sign = "-" if minor < 0 else ""
    minor = abs(minor)
    major, cents = divmod(minor, 100)
    if unit(code) == 100 and cents == 0:
        return f"{sign}{major:,}"
    return f"{sign}{major:,}.{cents:02d}"


def format_money(code: str, minor: int) -> str:
    """「JPY 1,200」「TWD 1,234.50」。"""
    return f"{code} {format_amount(code, minor)}"


# ---- 規則辨識用（text_parser、還款、改帳；§5.5）----

def _alias_rx(words) -> str:
    return "|".join(re.escape(w) for w in sorted(set(words), key=len, reverse=True))


ALL_ALIASES: tuple[str, ...] = tuple(sorted({a for c in _TABLE for a in c.aliases}
                                            | {a for al in UNSUPPORTED.values() for a in al}, key=len, reverse=True))
# 所有幣別寫法（支援＋已知不支援）的 regex 片段，長的先比（「NT$」先於「NT」、「新台幣」先於「台幣」）
ALIAS_RX: str = _alias_rx(ALL_ALIASES)
SUPPORTED_ALIAS_RX: str = _alias_rx(a for c in _TABLE for a in c.aliases)


def is_latin(word: str) -> bool:
    """寫法含英文字母（RM、USD、NT$、Rp…）：要跟金額連在一起或自成一個詞才算幣別（不然可能是名字的一部分）。"""
    return any(ch.isascii() and ch.isalpha() for ch in word)


def label(code: str) -> str:
    """按鈕／下拉選單用：「JPY 日圓」。"""
    return f"{code} {name(code)}"
