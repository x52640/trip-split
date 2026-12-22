"""換匯收據匯率（M4c）與「結算 台幣」匯率優先序。"""

from __future__ import annotations

from decimal import Decimal  # noqa: F401
from fractions import Fraction

import pytest

from app import flex
from app import fx_receipt as fr
from app.extractor import ExtractorError, parse_fx_result

from .conftest import ADMIN, image_at, intent, post_events
from .test_fx_rates import board


def fxr(is_ex=True, frm="TWD", fa="10000", to="MYR", ta="1180.00", rate=None, direction=None, fee=None,
        merchant="Max Money", confidence="high"):
    return {"is_exchange_receipt": is_ex, "from_currency": frm, "from_amount": fa, "to_currency": to,
            "to_amount": ta, "printed_rate": rate, "printed_rate_direction": direction, "fee": fee,
            "date": None, "merchant": merchant, "confidence": confidence}


def calc(**kw):
    return fr.compute(parse_fx_result(fxr(**kw)))


# ---- 純計算 ----

def test_amounts_give_effective_rate():
    c = calc()                                                          # 不分方向存：cur1 MYR < cur2 TWD；不捨入（D5）
    assert c.rate == Fraction(1000000, 118000) and (c.cur1, c.cur1_minor, c.cur2, c.cur2_minor, c.paid) == \
        ("MYR", 118000, "TWD", 1000000, "TWD")
    back = calc(frm="MYR", fa="100", to="TWD", ta="720")              # 令吉換回台幣
    assert back.rate == Fraction(72, 10) and back.paid == "MYR"
    assert calc(frm="rm", fa="100", to="ntd", ta="720").rate == Fraction(72, 10)   # 別名


@pytest.mark.parametrize("rate,direction,expect", [
    ("8.47", "TWD_per_MYR", Fraction("8.47")), ("0.118", "MYR_per_TWD", 1 / Fraction("0.118")),
    ("11.80", "MYR_per_100TWD", 100 / Fraction("11.80")),                  # 舊的三個值照舊對應
    ("0.118", "to_per_from", 1 / Fraction("0.118")), ("8.47", "from_per_to", Fraction("8.47")),   # 付 TWD 收 MYR
    ("11.80", "to_per_100from", 100 / Fraction("11.80")),
])
def test_printed_rate_directions_when_no_amounts(rate, direction, expect):
    c = calc(fa=None, ta=None, rate=rate, direction=direction)
    assert c.rate == expect and c.cur1_minor is None
    assert "不列入加權平均" in fr.format_calc(c, None)


def test_fee_cross_check_warns_over_2pct():
    c = calc(rate="8.20", direction="TWD_per_MYR", fee="300")
    assert c.warning and "超過 2%" in c.warning
    assert calc(rate="8.47", direction="TWD_per_MYR").warning is None
    text = fr.format_calc(c, None)
    assert "（含手續費 300）" in text and "匯率 MYR 8.47458" in text


@pytest.mark.parametrize("kw,msg", [
    ({"is_ex": False}, "不是換匯收據"), ({"to": "MXN"}, "不支援 MXN"),               # USD 等支援幣別改成可用（§5.7）
    ({"fa": None, "ta": None}, "讀不到"), ({"fa": None, "ta": None, "rate": "8.4", "direction": "other"}, "讀不到"),
    ({"frm": "USD", "fa": "0.014", "to": "TWD", "ta": "0.44"}, "不是合法的金額"),      # 不捨入
    ({"frm": "TWD", "fa": "1000", "to": "JPY", "ta": "4800.5"}, "不是合法的金額"),     # 日圓沒有小數
    ({"to": "TWD"}, "兩邊都是 TWD"),
])
def test_unusable(kw, msg):
    out = calc(**kw)
    assert isinstance(out, str) and msg in out


def test_schema_rejects_bad_numbers():
    with pytest.raises(ExtractorError):
        parse_fx_result(fxr(fa="10,000"))
    with pytest.raises(ExtractorError):
        parse_fx_result(fxr(direction="sideways"))


# ---- 指令 ----

@pytest.fixture
def ready(bot):
    bot.setup_roster()
    bot.n = 100
    return bot


def send_receipt(bot, fake_extractor, mid, result, user="Uuser1", text="匯率"):
    post_events(bot.client, [image_at("I" + mid, mid, user=user)])
    bot.drain()
    fake_extractor.fx_results = [result]
    return bot.send(text, user=user, quoted=mid)


def confirm_last(bot) -> str:
    """管理員按最後一張「等確認」收據的〔確認這張〕（FX-03），回傳確認後的回覆。"""
    from .test_flex import buttons
    (b,) = buttons(bot.line.replies[-1]["messages"][0])
    assert b["action"]["data"].startswith("cmd=fx_ok&")
    return bot.press(b["action"]["data"], user=ADMIN)


