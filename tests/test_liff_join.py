"""加入網頁（2026-12-16）：〔🙋 我要加入記帳〕開 LIFF 頁填暱稱＋別名 → 送出「🙋 加入：…」→ 機器人登記。
格式 Python／JS 一致、名字規則 Python／JS 一致、開頁 API、收到訊息登記＋別名、錯誤附按鈕、沒設 LIFF 行為不變。"""

from __future__ import annotations

import dataclasses
import json
import shutil
import subprocess
from pathlib import Path

import httpx
import pytest

from app import commands, liff
from app.commands.aliases import _bad_alias
from app.commands.liff_join import suggest_nickname
from app.commands.members import _bad_nickname
from app.fx_rates import FxClient
from app.liff import FormatError, JoinEntry, format_join, parse_join
from app.line_client import LineClient
from app.main import create_app

from .conftest import ADMIN, GROUP, post_events, text_event
from .test_flex import buttons, postback_event
from .test_liff import CHANNEL, LIFF_ID, FakeVerifier
from .test_members_join import joined_event

JS = Path(__file__).resolve().parent.parent / "app" / "static" / "liff" / "join.js"
ADD_JS = JS.with_name("add.js")
NODE = pytest.mark.skipif(shutil.which("node") is None, reason="沒有 node")


@pytest.fixture
def settings(settings, request):
    settings = dataclasses.replace(settings, settle_flex="flex_on" in request.node.name)
    if "liff_off" in request.node.name:
        return settings
    return dataclasses.replace(settings, liff_id=LIFF_ID, line_login_channel_id=CHANNEL)


@pytest.fixture
def verifier():
    v = FakeVerifier()
    v.users.update({"tok-new": "Unew", "tok-ming": "Uming"})
    return v


@pytest.fixture
def make_app(settings, fake_line, fake_extractor, fake_fx, verifier):
    def _make():
        return create_app(settings, LineClient("test-token", transport=httpx.MockTransport(fake_line.handler)),
                          start_worker=False, extractor=fake_extractor,
                          fx=FxClient(transport=httpx.MockTransport(fake_fx.handler)), liff_verifier=verifier)
    return _make


def three(bot):
    """三人登記（人數設定 4，名單未確認），阿明有別名 M。"""
    for uid, name in (("Uuser1", "Remus"), ("Uming", "阿明"), ("Uwang", "小王")):
        bot.send(f"我是 {name}", user=uid)
    bot.send("別名 M", user="Uming")


def say(bot, text: str, user: str = "Unew") -> list[dict]:
    """不 @ 的群組訊息（網頁以本人名義送出的那句）；回傳這次的回覆訊息。"""
    bot.n += 1
    before = len(bot.line.replies)
    post_events(bot.client, [text_event(eid=f"JW{bot.n}", text=text, user=user)])
    bot.drain()
    return [m for r in bot.line.replies[before:] for m in r["messages"]]


def member(bot, uid: str):
    rows = bot.rows("SELECT * FROM members WHERE line_user_id=?", (uid,))
    return rows[0] if rows else None


def uri_actions(msgs: list[dict]) -> list[str]:
    acts = [b["action"] for m in msgs for b in buttons(m)]
    acts += [i["action"] for m in msgs for i in m.get("quickReply", {}).get("items", [])]
    return [a["uri"] for a in acts if a["type"] == "uri"]


def all_text(msgs: list[dict]) -> str:
    return "\n".join(m.get("text") or m.get("altText") or "" for m in msgs) + json.dumps(msgs, ensure_ascii=False)


def is_join_uri(uri: str) -> bool:
    return uri.startswith(f"https://liff.line.me/{LIFF_ID}/join?t=")


# ---- 固定格式（唯一來源 app/liff.py；JS 要一字不差）----

