"""設定網頁（2026-12-16）：啟用後只出一張〔⚙️ 開始設定〕→ LIFF 頁一次填國家、日期、人數 → 送出「⚙️ 設定：…」
→ 機器人用發訊者身分重查權限、用精靈同一套規則套用 → 一張給大家看的卡。沒設 LIFF：精靈完全照舊。"""

from __future__ import annotations

import dataclasses
import json
import shutil
import subprocess
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest

from app import group_conf, liff, setup
from app.fx_rates import FxClient
from app.liff import FormatError, SetupEntry, format_setup, parse_setup
from app.line_client import LineClient
from app.main import create_app

from .conftest import ADMIN, GROUP, post_events, text_event
from .test_flex import buttons
from .test_liff import CHANNEL, LIFF_ID, FakeVerifier
from .test_m4d import NEW, Tapper

JS = Path(__file__).resolve().parent.parent / "app" / "static" / "liff" / "setup.js"
ADD_JS = JS.with_name("add.js")
NODE = pytest.mark.skipif(shutil.which("node") is None, reason="沒有 node")
KL = ZoneInfo("Asia/Kuala_Lumpur")


@pytest.fixture
def settings(settings, request):
    settings = dataclasses.replace(settings, settle_flex="plain" not in request.node.name)
    if "liff_off" in request.node.name:
        return settings
    return dataclasses.replace(settings, liff_id=LIFF_ID, line_login_channel_id=CHANNEL)


@pytest.fixture
def verifier():
    v = FakeVerifier()
    v.users.update({"tok-admin": ADMIN, "tok-ming": "Uming"})
    return v


@pytest.fixture
def make_app(settings, fake_line, fake_extractor, fake_fx, verifier):
    def _make():
        return create_app(settings, LineClient("test-token", transport=httpx.MockTransport(fake_line.handler)),
                          start_worker=False, extractor=fake_extractor,
                          fx=FxClient(transport=httpx.MockTransport(fake_fx.handler)), liff_verifier=verifier)
    return _make


@pytest.fixture
def tap(bot):
    return Tapper(bot)


def today(tz=KL) -> date:
    return datetime.now(tz).date()


PH = "ZZZZ"          # 測試訊息裡的群組碼佔位；say() 換成目標群組的真群組碼（raw=True 不換）


@pytest.fixture(autouse=True)
def _code_settings(settings):
    CODE_SETTINGS[0] = settings


CODE_SETTINGS: list = [None]


def code(group: str = NEW) -> str:
    return liff.group_code(CODE_SETTINGS[0], group)


def say(bot, text: str, user: str = ADMIN, group: str = NEW, raw: bool = False) -> list[dict]:
    """不 @ 的群組訊息（網頁以本人名義送出的那句）；回傳這次的回覆訊息。"""
    if not raw:
        text = text.replace(f"群組碼 {PH}", f"群組碼 {code(group)}")
    bot.n += 1
    before = len(bot.line.replies)
    post_events(bot.client, [text_event(eid=f"SW{bot.n}", text=text, user=user, group=group)])
    bot.drain()
    return [m for r in bot.line.replies[before:] for m in r["messages"]]


def last(bot) -> list[dict]:
    return bot.line.replies[-1]["messages"]


def acts(msgs: list[dict]) -> list[dict]:
    out = [b["action"] for m in msgs for b in buttons(m)]
    return out + [i["action"] for m in msgs for i in m.get("quickReply", {}).get("items", [])]


def uris(msgs: list[dict]) -> list[str]:
    return [a["uri"] for a in acts(msgs) if a["type"] == "uri"]


def all_text(msgs: list[dict]) -> str:
    return json.dumps(msgs, ensure_ascii=False)


def is_setup_uri(uri: str) -> bool:
    return uri.startswith(f"https://liff.line.me/{LIFF_ID}/setup?t=")


def is_join_uri(uri: str) -> bool:
    return uri.startswith(f"https://liff.line.me/{LIFF_ID}/join?t=")


def gconf(bot, group=NEW):
    return bot.rows("SELECT * FROM group_settings WHERE group_id=?", (group,))[0]


def enable(bot, tap) -> list[dict]:
    bot.send("嗨", user=ADMIN, group=NEW)
    before = len(bot.line.replies)
    tap("cmd=setup&step=enable")
    return [m for r in bot.line.replies[before:] for m in r["messages"]]


def msg(country="馬來西亞", start=None, end=None, n=4) -> str:
    """第一次設定的完整訊息（群組碼由 say() 換成真的）。"""
    return format_setup(SetupEntry(PH, country, start, end, n, dates=True))


