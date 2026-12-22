"""FX-01 換匯經美金換算：沒有 (code, T) 的管理員匯率與換匯收據時，用換匯收據 (code, USD) × (USD, T) 串出匯率，
排在兆豐 (code, T) 之前。"""

from __future__ import annotations

import dataclasses
from decimal import Decimal
from fractions import Fraction

import pytest

from app import fx_rates, ledger
from app import fx_receipt as fr
from app.commands import settle_fx
from app.extractor import parse_fx_result
from app.fx_rates import Quote
from app.settle import num_text

from .conftest import ADMIN, GROUP
from .test_fx_receipt import fxr
from .test_multi_currency_b import add, gs, put_quote, send_receipt, store_quotes

PHP_USD = Fraction(10000 + 20000, 570000 + 1150000)        # 兩張收據：USD 100 ↔ PHP 5,700、USD 200 ↔ PHP 11,500


@pytest.fixture
def ready(bot):
    bot.setup_roster()
    bot.n = 100
    return bot


def php_receipts(bot, excluded: int = 0) -> None:
    put_quote(bot, "PHP", 570000, "USD", 10000, excluded)
    put_quote(bot, "PHP", 1150000, "USD", 20000, excluded)


def set_pair(bot, code: str, base: str, num: str, den: str = "1") -> None:
    with bot.db() as conn:
        conn.execute("BEGIN")
        ledger.set_rate_pair(conn, GROUP, code, base, num, den, "Uadmin")
        conn.execute("COMMIT")


def live_board(**quotes: tuple[str, str]) -> fx_rates.Board:
    return {c: fx_rates.StoredQuote(Quote(c, Decimal(b), Decimal(s), "2026-12-21 09:30"),
                                    "2026-12-21T01:35:00.000Z", "live")
            for c, (b, s) in quotes.items()}


def pick(bot, code="PHP", base="TWD", live=None, group_base=None):
    with bot.db() as conn:
        return settle_fx.choose_rate(conn, GROUP, code, base, live, group_base=group_base)


# ---- 優先序四層 ----

def test_admin_pair_beats_bridge(ready):
    php_receipts(ready)
    store_quotes(ready, {"USD": ("31.2", "31.87"), "PHP": ("0.49", "0.6")})
    set_pair(ready, "PHP", "TWD", "0.55")
    src = pick(ready)
    assert src.kind == "admin" and src.fraction == Fraction("0.55")


def test_direct_receipts_beat_bridge(ready):
    php_receipts(ready)
    store_quotes(ready, {"USD": ("31.2", "31.87"), "PHP": ("0.49", "0.6")})
    put_quote(ready, "PHP", 100000, "TWD", 54000)                          # PHP 1,000 ↔ TWD 540
    src = pick(ready)
    assert src.kind == "receipts" and src.fraction == Fraction(54000, 100000)


def test_bridge_beats_mega_local(ready):
    php_receipts(ready)
    store_quotes(ready, {"USD": ("31.2", "31.87"), "PHP": ("0.49", "0.6")})
    src = pick(ready)
    assert src.kind == "usd" and (src.code, src.base) == ("PHP", "TWD")
    assert src.fraction == PHP_USD * Fraction("31.87")                    # 精確相乘，不先捨入
    assert src.label.startswith(f"經美金換算 1 PHP = {num_text(PHP_USD * Fraction('31.87'))} TWD"
                                f"（換匯收據 2 張 1 PHP = 0.0174419 USD × 兆豐現鈔賣出 1 USD = 31.87 TWD（")
    assert src.note.startswith("要固定用這個匯率，請管理員打：匯率 PHP 0.555872")


def test_no_usd_receipt_uses_mega_local(ready):
    store_quotes(ready, {"USD": ("31.2", "31.87"), "PHP": ("0.49", "0.6")})
    src = pick(ready)
    assert src.kind == "live" and src.fraction == Fraction("0.6")


