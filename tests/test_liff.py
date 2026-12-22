"""M4c LIFF 記帳表單：連結 token、固定格式、觸發、表單 API、不用 @ 的表單訊息記帳。"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import shutil
import subprocess
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app import commands, currency, flex, liff
from app.liff import FormEntry, FormatError, format_message, parse_message
from app.line_client import LineClient
from app.fx_rates import FxClient
from app.main import create_app
from tests.conftest import GROUP, post_events, text_event

LIFF_ID = "2001234567-AbCdEfGh"
CHANNEL = "1234567890"
TODAY = "2023-11-15"          # 測試事件 timestamp 1_700_000_000_000 在 Asia/Kuala_Lumpur 的日期
JS = Path(__file__).resolve().parent.parent / "app" / "static" / "liff" / "add.js"


class FakeVerifier:
    def __init__(self):
        self.users: dict[str, str] = {"tok-remus": "Uuser1", "tok-stranger": "Ustranger"}
        self.calls: list[str] = []

    async def __call__(self, id_token: str) -> str:
        self.calls.append(id_token)
        if id_token not in self.users:
            raise liff.VerifyError("bad")
        return self.users[id_token]


@pytest.fixture
def settings(settings, request):
    if "flex_on" in request.node.name:                 # 測試名稱含 flex_on → 記帳結果用卡片
        settings = dataclasses.replace(settings, settle_flex=True)
    if "liff_off" in request.node.name:                # 測試名稱含 liff_off → 不設定 LIFF
        return settings
    return dataclasses.replace(settings, liff_id=LIFF_ID, line_login_channel_id=CHANNEL)


@pytest.fixture
def verifier():
    return FakeVerifier()


@pytest.fixture
def make_app(settings, fake_line, fake_extractor, fake_fx, verifier):
    def _make():
        return create_app(settings, LineClient("test-token", transport=httpx.MockTransport(fake_line.handler)),
                          start_worker=False, extractor=fake_extractor,
                          fx=FxClient(transport=httpx.MockTransport(fake_fx.handler)), liff_verifier=verifier)
    return _make


def form(bot, text: str, eid: str, user="Uuser1"):
    post_events(bot.client, [text_event(eid=eid, text=text, user=user)])
    bot.drain()


def expenses(bot):
    return bot.rows("SELECT * FROM expenses ORDER BY seq_no")


def shares(bot, expense_id):
    return [r["nickname"] for r in bot.rows(
        "SELECT m.nickname FROM expense_shares s JOIN members m USING (member_id) WHERE s.expense_id=? "
        "ORDER BY m.member_id", (expense_id,))]


# ---- 固定格式（唯一來源：app/liff.py；JS 要一字不差）----

CASES = [
    (FormEntry("1200", "TWD", "Remus", None, "2026-12-08", "晚餐"),
     "📝 記帳：晚餐 1200 TWD｜付：Remus｜分：全部｜日期：2026-12-08"),
    (FormEntry("1200", "TWD", "Remus", None, "2026-12-08"),
     "📝 記帳：1200 TWD｜付：Remus｜分：全部｜日期：2026-12-08"),
    (FormEntry("35.5", "MYR", "阿明", ("Remus", "阿明"), "2026-12-07", "計程車"),
     "📝 記帳：計程車 35.5 MYR｜付：阿明｜分：Remus、阿明｜日期：2026-12-07"),
    (FormEntry("86.40", "MYR", "小王", ("小王",), "2026-11-30", "7-11 飲料 2 杯"),
     "📝 記帳：7-11 飲料 2 杯 86.40 MYR｜付：小王｜分：小王｜日期：2026-11-30"),
]


@pytest.mark.parametrize("entry,text", CASES)
def test_format_and_parse_round_trip(entry, text):
    assert format_message(entry) == text
    assert parse_message(text) == entry


def test_format_collapses_description_spaces():
    e = FormEntry("10", "MYR", "Remus", None, "2026-12-08", "  宵夜   雞飯 ")
    assert format_message(e) == "📝 記帳：宵夜 雞飯 10 MYR｜付：Remus｜分：全部｜日期：2026-12-08"


@pytest.mark.skipif(shutil.which("node") is None, reason="沒有 node")
def test_js_builder_matches_python():
    """網頁一律送名字（virtual-members §5.5）：JS 只比有寫名字的例子；「分：全部」只剩 Python 這邊認（手打）。"""
    named = [(e, t) for e, t in CASES if e.splitters]
    assert len(named) == 2
    js_cases = [{"description": e.description, "amount": e.amount, "currency": e.currency, "payer": e.payer,
                 "splitters": list(e.splitters), "date": e.date} for e, _ in named]
    script = ("const {buildMessage} = require(process.argv[1]);"
              "const cases = JSON.parse(process.argv[2]);"
              "console.log(JSON.stringify(cases.map(buildMessage)));")
    out = subprocess.run(["node", "-e", script, str(JS), json.dumps(js_cases, ensure_ascii=False)],
                         capture_output=True, text=True, check=True).stdout
    assert json.loads(out) == [t for _, t in named]
    none = subprocess.run(["node", "-e", "require(process.argv[1]).buildMessage({payer:'Remus',amount:'1',"
                           "currency:'MYR',date:'2026-12-08',splitters:null})", str(JS)], capture_output=True)
    assert none.returncode != 0                                    # 沒給名字不會變成「全部」
    bad = subprocess.run(["node", "-e", "require(process.argv[1]).buildMessage({payer:'A｜B',amount:'1',"
                          "currency:'MYR',date:'2026-12-08',splitters:['Remus']})", str(JS)], capture_output=True)
    assert bad.returncode != 0


@pytest.mark.parametrize("payer,splitters", [("A｜B", None), ("Remus", ("阿：明",)), ("Re\nmus", None),
                                             ("Remus", ("阿明、小王",)), ("", None), ("Remus", ())])
def test_format_refuses_bad_names(payer, splitters):
    with pytest.raises(FormatError):
        format_message(FormEntry("10", "MYR", payer, splitters, "2026-12-08"))


@pytest.mark.parametrize("text", [
    "📝 記帳：晚餐 TWD｜付：Remus｜分：全部｜日期：2026-12-08",          # 沒金額
    "📝 記帳：晚餐 1,200 TWD｜付：Remus｜分：全部｜日期：2026-12-08",    # 千分位
    "📝 記帳：晚餐 1200 TWD｜付：Remus｜分：全部",                        # 沒日期
    "📝 記帳：晚餐 1200 TWD｜付：Remus｜分：全部｜日期：2026/12/08",
    "📝 記帳：晚餐 1200 TWD｜付：Remus｜分：、阿明｜日期：2026-12-08",
    "📝 記帳：晚餐 1200 twd｜付：Remus｜分：全部｜日期：2026-12-08",
    "📝 記帳：晚餐 1200 TWD｜付：Remus｜分：全部｜日期：2026-12-08｜備註：x",
])
def test_parse_strict(text):
    with pytest.raises(FormatError):
        parse_message(text)


# ---- 連結 token ----

def test_token_sign_verify(settings):
    t = liff.make_token(settings, GROUP, now=1000)
    assert liff.check_token(settings, t, now=1000 + 29 * 86400) == GROUP
    assert liff.check_token(settings, t, now=1000 + 31 * 86400) is None          # 過期
    tampered = t[:-3] + ("A" if t[-3] != "A" else "B") + t[-2:]
    assert liff.check_token(settings, tampered, now=1000) is None
    other = dataclasses.replace(settings, line_channel_secret="another")
    assert liff.check_token(other, t, now=1000) is None                           # 不同金鑰
    # 群組是否仍啟用改由 group_settings 決定（main 的 /liff/api/form 另外查；見 test_m4d.py）
    gone = dataclasses.replace(settings, allowed_group_ids=frozenset({"Cother"}))
    assert liff.check_token(gone, t, now=1000) == GROUP
    forged = liff.make_token(dataclasses.replace(settings, allowed_group_ids=frozenset({"Cx"})), "Cx", now=1000)
    assert liff.check_token(settings, forged, now=1000) == "Cx"                  # 簽章對；未啟用由 main 擋
    for junk in ("", "!!!", "a" * 400, "Zm9v"):
        assert liff.check_token(settings, junk) is None


def test_form_url(settings):
    url = liff.form_url(settings, GROUP)
    assert url.startswith(f"https://liff.line.me/{LIFF_ID}?t=")
    assert liff.check_token(settings, url.split("?t=")[1]) == GROUP
    assert liff.form_url(settings, "Cnot-allowed") is None
    assert liff.form_url(dataclasses.replace(settings, liff_id=""), GROUP) is None


# ---- 觸發 ----

@pytest.mark.parametrize("word", ["記帳", "add", "ADD", "記一筆", "填表"])
def test_open_words_reply_form_card(bot, fake_line, settings, word):
    bot.setup_roster()
    reply = bot.send(word)
    assert f"https://liff.line.me/{LIFF_ID}?t=" in reply
    assert not expenses(bot)
    assert bot.rows("SELECT result_json FROM event_jobs WHERE webhook_event_id=?", (f"C{bot.n}",))[0][0] \
        == json.dumps({"command": "liff_open"})


def test_entry_with_amount_unchanged(bot):
    bot.setup_roster()
    reply = bot.send("記帳 晚餐 1200 全部分")
    assert "liff.line.me" not in reply
    rows = expenses(bot)
    assert len(rows) == 1 and rows[0]["amount_minor"] == 120000


def test_split_word_offers_form_and_settle(bot, fake_line):
    bot.setup_roster()
    reply = bot.send("分帳")
    assert "liff.line.me" in reply
    quick = fake_line.replies[-1]["messages"][-1]["quickReply"]["items"]
    assert quick[0]["action"]["data"] == "cmd=settle"
    for other in ("結算", "誰欠誰"):                  # 其他結算說法不變
        assert "結清" in bot.send(other)


def test_flex_cards(settings):
    s = dataclasses.replace(settings, settle_flex=True)
    url = liff.form_url(s, GROUP)
    open_msg = commands.liff_open_reply(s, url).messages[0]
    actions = [b["action"] for b in open_msg["contents"]["footer"]["contents"]]
    assert actions == [{"type": "uri", "label": "📝 開啟記帳表單", "uri": url}]
    split = commands.liff_split_reply(s, url).messages[0]
    actions = [b["action"] for b in split["contents"]["footer"]["contents"]]
    assert actions[0] == {"type": "uri", "label": "📝 填表記帳", "uri": url}
    assert actions[1]["type"] == "postback" and actions[1]["data"] == "cmd=settle"
    err = flex.liff_error_message("找不到成員", url)
    btn = err["contents"]["footer"]["contents"][0]["contents"][0]["action"]
    assert btn == {"type": "uri", "label": "📝 重新填表", "uri": url}


def test_help_has_form_button_only_with_liff(settings):
    s = dataclasses.replace(settings, settle_flex=True)
    bubble = commands.help_reply(s, group_id=GROUP).messages[0]["contents"]["contents"][1]
    assert "📝 填表記帳" in json.dumps(bubble, ensure_ascii=False)
    plain = commands.help_reply(dataclasses.replace(s, liff_id=""), group_id=GROUP)
    assert "liff.line.me" not in json.dumps(plain.messages, ensure_ascii=False)
    assert "liff.line.me" not in json.dumps(commands.help_reply(s).messages, ensure_ascii=False)


def test_liff_off_keeps_old_behavior(bot, fake_line, client):
    bot.setup_roster()
    assert "liff.line.me" not in bot.send("記帳")
    assert "liff.line.me" not in bot.send("分帳")
    n = len(fake_line.replies)
    form(bot, "📝 記帳：晚餐 1200 TWD｜付：Remus｜分：全部｜日期：" + TODAY, "F1")
    assert len(fake_line.replies) == n and not expenses(bot)       # 沒 @ 的文字照舊不理
    for path in ("/liff/add", "/liff/add.js"):
        assert client.get(path).status_code == 404
    assert client.post("/liff/api/form", json={"t": "x", "idToken": "y"}).status_code == 404


# ---- 表單 API ----

def api(client, settings, id_token="tok-remus", token=None):
    return client.post("/liff/api/form", json={"t": token or liff.make_token(settings, GROUP),
                                               "idToken": id_token})


def test_api_member_ok(bot, client, settings):
    bot.setup_roster()
    r = api(client, settings)
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    body = r.json()
    assert [m["name"] for m in body["members"]] == ["Remus", "阿明", "小王", "阿傑"]
    assert body["me"] == body["members"][0]["id"]
    # 預設幣別、結算幣別置頂，其餘支援幣別依中文名排序（§5.8）
    assert body["currencies"][:2] == ["MYR", "TWD"] and body["defaultCurrency"] == "MYR"
    assert sorted(body["currencies"]) == sorted(currency.CODES) and body["currencyNames"]["JPY"] == "日圓"
    assert body["rosterReady"] is True and body["maxSplit"] == 4
    assert len(body["today"]) == 10
    assert "Uuser1" not in r.text and "Uming" not in r.text          # 不回傳 LINE userId


def test_api_rejected_for_disabled_group(bot, client, settings):
    """M4d：群組停用後，舊的表單連結（簽章仍有效）也不能再取資料；連結也不再發。"""
    bot.setup_roster()
    assert api(client, settings).status_code == 200
    with bot.db() as conn:
        conn.execute("UPDATE group_settings SET enabled=0")
    r = api(client, settings)
    assert r.status_code == 403 and "連結" in r.json()["error"]
    other = liff.make_token(settings, "Cnever-enabled")
    assert api(client, settings, token=other).status_code == 403


def test_api_rejections(bot, client, settings, verifier):
    bot.setup_roster()
    r = api(client, settings, "tok-stranger")
    assert r.status_code == 403 and "我是" in r.json()["error"]
    good = liff.make_token(settings, GROUP)
    r = api(client, settings, token=good[:-10] + ("A" if good[-10] != "A" else "B") + good[-9:])   # 換一個字：一定跟原本不同
    assert r.status_code == 403 and "連結" in r.json()["error"]
    expired = liff.make_token(settings, GROUP, now=0)
    assert api(client, settings, token=expired).status_code == 403
    calls = len(verifier.calls)
    assert api(client, settings, "tok-bad").status_code == 401
    assert len(verifier.calls) == calls + 1
    assert client.post("/liff/api/form", content=b"not json").status_code == 400
    assert client.post("/liff/api/form", json={"t": 1, "idToken": "x"}).status_code == 400
    assert client.post("/liff/api/form", content=b"x" * 5000,
                       headers={"Content-Type": "application/json"}).status_code == 413
    assert client.get("/liff/api/form").status_code == 404


def test_inactive_member_forbidden(bot, client, settings):
    bot.setup_roster()
    from tests.conftest import ADMIN
    bot.send("成員停用 Remus", user=ADMIN)
    assert api(client, settings).status_code == 403


def test_page_served(client):
    r = client.get("/liff/add")
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    assert f'data-liff-id="{LIFF_ID}"' in r.text and "sdk.js" in r.text
    js = client.get("/liff/add.js")
    assert js.status_code == 200 and "buildMessage" in js.text
    assert client.get("/liff/other").status_code == 404


def test_line_verifier():
    asyncio.run(_line_verifier())


async def _line_verifier():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        form_ = dict(x.split("=") for x in request.content.decode().split("&"))
        if form_["id_token"] == "good":
            return httpx.Response(200, json={"sub": "U123", "aud": CHANNEL})
        if form_["id_token"] == "wrong-aud":
            return httpx.Response(200, json={"sub": "U123", "aud": "999"})
        return httpx.Response(400, json={"error": "invalid_request"})
    v = liff.LineIdTokenVerifier(CHANNEL, transport=httpx.MockTransport(handler))
    assert await v("good") == "U123"
    assert str(seen[0].url) == liff.VERIFY_URL and f"client_id={CHANNEL}" in seen[0].content.decode()
    for bad in ("wrong-aud", "expired"):
        with pytest.raises(liff.VerifyError):
            await v(bad)
    await v.aclose()


# ---- 不用 @ 的表單訊息 → 記帳 ----

def test_form_message_creates_entry(bot, fake_line):
    bot.setup_roster()
    form(bot, f"📝 記帳：晚餐 1200 TWD｜付：Remus｜分：全部｜日期：{TODAY}", "F1")
    rows = expenses(bot)
    assert len(rows) == 1
    e = rows[0]
    assert (e["description"], e["amount_minor"], e["currency"], e["occurred_on"], e["source"]) == \
        ("晚餐", 120000, "TWD", TODAY, "text")
    assert shares(bot, e["expense_id"]) == ["Remus", "阿明", "小王", "阿傑"]
    assert "#1" in fake_line.texts()[-1]
    assert fake_line.replies[-1]["replyToken"] == "rt-F1"
    assert bot.rows("SELECT COUNT(*) FROM audit_log")[0][0] >= 1


def test_form_message_subset_no_description(bot):
    bot.setup_roster()
    form(bot, f"📝 記帳：35.5 MYR｜付：阿明｜分：阿明、小王｜日期：{TODAY}", "F1")
    e = expenses(bot)[0]
    assert e["description"] == liff.DEFAULT_DESCRIPTION and e["amount_minor"] == 3550
    payer = bot.rows("SELECT nickname FROM members WHERE member_id=?", (e["payer_member_id"],))[0][0]
    assert payer == "阿明" and shares(bot, e["expense_id"]) == ["阿明", "小王"]


def test_form_message_redelivery_single_insert(bot, fake_line):
    bot.setup_roster()
    text = f"📝 記帳：晚餐 1200 TWD｜付：Remus｜分：全部｜日期：{TODAY}"
    ev = text_event(eid="F1", text=text, user="Uuser1")
    post_events(bot.client, [ev, ev])
    post_events(bot.client, [ev])
    bot.drain()
    form(bot, text, "F1")
    assert len(expenses(bot)) == 1
    assert len([r for r in fake_line.replies if r["replyToken"] == "rt-F1"]) == 1


@pytest.mark.parametrize("text,needle", [
    (f"📝 記帳：晚餐 1200 TWD｜付：Nobody｜分：全部｜日期：{TODAY}", "Nobody"),
    (f"📝 記帳：晚餐 1200 TWD｜付：Remus｜分：阿明、阿明｜日期：{TODAY}", "重複"),
    ("📝 記帳：晚餐 1200 TWD｜付：Remus｜分：全部｜日期：2020-01-01", "日期"),
    (f"📝 記帳：晚餐 1200.123 TWD｜付：Remus｜分：全部｜日期：{TODAY}", "兩位小數"),
    (f"📝 記帳：晚餐 0 TWD｜付：Remus｜分：全部｜日期：{TODAY}", "大於 0"),
    (f"📝 記帳：晚餐 1200 MXN｜付：Remus｜分：全部｜日期：{TODAY}", "幣別"),
    ("📝 記帳：晚餐 1200 TWD 我改過了", "格式"),
])
def test_form_message_errors(bot, fake_line, text, needle):
    bot.setup_roster()
    form(bot, text, "F1")
    reply = fake_line.texts()[-1]
    assert needle in reply and "重新填表：https://liff.line.me/" in reply
    assert not expenses(bot)


def test_form_message_requires_registered_sender(bot, fake_line):
    bot.setup_roster()
    form(bot, f"📝 記帳：晚餐 1200 TWD｜付：Remus｜分：全部｜日期：{TODAY}", "F1", user="Ustranger")
    assert "我是" in fake_line.texts()[-1] and not expenses(bot)


def test_form_message_all_needs_confirmed_roster(bot, fake_line):
    bot.setup_roster(confirm=False)
    form(bot, f"📝 記帳：晚餐 1200 TWD｜付：Remus｜分：全部｜日期：{TODAY}", "F1")
    assert "名單尚未確認" in fake_line.texts()[-1] and not expenses(bot)
    form(bot, f"📝 記帳：晚餐 1200 TWD｜付：Remus｜分：Remus、阿明｜日期：{TODAY}", "F2")
    assert len(expenses(bot)) == 1


def test_form_message_reply_is_quotable(bot):
    bot.setup_roster()
    form(bot, f"📝 記帳：晚餐 1200 TWD｜付：Remus｜分：全部｜日期：{TODAY}", "F1")
    seq = bot.rows("SELECT message_id FROM bot_messages")
    assert seq, "記帳結果要記住訊息 id，之後引用回覆可以改帳"


# ---- 記帳卡〔✏️ 修改〕：預填表單 → 「✏️ 修改 #N：…」→ 走改帳同一條路 ----

from app.liff import EditEntry, format_edit, parse_edit  # noqa: E402

EDIT_CASES = [
    (EditEntry(12, FormEntry("84.60", "MYR", "Remus", None, "2026-12-08", "晚餐")),
     "✏️ 修改 #12：晚餐 84.60 MYR｜付：Remus｜分：全部｜日期：2026-12-08"),
    (EditEntry(3, FormEntry("35.5", "TWD", "阿明", ("Remus", "阿明"), "2026-12-07")),
     "✏️ 修改 #3：35.5 TWD｜付：阿明｜分：Remus、阿明｜日期：2026-12-07"),
    (EditEntry(15, FormEntry("280.00", "MYR", "Remus", None, "2026-12-07", "臭豆腐"), keep_split=True),
     "✏️ 修改 #15：臭豆腐 280.00 MYR｜付：Remus｜分：不變｜日期：2026-12-07"),
]


@pytest.mark.parametrize("entry,text", EDIT_CASES)
def test_edit_format_round_trip(entry, text):
    assert format_edit(entry) == text
    assert parse_edit(text) == entry
    assert liff.is_edit_message(text) and not liff.is_form_message(text)
    assert liff.edit_seq(text) == entry.seq


def test_edit_parse_strict():
    for bad in ("✏️ 修改 #12 晚餐 84 MYR｜付：Remus｜分：全部｜日期：2026-12-08",      # 沒冒號
                "✏️ 修改 #：晚餐 84 MYR｜付：Remus｜分：全部｜日期：2026-12-08",
                "✏️ 修改 #12：晚餐 84 MYR｜付：Remus｜分：全部"):
        with pytest.raises(FormatError):
            parse_edit(bad)


@pytest.mark.skipif(shutil.which("node") is None, reason="沒有 node")
def test_js_edit_builder_matches_python():
    # 網頁不送「分：全部」（virtual-members §5.5）：只比有寫名字的與「分：不變」
    cases = [(e, t) for e, t in EDIT_CASES if e.entry.splitters or e.keep_split]
    assert len(cases) == 2
    js_cases = [{"seq": e.seq, "keepSplit": e.keep_split, "description": e.entry.description,
                 "amount": e.entry.amount, "currency": e.entry.currency, "payer": e.entry.payer,
                 "splitters": list(e.entry.splitters) if e.entry.splitters else None, "date": e.entry.date}
                for e, _ in cases]
    script = ("const {buildEdit} = require(process.argv[1]);"
              "console.log(JSON.stringify(JSON.parse(process.argv[2]).map(buildEdit)));")
    out = subprocess.run(["node", "-e", script, str(JS), json.dumps(js_cases, ensure_ascii=False)],
                         capture_output=True, text=True, check=True).stdout
    assert json.loads(out) == [t for _, t in cases]


def _footer_actions(msg):
    return [b["action"] for row in msg["contents"]["footer"]["contents"] if row.get("type") == "box"
            for b in row["contents"]]


def last_card(fake_line):
    msg = next(m for m in fake_line.replies[-1]["messages"] if m["type"] == "flex")
    return msg if msg["contents"]["type"] == "bubble" else {"contents": msg["contents"]["contents"][0]}


def test_entry_card_has_edit_button_flex_on(bot, fake_line, settings):
    bot.setup_roster()
    bot.send("晚餐 120 全部分")
    actions = _footer_actions(last_card(fake_line))
    edit = [a for a in actions if a["type"] == "uri"]
    assert len(edit) == 1 and edit[0]["label"] == "✏️ 修改"
    url = edit[0]["uri"]
    assert url.startswith(f"https://liff.line.me/{LIFF_ID}?t=") and url.endswith(f"&e=1&tr={bot.tr}")
    assert liff.check_token(settings, url.split("?t=")[1].split("&")[0]) == GROUP
    assert [a["data"] for a in actions if a["type"] == "postback"] == [f"cmd=delete&seq=1&tr={bot.tr}"]


def test_entry_card_no_edit_button_liff_off_flex_on(bot, fake_line):
    bot.setup_roster()
    bot.send("晚餐 120 全部分")
    assert not [a for a in _footer_actions(last_card(fake_line)) if a["type"] == "uri"]
    assert "liff.line.me" not in json.dumps(fake_line.replies[-1], ensure_ascii=False)


def test_repayment_card_no_edit_button_flex_on(bot, fake_line):
    bot.setup_roster()
    bot.send("還款 阿明 給 Remus 10", user="Uming")
    assert "還" in fake_line.texts()[-1]
    assert "liff.line.me" not in json.dumps(fake_line.replies[-1], ensure_ascii=False)


def current_tr(settings) -> str:
    import sqlite3
    with sqlite3.connect(settings.db_path) as conn:
        return conn.execute("SELECT trip_ref FROM groups WHERE group_id=?", (GROUP,)).fetchone()[0]


def edit_api(client, settings, seq, id_token="tok-remus", token=None, tr="current"):
    """tr＝〔✏️ 修改〕連結帶的旅程記號；預設＝群組現在的（None＝舊連結沒帶）。"""
    body = {"t": token or liff.make_token(settings, GROUP), "idToken": id_token, "e": str(seq)}
    if tr is not None:
        body["tr"] = current_tr(settings) if tr == "current" else tr
    return client.post("/liff/api/form", json=body)


def test_edit_api_prefill(bot, client, settings):
    bot.setup_roster()
    bot.send("晚餐 120 我 阿明 分")
    r = edit_api(client, settings, 1)
    assert r.status_code == 200
    body = r.json()
    ed = body["edit"]
    names = {m["id"]: m["name"] for m in body["members"]}
    assert (ed["seq"], ed["amount"], ed["currency"], ed["description"], ed["date"]) == \
        (1, "120.00", "MYR", "晚餐", TODAY)
    assert ed["payer"]["name"] == "Remus" and sorted(names[i] for i in ed["splitters"]) == ["Remus", "阿明"]
    assert ed["splitLocked"] is False
    assert "Uuser1" not in r.text and "Uming" not in r.text
    assert "edit" not in api(client, settings).json()                 # 沒帶 e：照舊是記帳表單


def test_edit_api_rejections(bot, client, settings):
    bot.setup_roster()
    bot.send("晚餐 120 全部分")
    r = edit_api(client, settings, 1, "tok-stranger")
    assert r.status_code == 403 and "我是" in r.json()["error"]
    r = edit_api(client, settings, 9)
    assert r.status_code == 409 and "找不到 #9" in r.json()["error"]
    bot.send("宵夜 50 全部分", user="Uming")                            # #2 是阿明建立的
    r = edit_api(client, settings, 2)
    assert r.status_code == 409 and "只有建立者或管理員" in r.json()["error"]
    with bot.db() as conn:
        conn.execute("UPDATE expenses SET status='deleted' WHERE seq_no=1")
    r = edit_api(client, settings, 1)
    assert r.status_code == 409 and "已刪除" in r.json()["error"]
    for junk in ("abc", "-1", "0", True, 1.5):
        r = client.post("/liff/api/form", json={"t": liff.make_token(settings, GROUP), "idToken": "tok-remus",
                                                "e": junk})
        assert r.status_code == 400, junk


def test_edit_api_repayment_refused(bot, client, settings, verifier):
    bot.setup_roster()
    verifier.users["tok-ming"] = "Uming"
    bot.send("還款 阿明 給 Remus 10", user="Uming")
    r = client.post("/liff/api/form", json={"t": liff.make_token(settings, GROUP), "idToken": "tok-ming", "e": 1,
                                            "tr": current_tr(settings)})
    assert r.status_code == 409 and "還款" in r.json()["error"] and "收款人" in r.json()["error"]


def test_edit_api_expired_link_explains_how_to_get_new_button(bot, client, settings):
    bot.setup_roster()
    bot.send("晚餐 120 全部分")
    r = edit_api(client, settings, 1, token=liff.make_token(settings, GROUP, now=0))
    assert r.status_code == 403
    msg = r.json()["error"]
    assert "過期" in msg and "@我 改 #1" in msg


def test_edit_api_custom_split_restorable_data(bot, client, settings):
    """可照原樣還原的自訂分攤：edit_data 給分法、每人份額、可還原成哪一種（鎖不鎖由 IS-02 的網頁看 splitForm 決定）。
    splitLocked／splitNote 是給還沒更新的舊網頁的（舊網頁照舊鎖住、送「分：不變」）。"""
    bot.setup_roster()
    bot.send("晚餐 300 我付 全部分")
    bot.send("改 #1 分 阿明 100 我 小王")
    ed = edit_api(client, settings, 1).json()["edit"]
    ming = next(p["id"] for p in edit_api(client, settings, 1).json()["members"] if p["name"] == "阿明")
    assert ed["splitForm"]["mode"] == "amounts"
    assert {p["id"]: p["minor"] for p in ed["splitForm"]["people"]}[ming] == 10000
    assert ed["splitSpec"]["portions"] == [{"amount": 10000, "members": [ming]}]
    assert {s["id"]: s["minor"] for s in ed["shares"]}[ming] == 10000
    assert ed["splitLocked"] is True and "自訂分攤" in ed["splitNote"] and "阿明" in ed["splitNote"]


def edit_msg(bot, text, eid, user="Uuser1", tr="current"):
    """修改表單送出的訊息；tr＝表單帶的旅程碼（預設＝群組現在的；None＝舊表單沒帶）。"""
    if tr is not None:
        text += f"｜旅程碼 {bot.tr if tr == 'current' else tr}"
    form(bot, text, eid, user)


def test_edit_message_updates_entry(bot, fake_line):
    bot.setup_roster()
    bot.send("晚餐 120 全部分")
    remembered = bot.rows("SELECT COUNT(*) FROM bot_messages WHERE seq_no=1")[0][0]
    n_audit = bot.rows("SELECT COUNT(*) FROM audit_log WHERE action='update'")[0][0]
    edit_msg(bot, f"✏️ 修改 #1：宵夜 84.60 TWD｜付：阿明｜分：Remus、阿明｜日期：{TODAY}", "F1")
    e = expenses(bot)[0]
    assert (e["description"], e["amount_minor"], e["currency"]) == ("宵夜", 8460, "TWD")
    payer = bot.rows("SELECT nickname FROM members WHERE member_id=?", (e["payer_member_id"],))[0][0]
    assert payer == "阿明" and shares(bot, e["expense_id"]) == ["Remus", "阿明"]
    assert bot.rows("SELECT COUNT(*) FROM audit_log WHERE action='update'")[0][0] == n_audit + 1   # 一次改完一筆 audit
    assert "已修改" in fake_line.texts()[-1] and fake_line.replies[-1]["replyToken"] == "rt-F1"
    assert not fake_line.forbidden                                      # 不用 push
    assert len(expenses(bot)) == 1
    assert bot.rows("SELECT COUNT(*) FROM bot_messages WHERE seq_no=1")[0][0] == remembered + 1   # 改完的卡也能引用回覆


def test_edit_message_card_flex_on(bot, fake_line):
    bot.setup_roster()
    bot.send("晚餐 120 全部分")
    edit_msg(bot, f"✏️ 修改 #1：晚餐 130 MYR｜付：Remus｜分：全部｜日期：{TODAY}", "F1")
    card = last_card(fake_line)
    assert "✏️ 已修改" in json.dumps(card, ensure_ascii=False)
    assert any(a["type"] == "uri" and "&e=1&" in a["uri"] for a in _footer_actions(card))


def test_edit_message_unchanged(bot, fake_line):
    bot.setup_roster()
    bot.send("晚餐 120 全部分")
    edit_msg(bot, f"✏️ 修改 #1：晚餐 120.00 MYR｜付：Remus｜分：全部｜日期：{TODAY}", "F1")
    assert "沒有變更" in fake_line.texts()[-1]
    assert bot.rows("SELECT COUNT(*) FROM audit_log WHERE action='update'")[0][0] == 0


def test_edit_message_permission_by_sender_not_text(bot, fake_line):
    bot.setup_roster()
    bot.send("晚餐 120 全部分")                                          # Remus 建立
    edit_msg(bot, f"✏️ 修改 #1：晚餐 999 MYR｜付：Remus｜分：全部｜日期：{TODAY}", "F1", user="Uming")
    assert "只有建立者或管理員" in fake_line.texts()[-1]
    assert expenses(bot)[0]["amount_minor"] == 12000
    from tests.conftest import ADMIN
    edit_msg(bot, f"✏️ 修改 #1：晚餐 999 MYR｜付：Remus｜分：全部｜日期：{TODAY}", "F2", user=ADMIN)
    assert expenses(bot)[0]["amount_minor"] == 99900                    # 管理員可以
    edit_msg(bot, f"✏️ 修改 #1：晚餐 1 MYR｜付：Remus｜分：全部｜日期：{TODAY}", "F3", user="Ustranger")
    assert expenses(bot)[0]["amount_minor"] == 99900


@pytest.mark.parametrize("text,needle", [
    (f"✏️ 修改 #1：晚餐 120 MYR｜付：Nobody｜分：全部｜日期：{TODAY}", "Nobody"),
    (f"✏️ 修改 #1：晚餐 120 MYR｜付：Remus｜分：阿明、阿明｜日期：{TODAY}", "重複"),
    (f"✏️ 修改 #1：晚餐 0 MYR｜付：Remus｜分：全部｜日期：{TODAY}", "大於 0"),
    (f"✏️ 修改 #1：晚餐 120 MXN｜付：Remus｜分：全部｜日期：{TODAY}", "幣別"),
    ("✏️ 修改 #1：晚餐 120 MYR 我改過了", "格式"),
])
def test_edit_message_errors_reopen_same_entry(bot, fake_line, text, needle):
    bot.setup_roster()
    bot.send("晚餐 120 全部分")
    edit_msg(bot, text, "F1")
    reply = fake_line.texts()[-1]
    assert needle in reply and "重新填表：https://liff.line.me/" in reply and "&e=1" in reply
    assert expenses(bot)[0]["amount_minor"] == 12000


def test_edit_message_deleted_and_missing(bot, fake_line):
    bot.setup_roster()
    bot.send("晚餐 120 全部分")
    with bot.db() as conn:
        conn.execute("UPDATE expenses SET status='deleted' WHERE seq_no=1")
    edit_msg(bot, f"✏️ 修改 #1：晚餐 130 MYR｜付：Remus｜分：全部｜日期：{TODAY}", "F1")
    assert "已刪除" in fake_line.texts()[-1]
    edit_msg(bot, f"✏️ 修改 #7：晚餐 130 MYR｜付：Remus｜分：全部｜日期：{TODAY}", "F2")
    assert "找不到 #7" in fake_line.texts()[-1]


def test_edit_message_custom_split_keeps_portions(bot, fake_line):
    bot.setup_roster()
    bot.send("晚餐 300 我付 全部分")
    bot.send("改 #1 分 阿明 100 我 小王")
    spec = expenses(bot)[0]["split_spec"]
    edit_msg(bot, f"✏️ 修改 #1：宵夜 400 MYR｜付：Remus｜分：不變｜日期：{TODAY}", "F1")
    e = expenses(bot)[0]
    assert e["amount_minor"] == 40000 and e["description"] == "宵夜" and e["split_spec"] == spec
    got = dict(bot.rows("SELECT m.nickname, s.share_minor FROM expense_shares s JOIN members m USING (member_id) "
                        "WHERE s.expense_id=?", (e["expense_id"],)))
    assert got == {"阿明": 10000, "Remus": 15000, "小王": 15000}
    # 自訂分攤的帳收到一般名單（例如表單打開後才被改成自訂）→ 不默默改回平分
    edit_msg(bot, f"✏️ 修改 #1：宵夜 400 MYR｜付：Remus｜分：Remus、阿明｜日期：{TODAY}", "F2")
    assert "自訂分攤" in fake_line.texts()[-1] and expenses(bot)[0]["split_spec"] == spec
    # 金額改到比指定的還少 → 既有的改帳錯誤（教他一起改分攤）
    edit_msg(bot, f"✏️ 修改 #1：宵夜 50 MYR｜付：Remus｜分：不變｜日期：{TODAY}", "F3")
    assert "指定個人金額" in fake_line.texts()[-1] and expenses(bot)[0]["amount_minor"] == 40000


def test_edit_message_repayment_refused(bot, fake_line):
    bot.setup_roster()
    bot.send("還款 阿明 給 Remus 10", user="Uming")
    edit_msg(bot, f"✏️ 修改 #1：20 MYR｜付：阿明｜分：Remus｜日期：{TODAY}", "F1", user="Uming")
    assert "還款" in fake_line.texts()[-1] and expenses(bot)[0]["amount_minor"] == 1000


def test_edit_message_ignored_liff_off(bot, fake_line):
    bot.setup_roster()
    bot.send("晚餐 120 全部分")
    n = len(fake_line.replies)
    edit_msg(bot, f"✏️ 修改 #1：晚餐 130 MYR｜付：Remus｜分：全部｜日期：{TODAY}", "F1")
    assert len(fake_line.replies) == n and expenses(bot)[0]["amount_minor"] == 12000


def test_bare_edit_command_gives_fresh_button_flex_on(bot, fake_line):
    """舊卡的按鈕過期（30 天）也不是死路：@我 改 #1 → 這筆的卡＋新的〔✏️ 修改〕。"""
    bot.setup_roster()
    bot.send("晚餐 120 全部分")
    bot.send("改 #1")
    actions = _footer_actions(last_card(fake_line))
    assert any(a["type"] == "uri" and "&e=1&tr=" in a["uri"] for a in actions)
    assert expenses(bot)[0]["amount_minor"] == 12000
    assert "只有建立者或管理員" in bot.send("改 #1", user="Uming")
    assert "找不到 #5" in bot.send("改 #5")