def edit(country=None, dates=None, n=None) -> str:
    """修改：只帶有變的欄位。dates＝(start, end) 或 None（不帶）。"""
    start, end = dates or (None, None)
    return format_setup(SetupEntry(PH, country, start, end, n, dates=dates is not None))


# ---- 固定格式（唯一來源 app/liff.py；JS 要一字不差）----

CASES = [
    (SetupEntry("K7Q2", "馬來西亞", "2027-01-10", "2027-01-18", 4, True),
     "⚙️ 設定：國家 馬來西亞｜出發 2027-01-10｜回程 2027-01-18｜人數 4｜群組碼 K7Q2"),
    (SetupEntry("AB2C", "台灣", None, None, 2, True), "⚙️ 設定：國家 台灣｜出發 未定｜回程 未定｜人數 2｜群組碼 AB2C"),
    (SetupEntry("K7Q2", "馬來西亞", "2027-01-10", None, 8, True),
     "⚙️ 設定：國家 馬來西亞｜出發 2027-01-10｜回程 未定｜人數 8｜群組碼 K7Q2"),
    (SetupEntry("K7Q2", "台灣"), "⚙️ 設定：國家 台灣｜群組碼 K7Q2"),                       # 修改：只帶有變的欄位
    (SetupEntry("K7Q2", None, "2027-01-10", None, None, True), "⚙️ 設定：出發 2027-01-10｜回程 未定｜群組碼 K7Q2"),
    (SetupEntry("K7Q2", members=6), "⚙️ 設定：人數 6｜群組碼 K7Q2"),
    (SetupEntry("K7Q2", None, None, None, 3, True), "⚙️ 設定：出發 未定｜回程 未定｜人數 3｜群組碼 K7Q2"),
]


@pytest.mark.parametrize("entry,text", CASES)
def test_setup_format_round_trip(entry, text):
    assert format_setup(entry) == text
    assert parse_setup(text) == entry
    assert liff.is_setup_message(text)


def test_setup_format_refuses_bad():
    for e in (SetupEntry("K7Q2", "", None, None, 4, True), SetupEntry("K7Q2", "A｜B", members=4),
              SetupEntry("K7Q2", "台灣", "2027-1-1", None, 4, True), SetupEntry("K7Q2", "台灣", "2027-02-30", None, 4, True),
              SetupEntry("K7Q2", "台灣", members=0), SetupEntry("K7Q2"), SetupEntry("k7q2", "台灣"),
              SetupEntry("", "台灣")):
        with pytest.raises(FormatError):
            format_setup(e)
    for bad in ("⚙️ 設定：國家 台灣", "⚙️ 設定：群組碼 K7Q2", "⚙️ 設定：國家 台灣｜出發 明天｜回程 未定｜人數 4｜群組碼 K7Q2",
                "⚙️ 設定：國家 台灣｜出發 2027-02-30｜回程 未定｜人數 4｜群組碼 K7Q2",
                "設定：國家 台灣｜出發 未定｜回程 未定｜人數 4｜群組碼 K7Q2",
                "⚙️ 設定：國家 台灣｜出發 未定｜人數 4｜群組碼 K7Q2",                  # 日期段要出發＋回程一起
                "⚙️ 設定：人數 4｜國家 台灣｜群組碼 K7Q2",                              # 順序固定
                "⚙️ 設定：國家 台灣｜群組碼 K7Q2｜X", "⚙️ 設定：國家 台灣｜群組碼 K7Q"):
        with pytest.raises(FormatError):
            parse_setup(bad)


def test_group_code_per_group(settings):
    a, b = liff.group_code(settings, GROUP), liff.group_code(settings, NEW)
    assert a != b and a == liff.group_code(settings, GROUP)
    assert len(a) == 4 and parse_setup(f"⚙️ 設定：人數 4｜群組碼 {a}").code == a


@NODE
def test_js_setup_builder_matches_python():
    cases = [{"code": e.code, "country": e.country, "dates": e.dates, "start": e.start, "end": e.end,
              "members": e.members} for e, _ in CASES]
    script = ("const {buildSetup} = require(process.argv[1]);"
              "console.log(JSON.stringify(JSON.parse(process.argv[2]).map(buildSetup)));")
    out = subprocess.run(["node", "-e", script, str(JS), json.dumps(cases, ensure_ascii=False)],
                         capture_output=True, text=True, check=True).stdout
    assert json.loads(out) == [t for _, t in CASES]
    for bad in ("{code:'K7Q2',country:'A｜B',members:4}", "{code:'K7Q2'}", "{code:'k7q2',members:4}",
                "{members:4}"):
        r = subprocess.run(["node", "-e", f"require(process.argv[1]).buildSetup({bad})", str(JS)], capture_output=True)
        assert r.returncode != 0, bad


