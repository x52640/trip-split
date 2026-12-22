"""多幣別 D 批（規格 §5.6 國家清單、§5.4 結算幣別設定）：國家表、沒有 LIFF 時用按鈕選到每一國、
跨時區改國家的保存期限與日期驗證、結算幣別按鈕／打字／設定網頁。"""

from __future__ import annotations

import json
import shutil
import subprocess
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs
from zoneinfo import ZoneInfo

import pytest

from app import currency, group_conf, setup
from app.commands.liff_setup import setup_data
from app.liff import BAD_TEXT, SetupEntry, format_setup, parse_setup

from .conftest import ADMIN
from .test_m4d import NEW, Tapper, conf, enable, quick

SETUP_JS = Path(__file__).resolve().parent.parent / "app" / "static" / "liff" / "setup.js"
NODE = pytest.mark.skipif(shutil.which("node") is None, reason="沒有 node")


@pytest.fixture
def tap(bot):
    return Tapper(bot)


# ---- 國家表 ----

def test_country_table_is_consistent():
    names = [v[0] for v in group_conf.COUNTRIES.values()]
    assert len(names) == len(set(names)), "名稱要唯一（設定訊息用名稱辨識）"
    for code, (name, flag, cur, tz) in group_conf.COUNTRIES.items():
        assert name.strip() == name and not BAD_TEXT.search(name), name
        assert currency.is_supported(cur), (code, cur)
        ZoneInfo(tz)                                                   # 時區都查得到
        assert group_conf.country_by_name(name) == code
        assert len(f"{flag} {name}") <= 20                             # 按鈕標籤上限
    assert list(group_conf.COUNTRIES)[:2] == ["TW", "MY"]
    for code in ("JP", "KR", "TH", "SG", "HK", "MO", "CN", "VN", "ID", "PH", "US-W", "US-E", "GB", "FR", "DE",
                 "IT", "ES", "NL", "AU-E", "NZ", "CA-E", "CA-W", "CH"):
        assert code in group_conf.COUNTRIES
    assert group_conf.COUNTRIES["US-W"][3] != group_conf.COUNTRIES["US-E"][3]       # 多時區國家拆開
    assert group_conf.country_by_name("火星") is None


def _country_buttons(view) -> list[dict]:
    return [parse_qs(a["data"]) for a in view[2]]


def test_every_country_reachable_by_buttons():
    """沒有 LIFF：第 0 頁常用 8 國＋〔🌏 更多國家〕，一路翻頁全部選得到，每頁 ≤ 13 顆（quick reply 上限）。"""
    seen: list[str] = []
    page, pages_seen = 0, []
    while page not in pages_seen:
        pages_seen.append(page)
        view = setup.country_view(True, None, False, page)
        btns = _country_buttons(view)
        assert len(btns) <= 13
        seen += [b["v"][0] for b in btns if b["step"] == ["country"]]
        nav = [b for b in btns if b["step"] == ["country_page"]]
        assert len(nav) == 1 and nav[0]["w"] == ["1"]
        page = int(nav[0]["v"][0])
    assert page == 0 and len(pages_seen) >= 2
    assert seen == list(group_conf.COUNTRIES)
    assert [b["v"][0] for b in _country_buttons(setup.country_view(False, None, False))][:8] == \
        ["TW", "MY", "JP", "KR", "TH", "SG", "HK", "MO"]


def test_wizard_more_countries_then_pick_ninth(bot, tap):
    enable(bot, tap)
    out = tap("cmd=setup&step=country_page&v=1&w=1")
    assert "要去哪個國家" in out
    datas = [a["data"] for a in quick(bot.line)]
    assert "cmd=setup&step=country&v=CN&w=1" in datas and "cmd=setup&step=country&v=TW&w=1" not in datas
    last = datas[-1]
    assert last.startswith("cmd=setup&step=country_page&v=")
    out = tap("cmd=setup&step=country&v=VN&w=1")
    assert "✅ 國家：🇻🇳 越南（幣別 VND）" in out and "出發日" in out          # 精靈接下一步
    row = conf(bot)
    assert (row["country"], row["currency"], row["tz"]) == ("VN", "VND", "Asia/Ho_Chi_Minh")