CASES = [
    (JoinEntry("Remus", ("R", "林林")), "🙋 加入：Remus｜別名：R、林林"),
    (JoinEntry("阿明"), "🙋 加入：阿明"),
    (JoinEntry("小王", ("W",)), "🙋 加入：小王｜別名：W"),
]


@pytest.mark.parametrize("entry,text", CASES)
def test_join_format_round_trip(entry, text):
    assert format_join(entry) == text
    assert parse_join(text) == entry
    assert liff.is_join_message(text)


def test_join_format_refuses_bad():
    for e in (JoinEntry(""), JoinEntry("A｜B"), JoinEntry("A", ("R、S",)), JoinEntry("A", ("x：y",))):
        with pytest.raises(FormatError):
            format_join(e)
    assert format_join(JoinEntry(" Remus ", (" R ", "  "))) == "🙋 加入：Remus｜別名：R"
    for bad in ("🙋 加入：", "🙋 加入：A｜別名：", "🙋 加入：A｜別名：R、", "🙋 加入：A｜別名：R｜X", "加入：A"):
        with pytest.raises(FormatError):
            parse_join(bad)


@NODE
def test_js_join_builder_matches_python():
    cases = [{"name": e.name, "aliases": list(e.aliases)} for e, _ in CASES] + [{"name": " Remus ", "aliases": [" R ", ""]}]
    script = ("const {buildJoin} = require(process.argv[1]);"
              "console.log(JSON.stringify(JSON.parse(process.argv[2]).map(buildJoin)));")
    out = subprocess.run(["node", "-e", script, str(JS), json.dumps(cases, ensure_ascii=False)],
                         capture_output=True, text=True, check=True).stdout
    assert json.loads(out) == [t for _, t in CASES] + ["🙋 加入：Remus｜別名：R"]
    bad = subprocess.run(["node", "-e", "require(process.argv[1]).buildJoin({name:'A｜B',aliases:[]})", str(JS)],
                         capture_output=True)
    assert bad.returncode != 0


NAMES = ["Remus", "Remy Hsiung", "阿明", "阿明2", "ＡＢＣ", "R#", "我", "大家", "阿明付", "小王分", "除了我", "a" * 20,
         "a" * 21, "林林", "rm", "MYR", "x:y", "問?", "⟦0⟧", "😀😀"]


@NODE
def test_js_name_rules_match_python():
    """前端即時提示跟機器人的規則一致（可不可以；文字不比）。"""
    rules = {"maxName": 20, "maxAliases": commands.MAX_ALIASES, "reserved": sorted(commands.RESERVED_NAMES),
             "currency": sorted(commands.ALIAS_CURRENCY)}
    script = ("const {nameProblem} = require(process.argv[1]); const [names, rules] = JSON.parse(process.argv[2]);"
              "console.log(JSON.stringify(names.map((n) => [!!nameProblem(n, rules, false), !!nameProblem(n, rules, true)])));")
    out = subprocess.run(["node", "-e", script, str(JS), json.dumps([NAMES, rules], ensure_ascii=False)],
                         capture_output=True, text=True, check=True).stdout
    from app.text_parser import normalize
    want = [[bool(_bad_nickname(normalize(n))), bool(_bad_alias(normalize(n)))] for n in NAMES]
    assert json.loads(out) == want


def test_suggest_nickname():
    assert suggest_nickname("Remus") == "Remus"
    assert suggest_nickname("Remy Hsiung") == "Remy"
    assert suggest_nickname("  林 小美 ") == "林"
    assert suggest_nickname("阿明2024") == "阿明"
    assert suggest_nickname("2024 好") == "好"
    assert suggest_nickname("123") == ""
    assert suggest_nickname("") == ""


# ---- 連結 ----

def test_join_url_and_token_purpose(settings):
    url = liff.join_url(settings, GROUP)
    assert is_join_uri(url)
    token = url.split("t=", 1)[1]
    assert liff.check_token(settings, token, purpose="join") == GROUP
    assert liff.check_token(settings, token) is None                       # 表單 token 打不開
    assert liff.check_token(settings, liff.make_token(settings, GROUP), purpose="join") is None
    assert liff.join_url(settings, "Cnot-allowed") is None


