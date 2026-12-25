"""UB-01 兆豐沒有牌價的幣別（印度盧比等）：能記帳、經美金結算（盧比 → 美金 → 台幣），不能當結算幣別。
金額都是手算的整數。"""

from __future__ import annotations

import dataclasses
import json
import re
import shutil
import subprocess
from fractions import Fraction
from pathlib import Path

import pytest

from app import currency, fx_rates, group_conf, ledger, report, setup
from app import fx_receipt as fr
from app import settle as st
from app.commands import settle_fx
from app.commands.liff_setup import settle_options
from app.extractor import parse_fx_result
from app.extractor.schemas import RECEIPT_CURRENCY_ENUM, SETTLE_CURRENCY_ENUM
from app.text_parser import foreign_currency
from app.worker.events import postback_command

from .conftest import ADMIN, GROUP, intent
from .test_choices_flex import choice_buttons
from .test_flex import texts
from .test_fx_receipt import fxr
from .test_fx_usd_bridge import live_board, pick, set_pair
from .test_multi_currency_b import (_walk, add, flex_on, gs, last_result, put_quote, send_receipt, set_group, snap,
                                    store_quotes, tap)
from .test_multi_items import item, multi

NO_MEGA = ("INR", "ZAR", "SEK", "NOK", "DKK", "AED", "TRY", "RUB")
ASK = ("INR 還沒有匯率，結算會換不成 TWD。請引用美金換印度盧比的換匯收據 @我 匯率，"
       "或打：@我 匯率 1 USD = 83 INR（管理員確認後生效）")
ONLY_ADMIN = "只有管理員可以設定匯率"
USD = {"USD": ("31.2", "31.87")}


@pytest.fixture(autouse=True)
def _legacy_trip(monkeypatch):
    """按鈕不帶旅程記號（同 test_multi_currency_b）。"""
    monkeypatch.setattr(group_conf, "new_trip_ref", lambda: group_conf.LEGACY_TRIP_REF)


@pytest.fixture
def ready(bot):
    bot.setup_roster()
    bot.n = 100
    set_group(bot, currency="TWD")
    return bot


def saved(bot) -> list[tuple]:
    return [tuple(r) for r in bot.rows("SELECT code, base, num, den FROM fx_rates_set ORDER BY code, base")]


def force_data(bot) -> str:
    (card,) = bot.line.replies[-1]["messages"]
    (data,) = [n["action"]["data"] for n in _walk(card) if n.get("type") == "button"]
    return data


# ---- §5.1 幣別表 ----

def test_table():
    assert tuple(c for c in currency.CODES if currency.no_mega(c)) == NO_MEGA
    assert currency.UNSUPPORTED == {} and not currency.no_mega("TWD") and not currency.no_mega("MXN")
    for c in NO_MEGA:
        cc = currency.get(c)
        assert cc.mega_code is None and cc.decimals == 2 and currency.max_minor(c) == currency.max_minor("USD")
        assert currency.from_alias(currency.typed(c)) == c and currency.usd_ok(c, Fraction(cc.usd_example))
        assert c not in fx_rates.RANGES and c in RECEIPT_CURRENCY_ENUM
    assert currency.typed("TRY") == "土耳其里拉" and currency.from_alias("try") is None and currency.typed("INR") == "INR"
    assert foreign_currency("午餐 500 盧比") is None


@pytest.mark.parametrize("text,code,minor", [("午餐 500 盧比 全部分", "INR", 50000), ("計程車 ₹120.5 全部分", "INR", 12050),
                                             ("烤肉 80 迪拉姆 全部分", "AED", 8000), ("茶 90 土耳其里拉 全部分", "TRY", 9000)])
def test_entry_recorded_directly(ready, text, code, minor):
    out = ready.send(text)
    assert out.startswith("✅ #1 ") and f"\n{code} " in out
    assert [tuple(r) for r in ready.rows("SELECT currency, amount_minor FROM expenses")] == [(code, minor)]


# ---- §5.1、§5.5-2 不能當結算幣別 ----