# ---- 美金段三種來源 ----

def test_usd_leg_admin(ready):
    php_receipts(ready)
    set_pair(ready, "USD", "TWD", "1", "0.032")                          # 管理員打「匯率 1 TWD = 0.032 USD」
    src = pick(ready)
    assert src.kind == "usd" and src.fraction == PHP_USD / Fraction("0.032")
    # 管理員反向輸入（1 TWD = 0.032 USD）：乘號後面照實際相乘的方向寫 1 USD = 31.25 TWD
    assert "× 1 USD = 31.25 TWD（管理員設定））" in src.label and "0.032" not in src.label


def test_usd_leg_receipts(ready):
    php_receipts(ready)
    put_quote(ready, "TWD", 3160000, "USD", 100000)                       # USD 1,000 ↔ TWD 31,600
    store_quotes(ready, {"USD": ("31.2", "31.87")})                       # 收據優先於兆豐
    src = pick(ready)
    assert src.kind == "usd" and src.fraction == PHP_USD * Fraction("31.6")
    assert "× 換匯收據加權平均（1 張）1 USD = 31.6 TWD）" in src.label


def test_usd_leg_live_then_stored(ready):
    php_receipts(ready)
    store_quotes(ready, {"USD": ("31.2", "31.87")})
    src = pick(ready, live=live_board(USD=("31.3", "31.9")))              # 這次查到的優先
    assert src.kind == "usd" and src.fraction == PHP_USD * Fraction("31.9")
    src = pick(ready, live=live_board(JPY=("0.19", "0.2")))               # 這次沒查到 USD → 最近一次存的
    assert src.fraction == PHP_USD * Fraction("31.87")


def test_usd_leg_missing_falls_to_mega_local(ready):
    php_receipts(ready)
    store_quotes(ready, {"PHP": ("0.49", "0.6")})                         # 兆豐沒有 USD
    src = pick(ready)
    assert src.kind == "live" and src.fraction == Fraction("0.6")
    store_quotes(ready, {"JPY": ("0.19", "0.2")}, batch="b2")             # PHP、USD 都沒有 → 選不到
    with ready.db() as conn:
        assert settle_fx.choose_rate(conn, GROUP, "PHP", "JPY") is None


# ---- 不經美金的情況 ----

def test_usd_ends_not_bridged(ready):
    php_receipts(ready)
    assert pick(ready, "USD", "TWD") is None                              # code＝USD：沒有 (USD, TWD) 就是沒有
    src = pick(ready, "PHP", "USD")                                       # T＝USD：本來就是直接收據
    assert src.kind == "receipts" and src.fraction == PHP_USD


def test_excluded_receipts_not_bridged(ready):
    php_receipts(ready, excluded=1)
    store_quotes(ready, {"USD": ("31.2", "31.87"), "PHP": ("0.49", "0.6")})
    assert pick(ready).kind == "live"


def test_other_target_note_and_low_precision(ready):
    php_receipts(ready)
    src = pick(ready, base="VND", group_base="TWD",
               live=live_board(USD=("31.2", "31.87"), VND=("0.0011", "0.0013")))
    assert src.kind == "usd" and src.fraction == PHP_USD * Fraction("31.87") / Fraction("0.0013")
    assert src.note.startswith(settle_fx.FIX_OTHER.format(base="VND"))
    assert "⚠ VND 牌價精度低" in src.note
    assert "精度低" not in pick(ready, base="TWD", live=live_board(USD=("31.2", "31.87"))).note


# ---- 結算整合 ----

