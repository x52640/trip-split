"""結算幣別（2026-12-10）：群組設定 TWD（預設）／原幣分開、migration v15、「結算」照設定、原幣結算、
沒匯率退回原幣、匯率來源文字、兆豐牌價快取（fx_live_quotes）、個人收付、網頁帳本 TWD 區塊、模型的 settle_currency。"""

from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import pytest

from app import commands, fx_rates, group_conf, setup
from app.db import MIGRATIONS, connect, migrate, utc_iso
from app.extractor import parse_text_intent
from app.fx_rates import Quote

from .conftest import ADMIN, GROUP, intent, post_events
from .test_flex import postback_event
from .test_fx_rates import board

JS = Path(__file__).resolve().parent.parent / "app" / "static" / "liff" / "ledger.js"


@pytest.fixture
def ready(bot):
    bot.setup_roster()
    bot.n = 100
    return bot


def last_result(bot) -> dict:
    return json.loads(bot.rows("SELECT result_json FROM event_jobs WHERE result_json IS NOT NULL "
                               "ORDER BY rowid DESC LIMIT 1")[0][0])


def tap(bot, data: str, user: str = "Uuser1") -> str:
    bot.n += 1
    post_events(bot.client, [postback_event(f"P{bot.n}", data, user=user)])
    bot.drain()
    return bot.line.texts()[-1]


def set_currency(bot, value: str) -> None:
    with bot.db() as conn:
        conn.execute("UPDATE group_settings SET settle_currency=? WHERE group_id=?", (value, GROUP))


def quick_data(bot) -> list[str]:
    last = bot.line.replies[-1]["messages"][-1]
    return [i["action"].get("data", "") for i in last.get("quickReply", {}).get("items", [])]


# ---- migration／設定 ----

def test_migration_v15_sets_existing_groups_to_twd(tmp_path: Path):
    path = tmp_path / "ledger.db"
    conn = connect(path)
    for step in MIGRATIONS[:14]:
        if callable(step):
            step(conn)
        else:
            for stmt in step.split(";"):
                if stmt.strip():
                    conn.execute(stmt)
    conn.execute("PRAGMA user_version = 14")
    conn.execute("INSERT INTO groups (group_id, created_at) VALUES ('Cold', 'x')")
    conn.execute("INSERT INTO group_settings (group_id, enabled, settle_mentions, updated_at) VALUES ('Cold', 1, 0, 'x')")
    conn.close()
    assert migrate(path) == len(MIGRATIONS) == 20
    with connect(path) as c:
        assert c.execute("SELECT settle_currency, settle_mentions FROM group_settings").fetchone()[:] == ("TWD", 0)
        assert c.execute("SELECT COUNT(*) FROM fx_live_quotes").fetchone()[0] == 0
        c.execute("UPDATE group_settings SET settle_currency='USD'")       # v19：任何幣別代碼都可（程式驗支援）
        for bad in ("usd", "US", "TWDX", ""):                                 # 格式不對仍被 CHECK 擋
            with pytest.raises(Exception):
                c.execute("UPDATE group_settings SET settle_currency=?", (bad,))


def test_group_conf_default_and_apply(ready, settings):
    with ready.db() as conn:
        assert group_conf.load(conn, GROUP, settings).settle_currency == "TWD"
        assert group_conf.load(conn, "Cnone", settings).settle_currency == "TWD"   # 沒有那一列也是 TWD
        conn.execute("BEGIN")
        group_conf.update(conn, GROUP, settle_currency="original")
        conn.execute("COMMIT")
        gs = group_conf.apply(settings, group_conf.load(conn, GROUP, settings))
    assert gs.settle_currency == "original"
    assert commands.target_code(gs, None) is None and commands.target_code(gs, "TWD") == "TWD"   # target（§5.4）
    assert commands.target_code(gs, "JPY") == "JPY" and commands.base_currency(gs) == "TWD"     # 原幣分開時 B＝TWD


def test_setup_summary_shows_and_admin_toggles(ready, fake_line):
    out = ready.send("設定")
    assert "結算幣別：台幣合併" in out
    out = ready.send("設定", user=ADMIN)
    labels = [i["action"]["label"] for i in fake_line.replies[-1]["messages"][-1]["quickReply"]["items"]]
    assert "💱 結算幣別" in labels                       # 多幣別：一顆〔💱 結算幣別〕→ 選擇卡（舊 postback 仍可用）
    assert "只有管理員或共同管理員" in tap(ready, "cmd=setup&step=settle_cur&v=original", user="Uming")
    assert ready.rows("SELECT settle_currency FROM group_settings")[0][0] == "TWD"
    out = tap(ready, "cmd=setup&step=settle_cur&v=original", user=ADMIN)
    assert "✅ 結算幣別：原幣分開" in out and "結算幣別：原幣分開" in out
    assert ready.rows("SELECT settle_currency FROM group_settings")[0][0] == "original"
    tap(ready, "cmd=setup&step=settle_cur&v=TWD", user=ADMIN)
    assert ready.rows("SELECT settle_currency FROM group_settings")[0][0] == "TWD"