def test_settle_lists_exclude_no_mega(settings):
    options = {o["value"] for o in settle_options()}
    view = str(setup.settle_other_view()) + str(setup.settle_view("TWD", "INR"))
    for c in NO_MEGA:
        assert c not in group_conf.SETTLE_CURRENCIES and c not in options
        assert c in SETTLE_CURRENCY_ENUM                                       # 模型照實回報，由 settle 說明
        assert f" {c}" not in view and f"v={c}" not in view
        assert setup.parse({"postback": {"data": f"cmd=setup&step=settle_cur&v={c}"}}) is None
        assert postback_command({"postback": {"data": f"cmd=settle&cur={c}"}}) is None
    assert {"USD", "TWD", "PHP", "original"} <= options
    assert {"USD", "TWD", "PHP", "original"} <= set(group_conf.SETTLE_CURRENCIES)      # TWD 也沒有兆豐代碼，但能當結算幣別
    for group, want in (("TWD", "TWD"), ("JPY", "JPY"), ("original", None)):              # 「結算 盧比」→ 照群組設定
        assert settle_fx.target_code(dataclasses.replace(settings, settle_currency=group), "INR") == want
    s = dataclasses.replace(settings, settle_currency="INR")               # 不該有的值 → 當台幣
    assert settle_fx.base_currency(s) == settle_fx.target_code(s) == "TWD"
    assert group_conf.settle_label("INR") == "台幣合併（TWD）"


def test_group_setting_refuses(ready, settings):
    out = ready.send("結算幣別 盧比", user=ADMIN)
    assert "INR 沒有兆豐牌價，不能當結算幣別" in out and "印度盧比 INR" not in out
    assert ready.rows("SELECT settle_currency FROM group_settings")[0][0] == "TWD"
    set_group(ready, settle_currency="INR")
    with ready.db() as conn:
        assert group_conf.load(conn, GROUP, settings).settle_currency == "TWD"
        assert settle_fx.current_settings(conn, settings, GROUP).settle_currency == "TWD"


@pytest.mark.parametrize("cmd", ["結算 盧比", "盧比結算", "結算 INR 明細"])
def test_one_off_settle_falls_back_to_group_setting(ready, cmd):
    add(ready, "TWD", 60000, "Remus", ["Remus", "阿明"])
    out = ready.send(cmd)
    assert "INR 沒有兆豐牌價，不能當結算幣別，這次照群組設定結算" in out and "300.00" in out
    assert last_result(ready)["currency"] == "TWD"                          # 不是「原幣分開」


def test_one_off_settle_original_group_still_explains(ready, monkeypatch):
    set_group(ready, settle_currency="original")
    add(ready, "TWD", 60000, "Remus", ["Remus", "阿明"])
    assert "INR 沒有兆豐牌價，不能當結算幣別" in ready.send("結算 盧比")
    assert last_result(ready)["currency"] == "original"
    assert "不能當結算幣別" not in ready.send("結算 原幣")
    flex_on(ready, monkeypatch)                                             # 卡片灰字也看得到
    ready.send("結算 盧比")
    assert "INR 沒有兆豐牌價，不能當結算幣別" in "".join(texts(ready.line.replies[-1]["messages"][0]))


@pytest.mark.parametrize("group,want", [("TWD", "TWD"), ("original", "original")])
def test_spoken_settle_in_rupees_explains(ready, fake_extractor, group, want):
    """口語：指定的目標由模型判斷；回報 INR → 說明不能當結算幣別，沒指定（null）→ 不說。"""
    set_group(ready, settle_currency=group)
    add(ready, "TWD", 60000, "Remus", ["Remus", "阿明"])
    fake_extractor.text_results = [intent("settle", settle_currency="INR"), intent("settle")]
    assert "INR 沒有兆豐牌價，不能當結算幣別" in ready.send("可以幫我把帳全部換成印度盧比結算嗎")
    assert last_result(ready)["currency"] == want
    assert "不能當結算幣別" not in ready.send("幫我結算盧比的帳好嗎")


