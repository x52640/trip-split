"""兆豐銀行現鈔牌價（幣別表裡有兆豐代碼的幣別）。只供查詢顯示與結算的最後一順位，**絕不自動設定結算匯率**。

台銀網站擋程式讀取（challenge 頁），不抓、也不做任何繞過；改用兆豐自己網頁載入的 JSON。
這不是公開 API：格式不同、數字不合理就略過那一幣，不猜數字（一個有效的都沒有 → RateError）。
牌價意義：1 外幣 = ? TWD；cash.bid＝銀行買入你的外幣現鈔，cash.ask＝銀行賣出外幣現鈔。TWD 不在清單，固定 1。
批次（§5.3.1、D12）：FxClient 每次真正向兆豐查詢成功產生一個 batch id，命中快取沿用；交叉匯率兩端必須同一批。
"""

from __future__ import annotations

import logging
import re
import time
import uuid
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from fractions import Fraction

import httpx

from . import currency as cur

log = logging.getLogger(__name__)

MEGA_URL = ("https://www.megabank.com.tw/api/client/ExchangeRate/GetRateData"
            "?sc_lang=zh-TW&sc_site=bank-zh-tw&dic_lang=zh-TW")
CACHE_SEC = 10 * 60
TIMEOUT_SEC = 8
UNAVAILABLE = "現在查不到兆豐匯率，晚點再試 🙏"
# 兆豐合理範圍改讀幣別表（currency.Currency.mega_range）；code → (下限, 上限)
RANGES = {c.code: c.mega_range for c in cur.TABLE.values() if c.mega_code and c.mega_range}
_NUM = re.compile(r"^\d+(\.\d+)?$")


class RateError(ValueError):
    pass


@dataclass(frozen=True)
class Quote:
    code: str
    cash_buy: Decimal      # 銀行買入（你拿外幣換台幣）
    cash_sell: Decimal     # 銀行賣出（你拿台幣換外幣）
    quoted_at: str         # "YYYY-MM-DD HH:MM"（台北時間）


def _num(value) -> Decimal | None:
    text = str(value if value is not None else "").strip()
    if not _NUM.match(text):
        return None
    try:
        n = Decimal(text)
    except InvalidOperation:
        return None
    return n if n > 0 else None


def _row(rows: list, code: str) -> Quote:
    mega = cur.TABLE[code].mega_code
    row = next((r for r in rows if isinstance(r, dict) and str(r.get("currKey", "")).split("|")[0] == mega), None)
    if row is None:
        raise RateError(f"找不到 {code}")
    cash = row.get("cash") if isinstance(row.get("cash"), dict) else {}
    buy, sell = _num(cash.get("bid")), _num(cash.get("ask"))
    if buy is None or sell is None:
        raise RateError(f"{code} 現鈔買入／賣出不是正數")
    if not in_range(code, buy, sell):
        raise RateError(f"{code} 牌價不合理：{buy}／{sell}")
    m = re.match(r"^(\d{4})(\d{2})(\d{2})(\d{2})(\d{2})", str(row.get("update", "")))
    if not m:
        raise RateError(f"{code} 沒有掛牌時間")
    return Quote(code, buy, sell, f"{m[1]}-{m[2]}-{m[3]} {m[4]}:{m[5]}")


def in_range(code: str, buy: Decimal, sell: Decimal) -> bool:
    """幣別表的兆豐合理範圍內、而且買入 ≤ 賣出（只用來發現格式變動）。"""
    lo, hi = RANGES.get(code) or (None, None)
    return lo is not None and lo <= buy <= hi and lo <= sell <= hi and buy <= sell


def parse(body) -> dict[str, Quote]:
    """逐幣檢查（兆豐代碼、合理範圍、買入 ≤ 賣出），壞的那一幣略過；一個有效的都沒有 → RateError（§5.1）。"""
    if not isinstance(body, dict) or not isinstance(body.get("rates"), list):
        raise RateError("兆豐回應格式不同")
    out = {}
    for code in RANGES:
        try:
            out[code] = _row(body["rates"], code)
        except RateError:
            pass
    if not out:
        raise RateError("兆豐回應沒有任何有效的現鈔牌價")
    return out