def test_join_url_liff_off(settings):
    assert liff.join_url(settings, GROUP) is None


# ---- 開頁 API ----

def api(client, settings, id_token="tok-new", token=None):
    return client.post("/liff/api/join", json={"t": token or liff.make_token(settings, GROUP, purpose="join"),
                                               "idToken": id_token})


def test_api_new_member_suggest_and_taken(bot, client, settings, fake_line):
    three(bot)
    fake_line.profiles["Unew"] = "Remy Hsiung"
    r = api(client, settings)
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    body = r.json()
    assert body["status"] == "new" and body["lineName"] == "Remy Hsiung" and body["suggest"] == "Remy"
    assert set(body["taken"]) == {"Remus", "阿明", "M", "小王"}
    assert body["rules"]["maxAliases"] == commands.MAX_ALIASES and body["rules"]["maxName"] == 20
    assert "U" + "user1" not in r.text and "Uming" not in r.text and "Unew" not in r.text   # 不回傳 LINE userId


def test_api_line_name_usable(bot, client, settings, fake_line):
    fake_line.profiles["Unew"] = "小美"
    body = api(client, settings).json()
    assert body["suggest"] == "小美" and body["taken"] == []


def test_api_joined_and_inactive(bot, client, settings):
    three(bot)
    body = api(client, settings, "tok-ming").json()
    assert body.pop("family").startswith("/liff/add/family?t=")     # 〔👪 幫家人或朋友加入〕（VM-06）
    assert body == {"status": "joined", "name": "阿明", "aliases": ["M"]}
    bot.send("成員停用 阿明", user=ADMIN)
    assert api(client, settings, "tok-ming").json()["status"] == "inactive"


def test_api_rejections(bot, client, settings, verifier):
    three(bot)
    r = api(client, settings, "tok-new")                 # 沒出現過、LINE 也查不到 → 不在群組
    assert r.status_code == 403 and "群組" in r.json()["error"]
    assert api(client, settings, token=liff.make_token(settings, GROUP)).status_code == 403   # 表單 token
    assert api(client, settings, token=liff.make_token(settings, GROUP, now=0, purpose="join")).status_code == 403
    assert api(client, settings, "tok-bad").status_code == 401
    assert client.post("/liff/api/join", content=b"nope").status_code == 400
    assert client.get("/liff/api/join").status_code == 404
    with bot.db() as conn:
        conn.execute("UPDATE group_settings SET enabled=0")
    assert api(client, settings, "tok-ming").status_code == 403


def test_page_served(client):
    r = client.get("/liff/add/join")
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    assert f'data-liff-id="{LIFF_ID}"' in r.text and "/liff/join.js" in r.text
    assert "例：R、林林、小林" in r.text                      # 別名欄有範例（擁有者指定）
    js = client.get("/liff/join.js")
    assert js.status_code == 200 and "buildJoin" in js.text and "/liff/api/join" in js.text
    assert "/join" in ADD_JS.read_text(encoding="utf-8")       # 表單頁會把 liff.state=/join 轉過來


def test_routes_404_liff_off(client):
    for path in ("/liff/add/join", "/liff/join.js"):
        assert client.get(path).status_code == 404
    assert client.post("/liff/api/join", json={"t": "x", "idToken": "y"}).status_code == 404


# ---- 收到「🙋 加入：…」----