@NODE
def test_js_sends_only_changed_fields():
    """修改：只帶跟開頁時不同的欄位；沒變動 → 不能送。第一次：全部帶。"""
    data = {"groupCode": "K7Q2", "firstTime": False,
            "current": {"country": "MY", "start": "2027-01-10", "end": None, "members": 4},
            "countries": [{"code": "MY", "name": "馬來西亞"}, {"code": "TW", "name": "台灣"}]}
    forms = [{"country": "TW", "start": "2027-01-10", "end": None, "members": 4},
             {"country": "MY", "start": "2027-01-10", "end": "2027-01-15", "members": 4},
             {"country": "MY", "start": "2027-01-10", "end": None, "members": 6},
             {"country": "MY", "start": "2027-01-10", "end": None, "members": 4}]
    first = {**data, "firstTime": True, "current": {"country": None, "start": None, "end": None, "members": 4}}
    script = ("const {buildSetup, setupEntry} = require(process.argv[1]); const [forms, data, first] = "
              "JSON.parse(process.argv[2]); const b = (f, d) => { try { return buildSetup(setupEntry(f, d)); }"
              " catch (e) { return null; } };"
              "console.log(JSON.stringify(forms.map((f) => b(f, data)).concat([b(forms[3], first)])));")
    out = subprocess.run(["node", "-e", script, str(JS), json.dumps([forms, data, first], ensure_ascii=False)],
                         capture_output=True, text=True, check=True).stdout
    assert json.loads(out) == ["⚙️ 設定：國家 台灣｜群組碼 K7Q2",
                               "⚙️ 設定：出發 2027-01-10｜回程 2027-01-15｜群組碼 K7Q2",
                               "⚙️ 設定：人數 6｜群組碼 K7Q2", None,
                               "⚙️ 設定：國家 馬來西亞｜出發 2027-01-10｜回程 未定｜人數 4｜群組碼 K7Q2"]


@NODE
def test_js_checks_match_python_rules():
    """前端即時檢查跟機器人的規則一致（可不可以；文字不比）。"""
    t = date(2026, 12, 16)
    rules = {"today": t.isoformat(), "startPastDays": setup.START_PAST_DAYS, "startFutureDays": setup.START_FUTURE_DAYS,
             "maxTripDays": setup.MAX_TRIP_DAYS, "endPastDays": setup.END_PAST_DAYS, "minMembers": 2, "maxMembers": group_conf.MAX_MEMBERS,
             "registered": 3}
    current = {"country": "MY", "start": "2026-10-01", "end": "2026-10-05", "members": 4}
    data = {"rules": rules, "current": current, "countries": [{"code": "MY"}, {"code": "TW"}]}
    d = lambda n: (t + timedelta(days=n)).isoformat()   # noqa: E731
    forms = [
        {"country": "MY", "start": d(10), "end": d(15), "members": 4},       # ok
        {"country": None, "start": None, "end": None, "members": 4},         # 沒選國家
        {"country": "TW", "start": d(-31), "end": None, "members": 4},       # 出發日太早
        {"country": "TW", "start": "2026-10-01", "end": "2026-10-05", "members": 4},   # 原樣送回（舊旅程）OK
        {"country": "TW", "start": "2026-10-01", "end": "2026-10-06", "members": 4},   # 改了回程日 → 太早
        {"country": "TW", "start": d(1), "end": d(0), "members": 4},         # 回程早於出發
        {"country": "TW", "start": d(1), "end": d(92), "members": 4},        # 超過 90 天
        {"country": "TW", "start": None, "end": d(3), "members": 4},         # 只有回程日
        {"country": "TW", "start": d(1), "end": None, "members": 2},         # 少於已登記
        {"country": "TW", "start": d(1), "end": None, "members": 13},        # 超過上限
    ]
    want = [True, False, False, True, False, False, False, False, False, False]
    script = ("const {checkSetup} = require(process.argv[1]); const [forms, data] = JSON.parse(process.argv[2]);"
              "console.log(JSON.stringify(forms.map((f) => { const r = checkSetup(f, data);"
              " return !(r.countryErr || r.dateErr || r.membersErr); })));")
    out = subprocess.run(["node", "-e", script, str(JS), json.dumps([forms, data])],
                         capture_output=True, text=True, check=True).stdout
    assert json.loads(out) == want