def test_setup_parse_rejects_bad_value():
    """多幣別：v＝任何支援幣別都收（USD 不再被拒）；格式不對或不支援的代碼 → 忽略。"""
    for bad in ("usd", "ZAR", "XYZ", "TW", "", "Original"):
        assert setup.parse({"postback": {"data": f"cmd=setup&step=settle_cur&v={bad}"}}) is None, bad
    for ok in ("original", "TWD", "USD", "JPY"):
        assert setup.parse({"postback": {"data": f"cmd=setup&step=settle_cur&v={ok}"}})[0] == "settle_cur"


# ---- LINE 結算 ----

def test_default_settle_is_twd_with_rate_source(ready):
    ready.send("晚餐 100 我跟阿明分")
    ready.send("計程車 TWD 300 我跟阿明分", user="Uwang")
    ready.send("匯率 7.05", user=ADMIN)
    out = ready.send("結算")
    assert "💰 結算（TWD，2 筆，匯率 1 MYR = 7.05 TWD（管理員設定））" in out
    assert "MYR" not in out.replace("1 MYR", "")
    r = last_result(ready)
    assert (r["currency"], r["rate"], r["rate_source"]) == ("TWD", "7.05", "匯率 1 MYR = 7.05 TWD（管理員設定）")
    assert "cmd=settle_orig" in quick_data(ready)                       # 另一種：原幣結算
    for text in ("原幣結算", "結算 原幣"):
        out = ready.send(text)
        assert "💰 結算（MYR，1 筆）" in out and "💰 結算（TWD，1 筆）" in out
        assert last_result(ready)["currency"] == "original"
    assert "💰 結算（MYR，1 筆）" in tap(ready, "cmd=settle_orig")
    assert "💰 結算（TWD，2 筆，匯率" in tap(ready, "cmd=settle")
    assert "🧮 結算推演（TWD，2 筆，匯率 1 MYR = 7.05 TWD（管理員設定），MYR 逐筆換算）" in ready.send("結算 明細")
    assert "🧮 結算推演（MYR" in ready.send("結算 明細 原幣")


def test_original_setting_and_explicit_twd(ready):
    set_currency(ready, "original")
    ready.send("晚餐 100 我跟阿明分")
    ready.send("匯率 8", user=ADMIN)
    assert ready.send("結算").startswith("💰 結算（MYR，1 筆）")
    assert "cmd=settle_twd" in quick_data(ready)
    assert "💰 結算（TWD，1 筆，匯率 1 MYR = 8 TWD（管理員設定））" in ready.send("結算 台幣")
    assert "💰 結算（TWD" in ready.send("台幣結算")


def test_no_rate_falls_back_to_original_with_hint(ready, fake_fx):
    ready.send("晚餐 100 我跟阿明分")
    out = ready.send("結算")                                           # 兆豐 503、沒有快取
    assert out.startswith("⚠ 台幣結算需要匯率（缺 MYR）：管理員 @我 匯率 MYR 數字")
    assert "💰 結算（MYR，1 筆）" in out and "TWD" not in out.split("\n\n", 1)[1]
    r = last_result(ready)
    assert r["currency"] == "original" and r["fx_missing"] == ["MYR"] and "rate" not in r
    assert len(fake_fx.requests) == 1
    assert "cmd=settle_twd" in quick_data(ready)


def test_twd_only_ledger_needs_no_rate(ready, fake_fx):
    ready.send("計程車 TWD 300 我跟阿明分")
    out = ready.send("結算")
    assert out.startswith("💰 結算（TWD，1 筆）") and "匯率" not in out
    assert fake_fx.requests == [] and "fx_missing" not in last_result(ready)


def test_live_quote_saved_then_cached_when_mega_fails(ready, fake_fx):
    ready.send("晚餐 100 我跟阿明分")
    fake_fx.body = board()
    out = ready.send("結算")
    assert "兆豐現鈔賣出 1 MYR = 8.515 TWD（2026-12-08 11:07 牌價，" in out and "查）" in out
    assert "牌價每天變，要固定請管理員打：匯率 MYR 8.515" in out and "👉 阿明 → Remus 425.75" in out
    (sell, quoted, fetched), = ready.rows("SELECT cash_sell, quoted_at, fetched_at FROM fx_live_quotes WHERE code='MYR'")
    assert (sell, quoted) == ("8.5150", "2026-12-08 11:07") and fetched.endswith("Z")
    assert ready.rows("SELECT MAX(num) FROM fx_rates_set WHERE code='MYR' AND base='TWD'")[0][0] is None       # 不設成結算匯率
    # 兆豐查不到（FxClient 有 10 分鐘快取 → 清掉再試）：改用 bot 最近一次查到的牌價
    ready.client.app_state.worker.fx._cache = None
    fake_fx.body = None
    out = ready.send("結算")
    assert "兆豐現鈔賣出 1 MYR = 8.515 TWD（2026-12-08 11:07 牌價，" in out and "👉 阿明 → Remus 425.75" in out