def test_bare_edit_command_plain_text_has_link(bot):
    bot.setup_roster()
    bot.send("晚餐 120 全部分")
    reply = bot.send("改 #1")
    assert "liff.line.me" in reply and "&e=1" in reply


def test_bare_edit_command_liff_off_unchanged(bot):
    bot.setup_roster()
    bot.send("晚餐 120 全部分")
    from app.commands import EDIT_FORMAT
    assert bot.send("改 #1") == EDIT_FORMAT


# ---- 多幣別 C 批：記帳表單的幣別（§5.8）----

def _set_group(bot, **cols):
    from tests.test_multi_currency_b import set_group
    set_group(bot, **cols)


def test_form_currencies_order_default_settle_used_then_by_name(bot, client, settings):
    bot.setup_roster()
    _set_group(bot, currency="JPY", settle_currency="TWD")
    form(bot, f"📝 記帳：晚餐 300 THB｜付：Remus｜分：全部｜日期：{TODAY}", "F1")
    body = api(client, settings).json()
    assert body["currencies"][:3] == ["JPY", "TWD", "THB"] and body["defaultCurrency"] == "JPY"
    rest = body["currencies"][3:]
    assert rest == sorted(rest, key=lambda c: (currency.name(c), c)) and len(body["currencies"]) == len(currency.CODES)