# ---- 連結 ----

def test_setup_url_and_token_purpose(settings):
    url = liff.setup_url(settings, GROUP)
    assert is_setup_uri(url)
    token = url.split("t=", 1)[1]
    assert liff.check_token(settings, token, purpose="setup") == GROUP
    assert liff.check_token(settings, token, purpose="join") is None
    assert liff.check_token(settings, token) is None


def test_setup_url_liff_off(settings):
    assert liff.setup_url(settings, GROUP) is None


# ---- 啟用後只出一張卡 ----

def test_enable_posts_one_start_card(bot, tap):
    msgs = enable(bot, tap)
    assert len(msgs) == 1
    out = all_text(msgs)
    assert "已啟用記帳" in out and "①" not in out and "要去哪個國家" not in out
    assert [a["label"] for a in acts(msgs)] == [setup.WEB_START_LABEL] and is_setup_uri(uris(msgs)[0])
    row = gconf(bot)
    assert row["enabled"] == 1 and row["setup_step"] == "country"


def test_enable_plain_quick_reply(bot, tap):
    msgs = enable(bot, tap)
    assert msgs[0]["type"] == "text" and is_setup_uri(uris(msgs)[0])


def test_enable_liff_off_keeps_wizard(bot, tap):
    msgs = enable(bot, tap)
    out = all_text(msgs)
    assert "要去哪個國家" in out and uris(msgs) == []


# ---- 開頁 API ----

def api(client, settings, id_token="tok-admin", token=None, group=NEW):
    return client.post("/liff/api/setup", json={"t": token or liff.make_token(settings, group, purpose="setup"),
                                                "idToken": id_token})


def test_api_first_time_admin(bot, tap, client, settings):
    enable(bot, tap)
    r = api(client, settings)
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    body = r.json()
    assert body["canEdit"] is True and body["firstTime"] is True
    assert body["groupCode"] == liff.group_code(settings, NEW) != liff.group_code(settings, GROUP)
    assert body["current"] == {"country": None, "start": None, "end": None, "members": 4, "settle": "TWD",
                               "mentions": True}
    assert "coAdmins" not in body                                     # 第一次設定還沒有人可選
    assert [c["code"] for c in body["countries"]] == list(group_conf.COUNTRIES)      # 多幣別 §5.6：完整國家清單
    rules = body["rules"]
    assert rules["startPastDays"] == setup.START_PAST_DAYS and rules["maxTripDays"] == setup.MAX_TRIP_DAYS
    assert rules["minMembers"] == 2 and rules["maxMembers"] == 12 and rules["registered"] == 0
    assert ADMIN not in r.text


def test_api_prefills_current_values(bot, client, settings):
    """已設定好的群組（fixture：MYR、4 人）：預填目前值、不是第一次。"""
    with bot.db() as conn:
        conn.execute("UPDATE group_settings SET country='MY', trip_start='2027-01-10', trip_end='2027-01-18'")
    bot.setup_roster(confirm=False)
    body = api(client, settings, group=GROUP).json()
    assert body["firstTime"] is False
    assert body["current"] == {"country": "MY", "start": "2027-01-10", "end": "2027-01-18", "members": 4,
                               "settle": "TWD", "mentions": True}
    assert body["rules"]["registered"] == 4


def test_api_not_admin(bot, tap, client, settings):
    enable(bot, tap)
    body = api(client, settings, "tok-ming").json()
    assert body == {"canEdit": False}


def test_api_coadmin_can_edit(bot, client, settings):
    with bot.db() as conn:
        conn.execute("UPDATE group_settings SET co_admin_user_ids=?", (json.dumps(["Uming"]),))
    assert api(client, settings, "tok-ming", group=GROUP).json()["canEdit"] is True


def test_api_rejections(bot, tap, client, settings):
    enable(bot, tap)
    assert api(client, settings, token=liff.make_token(settings, NEW, purpose="join")).status_code == 403
    assert api(client, settings, token=liff.make_token(settings, NEW, now=0, purpose="setup")).status_code == 403
    assert api(client, settings, "tok-bad").status_code == 401
    assert client.post("/liff/api/setup", content=b"nope").status_code == 400
    with bot.db() as conn:
        conn.execute("UPDATE group_settings SET enabled=0 WHERE group_id=?", (NEW,))
    assert api(client, settings).status_code == 403


