"""FX-02 結算卡〔固定 X 匯率〕：合併結算用的匯率不是管理員設的（兆豐牌價／換匯收據平均／經美金換算），而且這次的 T＝群組的 B
→ 結算卡（完整、明細、精簡）第一張的 footer 給按鈕；按下去走現有 set_fx_button → store_rate。"""

from __future__ import annotations

import dataclasses
from fractions import Fraction
from urllib.parse import parse_qsl

import pytest

from app import card_samples, flex, ledger
from app.commands import settle_fx
from app.context import Ctx
from app.settle import derive

from .conftest import ADMIN, GROUP
from .test_compact_cards import SIX, _exps, _fits, _group
from .test_flex import texts
from .test_fx_usd_bridge import php_receipts, set_pair
from .test_multi_currency_b import _walk, add, flex_on, gs, last_result, put_quote, store_quotes, tap


@pytest.fixture
def settings(settings):
    """同 test_compact_cards：6 人以上、有網頁帳本（精簡卡要用）；4 人的群組照舊是完整卡。"""
    return dataclasses.replace(settings, settle_flex=True, max_split=12, expected_member_count=12,
                               liff_ledger_id="2001234567-Ledger01", line_login_channel_id="1234567890")


@pytest.fixture
def ready(bot):
    _group(bot, SIX[:4])                       # 4 人（Remus、阿明、小王、阿傑），名單已確認
    bot.n = 100
    return bot


def ctx(user="Uuser1"):
    return Ctx(group_id=GROUP, event_id="x", user_id=user, text="結算", event_at="2027-01-09T00:00:00Z")


def fx_nodes(msg) -> list[dict]:
    return [n for n in _walk(msg) if n.get("type") == "button" and n["action"].get("type") == "postback"
            and n["action"]["data"].startswith("cmd=fx_set&")]


def run(bot, settings, target=None, detail=False, **kw):
    s = dataclasses.replace(gs(bot, settings), settle_flex=True, **kw)
    with bot.db() as conn:
        reply = settle_fx.settle(conn, s, ctx(), target, detail)
        exps = ledger.settle_expenses(conn, GROUP)
        rates = settle_fx.compute(conn, s, GROUP, exps, target)[2]
    return reply, rates


def receipts(bot):
    add(bot, "MYR", 10000, "Remus", ["Remus", "阿明"])
    put_quote(bot, "MYR", 100000, "TWD", 712345)                       # MYR 1,000 ↔ TWD 7,123.45


def live(bot):
    add(bot, "MYR", 10000, "Remus", ["Remus", "阿明"])
    store_quotes(bot, {"MYR": ("6.74", "7.123")})


def usd(bot):
    add(bot, "PHP", 123456, "Remus", ["Remus", "阿明"])
    php_receipts(bot)
    store_quotes(bot, {"USD": ("31.2", "31.87"), "PHP": ("0.49", "0.6")})


@pytest.mark.parametrize("make,code,kind", [(receipts, "MYR", "receipts"), (live, "MYR", "live"), (usd, "PHP", "usd")])
@pytest.mark.parametrize("detail", [False, True])
def test_non_admin_sources_get_button(ready, settings, make, code, kind, detail):
    make(ready)
    reply, rates = run(ready, settings, detail=detail)
    src = rates[code]
    assert src.kind == kind
    (msg,) = reply.messages[:1]
    (btn,) = fx_nodes(msg)
    first = msg["contents"] if msg["contents"]["type"] == "bubble" else msg["contents"]["contents"][0]
    assert btn in list(_walk(first["footer"]))                         # 第一張卡的 footer
    data = dict(parse_qsl(btn["action"]["data"]))
    assert (data["c"], data["b"]) == (code, "TWD")
    assert Fraction(int(data["n"]), int(data["d"])) == src.fraction    # 精確，不捨入
    text = st_num(src.fraction)
    assert btn["action"]["label"] == f"固定 {code} 匯率 {text}" and len(btn["action"]["label"]) <= 20
    assert btn["action"]["displayText"] == f"（固定匯率 1 {code} = {text} TWD）"
    assert "要固定" in "".join(texts(msg))                              # 原本的文字提示保留


def st_num(f):
    from app.settle import num_text
    return num_text(f)


def test_admin_rate_has_no_button(ready, settings):
    live(ready)
    set_pair(ready, "MYR", "TWD", "7")
    reply, rates = run(ready, settings)
    assert rates["MYR"].kind == "admin" and not fx_nodes(reply.messages[0])


def test_one_off_other_target_has_no_button(ready, settings):
    """T（結算 JPY）≠ B（TWD）：按鈕會存成 (X, TWD)，這次用不到 → 不給。"""
    add(ready, "MYR", 10000, "Remus", ["Remus", "阿明"])
    store_quotes(ready, {"MYR": ("6.74", "7.123"), "JPY": ("0.195", "0.2077")})
    reply, rates = run(ready, settings, "JPY")
    assert rates["MYR"].kind == "live" and rates["MYR"].base == "JPY"
    assert not fx_nodes(reply.messages[0])


def test_original_has_no_button(ready, settings):
    live(ready)
    add(ready, "TWD", 10000, "阿明", ["Remus", "阿明"])
    reply, rates = run(ready, settings, "original")
    assert rates is None and not fx_nodes(reply.messages[0])