def test_settle_merges_via_usd(ready, settings):
    add(ready, "PHP", 1234567, "Remus", ["Remus", "阿明", "小王"])
    add(ready, "PHP", 99999, "阿明", ["Remus", "阿明"])
    add(ready, "TWD", 50000, "小王", ["Remus", "阿傑"])
    php_receipts(ready)
    store_quotes(ready, {"USD": ("31.2", "31.87"), "PHP": ("0.49", "0.6")})
    s = gs(ready, settings)
    with ready.db() as conn:
        exps = ledger.settle_expenses(conn, GROUP)
        derivs, pending, rates, base, note, _, missing = settle_fx.compute(conn, s, GROUP, exps)
    assert base == "TWD" and note is None and not missing
    assert rates["PHP"].kind == "usd" and "經美金換算" in rates["PHP"].label
    (d,) = derivs
    assert d.currency == "TWD" and sum(d.balances.values()) == 0 and any(d.balances.values())


# ---- 收據回覆文字 ----

BRIDGE = "沒有 PHP↔TWD 的收據、管理員也沒設 PHP 匯率時，結算會用這張經美金換算成 TWD"


def test_receipt_reply_mentions_bridge():
    c = fr.compute(parse_fx_result(fxr(frm="USD", fa="100", to="PHP", ta="5700")))
    out = fr.format_calc(c, None, base="TWD", usd_leg=True)
    assert BRIDGE in out and "目前結算用不到" not in out
    assert "經美金" not in fr.format_calc(c, None, base="TWD")             # 美金段選不到 → 不說會經美金
    assert "經美金" not in fr.format_calc(c, None, base="USD", usd_leg=True)   # 含結算幣別 → 照舊給按鈕說明
    assert "經美金" not in fr.format_calc(c, None, base="PHP", usd_leg=True)
    assert "經美金" not in fr.format_calc(dataclasses.replace(c, excluded=True, reason="x"), None, base="TWD",
                                          usd_leg=True)
    printed = fr.compute(parse_fx_result(fxr(frm="USD", fa=None, to="PHP", ta=None, rate="57",
                                             direction="to_per_from")))
    assert printed.cur1_minor is None and "經美金" not in fr.format_calc(printed, None, base="TWD", usd_leg=True)
    other = fr.compute(parse_fx_result(fxr(frm="JPY", fa="10000", to="PHP", ta="3800")))
    assert "這張的幣別對不含結算幣別 TWD，目前結算用不到" in fr.format_calc(other, None, base="TWD", usd_leg=True)


def test_average_text_mentions_bridge(ready):
    php_receipts(ready)
    put_quote(ready, "JPY", 1000000, "PHP", 380000)
    with ready.db() as conn:
        text = fr.average_text(conn, GROUP, "TWD", usd_leg=True)
        no_leg = fr.average_text(conn, GROUP, "TWD")
        usd = fr.average_text(conn, GROUP, "USD", usd_leg=True)
    assert "沒有 PHP↔TWD 的收據、管理員也沒設 PHP 匯率時，結算會用這一對經美金換算成 TWD" in text
    assert "這一對不含結算幣別 TWD，結算成 TWD 用不到" in text                 # JPY↔PHP 照舊
    assert "經美金" not in usd and "經美金" not in no_leg


# ---- 端到端：回覆前先確認美金段選得到（Codex r1）----

def test_average_cmd_checks_usd_leg(ready):
    php_receipts(ready)
    assert "經美金" not in ready.send("匯率 平均")                       # 沒有任何 USD→TWD 匯率
    store_quotes(ready, {"USD": ("31.2", "31.87")})
    assert "結算會用這一對經美金換算成 TWD" in ready.send("匯率 平均")


def test_receipt_flow_checks_usd_leg(ready, fake_extractor, fake_fx):
    fake_fx.body = {"rates": [{"currKey": "USD|1", "cash": {"bid": "31.2", "ask": "31.87"}, "update": "20261221093000"},
                              {"currKey": "PHP|1", "cash": {"bid": "0.49", "ask": "0.6"}, "update": "20261221093000"}]}
    out = send_receipt(ready, fake_extractor, "900", fxr(frm="USD", fa="100", to="PHP", ta="5700"), user=ADMIN)
    assert BRIDGE in out