def test_page_served(client):
    r = client.get("/liff/add/setup")
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    assert f'data-liff-id="{LIFF_ID}"' in r.text and "/liff/setup.js" in r.text
    js = client.get("/liff/setup.js")
    assert js.status_code == 200 and "buildSetup" in js.text and "/liff/api/setup" in js.text
    assert "setup" in ADD_JS.read_text(encoding="utf-8")        # 表單頁會把 liff.state=/setup 轉過來


def test_routes_404_liff_off(client):
    for path in ("/liff/add/setup", "/liff/setup.js"):
        assert client.get(path).status_code == 404
    assert client.post("/liff/api/setup", json={"t": "x", "idToken": "y"}).status_code == 404


# ---- 收到「⚙️ 設定：…」：第一次 ----

def test_first_setup_applies_and_posts_one_card(bot, tap):
    enable(bot, tap)
    s, e = today() + timedelta(days=20), today() + timedelta(days=27)
    msgs = say(bot, msg("馬來西亞", s.isoformat(), e.isoformat(), 4))
    assert len(msgs) == 1                                             # 只一張給大家看的卡
    row = gconf(bot)
    assert (row["country"], row["currency"], row["tz"], row["expected_members"], row["setup_step"]) == \
        ("MY", "MYR", "Asia/Kuala_Lumpur", 4, "done")
    assert (row["trip_start"], row["trip_end"]) == (s.isoformat(), e.isoformat())
    assert row["retention_until"] == (e + timedelta(days=21)).isoformat()
    out = all_text(msgs)
    assert "設定好了" in out and "馬來西亞" in out and "MYR" in out and "4 人" in out
    assert "還沒有人加入（0／4）" in out
    assert [a["label"] for a in acts(msgs)] == ["🙋 我要加入記帳", "👪 幫家人或朋友加入"] and is_join_uri(uris(msgs)[0])


def test_first_setup_undecided_dates(bot, tap):
    enable(bot, tap)
    say(bot, msg("台灣", None, None, 3))
    row = gconf(bot)
    assert (row["country"], row["currency"], row["trip_start"], row["trip_end"], row["expected_members"]) == \
        ("TW", "TWD", None, None, 3)
    enabled_day = datetime.fromisoformat(row["enabled_at"].replace("Z", "+00:00")).astimezone(KL).date()
    assert row["retention_until"] == (enabled_day + timedelta(days=60)).isoformat()


def test_first_setup_auto_confirms_when_everyone_joined(bot, tap):
    """先有人加入、人數剛好＝已登記人數 → 自動確認＋開始使用卡（同精靈）。"""
    enable(bot, tap)
    for uid, name in (("Uuser1", "Remus"), ("Uming", "阿明")):
        bot.send(f"我是 {name}", user=uid, group=NEW)
    msgs = say(bot, msg("馬來西亞", None, None, 2))
    out = all_text(msgs)
    assert len(msgs) == 2 and "名單已自動確認" in out and "可以開始記帳了" in out
    assert bot.rows("SELECT roster_ready FROM groups WHERE group_id=?", (NEW,))[0][0] == 1
    audit = bot.rows("SELECT after_json FROM audit_log WHERE group_id=? AND action='roster'", (NEW,))
    assert audit and json.loads(audit[-1][0])["auto"] is True


# ---- 權限與錯誤 ----

def test_not_admin_rejected_text_only(bot, tap):
    """一般成員送出：只回 NOT_ADMIN 文字，不附按鈕（開了網頁也不能送）。"""
    enable(bot, tap)
    msgs = say(bot, msg(), user="Uming")
    assert [m.get("text") for m in msgs] == [setup.NOT_ADMIN]
    assert acts(msgs) == []
    assert gconf(bot)["setup_step"] == "country" and gconf(bot)["country"] is None


def test_coadmin_web_message_allowed(bot):
    with bot.db() as conn:
        conn.execute("UPDATE group_settings SET co_admin_user_ids=?", (json.dumps(["Uming"]),))
    say(bot, msg("台灣", None, None, 5), user="Uming", group=GROUP)
    row = gconf(bot, GROUP)
    assert (row["country"], row["expected_members"]) == ("TW", 5)