def test_country_page_rejects_bad_page():
    for bad in ("-1", "x", "", "99"):
        assert setup.parse({"postback": {"data": f"cmd=setup&step=country_page&v={bad}"}}) is None
    assert setup.parse({"postback": {"data": "cmd=setup&step=country&v=XX"}}) is None
    assert setup.parse({"postback": {"data": "cmd=setup&step=country&v=US-W"}})[1]["v"] == "US-W"


def test_country_page_needs_editor(bot, tap):
    enable(bot, tap)
    assert "只有管理員或共同管理員" in tap("cmd=setup&step=country_page&v=1", user="Uming")


def test_japan_saves_jpy_default_currency(bot, tap):
    """設定日本：group_settings.currency 存 JPY（v19 允許）；Settings 預設幣別跟著變。"""
    enable(bot, tap)
    tap("cmd=setup&step=country&v=JP&w=1")
    row = conf(bot)
    assert (row["country"], row["currency"], row["tz"]) == ("JP", "JPY", "Asia/Tokyo")
    with bot.db() as c:
        gs = group_conf.apply(bot.client.app_state.settings, group_conf.load(c, NEW, bot.client.app_state.settings))
    assert gs.default_currency == "JPY" and gs.tz_display == "Asia/Tokyo"


# ---- 跨時區改國家：保存期限 ----

LATE_UTC = "2026-12-17T15:30:00.000Z"      # 台北 12/17 23:30、東京 12/18 00:30、洛杉磯 12/17 07:30


def _set(bot, **values):
    with bot.db() as c:
        sets = ", ".join(f"{k}=?" for k in values)
        c.execute(f"UPDATE group_settings SET {sets} WHERE group_id=?", (*values.values(), NEW))


def test_change_country_without_trip_end_recomputes_retention(bot, tap):
    enable(bot, tap)
    tap("cmd=setup&step=country&v=TW&w=1")
    _set(bot, enabled_at=LATE_UTC, trip_started_at=LATE_UTC, retention_until="2027-02-15",
         setup_step="done")                                             # 台北起算日 12/17＋60
    out = tap("cmd=setup&step=country&v=JP")
    assert conf(bot)["retention_until"] == "2027-02-16"                 # 東京起算日 12/18＋60
    assert "2027-02-16" not in out and "2/16" not in out        # GROUP_DELETION=off：不公告日期（§5.0）
    tap("cmd=setup&step=country&v=US-W")
    assert conf(bot)["retention_until"] == "2027-02-15"                 # 洛杉磯 12/17＋60


def test_change_country_with_trip_end_keeps_retention(bot, tap):
    enable(bot, tap)
    tap("cmd=setup&step=country&v=TW&w=1")
    _set(bot, enabled_at=LATE_UTC, trip_start="2027-01-09", trip_end="2027-01-16", retention_until="2027-02-06",
         setup_step="done")
    tap("cmd=setup&step=country&v=JP")
    assert conf(bot)["retention_until"] == "2027-02-06"


def test_country_values_same_country_no_change():
    gc = group_conf.GroupConf("G", True, True, "TW", "TWD", "Asia/Taipei", None, None, 4, date(2027, 2, 15), True,
                              frozenset(), "done", LATE_UTC)
    assert "retention_until" not in setup.country_values(gc, "TW")
    assert setup.country_values(gc, "JP")["retention_until"] == "2027-02-16"


def test_country_values_fallback_day_uses_new_timezone():
    """沒有啟用紀錄（enabled_at NULL）：備援的「今天」用新國家時區（UTC 12/17 15:30＝台北 23:30、東京 12/18）。"""
    from datetime import UTC
    gc = group_conf.GroupConf("G", True, True, "TW", "TWD", "Asia/Taipei", None, None, 4, date(2027, 2, 15), True,
                              frozenset(), "done", None)
    now = datetime(2026, 12, 17, 15, 30, tzinfo=UTC)
    assert setup.country_values(gc, "JP", now)["retention_until"] == "2027-02-16"        # 東京 12/18＋60
    assert setup.country_values(gc, "US-W", now)["retention_until"] == "2027-02-15"      # 洛杉磯 12/17＋60


# ---- 結算幣別：按鈕、打字 ----

def _ready(bot, tap, country="MY"):
    enable(bot, tap)
    tap(f"cmd=setup&step=country&v={country}&w=1")
    _set(bot, setup_step="done")