@pytest.mark.parametrize("cmd", ["改 #1 幣別 土耳其里拉", "改 #1 幣別 TRY"])
def test_edit_currency_to_lira(ready, cmd):
    """引用記帳卡與模型都給代碼 TRY；代碼不是別名（英文 try），但改帳要收。"""
    add(ready, "TWD", 60000, "Remus", ["Remus", "阿明"])
    ready.send(cmd)
    assert ready.rows("SELECT currency FROM expenses")[0]["currency"] == "TRY"


# ---- §5.2 設「1 USD = 83 INR」----

@pytest.mark.parametrize("text,row,shown", [
    ("匯率 1 USD = 83 INR", ("INR", "USD", "1", "83"), "1 USD = 83 INR"),
    ("匯率 1美金=83.5盧比", ("INR", "USD", "1", "83.5"), "1 USD = 83.5 INR"),
    ("匯率 1 INR = 0.012 USD", ("INR", "USD", "0.012", "1"), "1 INR = 0.012 USD"),
    ("匯率 1 USD = 18 ZAR", ("ZAR", "USD", "1", "18"), "1 USD = 18 ZAR"),
    ("匯率 1 USD = 50 土耳其里拉", ("TRY", "USD", "1", "50"), "1 USD = 50 TRY")])
def test_member_proposes_admin_confirms(ready, monkeypatch, text, row, shown):
    assert f"{shown} 還沒生效，要管理員按〔確認匯率〕" in ready.send(text) and saved(ready) == []   # Uuser1：一般成員
    flex_on(ready, monkeypatch)
    ready.send(text)
    data = force_data(ready)
    assert ONLY_ADMIN in tap(ready, data) and saved(ready) == []              # 自己按不算
    assert "✅ 匯率設為 " in tap(ready, data, user=ADMIN)
    assert [(c, b, Fraction(n) / Fraction(d)) for c, b, n, d in saved(ready)] == \
        [(*row[:2], Fraction(row[2]) / Fraction(row[3]))]


@pytest.mark.parametrize("text,row,shown", [
    ("匯率 1 USD = 83 INR", ("INR", "USD", "1", "83"), "1 USD = 83 INR"),
    ("匯率 1 INR = 0.012 USD", ("INR", "USD", "0.012", "1"), "1 INR = 0.012 USD")])
def test_admin_sets_usd_rate(ready, text, row, shown):
    out = ready.send(text, user=ADMIN)
    assert f"✅ 匯率設為 {shown}" in out and saved(ready) == [row]
    assert "要改回 USD" not in out and f"{row[0]} 的帳結算成 TWD 時，會先換成美金再換成 TWD" in out


@pytest.mark.parametrize("text", ["匯率 INR 0.4", "匯率 1 INR = 0.4 TWD", "匯率 1 USD = 57 PHP", "匯率 USD 32", "匯率 7",
                                  "匯率 1 USD = 0 INR", "匯率 1 INR = 2 INR", "匯率 MXN 3", "匯率 1 JPY = 0.5 INR"])
def test_member_cannot_set_other_rates(ready, text):
    assert ready.send(text) == ONLY_ADMIN and saved(ready) == []


def test_stranger_cannot_set(ready):
    assert "登記" in ready.send("匯率 1 USD = 83 INR", user="Ustranger") and saved(ready) == []


def test_parse_rate_mega_currency_unchanged(ready):
    """有兆豐牌價的披索照舊：「1 USD = 57 PHP」不收；資料庫裡真有 (PHP, USD) 設定也不拿來串。"""
    assert "目前結算幣別是 TWD，請寫成 1 USD = ? TWD" in ready.send("匯率 1 USD = 57 PHP", user=ADMIN)
    set_pair(ready, "PHP", "USD", "1", "57")
    store_quotes(ready, {**USD, "PHP": ("0.49", "0.6")})
    assert pick(ready).kind == "live"


def test_out_of_range_needs_force_button(ready, monkeypatch):
    flex_on(ready, monkeypatch)
    ready.send("匯率 1 USD = 8 INR")                                          # 成員提的：管理員按確認時一樣核對
    tap(ready, force_data(ready), user=ADMIN)
    out = "".join(texts(ready.line.replies[-1]["messages"][0]))
    assert "1 USD = 8 INR 看起來不對（通常約 1 USD = 45～185 INR）" in out and saved(ready) == []
    data = force_data(ready)
    assert data == "cmd=fx_set&c=INR&b=USD&n=1&d=8&f=1"
    assert ONLY_ADMIN in tap(ready, data) and saved(ready) == []
    tap(ready, data, user=ADMIN)
    assert saved(ready) == [("INR", "USD", "1", "8")]