def test_join_message_registers_with_aliases_flex_on(bot):
    three(bot)
    with bot.db() as conn:
        conn.execute("UPDATE group_settings SET expected_members=5")
    msgs = say(bot, "🙋 加入：小美｜別名：Mei、美美")
    row = member(bot, "Unew")
    assert row["registered"] == 1 and row["nickname"] == "小美" and json.loads(row["aliases"]) == ["Mei", "美美"]
    text = all_text(msgs)
    assert "✅ 小美 加入了！（別名：Mei、美美）" in text and "已加入（4／4）" not in text
    assert any(is_join_uri(u) for u in uri_actions(msgs))       # 進度卡的加入按鈕開網頁
    assert "@我 我是" not in text
    audit = bot.rows("SELECT action FROM audit_log WHERE by_user='Unew' ORDER BY id")
    assert [a["action"] for a in audit] == ["member", "member"]   # 暱稱＋別名


def test_join_message_last_person_auto_confirms(bot):
    three(bot)
    with bot.db() as conn:
        conn.execute("UPDATE group_settings SET expected_members=4")
    msgs = say(bot, "🙋 加入：小美")
    text = all_text(msgs)
    assert "名單已自動確認" in text and "可以開始記帳了" in text
    assert bot.rows("SELECT roster_ready FROM groups")[0][0] == 1


def test_join_message_dedupes_alias_same_as_name(bot):
    say(bot, "🙋 加入：小美｜別名：小美、Mei、mei")
    assert json.loads(member(bot, "Unew")["aliases"]) == ["Mei"]


@pytest.mark.parametrize("text,needle,code", [
    ("🙋 加入：Remy Hsiung", "不能用", "nickname"),
    ("🙋 加入：阿明", "已經有人用了", "nickname_taken"),
    ("🙋 加入：M", "已經有人用了", "nickname_taken"),                    # 別人的別名
    ("🙋 加入：小美｜別名：M", "阿明", "alias"),
    ("🙋 加入：小美｜別名：RM", "幣別", "alias"),
    ("🙋 加入：小美｜別名：A、B、C、D、E、F", "最多", "alias"),
    ("🙋 加入：小美｜別名：", "格式", "liff_format"),
])
def test_join_message_errors_have_button_flex_on(bot, text, needle, code):
    three(bot)
    msgs = say(bot, text)
    out = all_text(msgs)
    assert needle in out and "按下面〔🙋 我要加入記帳〕重新填" in out
    assert "@我 我是" not in out and "請改打" not in out
    assert any(is_join_uri(u) for u in uri_actions(msgs))
    row = member(bot, "Unew")
    assert row is None or row["registered"] == 0
    assert row is None or json.loads(row["aliases"] or "[]") == []


def test_join_message_error_plain_quick_reply(bot):
    msgs = say(bot, "🙋 加入：Remy Hsiung")
    assert msgs[0]["type"] == "text" and any(is_join_uri(u) for u in uri_actions(msgs))


def test_join_message_already_joined_and_inactive(bot):
    three(bot)
    out = all_text(say(bot, "🙋 加入：阿明二號", user="Uming"))
    assert "你已經加入了（阿明）" in out and member(bot, "Uming")["nickname"] == "阿明"
    bot.send("成員停用 阿明", user=ADMIN)
    out = all_text(say(bot, "🙋 加入：阿明", user="Uming"))
    assert "被管理員停用" in out and member(bot, "Uming")["active"] == 0


def test_join_message_ignored_liff_off(bot):
    msgs = say(bot, "🙋 加入：小美")
    assert msgs == [] and (member(bot, "Unew") is None or member(bot, "Unew")["registered"] == 0)


def test_join_message_with_mention_not_form(bot):
    """有 @ 的就不是網頁送出的（照一般指令走，不會被當成加入）。"""
    bot.send("🙋 加入：小美", user="Unew")
    assert member(bot, "Unew")["registered"] == 0


# ---- 按鈕都改成開網頁 ----

def test_join_card_button_opens_web_flex_on(bot):
    msgs = [m for m in (bot.send("加入", user="Unew") and bot.line.replies[-1]["messages"])]
    out = all_text(msgs)
    assert any(is_join_uri(u) for u in uri_actions(msgs))
    assert "填你的名字和別名就能加入" in out
    assert "用你的 LINE 名稱加入" not in out and "@我 我是 暱稱" not in out
    assert all(b["action"].get("data") != "cmd=join" for m in msgs for b in buttons(m))