def test_at_most_three_buttons(ready, settings):
    for code in ("JPY", "KRW", "MYR", "USD"):
        add(ready, code, 10000, "Remus", ["Remus", "阿明"])
    store_quotes(ready, {"JPY": ("0.195", "0.2077"), "KRW": ("0.021", "0.0245"), "MYR": ("6.74", "7.123"),
                         "USD": ("31.2", "31.87")})
    reply, rates = run(ready, settings)
    assert list(rates) == ["JPY", "KRW", "MYR", "USD"]
    assert [dict(parse_qsl(b["action"]["data"]))["c"] for b in fx_nodes(reply.messages[0])] == ["JPY", "KRW", "MYR"]


def test_admin_tap_fixes_rate_then_button_gone(ready, settings, monkeypatch):
    """端到端：結算 → 卡上的按鈕（送出時補上旅程記號）→ 非管理員按被擋 → 管理員按存成同一個值 → 再結算是管理員設定、沒按鈕。"""
    flex_on(ready, monkeypatch)
    usd(ready)
    ready.send("結算")
    msg = ready.line.replies[-1]["messages"][0]
    (btn,) = fx_nodes(msg)
    data = btn["action"]["data"]
    with ready.db() as conn:
        want = settle_fx.choose_rate(conn, GROUP, "PHP", "TWD").fraction
    assert tap(ready, data) == "只有管理員可以設定匯率"
    assert tap(ready, data, user=ADMIN).startswith("✅ 匯率設為 1 PHP = ")
    with ready.db() as conn:
        src = settle_fx.choose_rate(conn, GROUP, "PHP", "TWD")
    assert src.kind == "admin" and src.fraction == want
    ready.send("結算")
    assert last_result(ready)["rates"]["PHP"].endswith("（管理員設定）")
    assert not fx_nodes(ready.line.replies[-1]["messages"][0])


def test_long_number_drops_from_label():
    """按鈕字 20 字上限：放不下數字就只寫幣別，數字照樣在 displayText。"""
    b = flex.fx_fix_button("IDR", "TWD", "0.00198765432", "cmd=fx_set&c=IDR&b=TWD&n=1&d=2")
    assert b["action"]["label"] == "固定 IDR 匯率" and "0.00198765432" in b["action"]["displayText"]


def test_unpostable_fraction_has_no_button():
    from decimal import Decimal

    from app.settle import RateSource
    huge = RateSource(Decimal(10 ** 31 + 1), Decimal(3 * 10 ** 30), "x", kind="usd", code="PHP", base="TWD")
    ok = RateSource(Decimal("0.5"), Decimal(1), "y", kind="live", code="MYR", base="TWD")
    assert [dict(parse_qsl(b["action"]["data"]))["c"]
            for b in settle_fx.fix_buttons({"PHP": huge, "MYR": ok}, "TWD", "TWD")] == ["MYR"]


# ---- 精簡卡、大小限制 ----

@pytest.mark.parametrize("detail", [False, True])
def test_compact_card_has_button(bot, settings, detail):
    _group(bot, SIX)
    bot.send("晚餐 1200 全部分")                                         # MYR；B＝TWD
    put_quote(bot, "MYR", 100000, "TWD", 712345)                         # 收據存在 DB → 網頁算得出同一份 → 精簡卡
    reply, rates = run(bot, settings, detail=detail)
    msg = reply.messages[0]
    assert flex.LEDGER_OPEN_LABEL in str(msg) and "應負擔" not in texts(msg)
    assert len(fx_nodes(msg)) == 1
    _fits(msg)


@pytest.mark.parametrize("k", [5, 12])
def test_three_buttons_fit(k):
    derivs, pending = derive(_exps(k))
    names = card_samples.TWELVE if k == 12 else {i: f"人{i}" for i in range(1, 13)}
    for msg in (flex.settle_message(derivs, pending, names, ledger_url=card_samples.LEDGER_URL, group_size=k,
                                    report_url=card_samples.REPORT_URL, fx_buttons=card_samples.FX_FIX_SAMPLE),
                flex.detail_message(derivs, pending, names, {}, ledger_url=card_samples.LEDGER_URL, group_size=k,
                                    report_url=card_samples.REPORT_URL, fx_buttons=card_samples.FX_FIX_SAMPLE)):
        _fits(msg)
        assert len(fx_nodes(msg)) == 3


def test_button_on_first_bubble_of_carousel():
    """明細多頁（carousel）：按鈕在第一張（匯率說明的那張），不在最後一張（網頁帳本／報告按鈕那張）。"""
    from app.ledger import split_equal
    from app.settle import Exp
    exps = [Exp(i, "MYR", 1000 + i, 1 + i % 4, tuple(sorted(split_equal(1000 + i, [1, 2, 3, 4], 1 + i % 4))))
            for i in range(1, 31)]
    derivs, pending = derive(exps)
    msg = flex.detail_message(derivs, pending, {i: f"人{i}" for i in range(1, 5)}, {},
                              ledger_url=card_samples.LEDGER_URL, fx_buttons=card_samples.FX_FIX_SAMPLE[:1])
    bubbles = msg["contents"]["contents"]
    assert len(bubbles) > 1
    assert len(fx_nodes(bubbles[0])) == 1 and not fx_nodes(bubbles[-1])