@pytest.mark.parametrize("per_usd,ok", [("45", True), ("185", True), ("44.9", False), ("185.1", False)])
def test_range_edges(ready, per_usd, ok):
    ready.send(f"匯率 1 USD = {per_usd} INR", user=ADMIN)
    assert bool(saved(ready)) is ok


def test_reversed_direct_rate_needs_force(ready, monkeypatch):
    """「匯率 INR 83」＝1 INR = 83 TWD：用美金牌價換算回 1 USD = 0.38 INR → 不存、出〔仍要設定〕。"""
    store_quotes(ready, USD)
    out = ready.send("匯率 INR 83", user=ADMIN)
    assert "1 INR = 83 TWD 換算是 1 USD = 0.3839759 INR，看起來不對" in out
    assert saved(ready) == []
    ready.send("匯率 INR 0.4", user=ADMIN)                                    # 31.87 ÷ 0.4 = 79.7，正常
    assert saved(ready) == [("INR", "TWD", "0.4", "1")]
    flex_on(ready, monkeypatch)
    ready.send("匯率 ZAR 18", user=ADMIN)
    tap(ready, force_data(ready), user=ADMIN)
    assert ("ZAR", "TWD", "18", "1") in saved(ready)


def test_usd_rate_unused_when_direct_rate_exists(ready):
    set_pair(ready, "INR", "TWD", "0.4")
    out = ready.send("匯率 1 USD = 83 INR", user=ADMIN)
    assert "目前 INR 仍用管理員直接設的 INR 對 TWD 匯率結算" in out and "先換成美金" not in out


def test_buttons_admin_only(ready):
    for pair in ("c=INR&b=USD&n=2&d=167", "c=INR&b=TWD&n=2&d=5", "c=PHP&b=USD&n=1&d=57", "c=USD&b=INR&n=83&d=1"):
        assert ONLY_ADMIN in tap(ready, "cmd=fx_set&" + pair)
    assert "幣別不正確" in tap(ready, "cmd=fx_set&c=USD&b=INR&n=83&d=1", user=ADMIN)
    assert saved(ready) == []
    assert "✅ 匯率設為 1 USD = 83.5 INR" in tap(ready, "cmd=fx_set&c=INR&b=USD&n=2&d=167", user=ADMIN)
    assert saved(ready) == [("INR", "USD", "1", "83.5")]


# ---- 結算：兩段相乘 ----

def test_settle_via_usd_setting(ready):
    add(ready, "INR", 830000, "Remus", ["Remus", "阿明"])                    # 8,300 INR = 100 USD = 3,187 TWD
    add(ready, "USD", 10000, "Remus", ["Remus", "阿明"])                     # 100 USD = 3,187 TWD
    ready.send("匯率 1 USD = 83 INR", user=ADMIN)
    store_quotes(ready, USD)
    out = ready.send("結算")
    assert "👉 阿明 → Remus 3,187.00" in out                                  # (3,187 + 3,187) ÷ 2
    assert "（1 USD = 83 INR（管理員設定） × 兆豐現鈔賣出 1 USD = 31.87 TWD（" in out
    assert "經美金換算 1 INR = 0.383976 TWD" in out and "換匯收據" not in out


def test_two_legs_exact(ready):
    set_pair(ready, "INR", "USD", "1", "83")
    src = pick(ready, "INR", live=live_board(USD=("31.2", "31.87")))
    assert src.kind == "usd" and src.fraction == Fraction("31.87") / 83       # 不捨入
    set_pair(ready, "USD", "TWD", "32")
    assert pick(ready, "INR").fraction == Fraction(32, 83)