@dataclass(frozen=True)
class StoredQuote:
    """一幣的牌價＋查到的時間（UTC ISO）＋批次 id（同一次向兆豐查詢的同一批）。"""
    quote: Quote
    fetched_at: str
    batch: str = ""


Board = dict[str, StoredQuote]


def sides(board: Board | None, a: str, b: str) -> tuple[tuple[Decimal, Decimal], tuple[Decimal, Decimal]] | None:
    """(buy, sell) of a、b（1 單位 = ? TWD）；TWD 固定 (1, 1)。缺一端、或兩端都不是 TWD 卻不同批（D12）→ None。"""
    one = (Decimal(1), Decimal(1))
    board = board or {}
    qa, qb = board.get(a), board.get(b)
    if (a != "TWD" and qa is None) or (b != "TWD" and qb is None):
        return None
    if a != "TWD" and b != "TWD" and qa.batch != qb.batch:
        return None
    end = lambda c, q: one if c == "TWD" else (q.quote.cash_buy, q.quote.cash_sell)   # noqa: E731
    return end(a, qa), end(b, qb)


def band(board: Board | None, a: str, b: str) -> tuple[Fraction, Fraction] | None:
    """合理區間（§5.3.3、§5.7）：1 a = ? b 在 [buy(a)／sell(b) × 0.7, sell(a)／buy(b) × 1.3]（含端點）；
    用分數精確計算（Decimal 除法會先捨入）。沒有參考值 → None。"""
    s = sides(board, a, b)
    if s is None:
        return None
    (buy_a, sell_a), (buy_b, sell_b) = (tuple(Fraction(x) for x in side) for side in s)
    return buy_a / sell_b * Fraction(7, 10), sell_a / buy_b * Fraction(13, 10)


def _fmt(n: Decimal) -> str:
    return format(n.normalize(), "f")


def rate_example(base: str) -> str:
    """設定匯率的範例（幣別一定 ≠ 結算幣別 base）。"""
    if base == "TWD":
        return "匯率 JPY 0.21（1 JPY = 0.21 TWD）"
    ex = "JPY" if base != "JPY" else "USD"
    return f"匯率 {ex} 數字（1 {ex} = ? {base}）"


def format_quote(board: Board | None, items: list[tuple[str, object]], base: str,
                 empty: str | None = None) -> str:
    """「匯率」回覆：items＝[(幣別, 目前會選到的 RateSource／None／還沒有匯率時的說明文字)]；board=None 表示這次查不到。結算匯率只顯示、不改。"""
    if not items:
        lines = [UNAVAILABLE] if board is None else []
        lines.append(empty or f"目前沒有外幣帳；記了外幣帳後，管理員可以設定匯率，例：{rate_example(base)}")
        return "\n".join(lines)
    lines = []
    # 沒有兆豐牌價的幣別結算經美金 → 列美金的牌價
    shown = [c for c in dict.fromkeys(["USD" if cur.no_mega(c) else c for c, _ in items] + [base]) if c != "TWD"]
    if board:
        quotes = [board[c].quote for c in shown if c in board]
        if quotes:
            lines.append(f"💱 兆豐銀行現鈔牌價（{quotes[0].quoted_at}）")
            lines += [f"1 {q.code}：銀行買入 {_fmt(q.cash_buy)}｜銀行賣出 {_fmt(q.cash_sell)}" for q in quotes]
            lines += ["・用台幣換外幣看「賣出」；外幣換回台幣看「買入」",
                      "・台銀網站不開放程式讀取，這裡用兆豐；數字與台銀不同"]
        missing = [c for c in shown if c not in board]
        if missing:
            lines.append(f"兆豐這次沒有 {'、'.join(missing)} 的牌價")
    else:
        lines.append(UNAVAILABLE)
    for code, src in items:
        if src is None:
            lines.append(f"目前結算匯率：{code} 未設定（管理員：匯率 {code} 數字，1 {code} = ? {base}）")
        elif isinstance(src, str):
            lines.append(f"目前結算匯率：{src}")
        else:
            lines.append(f"目前結算匯率：{src.label.removeprefix('匯率 ')}")
    return "\n".join(lines)