def test_old_postback_opens_card_not_register_flex_on(bot, fake_line):
    """有 LIFF 時舊卡片上的 postback〔🙋 我要加入記帳〕：不一鍵登記，回加入卡（按鈕開網頁）。"""
    fake_line.profiles["Unew"] = "小美"
    bot.n += 1
    post_events(bot.client, [postback_event(f"PJ{bot.n}", "cmd=join", user="Unew")])
    bot.drain()
    msgs = bot.line.replies[-1]["messages"]
    assert member(bot, "Unew")["registered"] == 0
    assert any(is_join_uri(u) for u in uri_actions(msgs))


def test_welcome_card_one_shared_button_flex_on(bot, fake_line):
    three(bot)
    fake_line.profiles.update({"Unew": "Remy Hsiung", "Unew2": "阿明"})
    bot.n += 1
    post_events(bot.client, [joined_event(f"JN{bot.n}", "Unew", "Unew2")])
    bot.drain()
    msgs = bot.line.replies[-1]["messages"]
    acts = [b["action"] for m in msgs for b in buttons(m)]
    assert len(acts) == 1 and is_join_uri(acts[0]["uri"])
    out = all_text(msgs)
    assert "每個人各按一次" in out and "@我 我是" not in out


def test_add_guide_and_gate_open_web_flex_on(bot):
    three(bot)
    bot.send("加人", user="Uming")
    msgs = bot.line.replies[-1]["messages"]
    assert any(is_join_uri(u) for u in uri_actions(msgs)) and "填名字和別名" in all_text(msgs)
    bot.send("結算", user="Unew")                                   # 沒登記被擋 → quick reply 開網頁
    msgs = bot.line.replies[-1]["messages"]
    assert any(is_join_uri(u) for u in uri_actions(msgs)) and "填名字就能加入" in all_text(msgs)


def test_register_progress_button_opens_web_flex_on(bot):
    """打字登記（還有人沒加入）→ 回覆上的〔🙋 我要加入記帳〕也開網頁。"""
    msgs = [bot.send("我是 Remus") and bot.line.replies[-1]["messages"]][0]
    assert any(is_join_uri(u) for u in uri_actions(msgs))


def test_intro_unregistered_opens_web_flex_on(bot):
    bot.send("自我介紹", user="Unew")
    msgs = bot.line.replies[-1]["messages"]
    assert any(is_join_uri(u) for u in uri_actions(msgs))


# ---- 沒設 LIFF：一律照舊 ----

def test_buttons_stay_postback_liff_off_flex_on(bot, fake_line):
    fake_line.profiles["Unew"] = "小美"
    bot.send("加入", user="Unew")
    msgs = bot.line.replies[-1]["messages"]
    assert uri_actions(msgs) == []
    assert any(b["action"].get("data") == "cmd=join" for m in msgs for b in buttons(m))
    assert "用你的 LINE 名稱加入" in all_text(msgs)
    bot.n += 1
    post_events(bot.client, [postback_event(f"PJ{bot.n}", "cmd=join", user="Unew")])
    bot.drain()
    assert member(bot, "Unew")["nickname"] == "小美"                 # 一鍵加入


def test_preview_cards_valid():
    """預覽樣本（scripts/flex_preview.py --members join_web|welcome_web|add_web|join_error）格式正確。"""
    from app.card_samples import MEMBER_WEB_KINDS, member_preview
    from .test_flex import valid
    for kind in MEMBER_WEB_KINDS:
        for big in (False, True):
            msg = member_preview(kind, big=big)
            valid(msg if msg.get("type") == "flex" else {"type": "flex", "altText": "x", "contents": msg})
            assert all(len(b["action"]["label"]) <= 20 for b in buttons(msg))