@pytest.mark.parametrize("text,needle,code", [
    (lambda: msg("火星"), "不認得國家", "country"),      # 日本在多幣別後支援了，改用清單外的名稱
    (lambda: msg(start=(today() - timedelta(days=31)).isoformat()), "出發日要在", "date"),
    (lambda: msg(start=(today() + timedelta(days=5)).isoformat(), end=today().isoformat()), "不能早於出發日", "date"),
    (lambda: msg(start=today().isoformat(), end=(today() + timedelta(days=91)).isoformat()), "旅程最長", "date"),
    (lambda: f"⚙️ 設定：國家 馬來西亞｜出發 未定｜回程 2027-01-01｜人數 4｜群組碼 {PH}", "先填出發日", "date"),
    (lambda: msg(n=13), "人數要在", "members"),
    (lambda: "⚙️ 設定：國家 馬來西亞｜出發 未定｜回程 未定", "格式", "liff_format"),
])
def test_invalid_rejected_with_button(bot, tap, text, needle, code):
    enable(bot, tap)
    msgs = say(bot, text())
    out = all_text(msgs)
    assert needle in out and f"按下面〔{setup.WEB_START_LABEL}〕重新設定" in out
    assert is_setup_uri(uris(msgs)[0])
    row = gconf(bot)
    assert row["setup_step"] == "country" and row["country"] is None and row["trip_start"] is None


def test_members_fewer_than_registered_rejected(bot, tap):
    enable(bot, tap)
    for uid, name in (("Uuser1", "Remus"), ("Uming", "阿明"), ("Uwang", "小王")):
        bot.send(f"我是 {name}", user=uid, group=NEW)
    out = all_text(say(bot, msg(n=2)))
    assert "「全部分」已經有 3 人" in out and gconf(bot)["expected_members"] is None     # 沒寫（照預設 4）


def test_ignored_liff_off(bot, tap):
    enable(bot, tap)
    assert say(bot, msg()) == [] and gconf(bot)["country"] is None


def test_with_mention_not_web_message(bot, tap):
    enable(bot, tap)
    bot.send(msg(), user=ADMIN, group=NEW)
    assert gconf(bot)["setup_step"] == "country"


# ---- 之後修改：同一個網頁 ----

def test_summary_card_uses_web_button(bot):
    bot.send("設定", user=ADMIN)
    labels = [a["label"] for a in acts(last(bot)[:1])]               # 名單沒確認：第 2 則是加入卡
    assert labels == [setup.WEB_EDIT_LABEL, "🏁 結束這趟、開新旅程", "停用或刪除"]    # 設定都在網頁裡（ST-02）
    assert any(is_setup_uri(u) for u in uris(last(bot)))


def test_summary_readonly_no_web_button(bot):
    bot.setup_roster()
    bot.send("設定", user="Uming")
    assert uris(last(bot)) == []


def test_summary_liff_off_keeps_buttons(bot):
    bot.send("設定", user=ADMIN)
    labels = [a["label"] for a in acts(last(bot))]
    assert {"🌏 改國家", "📅 改日期", "👥 改人數"} <= set(labels) and setup.WEB_EDIT_LABEL not in labels


def test_edit_updates_and_shows_changes(bot):
    bot.setup_roster()                                                # 4 人、名單已確認
    with bot.db() as conn:
        conn.execute("UPDATE group_settings SET country='MY'")
    s = today() + timedelta(days=3)
    msgs = say(bot, msg("馬來西亞", s.isoformat(), None, 4), group=GROUP)
    row = gconf(bot, GROUP)
    assert (row["trip_start"], row["trip_end"], row["expected_members"]) == (s.isoformat(), None, 4)
    out = all_text(msgs)
    assert len(msgs) == 1 and "✅ 旅程" in out and "✅ 國家" not in out and "✅ 人數" not in out
    assert setup.WEB_EDIT_LABEL in [a["label"] for a in acts(msgs)]
    assert bot.rows("SELECT roster_ready FROM groups")[0][0] == 1


def test_edit_members_unconfirms_roster(bot):
    bot.setup_roster()
    with bot.db() as conn:
        conn.execute("UPDATE group_settings SET country='MY'")
    out = all_text(say(bot, msg("馬來西亞", None, None, 6), group=GROUP))
    assert "✅ 人數：6 人" in out and "名單需重新確認" in out
    assert bot.rows("SELECT roster_ready FROM groups")[0][0] == 0


def test_edit_keeps_old_trip_dates(bot):
    """日期原樣送回（旅程已過）不會被「最早 14 天前」擋掉；只改人數。"""
    old_s, old_e = today() - timedelta(days=25), today() - timedelta(days=20)
    with bot.db() as conn:
        conn.execute("UPDATE group_settings SET country='MY', trip_start=?, trip_end=?",
                     (old_s.isoformat(), old_e.isoformat()))
    out = all_text(say(bot, msg("馬來西亞", old_s.isoformat(), old_e.isoformat(), 5), group=GROUP))
    assert "✅ 人數：5 人" in out and "⚠" not in out
    assert gconf(bot, GROUP)["expected_members"] == 5