def test_setting_beats_receipts_beats_nothing(ready):
    store_quotes(ready, USD)
    assert pick(ready, "INR") is None
    put_quote(ready, "INR", 800000, "USD", 10000)                             # 1 USD = 80 INR
    src = pick(ready, "INR")
    assert src.fraction == Fraction("31.87") / 80 and "（換匯收據 1 張 1 INR = 0.0125 USD × " in src.label
    set_pair(ready, "INR", "USD", "1", "83")
    assert pick(ready, "INR").fraction == Fraction("31.87") / 83
    set_pair(ready, "INR", "TWD", "0.5")                                      # 管理員直接設的最優先
    src = pick(ready, "INR")
    assert src.kind == "admin" and src.fraction == Fraction(1, 2) and "管理員設定" in src.label


def test_usd_settle_group(ready):
    """群組結算幣別是 USD：(INR, USD) 就是直接匯率，「匯率 INR 數字」也是同一對。"""
    set_group(ready, settle_currency="USD")
    add(ready, "INR", 830000, "Remus", ["Remus", "阿明"])
    out = ready.send("匯率 1 USD = 83 INR", user=ADMIN)
    assert "結算成 USD 時會用這個匯率換算全部 INR 帳" in out
    out = ready.send("結算")
    assert "匯率 1 USD = 83 INR（管理員設定）" in out and "👉 阿明 → Remus 50.00" in out
    assert "還沒生效" in ready.send("匯率 INR 0.0125") and saved(ready) == [("INR", "USD", "1", "83")]
    ready.send("匯率 INR 0.0125", user=ADMIN)
    assert saved(ready) == [("INR", "USD", "0.0125", "1")]
    assert ready.send("匯率 0.0125") == ONLY_ADMIN                            # 只有數字：看不出是哪一對
    assert "匯率 INR 83" not in out and "看起來不對" in ready.send("匯率 INR 83", user=ADMIN)
    assert ready.send("匯率 JPY 0.0067") == ONLY_ADMIN


def test_suggested_command_for_lira_is_accepted(ready):
    set_pair(ready, "TRY", "USD", "1", "50")
    note = pick(ready, "TRY", live=live_board(USD=("31.2", "32"))).note
    assert "匯率 土耳其里拉 0.64" in note                                      # 32 ÷ 50；不寫 TRY（指令不收）
    assert settle_fx.parse_rate("土耳其里拉 0.64", "TWD")[0] == ("TRY", "TWD")
    assert st.rate_cmd("INR", Fraction(2, 5)) == "匯率 INR 0.4"


# ---- §5.3 換匯收據 ----

@pytest.mark.parametrize("code,local,ok", [("INR", "8300", True), ("INR", "830", False), ("INR", "83000", False),
                                           ("ZAR", "1800", True), ("ZAR", "180", False), ("ZAR", "18000", False)])
@pytest.mark.parametrize("reverse", [False, True])
def test_judge_uses_usd_range(code, local, ok, reverse):
    """INR < USD < ZAR：兩種存放順序都換成 1 USD = ? 當地幣；沒有兆豐牌價也能判斷。"""
    sides = dict(frm="USD", fa="100", to=code, ta=local)
    if reverse:
        sides = dict(frm=code, fa=local, to="USD", ta="100")
    c = fr.judge(fr.compute(parse_fx_result(fxr(**sides))), None)
    assert c.excluded is not ok
    if not ok:
        assert f"通常約 {currency.usd_range_text(code)}" in c.reason
    other = fr.judge(fr.compute(parse_fx_result(fxr(frm="TWD", fa="4000", to=code, ta="10000"))), None)
    assert other.excluded and "查不到兆豐牌價" in other.reason                 # 其他對照舊


def test_receipt_end_to_end(ready, fake_extractor, fake_fx):
    fake_fx.body = {"rates": [{"currKey": "USD|1", "cash": {"bid": "31.2", "ask": "31.87"}, "update": "20261221093000"}]}
    add(ready, "INR", 830000, "Remus", ["Remus", "阿明"])
    out = send_receipt(ready, fake_extractor, "900", fxr(frm="USD", fa="100", to="INR", ta="8300"), user=ADMIN)
    assert "沒有 INR↔TWD 的收據、管理員也沒設 INR 匯率時，結算會用這張經美金換算成 TWD" in out
    assert ready.rows("SELECT cur1, excluded FROM fx_quotes")[0][:] == ("INR", 0)
    assert "👉 阿明 → Remus 1,594.00" in ready.send("結算")                    # 3,187 ÷ 2＝1,593.50 → 湊整 1,594


