"""多幣別 B 批（匯率與結算）：§5.3 匯率、§5.4 結算、§5.7 換匯收據、§5.8 網頁快照、§5.9 相容。

正式群組型態（MYR 帳＋管理員匯率 (MYR, TWD)＋結算 TWD）的期望值是用升級前的 app/settle.py
（git show d46b2fe^:app/settle.py）對同一組資料算出來後寫死的，升級後必須逐分相同。
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import random
from decimal import ROUND_HALF_UP, Decimal
from fractions import Fraction

import httpx
import pytest

from app import commands, currency, flex, fx_rates, group_conf, ledger, ledger_web
from app import fx_receipt as fr
from app import settle as st
from app.commands import command_lines, settle_fx
from app.context import Ctx
from app.extractor import parse_fx_result
from app.format import MAX_CHARS, pack
from app.fx_rates import Quote

from .conftest import ADMIN, GROUP, image_at, intent, post_events
from .test_card_widths import clipped
from .test_flex import postback_event
from .test_fx_receipt import fxr
from .test_fx_rates import board


@pytest.fixture(autouse=True)
def _legacy_trip(monkeypatch):
    """這個檔測名單／匯率按鈕本身的邏輯：群組用 legacy 旅程記號（按鈕不帶 tr、格式同上線前）。
    roster_fix／fx_set 的旅程記號比對另在 test_trip_purge 測。"""
    from app import group_conf
    monkeypatch.setattr(group_conf, "new_trip_ref", lambda: group_conf.LEGACY_TRIP_REF)


@pytest.fixture
def ready(bot):
    bot.setup_roster()
    bot.n = 100
    return bot


def ids(bot) -> dict[str, int]:
    return {r[1]: r[0] for r in bot.rows("SELECT member_id, nickname FROM members WHERE group_id=?", (GROUP,))}


def event_id(bot) -> str:
    return bot.rows("SELECT webhook_event_id FROM event_jobs ORDER BY rowid LIMIT 1")[0][0]


def add(bot, cur: str, minor: int, payer: str, members: list[str], kind: str = "expense") -> int:
    """直接用 ledger 寫帳（記帳入口在 C 批才開放其他幣別；寫入驗證已收整張幣別表）。"""
    m = ids(bot)
    item = ledger.NewExpense(m[payer], [m[x] for x in members], minor, cur, "2027-01-10", "text",
                             random.randrange(1, 10 ** 9), description=f"{cur} 帳", kind=kind)
    with bot.db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        seq = ledger.create_expense(conn, GROUP, event_id(bot), "Uuser1", item, max_split=8)
        conn.execute("COMMIT")
    return seq


def set_group(bot, **cols) -> None:
    with bot.db() as conn:
        for k, v in cols.items():
            conn.execute(f"UPDATE group_settings SET {k}=? WHERE group_id=?", (v, GROUP))


def store_quotes(bot, quotes: dict[str, tuple[str, str]], batch: str = "b1",
                 fetched: str = "2026-12-10T06:05:00.000Z") -> None:
    with bot.db() as conn:
        conn.execute("BEGIN")
        fx_rates.save_quotes(conn, {c: Quote(c, Decimal(b), Decimal(s), "2026-12-10 09:30")
                                    for c, (b, s) in quotes.items()}, fetched, batch)
        conn.execute("COMMIT")


def last_result(bot) -> dict:
    return json.loads(bot.rows("SELECT result_json FROM event_jobs WHERE result_json IS NOT NULL "
                               "ORDER BY rowid DESC LIMIT 1")[0][0])


def tap(bot, data: str, user: str = "Uuser1") -> str:
    bot.n += 1
    post_events(bot.client, [postback_event(f"P{bot.n}", data, user=user)])
    bot.drain()
    return bot.line.texts()[-1]


def flex_on(bot, monkeypatch) -> None:
    worker = bot.client.app_state.worker
    monkeypatch.setattr(worker, "_settings", dataclasses.replace(worker._settings, settle_flex=True))


def snap(bot, settings) -> dict:
    with bot.db() as conn:
        return ledger_web.build(conn, gs(bot, settings), GROUP, ids(bot)["Remus"])


def gs(bot, settings):
    with bot.db() as conn:
        return group_conf.apply(settings, group_conf.load(conn, GROUP, settings))


# ---- §5.9 正式群組型態：升級前後逐分相同 ----

PROD = [   # (seq, 幣別, 金額, 付款人, [(分攤者, 份額)], 待確認, kind)
    (1, "MYR", 12345, "Remus", [("Remus", 3087), ("阿明", 3086), ("小王", 3086), ("阿傑", 3086)], 0, "expense"),
    (2, "MYR", 9999, "阿明", [("Remus", 3333), ("阿明", 3333), ("小王", 3333)], 0, "expense"),
    (3, "TWD", 150000, "小王", [("Remus", 50000), ("小王", 50000), ("阿傑", 50000)], 0, "expense"),
    (4, "MYR", 100001, "阿傑", [("Remus", 20001), ("阿明", 40000), ("阿傑", 40000)], 0, "expense"),
    (5, "MYR", 777, "Remus", [("阿明", 259), ("小王", 259), ("阿傑", 259)], 0, "expense"),
    (6, "MYR", 25000, "小王", [("Remus", 25000)], 0, "repayment"),
    (7, "MYR", 50, "阿明", [("Remus", 25), ("阿明", 25)], 1, "expense"),
    (8, "MYR", 3, "Remus", [("Remus", 1), ("阿明", 1), ("小王", 1)], 0, "expense"),
    (9, "TWD", 101, "阿明", [("阿明", 51), ("阿傑", 50)], 0, "expense"),
]
# 舊版 settle.derive(exps, Decimal("8.4746")) 的結果（每人：應負擔 owed、實際付出 outlay、淨額 net；轉帳）
OLD_PEOPLE = {"Remus": (273916, -100636, -374552), "阿明": (395637, 84839, -310798),
              "小王": (106602, 361865, 255263), "阿傑": (417381, 847468, 430087)}
OLD_SHARES = {"Remus": [(1, 26161), (2, 28246), (3, 50000), (4, 169500), (8, 9)],
              "阿明": [(1, 26153), (2, 28246), (4, 338984), (5, 2195), (8, 8), (9, 51)],
              "小王": [(1, 26153), (2, 28246), (3, 50000), (5, 2195), (8, 8)],
              "阿傑": [(1, 26152), (3, 50000), (4, 338984), (5, 2195), (9, 50)]}
OLD_PAID = {"Remus": [(1, 104619), (5, 6585), (8, 25)], "阿明": [(2, 84738), (9, 101)],
            "小王": [(3, 150000)], "阿傑": [(4, 847468)]}
# 舊版轉帳 3,745.52／2,552.63／555.35；RP-02 起淨額先湊整數元（−3,746、−3,108、2,553、4,301）再配對
OLD_TRANSFERS = [("Remus", "阿傑", 374600), ("阿明", "小王", 255300), ("阿明", "阿傑", 55500)]


NOW = "2027-01-10T04:00:00.000Z"


def load_prod(bot) -> None:
    m = ids(bot)
    ev = event_id(bot)
    with bot.db() as conn:
        conn.execute("BEGIN")
        for seq, cur, amt, payer, shares, review, kind in PROD:
            eid = conn.execute(
                "INSERT INTO expenses (group_id, seq_no, payer_member_id, amount_minor, currency, description, "
                "occurred_on, source, source_event_id, source_item_index, needs_review, created_by, created_at, "
                "updated_at, kind) VALUES (?,?,?,?,?,?,'2027-01-10','text',?,?,?,'U',?,?,?)",
                (GROUP, seq, m[payer], amt, cur, f"#{seq}", ev, seq, review, NOW, NOW, kind)).lastrowid
            conn.executemany("INSERT INTO expense_shares (expense_id, member_id, share_minor) VALUES (?,?,?)",
                             [(eid, m[w], v) for w, v in shares])
        # migration 把 groups.fx_rate 搬成 (MYR, TWD, fx_rate, 1, 'migration')
        conn.execute("INSERT INTO fx_rates_set VALUES (?, 'MYR', 'TWD', '8.4746', '1', 'migration', ?)", (GROUP, NOW))
        conn.execute("COMMIT")


def test_production_group_settles_identically(ready, settings, client, fake_fx):
    load_prod(ready)
    m = ids(ready)
    name = {v: k for k, v in m.items()}
    with ready.db() as conn:
        derivs, pending, rates, base, note, _, _ = settle_fx.compute(
            conn, gs(ready, settings), GROUP, ledger.settle_expenses(conn, GROUP))
    assert (base, note, pending, list(rates)) == ("TWD", None, 1, ["MYR"])
    (d,) = derivs
    assert (d.currency, d.count, d.repayments) == ("TWD", 8, 1)
    for mid, p in d.people.items():
        assert (p.owed, p.outlay, p.net) == OLD_PEOPLE[name[mid]]
        assert p.shares == OLD_SHARES[name[mid]] and p.paid == OLD_PAID[name[mid]]
    assert [(name[a], name[b], v) for a, b, v in d.transfers] == OLD_TRANSFERS
    # LINE「結算」：同一組數字（顯示改千分位）；不連網（有管理員匯率）
    out = ready.send("結算")
    assert out.splitlines()[:8] == ["💰 結算（TWD，8 筆，含 1 筆還款，匯率 1 MYR = 8.4746 TWD（管理員設定））",
                                    "阿傑 +4,300.87", "小王 +2,552.63", "阿明 −3,107.98", "Remus −3,745.52",
                                    "👉 Remus → 阿傑 3,746.00", "👉 阿明 → 小王 2,553.00", "👉 阿明 → 阿傑 555.00"]
    assert fake_fx.requests == []
    detail = ready.send("結算 明細")
    assert "Remus：-1,006.36 − 2,739.16 = −3,745.52" in detail and "④ 驗算：加總 = 0.00 ✅" in detail
    # 網頁帳本：合併區塊同一組數字
    body = snap(ready, settings)
    (web,) = body["merged"]["settlements"]
    assert {name[p["id"]]: (p["owed"], p["paid"], p["net"]) for p in web["people"]} == OLD_PEOPLE
    assert [(name[t["from"]], name[t["to"]], t["amount"]) for t in web["transfers"]] == OLD_TRANSFERS
    # 個人收付
    with ready.db() as conn:
        reply = commands.query_view(conn, gs(ready, settings), Ctx(GROUP, "x", "Uuser1", "我要付多少", event_at=NOW),
                                    "personal", "all")
    assert "要付 TWD 3,746.00" in reply.texts[0] and "合併台幣：匯率 1 MYR = 8.4746 TWD（管理員設定）" in reply.texts[0]


def _old_convert(amount_minor: int, shares, payer: int, rate: Decimal):
    """升級前的 settle.convert（凍結的副本，對照用）。"""
    total = int((Decimal(amount_minor) * rate).to_integral_value(rounding=ROUND_HALF_UP))
    parts = []
    for m, s in shares:
        q, r = divmod(total * s, amount_minor)
        parts.append([m, q, r])
    left = total - sum(p[1] for p in parts)
    for p in sorted(parts, key=lambda p: (-p[2], p[0] != payer, p[0]))[:left]:
        p[1] += 1
    return total, [(m, q) for m, q, _ in parts]


@pytest.mark.parametrize("seed", range(30))
def test_convert_matches_old_for_admin_decimal_rates(seed):
    rng = random.Random(seed)
    rate = Decimal(str(round(rng.uniform(1, 20), rng.randint(0, 4))))
    src = settle_fx.admin_source("MYR", "TWD", (str(rate), "1"))
    for _ in range(50):
        members = rng.sample(range(1, 9), rng.randint(1, 8))
        amount = rng.randint(1, 10_000_000)
        shares = list(zip(members, ledger.allocate(amount, [rng.randint(1, 5) for _ in members])))
        payer = rng.choice(range(1, 9))
        e = st.Exp(1, "MYR", amount, payer, tuple(sorted(shares)))
        assert st.convert(e, src) == _old_convert(amount, sorted(shares), payer, rate)


# ---- §5.3 匯率：指令與按鈕 ----

def test_tw_group_without_foreign_needs_code(ready):
    set_group(ready, currency="TWD")
    assert "要設哪個幣別？例：匯率 JPY 0.21" in ready.send("匯率 7.05", user=ADMIN)
    assert ready.rows("SELECT COUNT(*) FROM fx_rates_set")[0][0] == 0
    assert "目前沒有外幣帳" in ready.send("匯率")


def test_one_twd_equals_33_krw_exact(ready):
    set_group(ready, currency="TWD")
    add(ready, "KRW", 33_000_000_000, "Remus", ["Remus", "阿明"])       # 330,000,000 KRW
    assert "✅ 匯率設為 1 TWD = 33 KRW" in ready.send("匯率 1 TWD = 33 KRW", user=ADMIN)
    assert ready.rows("SELECT code, base, num, den FROM fx_rates_set")[0][:] == ("KRW", "TWD", "1", "33")
    out = ready.send("結算")
    assert "匯率 1 TWD = 33 KRW（管理員設定）" in out and "👉 阿明 → Remus 5,000,000.00" in out   # 10,000,000.00 ÷ 2


@pytest.mark.parametrize("arg,msg", [("1 JPY = 0.05 USD", "目前結算幣別是 TWD，請寫成 1 JPY = ? TWD"),
                                     ("1 TWD = 2 TWD", "兩邊都是 TWD"), ("1 TWD = 0 KRW", "匯率要大於 0"),
                                     ("TWD 1", "結算幣別本身不用設匯率"), ("MXN 1.7", "不支援的幣別 MXN"),
                                     ("JPY 0", "匯率要大於 0")])
def test_rate_command_errors(ready, arg, msg):
    assert msg in ready.send(f"匯率 {arg}", user=ADMIN)
    assert ready.rows("SELECT COUNT(*) FROM fx_rates_set")[0][0] == 0


def test_rate_with_code_and_reverse_direction(ready):
    assert "✅ 匯率設為 1 JPY = 0.2077 TWD" in ready.send("匯率 JPY 0.2077", user=ADMIN)
    assert "✅ 匯率設為 1 TWD = 4.8 JPY" in ready.send("匯率 1 TWD = 4.8 JPY", user=ADMIN)   # 覆蓋，照輸入方向顯示
    assert ready.rows("SELECT num, den FROM fx_rates_set WHERE code='JPY'")[0][:] == ("1", "4.8")
    assert "✅ 匯率設為 1 USD = 31.5 TWD" in ready.send("匯率 美金 31.5", user=ADMIN)       # 幣別寫法讀別名表


def test_deviation_needs_confirm_button_and_batch_shows_cross(ready, settings):
    store_quotes(ready, {"MYR": ("6.74", "8.515")})
    out = ready.send("匯率 MYR 85", user=ADMIN)
    assert "差" in out and "仍要設定" in out and ready.rows("SELECT COUNT(*) FROM fx_rates_set")[0][0] == 0
    assert last_result(ready)["error"] == "fx_confirm"
    (card,) = ready.line.replies[-1]["messages"]
    assert "cmd=fx_set&c=MYR&b=TWD&n=85&d=1&f=1" in [n["action"]["data"] for n in _walk(card)
                                                    if n.get("type") == "button"]
    assert "只有管理員" in tap(ready, "cmd=fx_set&c=MYR&b=TWD&n=85&d=1&f=1")
    assert "✅ 匯率設為 1 MYR = 85 TWD" in tap(ready, "cmd=fx_set&c=MYR&b=TWD&n=85&d=1&f=1", user=ADMIN)
    # 批次指令：只取文字、error → ❌
    with ready.db() as conn:
        r = command_lines.run_lines(conn, gs(ready, settings), Ctx(GROUP, "x", ADMIN, ""), ["匯率 MYR 1"])
        conn.commit()
    assert "❌ 匯率 MYR 1" in r.texts[0] and r.result["failed"] == 1
    assert ready.rows("SELECT num FROM fx_rates_set")[0][0] == "85"


def test_bare_number_with_two_foreign_currencies_picks(ready, settings):
    add(ready, "JPY", 120000, "Remus", ["Remus", "阿明"])
    ready.send("晚餐 100 我跟阿明分")                                           # MYR
    out = ready.send("匯率 7.05", user=ADMIN)
    assert "JPY、MYR" in out and last_result(ready)["error"] == "fx_pick"
    (card,) = ready.line.replies[-1]["messages"]
    assert "cmd=fx_set&c=JPY&b=TWD&n=141&d=20" in json.dumps(card) and "cmd=fx_set&c=MYR&b=TWD" in json.dumps(card)
    assert ready.rows("SELECT COUNT(*) FROM fx_rates_set")[0][0] == 0
    with ready.db() as conn:
        r = command_lines.run_lines(conn, gs(ready, settings), Ctx(GROUP, "x", ADMIN, ""), ["匯率 7.05"])
        conn.commit()
    assert "❌ 匯率 7.05" in r.texts[0]
    assert "1 MYR = 7.05 TWD" in tap(ready, "cmd=fx_set&c=MYR&b=TWD&n=141&d=20", user=ADMIN)


def test_new_button_after_settle_currency_changed(ready):
    set_group(ready, settle_currency="JPY")
    out = tap(ready, "cmd=fx_set&c=MYR&b=TWD&n=8&d=1", user=ADMIN)
    assert "目前結算幣別是 JPY，要改回 TWD 才會用這個匯率" in out
    assert ready.rows("SELECT code, base FROM fx_rates_set")[0][:] == ("MYR", "TWD")
    # 原幣分開時 B＝TWD：打字的匯率存成 (X, TWD)
    set_group(ready, settle_currency="original")
    assert "✅ 匯率設為 1 JPY = 0.21 TWD" in ready.send("匯率 JPY 0.21", user=ADMIN)


def test_bad_fx_set_postbacks_ignored():
    from app.worker.events import postback_command
    ok = postback_command({"postback": {"data": "cmd=fx_set&c=MYR&b=TWD&n=500&d=59"}})
    assert ok == ("fx_set", None, {"c": "MYR", "b": "TWD", "n": "500", "d": "59"})
    for data in ("cmd=fx_set&c=MYR&b=MYR&n=1&d=1", "cmd=fx_set&c=MXN&b=TWD&n=1&d=1", "cmd=fx_set&c=MYR&b=TWD&n=0&d=1",
                 "cmd=fx_set&c=MYR&b=TWD&n=1&d=1&f=2", "cmd=fx_set&rate=123", "cmd=settle&cur=ZAR"):
        assert postback_command({"postback": {"data": data}}) is None
    assert postback_command({"postback": {"data": "cmd=settle_detail&cur=JPY"}}) == \
        ("settle_detail", None, {"cur": "JPY"})


# ---- §5.3.1、D12 兆豐批次與交叉匯率 ----

def test_cross_rate_needs_same_batch(ready):
    with ready.db() as conn:
        conn.execute("BEGIN")
        fx_rates.save_quotes(conn, {"JPY": Quote("JPY", Decimal("0.195"), Decimal("0.2077"), "t")}, "f1", "b1")
        fx_rates.save_quotes(conn, {"MYR": Quote("MYR", Decimal("6.74"), Decimal("8.515"), "t")}, "f2", "b2")
        conn.execute("COMMIT")
        assert settle_fx.choose_rate(conn, GROUP, "JPY", "MYR") is None          # 不同批 → 不用
        assert settle_fx.choose_rate(conn, GROUP, "JPY", "TWD").fraction == Fraction("0.2077")   # TWD 不受此限
        conn.execute("BEGIN")
        fx_rates.save_quotes(conn, {"MYR": Quote("MYR", Decimal("6.74"), Decimal("8.515"), "t")}, "f3", "b1")
        conn.execute("COMMIT")
        src = settle_fx.choose_rate(conn, GROUP, "JPY", "MYR")
    assert src.fraction == Fraction("0.2077") / Fraction("8.515")
    assert src.label.startswith("兆豐現鈔賣出交叉 1 JPY = 0.0243922 MYR（JPY 0.2077 ÷ MYR 8.515，")


def test_client_cache_keeps_batch():
    calls = []

    def handler(req):
        calls.append(req)
        return httpx.Response(200, json=board())

    async def go():
        c = fx_rates.FxClient(transport=httpx.MockTransport(handler))
        try:
            return await c.fetch(5), await c.fetch(5)
        finally:
            await c.aclose()
    (q1, b1), (q2, b2) = asyncio.run(go())
    assert b1 == b2 and len(calls) == 1 and q1 == q2                 # 命中快取 → 同一批


def test_base_myr_twd_and_jpy_cross(ready):
    set_group(ready, settle_currency="MYR")
    store_quotes(ready, {"MYR": ("6.74", "8.515"), "JPY": ("0.195", "0.2077")})
    add(ready, "TWD", 85150, "Remus", ["Remus", "阿明"])              # 851.50 TWD ÷ 8.515 = 100.00 MYR
    add(ready, "JPY", 1_000_000, "阿明", ["阿明"])                    # 自己付自己：只看換算後的總額
    with ready.db() as conn:
        exps = ledger.settle_expenses(conn, GROUP)
        rates, _ = settle_fx.choose_rates(conn, GROUP, ["JPY", "TWD"], "MYR")
    assert rates["TWD"].fraction == 1 / Fraction("8.515")              # 基準 MYR、TWD 帳 → 1／sell(MYR)
    (d,), _ = st.derive(exps, rates, "MYR")
    assert dict(d.people[ids(ready)["Remus"]].paid)[1] == 10000
    assert dict(d.people[ids(ready)["阿明"]].paid)[2] == 24392        # 10,000 JPY × 0.2077 ÷ 8.515 = 243.922… MYR
    out = ready.send("結算")
    assert out.startswith("💰 結算（MYR，2 筆）") and "👉 阿明 → Remus 50.00" in out
    assert "1 TWD = 0.117440 MYR" not in out and "1 TWD = 0.11744 MYR" in out


def test_twd_admin_jpy_rate_not_used_for_myr_target(ready, fake_fx):
    set_group(ready, currency="TWD")
    add(ready, "JPY", 120000, "Remus", ["Remus", "阿明"])
    ready.send("匯率 JPY 0.21", user=ADMIN)
    out = ready.send("結算 MYR")                                       # 要 (JPY, MYR)、(TWD, MYR)：都沒有
    assert out.startswith("⚠ 令吉結算需要匯率（缺 JPY）") and "0.21" not in out
    assert "💰 結算（JPY，1 筆）" in out and len(fake_fx.requests) == 1


def test_missing_one_rate_falls_back_to_original(ready, fake_fx):
    set_group(ready, currency="TWD")
    add(ready, "JPY", 120000, "Remus", ["Remus", "阿明"])
    add(ready, "KRW", 1_000_000, "阿明", ["Remus", "阿明"])
    ready.send("匯率 JPY 0.21", user=ADMIN)
    out = ready.send("結算")
    assert out.startswith("⚠ 台幣結算需要匯率（缺 KRW）：管理員 @我 匯率 KRW 數字（1 KRW = ? TWD）")
    assert "💰 結算（JPY，1 筆）" in out and "💰 結算（KRW，1 筆）" in out and "TWD" not in out.split("\n\n", 1)[1]
    assert last_result(ready)["fx_missing"] == ["KRW"]
    ready.send("匯率 KRW 0.0235", user=ADMIN)
    out = ready.send("結算")
    assert out.startswith("💰 結算（TWD，2 筆）") and "匯率 1 JPY = 0.21 TWD（管理員設定）" in out
    assert "匯率 1 KRW = 0.0235 TWD（管理員設定）" in out                # 多個幣別：每個一行


def test_live_quote_low_precision_note(ready, fake_fx):
    set_group(ready, currency="TWD")
    add(ready, "IDR", 125_000_000, "Remus", ["Remus", "阿明"])
    fake_fx.body = {"rates": [{"currKey": "IDR|20", "cash": {"bid": "0.0015", "ask": "0.0021"},
                               "update": "20261208110700"}]}
    out = ready.send("結算")
    assert "兆豐現鈔賣出 1 IDR = 0.0021 TWD" in out and "IDR 牌價精度低" in out
    assert "👉 阿明 → Remus 1,313.00" in out                          # 1,250,000 × 0.0021 = 2,625.00 ÷ 2＝1,312.50 → 湊整


# ---- §5.7 換匯收據 ----

def send_receipt(bot, fake_extractor, mid, result, user="Uuser1"):
    post_events(bot.client, [image_at("I" + mid, mid, user=user)])
    bot.drain()
    fake_extractor.fx_results = [result]
    return bot.send("匯率", user=user, quoted=mid)


def test_jpy_twd_receipt_and_set_button(ready, fake_extractor, fake_fx):
    fake_fx.body = {"rates": [{"currKey": "JPY|7", "cash": {"bid": "0.195", "ask": "0.2077"},
                               "update": "20261208110700"}]}
    out = send_receipt(ready, fake_extractor, "800", fxr(frm="TWD", fa="1000", to="JPY", ta="4800"), user=ADMIN)
    assert "付 TWD 1,000.00 → 收 JPY 4,800" in out and "實際匯率 1 JPY = 0.208333 TWD" in out
    r = last_result(ready)
    assert r["fx_button"] == {"c": "JPY", "b": "TWD", "n": "5", "d": "24", "text": "0.208333"} and not r["excluded"]
    assert ready.rows("SELECT cur1, cur1_minor, cur2, cur2_minor, paid_code, excluded FROM fx_quotes")[0][:] == \
        ("JPY", 480000, "TWD", 100000, "TWD", 0)
    add(ready, "JPY", 480000, "Remus", ["Remus", "阿明"])
    n = len(fake_fx.requests)
    out = ready.send("結算")
    assert "換匯收據加權平均（1 張）1 JPY = 0.208333 TWD" in out and "👉 阿明 → Remus 500.00" in out
    assert len(fake_fx.requests) == n                                 # 有可用收據 → 不連網


def test_deviating_receipt_is_excluded_and_mega_still_queried(ready, fake_extractor, fake_fx):
    fake_fx.body = {"rates": [{"currKey": "JPY|7", "cash": {"bid": "0.195", "ask": "0.2077"},
                               "update": "20261208110700"}]}
    out = send_receipt(ready, fake_extractor, "801", fxr(frm="TWD", fa="1000", to="JPY", ta="480"))   # 差 10 倍
    assert "跟兆豐牌價差很多" in out and last_result(ready)["excluded"] is True
    assert ready.rows("SELECT excluded FROM fx_quotes")[0][0] == 1
    add(ready, "JPY", 480000, "Remus", ["Remus", "阿明"])
    with ready.db() as conn:
        assert fr.average(conn, GROUP, "JPY", "TWD") is None
        assert settle_fx.needs_live(conn, gs(ready, ready.client.app_state.settings), GROUP)
    out = ready.send("結算")                                           # （FxClient 快取內 → 用同一批牌價）
    assert "兆豐現鈔賣出 1 JPY = 0.2077 TWD" in out and "換匯收據" not in out   # 只有被排除的收據 → 照樣查兆豐


def test_receipt_without_reference_is_excluded(ready, fake_extractor, fake_fx):
    out = send_receipt(ready, fake_extractor, "802", fxr())           # 兆豐 503、沒有存過的牌價
    assert "查不到兆豐牌價可以核對" in out and ready.rows("SELECT excluded FROM fx_quotes")[0][0] == 1


def test_same_pair_same_result_whoever_paid():
    a = fr.compute(parse_fx_result(fxr(frm="USD", fa="100", to="TWD", ta="4200")))
    b = fr.compute(parse_fx_result(fxr(frm="TWD", fa="4200", to="USD", ta="100")))
    assert (a.cur1, a.cur2, a.rate, a.cur1_minor, a.cur2_minor) == (b.cur1, b.cur2, b.rate, b.cur1_minor, b.cur2_minor)
    assert (a.cur1, a.cur2, a.rate) == ("TWD", "USD", Fraction(1, 42)) and (a.paid, b.paid) == ("USD", "TWD")
    q = fx_rates.board_of({"USD": Quote("USD", Decimal("31.2"), Decimal("31.87"), "t")}, "f", "b")
    assert fr.judge(a, q).excluded == fr.judge(b, q).excluded is False


def test_usd_jpy_receipt_has_no_button_when_base_twd(ready, fake_extractor, fake_fx):
    out = send_receipt(ready, fake_extractor, "803", fxr(frm="USD", fa="100", to="JPY", ta="15000"))
    assert "這張的幣別對不含結算幣別 TWD，目前結算用不到" in out           # 查不到牌價核對 → 不列入，也不經美金
    assert "fx_button" not in last_result(ready)


# ---- §5.4 結算 ----

def test_one_off_jpy_detail_button_keeps_target(ready, monkeypatch):
    flex_on(ready, monkeypatch)
    store_quotes(ready, {"JPY": ("0.195", "0.2077"), "MYR": ("6.74", "8.515")})
    ready.send("晚餐 100 我跟阿明分")
    ready.send("結算 JPY")
    assert last_result(ready)["currency"] == "JPY"
    msg = ready.line.replies[-1]["messages"][0]
    data = [n["action"]["data"] for n in _walk(msg) if isinstance(n, dict) and n.get("type") == "button"
            and n["action"].get("type") == "postback"]
    assert "cmd=settle_detail&cur=JPY" in data
    tap(ready, "cmd=settle_detail&cur=JPY")
    assert last_result(ready)["currency"] == "JPY" and last_result(ready)["command"] == "settle_detail"
    tap(ready, "cmd=settle_detail")                                    # 舊按鈕沒帶 cur → 照群組設定
    assert last_result(ready)["currency"] == "TWD"


def _walk(o):
    if isinstance(o, dict):
        yield o
        for v in o.values():
            yield from _walk(v)
    elif isinstance(o, list):
        for v in o:
            yield from _walk(v)


def test_llm_jpy_and_rule_fallback(ready, fake_extractor):
    store_quotes(ready, {"JPY": ("0.195", "0.2077"), "MYR": ("6.74", "8.515")})
    ready.send("晚餐 100 我跟阿明分")
    fake_extractor.text_results = [intent("settle", settle_currency="JPY")]
    assert ready.send("全部換成日圓算誰欠誰").startswith("💰 結算（JPY，1 筆")
    for text in ("結算 日圓", "日圓結算", "結算 明細 JPY"):
        assert "（JPY，1 筆" in ready.send(text)
    assert ready.send("原幣結算").startswith("💰 結算（MYR，1 筆）")


def test_unsafe_totals_fall_back(ready, client, settings):
    set_group(ready, currency="TWD")
    add(ready, "IDR", 100_000_000_000, "Remus", ["Remus", "阿明"])      # 1,000,000,000 IDR
    add(ready, "IDR", 100_000_000_000, "Remus", ["Remus", "阿明"])
    # 每筆 1e11 × 50000 = 5e15 < 2^53，但 Remus 實際付出累計 1e16 ≥ 2^53
    assert "✅" in tap(ready, "cmd=fx_set&c=IDR&b=TWD&n=50000&d=1&f=1", user=ADMIN)
    out = ready.send("結算")
    assert out.startswith("⚠ 匯率（IDR）換算後金額過大，請確認匯率") and "💰 結算（IDR，2 筆）" in out
    body = snap(ready, settings)
    assert body["merged"] is None and body["fx_unsafe"].startswith("匯率（IDR）換算後金額過大")
    (d,), _ = st.derive([st.Exp(1, "IDR", 100_000_000_000, 1, ((1, 50_000_000_000), (2, 50_000_000_000)))],
                        {"IDR": settle_fx.admin_source("IDR", "TWD", ("50000", "1"))}, "TWD")
    assert not st.unsafe([d])                                          # 單筆 5e15 本身安全


def test_offset_after_conversion(ready, client, settings, monkeypatch):
    ready.send("晚餐 100 我跟阿明分")                                    # MYR：阿明欠 Remus 50
    add(ready, "TWD", 80000, "阿明", ["Remus", "阿明"])                  # TWD：Remus 欠阿明 400
    ready.send("匯率 8", user=ADMIN)
    out = ready.send("結算")
    assert out.startswith("💰 換算成 TWD 後不用轉帳\n匯率 1 MYR = 8 TWD（管理員設定）")
    assert "結清了" not in out
    assert "（換算成 TWD 後不用轉帳）" in ready.send("結算 明細")
    assert ready.send("結算 原幣").count("👉") == 2
    body = snap(ready, settings)
    assert body["merged"]["offset"] is True and body["merged"]["settlements"][0]["offset"] is True
    flex_on(ready, monkeypatch)
    ready.send("結算 明細")
    assert "換算成 TWD 後不用轉帳" in json.dumps(ready.line.replies[-1]["messages"][0], ensure_ascii=False)


def test_original_order_default_then_settle_currency(ready):
    set_group(ready, currency="TWD")
    add(ready, "JPY", 120000, "Remus", ["Remus", "阿明"])
    add(ready, "TWD", 10000, "Remus", ["Remus", "阿明"])
    add(ready, "AUD", 10000, "Remus", ["Remus", "阿明"])
    out = ready.send("結算 原幣")
    heads = [x.split("（")[1].split("，")[0] for x in out.split("\n\n") if x.startswith("💰 結算")]
    assert heads == ["TWD", "AUD", "JPY"]                              # 預設幣別先、其他依代碼
    assert "👉 阿明 → Remus 600" in out and "600.00" not in out.split("JPY")[1].split("\n\n")[0]   # 日圓沒有小數


def test_eight_people_idr_derivation_split_not_truncated():
    names = {i: f"旅伴第{i}號同學" for i in range(1, 9)}
    rng = random.Random(3)
    exps = []
    for seq in range(1, 37):
        who = sorted(rng.sample(range(1, 9), rng.randint(2, 4)))
        amount = rng.randint(1, 9999) * 100_000                        # IDR 1,000～999,900,000（零小數）
        exps.append(st.Exp(seq, "IDR", amount, rng.randint(1, 8),
                           tuple(zip(who, ledger.allocate(amount, [1] * len(who), 100)))))
    derivs, pending = st.derive(exps)
    blocks = st.format_derivation(derivs, pending, names)
    long_block = blocks[0] + "\n" + "\n".join(f"說明第 {i} 行 " + "很長" * 40 for i in range(80))
    msgs = pack([long_block + "\n④ 驗算：加總 = 0 ✅\n⑤ 轉帳\n👉 最後一筆"])
    assert len(msgs) > 1 and all(len(m) <= MAX_CHARS for m in msgs)
    assert "⑤ 轉帳\n👉 最後一筆" in msgs[-1] and "截斷" not in "".join(msgs)
    text = "\n".join(pack(blocks))
    assert "④ 驗算：加總 = 0 ✅" in text and "⑤ 轉帳" in text and ".00" not in text   # IDR 不顯示小數


def test_idr_nine_digit_cards_fit():
    names = {1: "阿明明", 2: "小王王", 3: "阿傑傑", 4: "帥哥馬克"}
    exps = [st.Exp(1, "IDR", 99_999_900_000, 1, ((1, 24_999_975_000), (2, 24_999_975_000),
                                                 (3, 24_999_975_000), (4, 24_999_975_000))),
            st.Exp(2, "IDR", 12_345_600_000, 2, ((2, 6_172_800_000), (3, 6_172_800_000)))]
    derivs, pending = st.derive(exps)
    cards = {"settle_idr": flex.settle_message(derivs, pending, names),
             "detail_idr": flex.detail_message(derivs, pending, names, {1: "峇里島別墅", 2: "晚餐"})}
    assert not clipped(cards)
    assert "999,999,000" in json.dumps(cards, ensure_ascii=False)


# ---- §5.8 網頁帳本跟 LINE 一致（多幣別）----

def test_web_snapshot_matches_line_multi_currency(ready, client, settings):
    set_group(ready, currency="TWD")
    add(ready, "JPY", 1_000_100, "Remus", ["Remus", "阿明", "小王"])
    add(ready, "TWD", 30000, "阿明", ["Remus", "阿明"])
    ready.send("匯率 JPY 0.2077", user=ADMIN)
    body = snap(ready, settings)
    merged = body["merged"]
    assert merged["base"] == "TWD" and [r["code"] for r in merged["rates"]] == ["JPY"]
    assert body["zero_decimal"] == ["JPY", "KRW", "IDR", "VND"]
    names = {m["id"]: m["name"] for m in body["members"]}
    out = ready.send("結算")
    for t in merged["settlements"][0]["transfers"]:
        assert f"👉 {names[t['from']]} → {names[t['to']]} {currency.format_amount('TWD', t['amount'])}" in out
    jpy = next(s for s in body["settlements"] if s["currency"] == "JPY")
    assert all(v % 100 == 0 for r in jpy["rows"] for _, v in r["shares"])
    assert ledger_web.SCHEMA_VERSION == 1


# ---- codex review 第 1 次 ----

def put_quote(bot, c1, m1, c2, m2, excluded=0, mid=None):
    with bot.db() as conn:
        conn.execute("INSERT INTO fx_quotes (group_id, source_message_id, cur1, cur1_minor, cur2, cur2_minor, rate, "
                     "excluded, created_by, source_event_id, at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                     (GROUP, mid or f"m{random.randrange(10 ** 9)}", c1, m1, c2, m2, "x", excluded, "Uuser1",
                      event_id(bot), NOW))
        conn.commit()


def test_one_off_target_hint_does_not_offer_wrong_pair(ready, fake_fx):
    """§5.3.2：一次性 T ≠ 群組 B 時，「匯率 X 數字」會存成 (X, B)、這次用不到 → 不給這個指令。"""
    ready.send("晚餐 100 我跟阿明分")                                    # MYR；群組 B＝TWD
    out = ready.send("結算 JPY")                                        # 缺 (MYR, JPY)
    assert out.startswith("⚠ 日圓結算需要匯率（缺 MYR）：要固定匯率請先把群組結算幣別改成 JPY 再請管理員設定")
    assert "匯率 MYR 數字" not in out
    out = ready.send("結算")                                            # T＝B：照舊給指令
    assert "管理員 @我 匯率 MYR 數字（1 MYR = ? TWD）" in out
    store_quotes(ready, {"JPY": ("0.195", "0.2077"), "MYR": ("6.74", "8.515")})
    out = ready.send("結算 JPY")                                        # 兆豐交叉：提示也不給錯對的指令
    assert "兆豐現鈔賣出交叉 1 MYR" in out and "請管理員打" not in out
    assert "要固定請先把群組結算幣別改成 JPY，再請管理員設定匯率" in out
    assert "牌價每天變，要固定請管理員打：匯率 MYR 8.515" in ready.send("結算")
    put_quote(ready, "JPY", 4_000_000, "MYR", 8_500)                     # 收據 (MYR, JPY)：T≠B 也不給指令
    out = ready.send("結算 JPY")
    assert "換匯收據加權平均（1 張）" in out and "請管理員打" not in out
    card = settle_fx.no_fx_note("JPY", ["MYR"], short=True, group_base="TWD")
    assert card == "⚠ 日圓結算缺 MYR 匯率（先把結算幣別改成 JPY 再設），先用原幣分開"


def test_receipt_reference_falls_back_per_pair(ready, fake_extractor, fake_fx):
    """live 有回應但沒有這一對 → 用已存的牌價核對，不是直接當沒參考值。"""
    store_quotes(ready, {"MYR": ("6.74", "8.515")})
    fake_fx.body = {"rates": [{"currKey": "JPY|7", "cash": {"bid": "0.195", "ask": "0.2077"},
                               "update": "20261208110700"}]}
    send_receipt(ready, fake_extractor, "810", fxr())                   # TWD 10,000 → MYR 1,180
    assert last_result(ready)["excluded"] is False and len(fake_fx.requests) == 1
    live = fx_rates.board_of({"JPY": Quote("JPY", Decimal("0.195"), Decimal("0.2077"), "t")}, "f", "L")
    stored = fx_rates.board_of({"MYR": Quote("MYR", Decimal("6.74"), Decimal("8.515"), "t")}, "f", "S")
    assert fr.reference(live, stored, "MYR", "TWD") is stored and fr.reference(live, stored, "JPY", "TWD") is live
    mixed = {**stored, **live}                                          # 不同批：交叉不算 live 有
    assert fr.reference(mixed, stored, "JPY", "MYR") is stored


def test_duplicate_receipt_reply_uses_stored_row(ready, fake_extractor, fake_fx):
    send_receipt(ready, fake_extractor, "811", fxr())                   # 查不到牌價 → excluded
    assert last_result(ready)["excluded"] is True
    store_quotes(ready, {"MYR": ("6.74", "8.515")})
    fake_extractor.fx_results = [fxr(fa="20000", ta="2360.00")]          # 這次讀成別的金額、也會通過
    out = ready.send("匯率", quoted="811")
    assert "（這張之前已經算過，沒有重複列入）" in out and "付 TWD 10,000.00 → 收 MYR 1,180.00" in out
    assert "當初沒通過合理性檢查" in out and last_result(ready)["excluded"] is True
    assert ready.rows("SELECT COUNT(*) FROM fx_quotes")[0][0] == 1


def test_personal_view_offset_wording(ready, settings, monkeypatch):
    ready.send("晚餐 100 我跟阿明分")
    add(ready, "TWD", 80000, "阿明", ["Remus", "阿明"])
    ready.send("匯率 8", user=ADMIN)
    with ready.db() as conn:
        reply = commands.query_view(conn, gs(ready, settings), Ctx(GROUP, "x", "Uuser1", "我要付多少", event_at=NOW),
                                    "personal", "all")
    text = reply.texts[0] + json.dumps(reply.messages or [], ensure_ascii=False)
    assert "換算成 TWD 後不用轉帳" in text and "已結清" not in text and "不用收付" not in text


def test_suggested_rate_commands_are_accepted(ready):
    put_quote(ready, "TWD", 12_642_357, "USD", 400_000)                  # USD 4,000 ↔ TWD 126,423.57
    with ready.db() as conn:
        text = fr.average_text(conn, GROUP, "TWD")
        src = settle_fx.choose_rate(conn, GROUP, "USD", "TWD")
    assert "1 USD = 31.6059 TWD" in text and "管理員請打：匯率 USD 31.6059（已四捨五入）" in text
    assert "匯率 USD 31.6059（已四捨五入）" in src.note
    assert settle_fx.parse_rate("USD 31.6059", "TWD")[0] == ("USD", "TWD")
    rng = random.Random(7)
    for _ in range(300):
        value = Fraction(rng.randint(1, 10 ** 10), rng.randint(1, 10 ** 10))
        number = st.rate_cmd("JPY", value).split()[2].split("（")[0]
        assert settle_fx._number(number) > 0                           # 不會被「匯率」指令拒絕
    c = fr.compute(parse_fx_result(fxr(frm="USD", fa="4000", to="TWD", ta="126423.57")))
    assert "打：匯率 USD 31.6059（已四捨五入）" in fr.format_calc(c, None)


@pytest.mark.parametrize("arg", ["MXN 1.7", "mxn 1.7", "1 MXN = 2 TWD"])
def test_explicit_unknown_code_handled_by_rule(ready, fake_extractor, arg):
    assert settle_fx.is_rate_syntax(arg)
    assert "不支援的幣別" in ready.send(f"匯率 {arg}", user=ADMIN)
    assert fake_extractor.text_calls == []                             # 不丟給模型


def test_lead_of_uses_group_settle_currency(settings):
    base = dataclasses.replace(settings, default_currency="MYR")
    assert settle_fx.lead_of(dataclasses.replace(base, settle_currency="original")) == ("MYR",)
    assert settle_fx.lead_of(dataclasses.replace(base, settle_currency="JPY")) == ("MYR", "JPY")


def test_original_order_without_settle_currency(ready):
    set_group(ready, settle_currency="original")                       # 預設 MYR；沒有第二順位 → 其他依代碼
    ready.send("晚餐 100 我跟阿明分")
    add(ready, "TWD", 10000, "Remus", ["Remus", "阿明"])
    add(ready, "AUD", 10000, "Remus", ["Remus", "阿明"])
    out = ready.send("結算")
    heads = [x.split("（")[1].split("，")[0] for x in out.split("\n\n") if x.startswith("💰 結算")]
    assert heads == ["MYR", "AUD", "TWD"]


def test_average_text_all_excluded_and_pair_without_base(ready):
    put_quote(ready, "MYR", 118000, "TWD", 1_000_000, excluded=1)
    put_quote(ready, "MYR", 118000, "TWD", 1_000_000, excluded=1)
    with ready.db() as conn:
        text = fr.average_text(conn, GROUP, "TWD")
    assert text.startswith("💱 換匯收據有 2 張，但都沒通過合理性檢查") and "不用於結算" in text
    put_quote(ready, "JPY", 1_500_000, "KRW", 15_000_000)              # JPY↔KRW，B＝TWD
    put_quote(ready, "JPY", 1_500_000, "USD", 10_000)                  # USD↔JPY：經美金換算（FX-01）
    with ready.db() as conn:
        text = fr.average_text(conn, GROUP, "TWD", usd_leg=True)
    assert "這一對不含結算幣別 TWD，結算成 TWD 用不到" in text and "管理員請打" not in text
    assert "沒有 JPY↔TWD 的收據、管理員也沒設 JPY 匯率時，結算會用這一對經美金換算成 TWD" in text
    assert "結算成 TWD 也會先用這個平均" not in text and "（另有 2 張沒通過合理性檢查，不列入平均）" in text


# ---- codex review 第 2 次：存檔／計算一律精確，捨入只用於顯示 ----

@pytest.mark.parametrize("cmd,stored", [("匯率 JPY 0.20771234", ("0.20771234", "1")),
                                        ("匯率 1 TWD = 4.8123456 JPY", ("1", "4.8123456")),
                                        ("匯率 JPY 12.345678", ("12.345678", "1"))])
def test_typed_rate_stored_exactly(ready, cmd, stored):
    assert "✅" in ready.send(cmd, user=ADMIN)
    assert ready.rows("SELECT num, den FROM fx_rates_set WHERE code='JPY'")[0][:] == stored
    with ready.db() as conn:
        (num, den), = [r[:] for r in conn.execute("SELECT num, den FROM fx_rates_set")]
        assert settle_fx.admin_source("JPY", "TWD", (num, den)).fraction == Fraction(Decimal(num)) / Fraction(Decimal(den))


def test_button_rate_stored_exactly(ready):
    assert "✅" in tap(ready, "cmd=fx_set&c=USD&b=TWD&n=12642357&d=400000&f=1", user=ADMIN)   # 31.6058925：9 位
    assert ready.rows("SELECT num, den FROM fx_rates_set")[0][:] == ("31.6058925", "1")
    assert "✅" in tap(ready, "cmd=fx_set&c=JPY&b=TWD&n=5&d=24&f=1", user=ADMIN)               # 除不盡 → 分子分母
    assert ready.rows("SELECT num, den FROM fx_rates_set WHERE code='JPY'")[0][:] == ("5", "24")


def test_receipt_rate_column_exact():
    assert fr.rate_column(Fraction(12642357, 400000)) == "31.6058925"
    assert fr.rate_column(Fraction(5, 24)) == "5/24"
    assert st.exact_text(Fraction(1, 3)) is None and st.exact_text(Fraction(1, 1024)) == "0.0009765625"


def test_band_is_exact_and_inclusive():
    board = fx_rates.board_of({"JPY": Quote("JPY", Decimal("0.2"), Decimal("0.21"), "t"),
                               "MYR": Quote("MYR", Decimal("7.2"), Decimal("7.5"), "t")}, "f", "b")
    lo, hi = fx_rates.band(board, "JPY", "MYR")
    assert lo == Fraction(2, 10) / Fraction(75, 10) * Fraction(7, 10) == Fraction(7, 375)
    c = fr.compute(parse_fx_result(fxr(frm="JPY", fa="375", to="MYR", ta="7")))   # 1 JPY = 7／375 MYR：剛好下界
    assert c.rate == lo and fr.judge(c, board).excluded is False
    c = fr.compute(parse_fx_result(fxr(frm="JPY", fa="376", to="MYR", ta="7")))
    assert fr.judge(c, board).excluded is True


def test_web_spending_order_matches_line(ready, settings):
    set_group(ready, currency="TWD", settle_currency="JPY")
    add(ready, "AUD", 10000, "Remus", ["Remus", "阿明"])
    add(ready, "JPY", 120000, "Remus", ["Remus", "阿明"])
    add(ready, "TWD", 10000, "Remus", ["Remus", "阿明"])
    body = snap(ready, settings)
    assert [s["currency"] for s in body["spending"]] == ["TWD", "JPY", "AUD"]


# ---- codex review 第 3 次 ----

def test_stored_receipt_without_payer_shows_no_direction(ready):
    put_quote(ready, "MYR", 118000, "TWD", 1_000_000, mid="old-1")      # 舊資料：paid_code NULL
    with ready.db() as conn:
        c = fr.stored_calc(conn, GROUP, "old-1")
    assert c.paid is None
    text = fr.format_calc(c, None, duplicate=True)
    assert "💱 換匯收據：MYR 1,180.00 ⇄ TWD 10,000.00" in text and "付 " not in text


def test_printed_only_unverified_has_reason_and_no_button(ready, fake_extractor, fake_fx):
    printed = fxr(fa=None, ta=None, rate="8.47", direction="from_per_to")   # 1 MYR = 8.47 TWD
    out = send_receipt(ready, fake_extractor, "820", printed)            # 兆豐 503、沒有存過的牌價
    assert "查不到兆豐牌價可以核對" in out and "不提供按鈕" in out and "匯率 MYR 8.47" in out
    assert "fx_button" not in last_result(ready) and last_result(ready)["excluded"] is True
    store_quotes(ready, {"MYR": ("6.74", "8.515")})
    out = send_receipt(ready, fake_extractor, "821", printed)            # 有參考值、合理 → 照舊給按鈕
    assert "不提供按鈕" not in out and last_result(ready)["fx_button"]["c"] == "MYR"
    out = send_receipt(ready, fake_extractor, "822", fxr(fa=None, ta=None, rate="85", direction="from_per_to"))
    assert "跟兆豐牌價差很多" in out and "fx_button" not in last_result(ready)


def test_offset_keeps_rate_note(ready, fake_fx):
    set_group(ready, currency="TWD")
    fake_fx.body = {"rates": [{"currKey": "IDR|20", "cash": {"bid": "0.0015", "ask": "0.0021"},
                               "update": "20261208110700"}]}
    add(ready, "IDR", 100_000_000, "Remus", ["Remus", "阿明"])            # 1,000,000 IDR → 2,100 TWD
    add(ready, "TWD", 210000, "阿明", ["Remus", "阿明"])
    out = ready.send("結算")
    assert out.startswith("💰 換算成 TWD 後不用轉帳") and "IDR 牌價精度低" in out
    assert "牌價每天變，要固定請管理員打：匯率 IDR 0.0021" in out


@pytest.mark.parametrize("frm,fa,to,ta", [(None, None, None, None), ("TWD", "10000", None, "1180"),
                                          (None, "10000", "MYR", "1180")])
def test_legacy_direction_infers_pair(frm, fa, to, ta):
    c = fr.compute(parse_fx_result(fxr(frm=frm, fa=fa, to=to, ta=ta, rate="8.47", direction="TWD_per_MYR")))
    assert (c.cur1, c.cur2) == ("MYR", "TWD")
    if frm or to:
        assert c.rate == Fraction(1_000_000, 118_000) and c.paid == "TWD"
    else:
        assert c.rate == Fraction("8.47") and c.cur1_minor is None
    assert isinstance(fr.compute(parse_fx_result(fxr(frm="JPY", fa=None, to=None, ta=None, rate="8.47",
                                                     direction="TWD_per_MYR"))), str)


def test_rate_examples_never_use_base_currency(ready):
    for base in ("TWD", "JPY", "KRW", "USD"):
        ex = fx_rates.rate_example(base)
        assert f"1 {base} = ? {base}" not in ex and f"匯率 {base} " not in ex
        fmt = settle_fx.rate_format(base)
        assert f"匯率 {base} " not in fmt
    assert settle_fx.rate_format("JPY") == "匯率格式：匯率 USD 數字（1 USD = ? JPY）、匯率 1 JPY = 數字 USD"
    set_group(ready, currency="JPY", settle_currency="JPY")
    assert "例：匯率 USD 數字（1 USD = ? JPY）" in ready.send("匯率 7", user=ADMIN)
    assert "匯率 USD 數字" in ready.send("匯率 1 JPY = 2 MXN", user=ADMIN)
    assert "例：匯率 USD 數字（1 USD = ? JPY）" in ready.send("匯率")