def test_edit_no_change(bot):
    with bot.db() as conn:
        conn.execute("UPDATE group_settings SET country='MY'")
    out = all_text(say(bot, msg("馬來西亞", None, None, 4), group=GROUP))
    assert "設定沒有變動" in out


def test_edit_error_button_says_edit(bot):
    out = say(bot, msg(n=13), group=GROUP)
    assert f"〔{setup.WEB_EDIT_LABEL}〕" in all_text(out) and is_setup_uri(uris(out)[0])


# ---- 群組碼：別的群組的連結／貼錯群組 ----

def test_wrong_group_code_not_applied(bot, tap):
    """在 NEW 群組送出帶 GROUP 群組碼的設定（例：在 B 群組開了 A 群組的連結）→ 不寫。"""
    enable(bot, tap)
    text = msg("台灣", None, None, 3).replace(f"群組碼 {PH}", f"群組碼 {code(GROUP)}")
    msgs = say(bot, text, raw=True)
    assert [m.get("text") for m in msgs] == ["這是別的群組的設定連結，請在這個群組 @我 設定 重開"]
    row = gconf(bot)
    assert (row["country"], row["setup_step"], row["expected_members"]) == (None, "country", None)


def test_wrong_group_code_edit_not_applied(bot):
    before = dict(gconf(bot, GROUP))
    out = all_text(say(bot, edit(country="台灣", n=6).replace(f"群組碼 {PH}", f"群組碼 {code(NEW)}"),
                       group=GROUP, raw=True))
    assert "別的群組" in out
    after = dict(gconf(bot, GROUP))
    assert {k: after[k] for k in ("country", "currency", "expected_members", "retention_until")} == \
        {k: before[k] for k in ("country", "currency", "expected_members", "retention_until")}


def test_first_setup_needs_all_fields(bot, tap):
    enable(bot, tap)
    out = all_text(say(bot, edit(country="台灣")))
    assert "第一次設定要一起填" in out and gconf(bot)["country"] is None


# ---- 修改只帶有變的欄位：舊表單不蓋掉別人剛改的 ----

def test_edit_partial_keeps_other_fields(bot):
    s = today() + timedelta(days=10)
    with bot.db() as conn:
        conn.execute("UPDATE group_settings SET country='MY', trip_start=?, expected_members=5", (s.isoformat(),))
    say(bot, edit(country="台灣"), group=GROUP)
    row = gconf(bot, GROUP)
    assert (row["country"], row["currency"], row["trip_start"], row["expected_members"]) == \
        ("TW", "TWD", s.isoformat(), 5)


def test_two_admins_stale_form_does_not_revert(bot):
    """管理員 A 把國家改台灣；共同管理員 B 開頁比 A 早、只改了人數 → B 送出不會把國家改回馬來西亞。"""
    with bot.db() as conn:
        conn.execute("UPDATE group_settings SET country='MY', co_admin_user_ids=?", (json.dumps(["Uming"]),))
    say(bot, edit(country="台灣"), group=GROUP)
    say(bot, edit(n=6), user="Uming", group=GROUP)
    row = gconf(bot, GROUP)
    assert (row["country"], row["expected_members"]) == ("TW", 6)


# ---- 同一次改國家＋自動確認：開始使用卡用新幣別 ----

def test_edit_country_and_auto_confirm_uses_new_currency(bot):
    bot.setup_roster(confirm=False)                                    # 4 人登記、人數設定 4、名單未確認
    with bot.db() as conn:
        conn.execute("UPDATE group_settings SET country='MY', expected_members=5")
        conn.execute("UPDATE groups SET roster_ready=0")
    msgs = say(bot, edit(country="台灣", n=4), group=GROUP)
    out = all_text(msgs)
    assert "名單已自動確認" in out and "可以開始記帳了" in out
    start = msgs[-1]
    assert "TWD" in all_text([start]) and "MYR" not in all_text([start])


def test_first_setup_country_and_auto_confirm_uses_new_currency(bot, tap):
    enable(bot, tap)
    for uid, name in (("Uuser1", "Remus"), ("Uming", "阿明")):
        bot.send(f"我是 {name}", user=uid, group=NEW)
    msgs = say(bot, msg("台灣", None, None, 2))
    assert "可以開始記帳了" in all_text(msgs)
    assert "TWD" in all_text([msgs[-1]]) and "MYR" not in all_text([msgs[-1]])