# ---- §5.4 沒匯率時問一次 ----

def test_reminder_only_on_first_entry(ready):
    assert ASK in ready.send("午餐 500 盧比 全部分")
    assert "還沒有匯率" not in ready.send("晚餐 700 盧比 全部分")
    assert "ZAR 還沒有匯率" in ready.send("晚餐 70 南非幣 全部分")               # 每個幣別各一次
    assert "還沒有匯率" not in ready.send("晚餐 70 披索 全部分")                 # 有兆豐牌價的不提醒


def test_reminder_first_active_entry(ready):
    """刪掉的不算、還款不算：還是這個幣別的第一筆有效帳 → 再提醒。"""
    ready.send("還款 我 給 阿明 300 盧比")
    assert ASK in ready.send("午餐 500 盧比 全部分")
    ready.send("刪 #2")
    assert ASK in ready.send("午餐 600 盧比 全部分")


def test_reminder_once_in_multi(ready, fake_extractor, fake_line, monkeypatch):
    flex_on(ready, monkeypatch)
    fake_extractor.text_results = [{**multi(item("午餐", "500"), item("咖啡", "120")), "currency": "INR"}]
    ready.send("午餐500 咖啡120 盧比 全部分")
    tap(ready, next(v for k, v in choice_buttons(fake_line).items() if k.startswith("全部記下")))
    assert ready.rows("SELECT COUNT(*) FROM expenses")[0][0] == 2
    assert "".join(texts(ready.line.replies[-1]["messages"][0])).count(ASK) == 1


@pytest.mark.parametrize("pair", [("INR", "USD", "1", "83"), ("INR", "TWD", "0.4", "1")])
def test_no_reminder_when_rate_set(ready, pair):
    """已有美金那段（沒查過兆豐美金牌價也一樣，結算時會現查）或管理員直接設的 → 不提醒。"""
    set_pair(ready, *pair)
    assert "還沒有匯率" not in ready.send("午餐 500 盧比 全部分")


def test_no_reminder_with_receipt_or_original(ready):
    set_group(ready, settle_currency="original")
    assert "還沒有匯率" not in ready.send("午餐 500 盧比 全部分")
    set_group(ready, settle_currency="TWD")
    put_quote(ready, "USD", 10000, "ZAR", 180000)
    assert "還沒有匯率" not in ready.send("午餐 500 南非幣 全部分")
    assert "SEK 還沒有匯率" in ready.send("午餐 500 瑞典克朗 全部分")


# ---- 缺匯率提示（§5.5-7、8）----

def test_missing_notes_per_leg(ready, settings):
    add(ready, "INR", 50000, "Remus", ["Remus", "阿明"])
    out = ready.send("結算")
    assert f"⚠ {ASK}；下面先用原幣分開結算" in out and "匯率 INR 數字" not in out
    assert last_result(ready)["fx_missing"] == ["INR"]
    set_pair(ready, "INR", "USD", "1", "83")                                   # 只剩缺美金↔台幣
    out = ready.send("結算")
    assert "缺 USD）：管理員 @我 匯率 USD 數字（1 USD = ? TWD）" in out and "INR 還沒有匯率" not in out
    add(ready, "TRY", 50000, "Remus", ["Remus", "阿明"])
    add(ready, "JPY", 50000, "Remus", ["Remus", "阿明"])
    out = ready.send("結算")                                                    # 三種缺法各給各的
    assert "TRY 還沒有匯率" in out and "匯率 1 USD = 50 土耳其里拉" in out and "缺 USD、JPY）" in out
    assert snap(ready, settings)["fx_missing_codes"] == ["INR", "JPY", "TRY"]