def test_receipt_flow_average_duplicate_and_never_sets_rate(ready, fake_extractor, fake_fx):
    fake_fx.body = board()                                               # 合理性參考（§5.7）
    out = send_receipt(ready, fake_extractor, "700", fxr(), user=ADMIN)   # 管理員傳的直接生效（FX-03）
    assert out.startswith("💱 換匯收據：付 TWD 10,000.00 → 收 MYR 1,180.00｜Max Money")
    assert "實際匯率 1 MYR = 8.47458 TWD" in out and "管理員請按下面的按鈕或打：匯率 MYR 8.47458" in out
    assert "加權平均" in out
    send_receipt(ready, fake_extractor, "701", fxr(fa="5000", ta="600"), user="Uming", text="用這張的換匯")
    out = confirm_last(ready)                                            # 成員傳的：管理員確認後才算
    assert "目前 2 張收據加權平均：1 MYR = 8.42697 TWD" in out             # 15000 ÷ 1780（不捨入，顯示 6 位）
    fake_extractor.fx_results = [fxr()]
    out = ready.send("匯率", quoted="700")                                # 同一張再送：不重複列入
    assert "已經算過" in out
    assert ready.rows("SELECT count(*) FROM fx_quotes")[0][0] == 2
    assert "加權平均（2 張）" in ready.send("匯率 平均") and "15,000.00" in ready.send("匯率 平均")
    lst = ready.send("匯率 清單")
    assert "1. TWD 10,000.00 ↔ MYR 1,180.00" in lst and "2. TWD 5,000.00" in lst
    assert ready.rows("SELECT MAX(num) FROM fx_rates_set WHERE code='MYR' AND base='TWD'")[0][0] is None         # 絕不自動設定
    assert ready.rows("SELECT count(*) FROM expenses")[0][0] == 0         # 不是帳
    assert "只有送出這張收據的人或管理員" in ready.send("匯率 刪 2")
    assert "已刪除換匯收據 2" in ready.send("匯率 刪 2", user="Uming")
    assert "找不到換匯收據 9" in ready.send("匯率 刪 9", user=ADMIN)
    assert "只有管理員" in ready.send("匯率 8.4746", user="Uming")
    assert ready.rows("SELECT excluded, paid_code FROM fx_quotes WHERE quote_id=1")[0][:] == (0, "TWD")


def test_receipt_non_exchange_and_errors(ready, fake_extractor):
    assert "不是換匯收據" in send_receipt(ready, fake_extractor, "710", fxr(is_ex=False))
    fake_extractor.fx_results = [ExtractorError("timeout")]
    assert "逾時" in ready.send("匯率", quoted="710") or "稍後" in ready.line.texts()[-1]
    assert ready.rows("SELECT count(*) FROM fx_quotes")[0][0] == 0
    assert "找不到被引用的圖片" in ready.send("匯率", quoted="999")
    assert fake_extractor.calls == []                                    # 沒有走記帳讀圖


def test_unregistered_can_submit_quote(ready, fake_extractor):
    out = send_receipt(ready, fake_extractor, "720", fxr(), user="Ustranger")
    assert "8.47458" in out


# ---- 結算 台幣：匯率優先序 ----

def test_rate_tier_admin_then_receipts_then_mega(ready, fake_extractor, fake_fx):
    ready.send("晚餐 100 我跟阿明分")
    fake_fx.body = board()                                               # 兆豐賣出 8.5150
    out = ready.send("結算 台幣")
    assert "兆豐現鈔賣出 1 MYR = 8.515 TWD（2026-12-08 11:07 牌價，" in out
    assert "牌價每天變，要固定請管理員打：匯率 MYR 8.515" in out and "👉 阿明 → Remus 425.75" in out
    assert ready.rows("SELECT MAX(num) FROM fx_rates_set WHERE code='MYR' AND base='TWD'")[0][0] is None         # 不設成結算匯率
    assert tuple(ready.rows("SELECT cash_sell, quoted_at FROM fx_live_quotes WHERE code='MYR'")[0]) == \
        ("8.5150", "2026-12-08 11:07")                                   # 只存進牌價快取（網頁帳本用）
    send_receipt(ready, fake_extractor, "730", fxr(), user=ADMIN)
    out = ready.send("結算 台幣 明細")
    assert "換匯收據加權平均（1 張）1 MYR = 8.47458 TWD" in out and "兆豐" not in out
    requests = len(fake_fx.requests)
    ready.send("匯率 7", user=ADMIN)
    out = ready.send("結算 台幣")
    assert "匯率 1 MYR = 7 TWD（管理員設定）" in out and "👉 阿明 → Remus 350.00" in out
    assert len(fake_fx.requests) == requests                             # 有更高優先的匯率就不查兆豐


def test_rate_tier_mega_failure_asks_admin(ready, fake_fx):
    ready.send("晚餐 100 我跟阿明分")
    out = ready.send("結算 台幣")                    # 沒匯率、兆豐查不到、也沒有快取 → 原幣分開＋提示
    assert out.startswith("⚠ 台幣結算需要匯率（缺 MYR）：管理員 @我 匯率 MYR 數字") and "💰 結算（MYR，1 筆）" in out


def test_rate_label_in_flex_and_alt(ready, fake_fx, monkeypatch):
    from dataclasses import replace
    app_settings = ready.client.app_state.settings
    monkeypatch.setattr(ready.client.app_state.worker, "settings", replace(app_settings, settle_flex=True))
    ready.send("晚餐 100 我跟阿明分")
    fake_fx.body = board()
    out = ready.send("結算 台幣")
    assert out.startswith("結算（兆豐現鈔賣出 1 MYR = 8.515 TWD（2026-12-08 11:07 牌價，")   # altText（含查詢時間）
    msg = ready.line.replies[-1]["messages"][0]
    header = [c["text"] for c in msg["contents"]["header"]["contents"]]
    assert "兆豐現鈔賣出 1 MYR = 8.515 TWD（2026-12-08 11:07 牌價，" in header[1] and "查）" in header[1]
    assert "牌價每天變" in header[1]
    assert flex._size(msg) < flex.MAX_MESSAGE_BYTES


def test_settle_twd_intent_uses_tiers(ready, fake_extractor, fake_fx):
    ready.send("晚餐 100 我跟阿明分")
    fake_fx.body = board()
    fake_extractor.text_results = [intent("settle", settle_currency="TWD")]
    assert "兆豐現鈔賣出 1 MYR = 8.515 TWD" in ready.send("用台幣算我要給誰多少")