def test_choose_rate_cached_quote_then_admin(ready):
    ready.send("晚餐 100 我跟阿明分")
    with ready.db() as conn:
        assert commands.choose_rate(conn, GROUP) is None
        conn.execute("BEGIN")
        fx_rates.save_quotes(conn, {"MYR": Quote("MYR", Decimal("6.74"), Decimal("8.515"), "2026-12-08 11:07")},
                             "2026-12-10T06:05:00.000Z")
        conn.execute("COMMIT")
        src = commands.choose_rate(conn, GROUP)
    assert src.kind == "live" and src.label == "兆豐現鈔賣出 1 MYR = 8.515 TWD（2026-12-08 11:07 牌價，12-10 14:05 查）"
    ready.send("匯率 8", user=ADMIN)
    with ready.db() as conn:
        assert commands.choose_rate(conn, GROUP).kind == "admin"


def test_mentions_use_twd(ready, monkeypatch):
    worker = ready.client.app_state.worker
    monkeypatch.setattr(worker, "_settings", replace(worker._settings, settle_flex=True))
    ready.send("晚餐 100 我跟阿明分")
    ready.send("匯率 8", user=ADMIN)
    ready.send("結算")
    msgs = ready.line.replies[-1]["messages"]
    assert msgs[0]["type"] == "flex" and "TWD" in msgs[0]["altText"]
    assert msgs[1]["type"] == "textV2" and msgs[1]["text"] == "{m2} 要轉 TWD 400.00 給 {m1}"


def test_no_rate_flex_card_note(ready, monkeypatch):
    worker = ready.client.app_state.worker
    monkeypatch.setattr(worker, "_settings", replace(worker._settings, settle_flex=True))
    ready.send("晚餐 100 我跟阿明分")
    ready.send("結算")
    msg = ready.line.replies[-1]["messages"][0]
    card = commands.settle_fx.no_fx_note("TWD", ["MYR"], short=True)
    assert card == "⚠ 台幣結算缺 MYR 匯率（管理員 @我 匯率 MYR 數字），先用原幣分開"
    assert msg["altText"].startswith(card + "｜結算：")
    header = [c["text"] for c in msg["contents"]["header"]["contents"]]
    assert header[1].startswith(card)


# ---- 模型產生的結算 ----

@pytest.mark.parametrize("cur,expect", [(None, "💰 結算（TWD"), ("TWD", "💰 結算（TWD"), ("original", "💰 結算（MYR")])
def test_llm_settle_follows_setting(ready, fake_extractor, cur, expect):
    ready.send("晚餐 100 我跟阿明分")
    ready.send("匯率 8", user=ADMIN)
    fake_extractor.text_results = [intent("settle", settle_currency=cur)]
    assert ready.send("帳務現在是怎樣").startswith(expect)


def test_llm_settle_live_quote(ready, fake_extractor, fake_fx):
    ready.send("晚餐 100 我跟阿明分")
    fake_fx.body = board()
    fake_extractor.text_results = [intent("settle")]
    assert "兆豐現鈔賣出 1 MYR = 8.515 TWD" in ready.send("誰欠誰")


def test_llm_commands_settle_original(ready, fake_extractor):
    ready.send("晚餐 100 我跟阿明分")
    ready.send("匯率 8", user=ADMIN)
    fake_extractor.text_results = [{**intent("command"), "commands": [{"name": "結算", "args": "原幣"}]}]
    assert "💰 結算（MYR，1 筆）" in ready.send("幫我用原幣結算一下")


def test_parse_accepts_original_and_supported_codes():
    """多幣別 §5.5：settle_currency＝original／任何支援的 ISO 碼／null；不支援或格式不對 → schema 錯。"""
    base = intent("settle", settle_currency="original")
    assert parse_text_intent(base).settle_currency == "original"
    assert parse_text_intent(intent("settle", settle_currency="USD")).settle_currency == "USD"
    for bad in ("ZAR", "usd", "台幣"):
        with pytest.raises(Exception):
            parse_text_intent(intent("settle", settle_currency=bad))


# ---- 個人收付 ----

def test_personal_view_twd(ready, fake_extractor):
    ready.send("晚餐 100 我跟阿明分")
    ready.send("匯率 8", user=ADMIN)
    fake_extractor.text_results = [{**intent("query"), "view": "personal", "person": "m2", "date_scope": "all"}]
    out = ready.send("阿明要付多少")
    assert "要付 TWD 400.00" in out and "合併台幣：匯率 1 MYR = 8 TWD（管理員設定）" in out
    assert "MYR（全部）消費 50.00" in out                                # 消費／墊付照舊原幣
    set_currency(ready, "original")
    fake_extractor.text_results = [{**intent("query"), "view": "personal", "person": "m2", "date_scope": "all"}]
    assert "要付 MYR 50.00" in ready.send("阿明要付多少")