def test_form_currencies_original_settle_not_listed(bot, client, settings):
    """原幣分開的群組：表單幣別沒有 original（不是幣別），只有支援幣別。"""
    bot.setup_roster()
    _set_group(bot, currency="MYR", settle_currency="original")
    cs = api(client, settings).json()["currencies"]
    assert "original" not in cs and cs[0] == "MYR" and set(cs) == set(currency.CODES)


def test_form_message_any_supported_currency_and_yen_decimals(bot, fake_line):
    bot.setup_roster()
    form(bot, f"📝 記帳：拉麵 1200 JPY｜付：Remus｜分：全部｜日期：{TODAY}", "F1")
    assert [(e["amount_minor"], e["currency"]) for e in expenses(bot)] == [(120000, "JPY")]
    form(bot, f"📝 記帳：拉麵 1200.5 JPY｜付：Remus｜分：全部｜日期：{TODAY}", "F2")
    assert "日圓沒有小數" in fake_line.texts()[-1] and len(expenses(bot)) == 1


# ---- 旅程記號（settlement-report §5.7a）：上一趟的〔✏️ 修改〕不能動到新旅程的同號帳 ----

def test_edit_link_from_other_trip_refused(bot, client, settings, fake_line):
    bot.setup_roster()
    bot.send("晚餐 120 全部分")
    r = edit_api(client, settings, 1, tr="abc123")                    # 別趟的記號
    assert r.status_code == 403 and "過期" in r.json()["error"] and "@我 改 #1" in r.json()["error"]
    r = edit_api(client, settings, 1, tr=None)                         # 沒帶記號：只有 legacy 群組有效
    assert r.status_code == 403
    assert edit_api(client, settings, 1).json()["edit"]["tr"] == bot.tr
    edit_msg(bot, f"✏️ 修改 #1：晚餐 999 MYR｜付：Remus｜分：全部｜日期：{TODAY}", "F1", tr="abc123")
    assert fake_line.texts()[-1].startswith("這個按鈕已經停用了")
    edit_msg(bot, f"✏️ 修改 #1：晚餐 999 MYR｜付：Remus｜分：全部｜日期：{TODAY}", "F2", tr=None)
    assert expenses(bot)[0]["amount_minor"] == 12000


def test_legacy_group_old_edit_links_still_work(bot, client, settings, fake_line):
    bot.setup_roster()
    bot.send("晚餐 120 全部分")
    with bot.db() as conn:
        conn.execute("UPDATE groups SET trip_ref='legacy'")
        conn.commit()
    assert edit_api(client, settings, 1, tr=None).status_code == 200
    out = bot.send("改 #1")
    assert "&e=1\n" in out and "tr=" not in out                                        # legacy 群組不帶 tr（格式同上線前）
    edit_msg(bot, f"✏️ 修改 #1：晚餐 130 MYR｜付：Remus｜分：全部｜日期：{TODAY}", "F1", tr=None)
    assert expenses(bot)[0]["amount_minor"] == 13000


def test_edit_message_trip_code_roundtrip():
    from app.liff import EditEntry, FormEntry, format_edit, parse_edit
    e = EditEntry(3, FormEntry("10", "MYR", "Remus", None, "2026-12-01", "午餐"), tr="a1b2c3")
    text = format_edit(e)
    assert text.endswith("｜旅程碼 a1b2c3") and parse_edit(text) == e
    with pytest.raises(liff.FormatError):
        format_edit(EditEntry(3, e.entry, tr="BAD!"))