def test_missing_note_on_card_and_personal(ready, monkeypatch):
    add(ready, "INR", 50000, "Remus", ["Remus", "阿明"])
    flex_on(ready, monkeypatch)
    ready.send("結算")
    assert f"⚠ {ASK}；先用原幣分開" in "".join(texts(ready.line.replies[-1]["messages"][0]))
    with ready.db() as conn:
        s = gs(ready, ready.client.app_state.settings)
        note = settle_fx.settle_rate(conn, s, GROUP, ledger.settle_expenses(conn, GROUP))[2]
    assert note == ASK + "；下面先用原幣分開結算"


# ---- 網頁帳本的缺匯率提示 ----

LEDGER_JS = Path(__file__).resolve().parent.parent / "app" / "static" / "liff" / "ledger.js"
WEB_INR = ("INR 還沒有匯率，結算會換不成 TWD。請在群組引用美金換印度盧比的換匯收據 @我 匯率，"
           "或打：@我 匯率 1 USD = 83 INR（管理員確認後生效）。")
WEB_TRY = ("TRY 還沒有匯率，結算會換不成 TWD。請在群組引用美金換土耳其里拉的換匯收據 @我 匯率，"
           "或打：@我 匯率 1 USD = 50 土耳其里拉（管理員確認後生效）。")
WEB_JPY = ("結算成 TWD 需要匯率（缺 JPY）：管理員在群組 @我 匯率 JPY 數字（1 JPY = ? TWD），"
           "或引用換匯收據照片 @我 匯率。")
WEB_USD = WEB_JPY.replace("JPY", "USD")
WEB_END = "下面先用原幣分開結算。"


@pytest.mark.skipif(shutil.which("node") is None, reason="沒有 node")
@pytest.mark.parametrize("codes,leg,want", [
    (["INR"], None, [WEB_INR]), (["TRY"], None, [WEB_TRY]), (["INR", "JPY"], None, [WEB_INR, WEB_JPY]),
    (["JPY"], None, [WEB_JPY]), (["INR"], ("INR", "USD", "1", "83"), [WEB_USD]),
    (["TRY", "JPY", "KRW", "INR"], None,
     [WEB_INR, WEB_TRY, WEB_JPY.replace("缺 JPY", "缺 JPY、KRW")])])
def test_web_hint(ready, settings, codes, leg, want):
    """頁面實際顯示的字（快照丟給 ledger.js）；報告不教指令。"""
    for c in codes:
        add(ready, c, 50000, "Remus", ["Remus", "阿明"])
    if leg:
        set_pair(ready, *leg)
    s = snap(ready, settings)
    script = ("const L = require(process.argv[1]);"
              "console.log(JSON.stringify(L.sectionsInOrder(JSON.parse(process.argv[2]), [], ['O'], '')))")
    out = json.loads(subprocess.run(["node", "-e", script, str(LEDGER_JS), json.dumps(s)], capture_output=True,
                                    text=True, check=True).stdout)
    assert out == ["\n".join([*want, WEB_END]), "O"]
    assert s["fx_missing_codes"] == sorted(codes)
    assert report.no_fx_text(s) == f"結算成 TWD 需要匯率（缺 {'、'.join(sorted(codes))}），下面用原幣分開結算。"


def test_web_hint_absent(ready, settings):
    """原幣分開、或匯率都有 → 沒有提示。"""
    add(ready, "INR", 50000, "Remus", ["Remus", "阿明"])
    set_group(ready, settle_currency="original")
    s = snap(ready, settings)
    assert s["fx_hint"] is None and s["fx_missing"] is False
    set_group(ready, settle_currency="TWD")
    set_pair(ready, "INR", "TWD", "0.4")
    s = snap(ready, settings)
    assert s["fx_hint"] is None and s["merged"] is not None