def test_settle_picker_buttons(bot, tap):
    _ready(bot, tap, "JP")
    out = tap("cmd=setup&step=settle_pick")
    assert "目前：台幣合併（TWD）" in out
    datas = [a["data"] for a in quick(bot.line)]
    assert datas == ["cmd=setup&step=settle_cur&v=TWD", "cmd=setup&step=settle_cur&v=JPY",
                     "cmd=setup&step=settle_cur&v=original", "cmd=setup&step=settle_other"]
    labels = [a["label"] for a in quick(bot.line)]
    assert labels[0] == "✅ 台幣合併" and labels[1] == "日圓合併"
    out = tap("cmd=setup&step=settle_cur&v=JPY")
    assert "✅ 結算幣別：日圓合併（JPY）" in out and "結算幣別：日圓合併（JPY）" in out
    assert conf(bot)["settle_currency"] == "JPY"
    with bot.db() as c:
        assert group_conf.load(c, NEW, bot.client.app_state.settings).settle_currency == "JPY"


def test_settle_picker_twd_group_and_other_current(bot, tap):
    _ready(bot, tap, "TW")
    tap("cmd=setup&step=settle_pick")
    assert [a["data"] for a in quick(bot.line)] == [                    # 台灣群組：預設幣別＝台幣，不重複
        "cmd=setup&step=settle_cur&v=TWD", "cmd=setup&step=settle_cur&v=original", "cmd=setup&step=settle_other"]
    tap("cmd=setup&step=settle_cur&v=USD")                              # 舊格式 postback，v＝任何支援幣別
    assert conf(bot)["settle_currency"] == "USD"
    tap("cmd=setup&step=settle_pick")
    labels = [a["label"] for a in quick(bot.line)]
    assert "✅ 美金合併" in labels                                        # 目前是其他幣別也看得到


def test_old_postbacks_still_work(bot, tap):
    _ready(bot, tap)
    tap("cmd=setup&step=settle_cur&v=original")
    assert conf(bot)["settle_currency"] == "original"
    tap("cmd=setup&step=settle_cur&v=TWD")
    assert conf(bot)["settle_currency"] == "TWD"


def test_settle_other_and_typed(bot, tap):
    _ready(bot, tap)
    out = tap("cmd=setup&step=settle_other")
    assert "@我 結算幣別 日圓" in out and "韓元 KRW" in out
    assert [a["data"] for a in quick(bot.line)] == ["cmd=setup&step=settle_pick"]
    out = bot.send("結算幣別 韓元", user=ADMIN, group=NEW)
    assert "✅ 結算幣別：韓元合併（KRW）" in out and conf(bot)["settle_currency"] == "KRW"
    bot.send("結算幣別 jpy", user=ADMIN, group=NEW)
    assert conf(bot)["settle_currency"] == "JPY"
    bot.send("結算幣別 原幣", user=ADMIN, group=NEW)
    assert conf(bot)["settle_currency"] == "original"
    out = bot.send("結算幣別 南非幣", user=ADMIN, group=NEW)
    assert "ZAR 沒有兆豐牌價，不能當結算幣別" in out and conf(bot)["settle_currency"] == "original"
    out = bot.send("結算幣別 火星幣", user=ADMIN, group=NEW)
    assert "不認得「火星幣」" in out and conf(bot)["settle_currency"] == "original"
    out = bot.send("結算幣別", user=ADMIN, group=NEW)
    assert "「結算」要用哪個幣別" in out


def test_settle_typed_needs_editor(bot, tap):
    _ready(bot, tap)
    out = bot.send("結算幣別 日圓", user="Uming", group=NEW)
    assert "只有管理員或共同管理員" in out and conf(bot)["settle_currency"] == "TWD"
    assert "只有管理員或共同管理員" in tap("cmd=setup&step=settle_pick", user="Uming")


def test_group_conf_loads_any_supported_settle_currency(bot, tap):
    _ready(bot, tap)
    for value, expect in (("USD", "USD"), ("original", "original"), ("ZAR", "TWD"), ("MXN", "TWD")):   # 不能當結算幣別、不支援 → 預設
        _set(bot, settle_currency=value)
        with bot.db() as c:
            assert group_conf.load(c, NEW, bot.client.app_state.settings).settle_currency == expect


def test_settle_label():
    assert group_conf.settle_label("TWD") == "台幣合併（TWD）"
    assert group_conf.settle_label("original") == "原幣分開"
    assert group_conf.settle_label("JPY") == "日圓合併（JPY）"


# ---- 設定網頁：結算幣別欄位、每國的「今天」 ----