class FxClient:
    def __init__(self, transport: httpx.AsyncBaseTransport | None = None):
        self._client = httpx.AsyncClient(transport=transport, follow_redirects=False,
                                         headers={"accept": "application/json", "User-Agent": "line-bot-fx"})
        self._cache: tuple[float, dict[str, Quote], str] | None = None

    async def aclose(self) -> None:
        await self._client.aclose()

    async def quotes(self, timeout: float) -> dict[str, Quote] | None:
        got = await self.fetch(timeout)
        return got[0] if got else None

    async def fetch(self, timeout: float) -> tuple[dict[str, Quote], str] | None:
        """(牌價, 批次 id)。快取 10 分鐘（命中沿用同一個批次 id）；任何失敗回 None（不快取失敗）。"""
        if self._cache and self._cache[0] > time.monotonic():
            return self._cache[1], self._cache[2]
        try:
            resp = await self._client.get(MEGA_URL, timeout=max(min(timeout, TIMEOUT_SEC), 0.5))
            resp.raise_for_status()
            result = parse(resp.json())
        except (httpx.HTTPError, ValueError) as exc:     # RateError 與 JSON 錯誤都是 ValueError
            log.warning("兆豐匯率查詢失敗：%s %s", type(exc).__name__, str(exc)[:100])
            return None
        batch = uuid.uuid4().hex
        self._cache = (time.monotonic() + CACHE_SEC, result, batch)
        return result, batch


# ---- 最近一次查到的牌價（fx_live_quotes；2026-12-10）----
# bot 每次查兆豐成功就存一份（覆蓋）；網頁帳本不連網，結算查不到時也退用它。只是快取，不是結算匯率設定。

def board_of(quotes: dict[str, Quote], fetched_at: str, batch: str) -> Board:
    return {c: StoredQuote(q, fetched_at, batch) for c, q in quotes.items()}


def save_quotes(conn, quotes: dict[str, Quote], fetched_at: str, batch: str | None = None) -> None:
    """呼叫端持有交易。batch＝兆豐同一次查詢的批次 id（沒給 → 用 fetched_at：同一次存的各幣別同一批）。"""
    for code, q in quotes.items():
        conn.execute(
            "INSERT INTO fx_live_quotes (code, cash_buy, cash_sell, quoted_at, fetched_at, batch) "
            "VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(code) DO UPDATE SET cash_buy=excluded.cash_buy, cash_sell=excluded.cash_sell, "
            "quoted_at=excluded.quoted_at, fetched_at=excluded.fetched_at, batch=excluded.batch",
            (code, str(q.cash_buy), str(q.cash_sell), q.quoted_at, fetched_at, batch or fetched_at))


def _stored(row) -> StoredQuote | None:
    buy, sell = _num(row["cash_buy"]), _num(row["cash_sell"])
    if buy is None or sell is None or not in_range(row["code"], buy, sell):
        return None
    return StoredQuote(Quote(row["code"], buy, sell, row["quoted_at"]), row["fetched_at"],
                       row["batch"] or row["fetched_at"])


def stored_board(conn) -> Board:
    """最近一次查到的各幣牌價（資料不合理的那一幣略過）。"""
    out = {}
    for row in conn.execute("SELECT * FROM fx_live_quotes"):
        if (q := _stored(row)) is not None:
            out[row["code"]] = q
    return out


def last_quote(conn, code: str = "MYR") -> StoredQuote | None:
    """最近一次查到的牌價；沒有或資料不合理 → None。"""
    row = conn.execute("SELECT * FROM fx_live_quotes WHERE code=?", (code,)).fetchone()
    return _stored(row) if row is not None else None