@pytest.mark.parametrize("code", ["INR", "TRY"])
def test_web_hint_command_works(ready, settings, monkeypatch, code):
    """照網頁提示的字打：一般成員提、管理員確認後，合併結算算得出來。"""
    add(ready, code, 50000, "Remus", ["Remus", "阿明"])
    store_quotes(ready, USD)
    flex_on(ready, monkeypatch)
    cmd = re.search(r"或打：@我 (.+?)（管理員確認後生效）", snap(ready, settings)["fx_hint"])[1]
    ready.send(cmd)
    assert saved(ready) == [] and snap(ready, settings)["merged"] is None
    assert "✅ 匯率設為 " in tap(ready, force_data(ready), user=ADMIN)
    s = snap(ready, settings)
    assert s["merged"]["base"] == "TWD" and s["fx_hint"] is None
    (d,) = s["merged"]["settlements"]
    owes = {"INR": 9599, "TRY": 15935}[code]                # 500 ÷ 83（50）× 31.87＝191.99（318.70）；零頭 1 分歸付款人
    assert sorted(p["net"] for p in d["people"]) == [-owes, owes]
    assert [t["amount"] for t in d["transfers"]] == [{"INR": 9600, "TRY": 15900}[code]]                # 轉帳湊整數元


def test_fx_query_text(ready, fake_fx):
    fake_fx.body = {"rates": [{"currKey": "USD|1", "cash": {"bid": "31.2", "ask": "31.87"}, "update": "20261221093000"}]}
    add(ready, "INR", 50000, "Remus", ["Remus", "阿明"])
    out = ready.send("匯率")
    assert f"目前結算匯率：{ASK}" in out and "1 USD：銀行買入 31.2" in out and "沒有 INR 的牌價" not in out
    ready.send("匯率 1 USD = 83 INR", user=ADMIN)
    assert "目前結算匯率：經美金換算 1 INR = 0.383976 TWD（1 USD = 83 INR（管理員設定） × " in ready.send("匯率")


def test_fx_query_usd_leg_missing(ready):
    add(ready, "INR", 50000, "Remus", ["Remus", "阿明"])
    set_pair(ready, "INR", "USD", "1", "83")
    assert "INR 未設定（管理員：匯率 USD 數字，1 USD = ? TWD）" in ready.send("匯率")


# ---- 口語提匯率、打字回答幣別 ----

def test_member_proposal_in_command_lines_keeps_button(ready, settings):
    """口語 → 按〔執行〕走 run_lines：〔確認匯率〕的卡要跟著出去，不算失敗；其他行照做。"""
    from app.commands import command_lines
    from app.commands.common import Ctx
    with ready.db() as conn:
        r = command_lines.run_lines(conn, gs(ready, settings), Ctx(GROUP, "x", "Uuser1", ""),
                                    ["匯率 1 USD = 83 INR", "匯率 MXN 3", "成員"])
    assert "⏸ 匯率 1 USD = 83 INR" in r.texts[0] and "❌ 匯率 MXN 3" in r.texts[0] and "✅ 成員" in r.texts[0]
    assert r.result["failed"] == 1 and saved(ready) == []
    data = [n["action"]["data"] for m in r.messages for n in _walk(m) if n.get("type") == "button"]
    assert data == ["cmd=fx_set&c=INR&b=USD&n=1&d=83"]
    assert "✅ 匯率設為 1 USD = 83 INR" in tap(ready, data[0], user=ADMIN)


def test_currency_question_hint_is_typeable(ready, fake_extractor):
    """「是哪個幣別？」的打字提示照著打要記得進去（TRY 不收 → 土耳其里拉）。"""
    fake_extractor.text_results = [{**intent(amount="18", description="早餐"), "currency": "TRY"}]
    out = ready.send("早餐 18 lira 全部分")
    assert "是哪個幣別" in out and "@我 土耳其里拉／@我 TWD" in out and "@我 TRY" not in out
    ready.send("土耳其里拉")
    assert [tuple(r) for r in ready.rows("SELECT currency, amount_minor FROM expenses")] == [("TRY", 1800)]


def test_model_is_told_recognized_currency():
    """模型不知道「盧比」＝INR 會反問（真模型 13 次有 4 次）→ 附上程式認出的幣別；其他幣別送出的內容不變。"""
    from app.extractor.claude_cli import build_text_message

    def sent(text):
        return build_text_message(text, [], "m1", "2026-12-22").decode()
    assert '\\"currency_recognized_by_program\\": [\\"INR\\"]' in sent("午餐 500 盧比 全部分")
    for text in ("午餐 500 日圓 全部分", "午餐 500 全部分"):
        assert "currency_recognized_by_program" not in sent(text)