@pytest.mark.parametrize("entry,text", [
    (SetupEntry("K7Q2", settle="JPY"), "⚙️ 設定：結算 JPY｜群組碼 K7Q2"),
    (SetupEntry("K7Q2", settle="original"), "⚙️ 設定：結算 原幣分開｜群組碼 K7Q2"),
    (SetupEntry("K7Q2", "日本", None, None, 4, True, "TWD"),
     "⚙️ 設定：國家 日本｜出發 未定｜回程 未定｜人數 4｜結算 TWD｜群組碼 K7Q2"),
])
def test_setup_message_settle_round_trip(entry, text):
    assert format_setup(entry) == text and parse_setup(text) == entry


@NODE
def test_js_builds_settle_like_python():
    cases = [{"code": "K7Q2", "settle": "JPY"}, {"code": "K7Q2", "settle": "original"},
             {"code": "K7Q2", "country": "日本", "dates": True, "start": None, "end": None, "members": 4,
              "settle": "TWD"}]
    script = ("const {buildSetup} = require(process.argv[1]);"
              "console.log(JSON.stringify(JSON.parse(process.argv[2]).map(buildSetup)));")
    out = subprocess.run(["node", "-e", script, str(SETUP_JS), json.dumps(cases, ensure_ascii=False)],
                         capture_output=True, text=True, check=True).stdout
    assert json.loads(out) == [format_setup(SetupEntry("K7Q2", settle="JPY")),
                               format_setup(SetupEntry("K7Q2", settle="original")),
                               format_setup(SetupEntry("K7Q2", "日本", None, None, 4, True, "TWD"))]


@NODE
def test_js_sends_settle_only_when_changed_and_checks_with_country_today():
    data = {"groupCode": "K7Q2", "firstTime": False,
            "current": {"country": "TW", "start": None, "end": None, "members": 4, "settle": "TWD"},
            "countries": [{"code": "TW", "name": "台灣", "today": "2026-12-17"},
                          {"code": "JP", "name": "日本", "today": "2026-12-18"}],
            "rules": {"today": "2026-12-17", "startPastDays": 30, "startFutureDays": 365, "maxTripDays": 90,
                      "endPastDays": 14, "minMembers": 2, "maxMembers": 8, "registered": 0}}
    forms = [{"country": "TW", "start": None, "end": None, "members": 4, "settle": "JPY"},
             {"country": "TW", "start": None, "end": None, "members": 4, "settle": "TWD"},
             {"country": "JP", "start": "2026-11-17", "end": None, "members": 4, "settle": "TWD"},
             {"country": "TW", "start": "2026-11-17", "end": None, "members": 4, "settle": "TWD"}]
    script = ("const {buildSetup, setupEntry, checkSetup} = require(process.argv[1]);"
              "const [forms, data] = JSON.parse(process.argv[2]);"
              "const b = (f) => { try { return buildSetup(setupEntry(f, data)); } catch (e) { return null; } };"
              "console.log(JSON.stringify(forms.map((f) => [b(f), checkSetup(f, data).dateErr])));")
    out = json.loads(subprocess.run(["node", "-e", script, str(SETUP_JS), json.dumps([forms, data],
                                    ensure_ascii=False)], capture_output=True, text=True, check=True).stdout)
    assert out[0][0] == "⚙️ 設定：結算 JPY｜群組碼 K7Q2"
    assert out[1][0] is None                                             # 沒變動不能送
    assert "出發日要在" in out[2][1]                                       # 日本的今天 12/18：11/17 是 31 天前
    assert out[3][1] == ""                                               # 台灣的今天 12/17：剛好 30 天前


def test_setup_data_has_country_today_and_settle_options(bot, tap):
    enable(bot, tap)
    st = bot.client.app_state
    body = setup_data(st.db, st.settings, NEW, ADMIN)
    assert body["current"]["settle"] == "TWD"
    by = {c["code"]: c for c in body["countries"]}
    for code, (_, _, cur, tz) in group_conf.COUNTRIES.items():
        assert by[code]["currency"] == cur
        assert by[code]["today"] in ((datetime.now(ZoneInfo(tz)).date() + timedelta(days=d)).isoformat()
                                     for d in (-1, 0))
    values = [o["value"] for o in body["settleOptions"]]
    assert values[:2] == ["TWD", "original"] and set(values) == set(group_conf.SETTLE_CURRENCIES)


