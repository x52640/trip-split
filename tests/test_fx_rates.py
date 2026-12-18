"""兆豐現鈔牌價：解析、快取、失敗、不合理數字、不自動設定結算匯率、意圖路由。"""

from __future__ import annotations

import asyncio
from decimal import Decimal

import httpx
import pytest

from app import fx_rates
from app.fx_rates import FxClient, RateError, format_quote, parse

from .conftest import ADMIN, intent


def board(myr=("6.7400", "8.5150"), usd=("31.2000", "31.8700"), update="20261208110700"):
    rows = [{"currKey": "USD|1", "cash": {"bid": usd[0], "ask": usd[1]}, "spot": {}, "update": update},
            {"currKey": "MYR|14", "cash": {"bid": myr[0], "ask": myr[1]}, "spot": {"bid": "", "ask": ""},
             "update": update}]
    return {"updateTime": "2026/12/08 11:07", "rates": rows}


def test_parse_ok():
    q = parse(board())
    assert q["MYR"].cash_buy == Decimal("6.7400") and q["MYR"].cash_sell == Decimal("8.5150")
    assert q["MYR"].quoted_at == "2026-12-08 11:07" and q["USD"].cash_sell == Decimal("31.8700")
    assert "USD" not in parse(board(usd=("", "")))                 # USD 壞了不影響 MYR


BAD_MYR = [("", "8.5"), ("abc", "8.5"), ("-6.7", "8.5"), ("0", "8.5"), ("67.4", "85.1"), ("1.2", "8.5"),
           ("8.6", "8.5"), ("NaN", "8.5"), ("1e1", "8.5")]                    # 空、非數字、負、0、範圍、買>賣


@pytest.mark.parametrize("myr", BAD_MYR)
def test_parse_skips_bad_currency(myr):
    """多幣別 §5.1：逐幣檢查，壞的那一幣略過（MYR 壞、USD 好 → 回 USD，不再整份失敗）。"""
    q = parse(board(myr=myr))
    assert "MYR" not in q and q["USD"].cash_sell == Decimal("31.8700")


@pytest.mark.parametrize("body", [
    None, {}, {"rates": "x"}, {"rates": []}, board(update="bad"),
    *[board(myr=m, usd=m) for m in BAD_MYR],                                 # 沒有任何有效幣別
])
def test_parse_rejects(body):
    with pytest.raises(RateError):
        parse(body)


def test_parse_other_currencies_from_table():
    rows = [{"currKey": "JPY|7", "cash": {"bid": "0.1950", "ask": "0.2077"}, "update": "20261208110700"},
            {"currKey": "KRW|12", "cash": {"bid": "0.0228", "ask": "0.0264"}, "update": "20261208110700"},
            {"currKey": "THB|9", "cash": {"bid": "0.85", "ask": "50"}, "update": "20261208110700"}]   # THB 不合理
    q = parse({"rates": rows})
    assert set(q) == {"JPY", "KRW"} and q["KRW"].cash_sell == Decimal("0.0264")   # 4 位小數原樣（D5）


def test_format():
    q = parse(board())
    live = fx_rates.board_of(q, "2026-12-08T03:10:00.000Z", "b1")
    text = format_quote(live, [("MYR", None)], "TWD")
    assert text.splitlines() == [
        "💱 兆豐銀行現鈔牌價（2026-12-08 11:07）",
        "1 MYR：銀行買入 6.74｜銀行賣出 8.515",
        "・用台幣換外幣看「賣出」；外幣換回台幣看「買入」",
        "・台銀網站不開放程式讀取，這裡用兆豐；數字與台銀不同",
        "目前結算匯率：MYR 未設定（管理員：匯率 MYR 數字，1 MYR = ? TWD）",
    ]
    assert format_quote(None, [], "TWD").startswith("現在查不到兆豐匯率，晚點再試 🙏\n目前沒有外幣帳")


def test_client_cache_failure_and_request():
    seen = []
    state = {"body": board(), "status": 200}

    def handler(req):
        seen.append(req)
        return httpx.Response(state["status"], json=state["body"])

    async def go():
        c = FxClient(transport=httpx.MockTransport(handler))
        try:
            a = await c.quotes(5)
            b = await c.quotes(5)                                       # 快取
            return a, b
        finally:
            await c.aclose()
    a, b = asyncio.run(go())
    assert a == b and len(seen) == 1
    req = seen[0]
    assert str(req.url) == fx_rates.MEGA_URL and req.headers["accept"] == "application/json"
    assert "bot.com.tw" not in str(req.url)
    for status, body in ((503, board()), (200, {"rates": []}), (200, board(myr=("99", "99"), usd=("99", "99")))):
        state.update(status=status, body=body)
        seen.clear()
        assert asyncio.run(go())[0] is None                             # 失敗不快取、回 None


@pytest.fixture
def ready(bot):
    bot.setup_roster()
    bot.n = 100
    return bot


def test_fx_command_live_and_never_sets_rate(ready, fake_fx):
    fake_fx.body = board()
    out = ready.send("匯率")
    assert out.startswith("💱 兆豐銀行現鈔牌價（2026-12-08 11:07）")
    assert "目前結算匯率：兆豐現鈔賣出 1 MYR = 8.515 TWD（2026-12-08 11:07 牌價，" in out   # §5.3.4：目前會選到的
    assert ready.rows("SELECT MAX(num) FROM fx_rates_set WHERE code='MYR' AND base='TWD'")[0][0] is None    # 絕不自動設定
    assert not ready.rows("SELECT 1 FROM audit_log WHERE action='fx'")
    ready.send("匯率 8.52", user=ADMIN)
    assert "目前結算匯率：1 MYR = 8.52 TWD" in ready.send("匯率")
    assert len(fake_fx.requests) == 1                                 # 第二次走快取


def test_fx_command_failure_polite(ready, fake_fx):
    assert ready.send("匯率").startswith("現在查不到兆豐匯率")


def test_fx_intent_routing(ready, fake_fx, fake_extractor):
    fake_fx.body = board()
    fake_extractor.text_results = [intent("fx_quote")]
    out = ready.send("台銀查一下目前匯率")
    assert "1 MYR：銀行買入 6.74｜銀行賣出 8.515" in out
    assert ready.rows("SELECT MAX(num) FROM fx_rates_set WHERE code='MYR' AND base='TWD'")[0][0] is None
    fake_extractor.text_results = [intent("fx_quote")]
    assert "💱" in ready.send("現在匯率多少", user="Ustranger")          # 未登記也可查（唯讀）