# ---- 設定中途接回 ----

def test_nudge_admin_gets_start_card(bot, tap):
    enable(bot, tap)
    bot.send("", user=ADMIN, group=NEW)
    msgs = last(bot)
    out = all_text(msgs)
    assert "設定還沒做完" in out and "要去哪個國家" not in out
    assert [a["label"] for a in acts(msgs)] == [setup.WEB_START_LABEL]


def test_nudge_member_gets_join_card(bot, tap):
    enable(bot, tap)
    bot.send("", user="Uming", group=NEW)
    out = all_text(last(bot))
    assert "管理員還在設定" in out and setup.WEB_START_LABEL not in out


def test_nudge_liff_off_keeps_wizard_step(bot, tap):
    enable(bot, tap)
    bot.send("", user=ADMIN, group=NEW)
    out = all_text(last(bot))
    assert "設定還差 3 步" in out and "要去哪個國家" in out


# ---- 預覽 ----

def test_preview_cards_valid():
    """預覽樣本（scripts/flex_preview.py --setup enable_web|setup_done_web|…）格式正確。"""
    from app.card_samples import SETUP_WEB_KINDS, setup_preview
    from .test_flex import valid
    for kind in SETUP_WEB_KINDS:
        for big in (False, True):
            m = setup_preview(kind, big=big)
            valid(m)
            assert all(len(b["action"]["label"]) <= 20 for b in buttons(m))


# ---- 多幣別 D 批：結算幣別欄位、跨時區改國家（§5.4、§5.6）----

def test_web_settle_currency(bot):
    with bot.db() as conn:
        conn.execute("UPDATE group_settings SET country='MY'")
    out = all_text(say(bot, format_setup(SetupEntry(PH, settle="JPY")), group=GROUP))
    assert "✅ 結算幣別：日圓合併（JPY）" in out and gconf(bot, GROUP)["settle_currency"] == "JPY"
    say(bot, format_setup(SetupEntry(PH, settle="original")), group=GROUP)
    assert gconf(bot, GROUP)["settle_currency"] == "original"
    out = all_text(say(bot, format_setup(SetupEntry(PH, settle="ZAR")), group=GROUP))
    assert "結算幣別不支援「ZAR」" in out and gconf(bot, GROUP)["settle_currency"] == "original"


def test_web_change_country_recomputes_retention_in_new_tz(bot):
    """沒有回程日：改國家 → 保存期限＝新時區的啟用日＋60 天（台北 12/17 23:30＝東京 12/18）。"""
    with bot.db() as conn:
        conn.execute("UPDATE group_settings SET country='TW', currency='TWD', tz='Asia/Taipei', trip_start=NULL, "
                     "trip_end=NULL, enabled_at='2026-12-17T15:30:00.000Z', "
                     "trip_started_at='2026-12-17T15:30:00.000Z', retention_until='2027-02-15'")
    out = all_text(say(bot, edit(country="日本"), group=GROUP))
    row = gconf(bot, GROUP)
    assert (row["country"], row["currency"], row["tz"], row["retention_until"]) == \
        ("JP", "JPY", "Asia/Tokyo", "2027-02-16")
    assert "2027-02-16" not in out and "2/16" not in out        # GROUP_DELETION=off：不公告日期（§5.0）


def test_web_change_country_validates_dates_in_new_tz(bot):
    """出發日用新國家的「今天」驗（同時改國家＋日期）。"""
    with bot.db() as conn:
        conn.execute("UPDATE group_settings SET country='MY'")
    la = datetime.now(ZoneInfo("America/Los_Angeles")).date()
    s = la - timedelta(days=setup.START_PAST_DAYS)                   # 洛杉磯剛好 30 天前：可以
    say(bot, edit(country="美西（洛杉磯）", dates=(s.isoformat(), None)), group=GROUP)
    row = gconf(bot, GROUP)
    assert (row["country"], row["trip_start"]) == ("US-W", s.isoformat())


def test_first_setup_card_shows_settle_currency(bot, tap):
    """第一次設定選了結算幣別 → 給大家看的那張卡也列出來（跟修改後的摘要一致）。"""
    enable(bot, tap)
    entry = SetupEntry(PH, "日本", None, None, 4, True, "JPY")
    out = all_text(say(bot, format_setup(entry)))
    assert "結算幣別：日圓合併（JPY）" in out and gconf(bot)["settle_currency"] == "JPY"
