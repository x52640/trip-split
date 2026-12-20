"""VM-06 家人朋友網頁（virtual-members §5.3 入口二、§5.10）：開頁 API、兩種固定格式（Python／JS 一致）、
收到「👪 代加入：…」「👪 修改家人朋友…」照現況重驗、入口按鈕有 LIFF 開網頁／沒有照舊。

名單（ready）：m1 Remus(Uuser1) m2 阿明(Uming) m3 小王(Uwang) m4 阿傑(Ujie)；名單已確認、人數設定 4。
"""

from __future__ import annotations

import dataclasses
import json
import shutil
import subprocess
from pathlib import Path

import httpx
import pytest

from app import liff
from app.commands import member_card
from app.commands.aliases import ALIAS_CURRENCY, MAX_ALIASES, _bad_alias
from app.commands.members import RESERVED_NAMES, _bad_nickname
from app.fx_rates import FxClient
from app.liff import FamilyAdd, FamilyChange, FamilyEdit, FormatError
from app.line_client import LineClient
from app.main import create_app
from app.text_parser import normalize

from .conftest import ADMIN, GROUP, post_events, text_event
from .test_flex import buttons
from .test_liff import CHANNEL, LIFF_ID, FakeVerifier

ROOT = Path(__file__).resolve().parent.parent
JS = ROOT / "app" / "static" / "liff" / "family.js"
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
    v.users.update({"tok-ming": "Uming", "tok-wang": "Uwang", "tok-admin": ADMIN, "tok-new": "Unew"})
    return v


@pytest.fixture
def make_app(settings, fake_line, fake_extractor, fake_fx, verifier):
    def _make():
        return create_app(settings, LineClient("test-token", transport=httpx.MockTransport(fake_line.handler)),
                          start_worker=False, extractor=fake_extractor,
                          fx=FxClient(transport=httpx.MockTransport(fake_fx.handler)), liff_verifier=verifier)
    return _make


@pytest.fixture
def ready(bot):
    bot.setup_roster()
    bot.n = 100
    return bot


@pytest.fixture
def nana(ready):
    """阿明加了奶奶（之後全部分也算）→ 阿明負責；全部分 5 人、維持已確認。回傳奶奶的成員編號。"""
    assert ready.add_family("奶奶", user="Uming").startswith("✅ 奶奶已加入")
    return ready.member_id("奶奶")


def say(bot, text: str, user: str = "Uming") -> list[dict]:
    """不 @ 的群組訊息（網頁以本人名義送出的那句）；回傳這次的回覆訊息。"""
    bot.n += 1
    before = len(bot.line.replies)
    post_events(bot.client, [text_event(eid=f"FW{bot.n}", text=text, user=user)])
    bot.drain()
    return [m for r in bot.line.replies[before:] for m in r["messages"]]


def all_text(msgs: list[dict]) -> str:
    return "\n".join(m.get("text") or m.get("altText") or "" for m in msgs) + json.dumps(msgs, ensure_ascii=False)


def actions(msgs: list[dict]) -> list[dict]:
    acts = [b["action"] for m in msgs for b in buttons(m)]
    return acts + [i["action"] for m in msgs for i in m.get("quickReply", {}).get("items", [])]


def family_uris(msgs: list[dict]) -> list[str]:
    return [a["uri"] for a in actions(msgs) if a["type"] == "uri" and f"/{LIFF_ID}/family?t=" in a["uri"]]


def row(bot, mid: int):
    return bot.rows("SELECT * FROM members WHERE member_id=?", (mid,))[0]


def edit_msg(bot, *changes: FamilyChange, tr: str | None = None) -> str:
    return liff.format_family_edit(FamilyEdit(tuple(changes), tr or bot.tr))


def add_msg(bot, *names: str, in_default=True, joint=False, tr: str | None = None) -> str:
    return liff.format_family_add(FamilyAdd(tuple(names), in_default, tr or bot.tr, joint))


# ---- 固定格式（唯一來源 app/liff.py；JS 要一字不差）----

ADD_CASES = [
    (FamilyAdd(("小宇", "小安"), True, "ab12cd"), "👪 代加入：小宇、小安｜全部分：是｜一起結算：否｜旅程碼 ab12cd"),
    (FamilyAdd(("奶奶",), False, "legacy"), "👪 代加入：奶奶｜全部分：否｜一起結算：否｜旅程碼 legacy"),
]
EDIT_CASES = [
    (FamilyEdit((FamilyChange(5, "奶奶", "阿嬤", ("阿媽", "玉蘭"), ("奶奶奶",), False),
                 FamilyChange(6, "小宇", in_default=True)), "ab12cd"),
     "👪 修改家人朋友｜旅程碼 ab12cd\n奶奶（成員5）｜改名：阿嬤｜加別名：阿媽、玉蘭｜刪別名：奶奶奶｜全部分：否\n"
     "小宇（成員6）｜全部分：是"),
    (FamilyEdit((FamilyChange(12, "阿明的老婆", add_aliases=("阿美",)),), "f00d01"),
     "👪 修改家人朋友｜旅程碼 f00d01\n阿明的老婆（成員12）｜加別名：阿美"),
    (FamilyEdit((FamilyChange(7, "Kid", drop_aliases=("K",)),), "ab12cd"),
     "👪 修改家人朋友｜旅程碼 ab12cd\nKid（成員7）｜刪別名：K"),
]


@pytest.mark.parametrize("entry,text", ADD_CASES)
def test_add_format_round_trip(entry, text):
    assert liff.format_family_add(entry) == text
    assert liff.parse_family_add(text) == entry
    assert liff.is_family_message(text) and liff.is_family_add(text)


@pytest.mark.parametrize("entry,text", EDIT_CASES)
def test_edit_format_round_trip(entry, text):
    assert liff.format_family_edit(entry) == text
    assert liff.parse_family_edit(text) == entry
    assert liff.is_family_message(text) and not liff.is_family_add(text)


def test_formats_refuse_bad():
    for e in (FamilyAdd((), True, "ab"), FamilyAdd(("A｜B",), True, "ab"), FamilyAdd(("A",), True, "AB"),
              FamilyAdd(("A",), True, "")):
        with pytest.raises(FormatError):
            liff.format_family_add(e)
    for e in (FamilyEdit((), "ab"), FamilyEdit((FamilyChange(5, "奶奶"),), "ab"),          # 沒有要改的
              FamilyEdit((FamilyChange(5, "奶奶", "阿嬤"), FamilyChange(5, "奶奶", "阿媽")), "ab"),
              FamilyEdit((FamilyChange(5, "奶奶", "阿：嬤"),), "ab"), FamilyEdit((FamilyChange(0, "奶奶", "阿嬤"),), "ab"),
              FamilyEdit((FamilyChange(5, "奶奶", "阿嬤"),), "x y")):
        with pytest.raises(FormatError):
            liff.format_family_edit(e)
    for bad in ("👪 代加入：小宇｜全部分：是｜一起結算：否",                     # 沒有旅程碼
                "👪 代加入：小宇、｜全部分：是｜一起結算：否｜旅程碼 ab", "👪 代加入：小宇｜全部分：對｜一起結算：否｜旅程碼 ab"):
        with pytest.raises(FormatError):
            liff.parse_family_add(bad)
    for bad in ("👪 修改家人朋友｜旅程碼 ab", "👪 修改家人朋友\n奶奶（成員5）｜改名：阿嬤",
                "👪 修改家人朋友｜旅程碼 ab\n奶奶（成員5）", "👪 修改家人朋友｜旅程碼 ab\n奶奶｜改名：阿嬤",
                "👪 修改家人朋友｜旅程碼 ab\n奶奶（成員5）｜改名：阿嬤\n奶奶（成員5）｜全部分：否",
                "👪 修改家人朋友｜旅程碼 ab\n奶奶（成員5）｜全部分：否｜改名：阿嬤"):          # 欄位順序固定
        with pytest.raises(FormatError):
            liff.parse_family_edit(bad)


def test_add_format_joint_yes_parsed_but_ignored(nana, ready):
    """一起結算：網頁第一期固定送否；就算收到「是」，伺服器一律當否（settle_joint 恆 0）。"""
    text = add_msg(ready, "小宇", in_default=False, joint=True)
    assert text.endswith(f"｜全部分：否｜一起結算：是｜旅程碼 {ready.tr}") and liff.parse_family_add(text).joint is True
    say(ready, text)
    r = row(ready, ready.member_id("小宇"))
    assert r["settle_joint"] == 0 and r["in_default"] == 0


@NODE
def test_js_builders_match_python():
    adds = [{"names": list(e.names), "inDefault": e.in_default, "tr": e.tr} for e, _ in ADD_CASES]
    edits = [{"tr": e.tr, "changes": [{"id": c.member_id, "name": c.name, "rename": c.rename,
                                       "addAliases": list(c.add_aliases), "dropAliases": list(c.drop_aliases),
                                       "inDefault": c.in_default} for c in e.changes]} for e, _ in EDIT_CASES]
    script = ("const f = require(process.argv[1]); const [a, e] = JSON.parse(process.argv[2]);"
              "console.log(JSON.stringify([a.map(f.buildFamilyAdd), e.map(f.buildFamilyEdit)]));")
    out = subprocess.run(["node", "-e", script, str(JS), json.dumps([adds, edits], ensure_ascii=False)],
                         capture_output=True, text=True, check=True).stdout
    assert json.loads(out) == [[t for _, t in ADD_CASES], [t for _, t in EDIT_CASES]]
    for bad in ("f.buildFamilyAdd({names:['A｜B'],inDefault:true,tr:'ab'})",
                "f.buildFamilyEdit({tr:'ab',changes:[{id:5,name:'奶奶'}]})"):
        r = subprocess.run(["node", "-e", f"const f=require(process.argv[1]);{bad}", str(JS)], capture_output=True)
        assert r.returncode != 0


NAMES = ["Remus", "Remy Hsiung", "阿明", "阿明2", "ＡＢＣ", "R#", "我", "大家", "阿明付", "小王分", "除了我", "a" * 20,
         "a" * 21, "林林", "rm", "MYR", "x:y", "問?", "⟦0⟧", "😀😀", "阿明的老婆"]


@NODE
def test_js_name_rules_match_python():
    rules = {"maxName": 20, "maxAliases": MAX_ALIASES, "reserved": sorted(RESERVED_NAMES),
             "currency": sorted(ALIAS_CURRENCY)}
    script = ("const {nameProblem} = require(process.argv[1]); const [names, rules] = JSON.parse(process.argv[2]);"
              "console.log(JSON.stringify(names.map((n) => [!!nameProblem(n, rules, false), !!nameProblem(n, rules, true)])));")
    out = subprocess.run(["node", "-e", script, str(JS), json.dumps([NAMES, rules], ensure_ascii=False)],
                         capture_output=True, text=True, check=True).stdout
    assert json.loads(out) == [[bool(_bad_nickname(normalize(n))), bool(_bad_alias(normalize(n)))] for n in NAMES]


@NODE
def test_js_checks_collisions_and_limits():
    """網頁的即時檢查：撞名（別人的名字、別名；自己的不算）、同一批重複、12 人、別名撞名、全部分上限。"""
    data = {"rules": {"maxName": 20, "maxAliases": 5, "maxBatch": 4, "maxMembers": 12,
                      "reserved": sorted(RESERVED_NAMES), "currency": sorted(ALIAS_CURRENCY)},
            "taken": [["Remus", 1], ["R", 1], ["奶奶", 5], ["阿嬤", 5]], "activeCount": 11, "defaultCount": 12,
            "people": [{"id": 5, "name": "奶奶", "aliases": ["阿嬤"], "inDefault": False, "active": True}]}
    script = """
const f = require(process.argv[1]); const d = JSON.parse(process.argv[2]); const p = d.people[0];
console.log(JSON.stringify([
  f.checkAdd(["小宇", "R"], d).errors, f.checkAdd(["小宇", "小宇"], d).errors[1] !== "",
  f.checkAdd(["小宇", "小安"], d).error !== "", f.checkAdd(["小宇"], d).error,
  f.checkPerson(p, {name: "阿嬤", aliases: ["奶奶"], inDefault: false}, d),
  f.checkPerson(p, {name: "Remus", aliases: [], inDefault: false}, d) !== "",
  f.checkPerson(p, {name: "奶奶", aliases: ["R"], inDefault: false}, d) !== "",
  f.diffPerson(p, {name: "阿嬤", aliases: ["奶奶"], inDefault: true}),
  f.diffPerson(p, {name: "奶奶", aliases: ["阿嬤"], inDefault: false}),
  f.defaultAfter([{id: 5, inDefault: true}], d),
]));"""
    out = subprocess.run(["node", "-e", script, str(JS), json.dumps(data, ensure_ascii=False)],
                         capture_output=True, text=True, check=True).stdout
    got = json.loads(out)
    assert got[0][0] == "" and "Remus" in got[0][1]                 # R 是 Remus 的別名
    assert got[1] is True and got[2] is True and got[3] == ""         # 11＋2 > 12；11＋1 可以
    assert got[4] == ""                                               # 自己的名字、別名對調不算撞名
    assert got[5] is True and got[6] is True
    assert got[7] == {"id": 5, "name": "奶奶", "rename": "阿嬤", "addAliases": ["奶奶"], "dropAliases": ["阿嬤"],
                      "inDefault": True}
    assert got[8] is None and got[9] == 13


# ---- 連結 ----

def test_family_url_and_token_purpose(settings):
    url = liff.family_url(settings, GROUP)
    assert url.startswith(f"https://liff.line.me/{LIFF_ID}/family?t=")
    token = url.split("t=", 1)[1]
    assert liff.check_token(settings, token, purpose="family") == GROUP
    assert liff.check_token(settings, token, purpose="join") is None and liff.check_token(settings, token) is None
    assert liff.family_url(settings, GROUP, 7).endswith("&m=7")
    assert liff.family_url(settings, "Cnot-allowed") is None


def test_family_url_liff_off(settings):
    assert liff.family_url(settings, GROUP) is None


# ---- 開頁 API ----

def api(client, settings, id_token="tok-ming", token=None, **extra):
    return client.post("/liff/api/family", json={"t": token or liff.make_token(settings, GROUP, purpose="family"),
                                                 "idToken": id_token, **extra})


def test_api_caretaker_sees_own_people_no_user_ids(nana, ready, client, settings):
    ready.add_family("小宇", user="Uwang")                             # 小王負責的：阿明看不到
    r = api(client, settings)
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    body = r.json()
    assert body["status"] == "joined" and body["me"]["name"] == "阿明" and body["admin"] is False
    assert [p["name"] for p in body["people"]] == ["奶奶"] and body["people"][0]["mine"] is True
    assert body["tr"] == ready.tr and body["activeCount"] == 6 and body["defaultCount"] == 6
    assert ["Remus", ready.member_id("Remus")] in body["taken"] and ["小宇", ready.member_id("小宇")] in body["taken"]
    assert body["rules"]["maxBatch"] == 4 and body["rules"]["maxMembers"] == 12
    for uid in ("Uuser1", "Uming", "Uwang", "Ujie", "virtual:", "void:"):     # 不回任何 userId（含合成的）
        assert uid not in r.text


def test_api_other_member_sees_nobody_and_focus_denied(nana, ready, client, settings):
    body = api(client, settings, "tok-wang", m=nana).json()
    assert body["people"] == [] and body["focus"] is None and body["focusDenied"] is True
    assert api(client, settings, "tok-ming", m=nana).json()["focus"] == nana


def test_api_admin_sees_all_virtual(bot, client, settings):
    bot.setup_roster(names=((ADMIN, "管理"), ("Uming", "阿明"), ("Uwang", "小王"), ("Ujie", "阿傑")))
    bot.add_family("奶奶", user="Uming")
    bot.add_family("小宇", user="Uwang")
    bot.add_virtual("阿公")                                             # 沒有人負責
    body = api(client, settings, "tok-admin").json()
    assert body["admin"] is True
    people = {p["name"]: p for p in body["people"]}
    assert set(people) == {"奶奶", "小宇", "阿公"}
    assert people["阿公"]["caretaker"] is None and people["奶奶"]["caretaker"] == "阿明"
    assert not any(p["mine"] for p in people.values())


def test_api_not_joined_and_inactive(ready, client, settings):
    say(ready, "大家好", user="Unew")                                    # 在群組裡說過話（有成員列）但還沒加入
    assert ready.rows("SELECT registered FROM members WHERE line_user_id='Unew'")[0][0] == 0
    body = api(client, settings, "tok-new").json()
    assert body["status"] == "new" and body["join"].startswith("/liff/add/join?t=")
    tok = body["join"].split("t=", 1)[1]
    assert liff.check_token(settings, tok, purpose="join") == GROUP
    assert set(body) == {"status", "join"}                              # 沒加入：不給任何名單資料
    ready.send("成員停用 阿明", user=ADMIN)
    assert api(client, settings).json() == {"status": "inactive", "name": "阿明"}


def test_api_rejections(ready, client, settings):
    assert api(client, settings, token=liff.make_token(settings, GROUP, purpose="join")).status_code == 403
    assert api(client, settings, token=liff.make_token(settings, GROUP, now=0, purpose="family")).status_code == 403
    assert api(client, settings, token=liff.make_token(settings, "Cother", purpose="family")).status_code == 403
    assert api(client, settings, "tok-bad").status_code == 401
    assert api(client, settings, m="x").status_code == 400
    assert client.post("/liff/api/family", content=b"nope").status_code == 400
    assert client.get("/liff/api/family").status_code == 404
    with ready.db() as conn:
        conn.execute("UPDATE group_settings SET enabled=0")
    assert api(client, settings).status_code == 403


def test_page_served(client):
    r = client.get("/liff/add/family")
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    assert f'data-liff-id="{LIFF_ID}"' in r.text and "/liff/family.js" in r.text
    assert "名字寫得出是誰比較好，例：阿明的老婆、小宇" in r.text and "跟我一起結算" not in r.text
    assert "虛擬" not in r.text and "代加入" not in r.text
    js = client.get("/liff/family.js")
    assert js.status_code == 200 and "buildFamilyAdd" in js.text and "/liff/api/family" in js.text
    assert "|family)" in (JS.with_name("add.js")).read_text(encoding="utf-8")   # liff.state=/family 會轉過來


def test_routes_404_liff_off(client):
    for path in ("/liff/add/family", "/liff/family.js"):
        assert client.get(path).status_code == 404
    assert client.post("/liff/api/family", json={"t": "x", "idToken": "y"}).status_code == 404


def test_join_page_joined_has_family_link(ready, client, settings):
    body = client.post("/liff/api/join", json={"t": liff.make_token(settings, GROUP, purpose="join"),
                                               "idToken": "tok-ming"}).json()
    assert body["status"] == "joined" and body["family"].startswith("/liff/add/family?t=")
    assert liff.check_token(settings, body["family"].split("t=", 1)[1], purpose="family") == GROUP


# ---- 收到「👪 代加入：…」----

def test_add_message_same_reply_as_typing(ready):
    msgs = say(ready, add_msg(ready, "小宇", "小安"))
    text = all_text(msgs)
    assert "✅ 小宇、小安已加入，由你負責" in text and "之後「全部分」是這 6 人" in text
    for n in ("小宇", "小安"):
        r = row(ready, ready.member_id(n))
        assert r["kind"] == "virtual" and r["caretaker_id"] == ready.member_id("阿明") and r["in_default"] == 1
    assert ready.rows("SELECT expected_members FROM group_settings")[0][0] == 6


def test_add_message_named_only(ready):
    text = all_text(say(ready, add_msg(ready, "小宇", in_default=False)))
    assert "只在指定小宇時才算" in text and row(ready, ready.member_id("小宇"))["in_default"] == 0


def test_add_message_rechecks(ready):
    assert "名單上已經有「阿傑」了" in all_text(say(ready, add_msg(ready, "阿傑")))
    assert "寫了兩次" in all_text(say(ready, add_msg(ready, "小宇", "小宇")))
    assert "先加入記帳" in all_text(say(ready, add_msg(ready, "小宇"), user="Unew"))
    assert "上一趟" in all_text(say(ready, add_msg(ready, "小宇", tr="abc123")))          # 不是這一趟開的
    assert not ready.rows("SELECT 1 FROM members WHERE nickname='小宇'")


def test_add_message_twelve_limit(ready):
    for i, n in enumerate(["甲", "乙", "丙", "丁", "戊", "己", "庚"]):
        ready.add_virtual(n, caretaker="阿明")
    text = all_text(say(ready, add_msg(ready, "小宇", "小安")))
    assert "已有 11 人，再加 2 位會超過 12 人" in text
    assert not ready.rows("SELECT 1 FROM members WHERE nickname IN ('小宇','小安')")


def test_messages_ignored_liff_off(ready):
    say(ready, liff.format_family_add(FamilyAdd(("小宇",), True, ready.tr)))
    assert not ready.rows("SELECT 1 FROM members WHERE nickname='小宇'")


# ---- 收到「👪 修改家人朋友…」----

def test_edit_rename_alias_toggle_one_reply(nana, ready):
    before = len(ready.line.replies)
    msgs = say(ready, edit_msg(ready, FamilyChange(nana, "奶奶", "阿嬤", ("奶奶", "玉蘭"), (), False)))
    assert len(ready.line.replies) - before == 1
    r = row(ready, nana)
    assert r["nickname"] == "阿嬤" and json.loads(r["aliases"]) == ["奶奶", "玉蘭"] and r["in_default"] == 0
    text = all_text(msgs)
    assert "・奶奶 → 阿嬤（舊帳也會顯示新名字）" in text and "・阿嬤的別名：奶奶、玉蘭" in text
    assert "・阿嬤之後不算進全部分（只在指定時才算）" in text and "之後「全部分」是這 4 人" in text
    assert ready.rows("SELECT expected_members FROM group_settings")[0][0] == 4


def test_edit_two_people_one_roster_change(nana, ready):
    ready.add_family("小宇", user="Uming")
    kid = ready.member_id("小宇")
    roster_audits = len(ready.rows("SELECT 1 FROM audit_log WHERE action='roster'"))
    msgs = say(ready, edit_msg(ready, FamilyChange(nana, "奶奶", in_default=False),
                               FamilyChange(kid, "小宇", in_default=False)))
    assert len(msgs) == 1 and msgs[0]["text"].count("之後「全部分」是這 4 人") == 1
    assert len(ready.rows("SELECT 1 FROM audit_log WHERE action='roster'")) == roster_audits + 1   # 名單變動只走一次
    assert row(ready, nana)["in_default"] == 0 and row(ready, kid)["in_default"] == 0


def test_edit_whole_message_rolled_back(nana, ready):
    """第二個人不通過（撞名）→ 第一個人的改名也不做，說是哪一個、為什麼。"""
    ready.add_family("小宇", user="Uming")
    kid = ready.member_id("小宇")
    text = all_text(say(ready, edit_msg(ready, FamilyChange(nana, "奶奶", "阿嬤"),
                                        FamilyChange(kid, "小宇", "阿傑"))))
    assert "小宇不能改成「阿傑」：名單上已經有「阿傑」了" in text and "這次都沒有改" in text
    assert row(ready, nana)["nickname"] == "奶奶" and row(ready, kid)["nickname"] == "小宇"
    assert not ready.rows("SELECT 1 FROM audit_log WHERE action='member' AND after_json LIKE '%阿嬤%'")


def test_edit_permissions(nana, ready):
    text = all_text(say(ready, edit_msg(ready, FamilyChange(nana, "奶奶", "阿嬤")), user="Uwang"))
    assert "只有負責奶奶的人（阿明）或管理員" in text and row(ready, nana)["nickname"] == "奶奶"
    assert "✅" in all_text(say(ready, edit_msg(ready, FamilyChange(nana, "奶奶", "阿嬤")), user=ADMIN))
    assert row(ready, nana)["nickname"] == "阿嬤"


def test_edit_unowned_admin_only(ready):
    gid = ready.add_virtual("阿公")
    assert "只有管理員" in all_text(say(ready, edit_msg(ready, FamilyChange(gid, "阿公", in_default=False))))
    assert row(ready, gid)["in_default"] == 1
    say(ready, edit_msg(ready, FamilyChange(gid, "阿公", in_default=False)), user=ADMIN)
    assert row(ready, gid)["in_default"] == 0


def test_edit_renamed_or_voided_after_open(nana, ready):
    ready.send("成員改名 奶奶 阿嬤", user="Uming")
    text = all_text(say(ready, edit_msg(ready, FamilyChange(nana, "奶奶", in_default=False))))
    assert "奶奶在你打開網頁之後被改名成「阿嬤」了" in text and row(ready, nana)["in_default"] == 1
    ready.void_member(nana)
    text = all_text(say(ready, edit_msg(ready, FamilyChange(nana, "阿嬤", in_default=False))))
    assert "阿嬤已經不在名單上了" in text


def test_edit_real_person_and_trip(nana, ready):
    me = ready.member_id("小王")
    assert "自己加入記帳的" in all_text(say(ready, edit_msg(ready, FamilyChange(me, "小王", in_default=False)),
                                           user=ADMIN))
    assert row(ready, me)["in_default"] == 1
    assert "上一趟" in all_text(say(ready, edit_msg(ready, FamilyChange(nana, "奶奶", "阿嬤"), tr="abc123")))
    assert row(ready, nana)["nickname"] == "奶奶"


def test_edit_alias_rules(nana, ready):
    text = all_text(say(ready, edit_msg(ready, FamilyChange(nana, "奶奶", add_aliases=("阿傑",)))))
    assert "別名「阿傑」已經是 阿傑 的名字或別名" in text
    text = all_text(say(ready, edit_msg(ready, FamilyChange(nana, "奶奶", add_aliases=("rm",)))))
    assert "是幣別" in text
    six = tuple(f"阿{c}" for c in "甲乙丙丁戊己")
    assert "別名最多 5 個" in all_text(say(ready, edit_msg(ready, FamilyChange(nana, "奶奶", add_aliases=six))))
    assert json.loads(row(ready, nana)["aliases"]) == []
    say(ready, edit_msg(ready, FamilyChange(nana, "奶奶", add_aliases=("阿嬤",))))
    say(ready, edit_msg(ready, FamilyChange(nana, "奶奶", add_aliases=("阿嬤", "奶奶"))))     # 已經有的、自己的名字：略過
    assert json.loads(row(ready, nana)["aliases"]) == ["阿嬤"]
    say(ready, edit_msg(ready, FamilyChange(nana, "奶奶", drop_aliases=("阿嬤", "不存在"))))   # 不存在的略過
    assert json.loads(row(ready, nana)["aliases"]) == []


def test_edit_twelve_limit(ready):
    for n in ["甲", "乙", "丙", "丁", "戊", "己", "庚", "辛"]:
        ready.add_virtual(n, caretaker="阿明")                          # 全部分 12 人
    kid = ready.add_virtual("小宇", caretaker="阿明", in_default=False)
    text = all_text(say(ready, edit_msg(ready, FamilyChange(kid, "小宇", in_default=True))))
    assert "「全部分」最多 12 人" in text and row(ready, kid)["in_default"] == 0
    # 同一則先把另一位切出去 → 還是 12 人，可以
    first = ready.member_id("甲")
    say(ready, edit_msg(ready, FamilyChange(first, "甲", in_default=False), FamilyChange(kid, "小宇", in_default=True)))
    assert row(ready, kid)["in_default"] == 1 and row(ready, first)["in_default"] == 0


def test_edit_noop(nana, ready):
    text = all_text(say(ready, edit_msg(ready, FamilyChange(nana, "奶奶", in_default=True))))
    assert "沒有要改的地方" in text


# ---- 入口按鈕：有 LIFF 開網頁、沒有照舊 ----

def test_buttons_open_web_flex_on(nana, ready):
    def msgs_of(text, user="Uming"):
        before = len(ready.line.replies)
        ready.send(text, user=user)
        return [m for r in ready.line.replies[before:] for m in r["messages"]]
    assert family_uris(msgs_of("成員"))                                  # 名單卡
    assert family_uris(msgs_of("加入"))                                  # 加入卡
    assert family_uris(msgs_of("加人"))                                  # 加人步驟卡
    card = msgs_of("成員 奶奶")                                          # 成員卡〔改名字／別名〕帶成員編號
    assert any(u.endswith(f"&m={nana}") for u in family_uris(card))
    assert not any(a.get("data", "").startswith("cmd=vm_rename") for a in actions(card))
    # 舊卡片上的 postback：有 LIFF 時回一顆開網頁的按鈕
    ready.press("cmd=family_add", user="Uming")
    assert family_uris(ready.line.replies[-1]["messages"])


def test_buttons_postback_liff_off_flex_on(nana, ready):
    before = len(ready.line.replies)
    ready.send("成員 奶奶", user="Uming")
    card = [m for r in ready.line.replies[before:] for m in r["messages"]]
    assert not family_uris(card) and any(a.get("data") == f"cmd=vm_rename&m={nana}" for a in actions(card))
    assert ready.press("cmd=family_add") == "請打：@我 加成員 名字（可以一次寫多個）"


def test_register_and_one_more_open_web(bot):
    bot.send("我是 Remus")                                               # 還有 3 人沒加入 → 〔👪 幫家人或朋友加入〕
    assert family_uris(bot.line.replies[-1]["messages"])
    # 預設名單剩 1 人：新增回覆的〔👪 再加一個人〕也開網頁
    say(bot, add_msg(bot, "小宇", in_default=False), user="Uuser1")
    uris = [a for a in actions(bot.line.replies[-1]["messages"]) if a.get("label") == "👪 再加一個人"]
    assert uris and uris[0]["type"] == "uri"


def test_rename_hint_postback_with_liff_has_web_button(nana, ready):
    ready.press(f"cmd=vm_rename&m={nana}", user="Uming")
    msgs = ready.line.replies[-1]["messages"]
    assert "@我 成員改名 奶奶 新名字" in all_text(msgs) and family_uris(msgs)


def test_member_card_rename_reuses_core(nana, ready):
    """成員改名（打字）與網頁共用 name_taken_by／write_rename：改成自己的別名 → 那個別名拿掉。"""
    ready.send("別名 奶奶 阿嬤", user="Uming")
    assert ready.send("成員改名 奶奶 阿嬤", user="Uming").startswith("✅ 已改名：奶奶 → 阿嬤")
    r = row(ready, nana)
    assert r["nickname"] == "阿嬤" and json.loads(r["aliases"]) == []
    assert member_card.RENAME_LABEL == "改名字／別名"


def test_edit_and_add_replies_valid_flex_on(nana, ready):
    from .test_flex import valid
    for text in (edit_msg(ready, FamilyChange(nana, "奶奶", "阿嬤", in_default=False)), add_msg(ready, "小宇"),
                 edit_msg(ready, FamilyChange(nana, "奶奶", "阿嬤嬤"))):          # 最後一則：對象已改名 → 錯誤卡
        msgs = say(ready, text)
        assert msgs
        for m in msgs:
            if m["type"] == "flex":
                valid(m)
    assert family_uris(msgs)                                           # 錯誤卡附〔👪 重新打開家人朋友頁〕


@NODE
def test_setup_js_members_error_same_as_server():
    """ISS-0003：設定網頁的人數錯誤句跟伺服器（setup.members_error）同一句。"""
    from app import setup
    js = JS.with_name("setup.js")
    script = ("const {checkSetup} = require(process.argv[1]);"
              "const d = {countries: [{code: 'MY'}], rules: {minMembers: 2, maxMembers: 12, registered: 5, today: '2026-12-01',"
              " startPastDays: 30, startFutureDays: 365, maxTripDays: 90, endPastDays: 14}, current: {}};"
              "console.log(checkSetup({country: 'MY', start: null, end: null, members: 3}, d).membersErr);")
    out = subprocess.run(["node", "-e", script, str(js)], capture_output=True, text=True, check=True).stdout.strip()
    assert out == setup.members_error(3, 5)


def test_edit_from_unregistered_sender_says_join_first(nana, ready):
    """沒加入記帳的人送修改訊息 → 回「請先登記」，不說權限、不改資料。"""
    from app.entries import NOT_REGISTERED
    msgs = say(ready, edit_msg(ready, FamilyChange(nana, "奶奶", in_default=False)), user="Ustranger")
    assert NOT_REGISTERED in all_text(msgs)
    assert row(ready, nana)["in_default"] == 1


# ---- Codex 審查補修（VM-06）----

@NODE
def test_js_alias_draft_kept_per_person():
    """打了奶奶的別名、沒按〔加別名〕就切到小宇：輸入框換成小宇自己的草稿（空的），切回奶奶草稿還在。"""
    script = """
const f = require(process.argv[1]);
const edits = new Map([[5, {name: "奶奶", aliases: []}], [6, {name: "小宇", aliases: []}]]);
const a = f.switchAliasDraft(edits, null, 5, "");
const b = f.switchAliasDraft(edits, 5, 6, "阿嬤");
const c = f.switchAliasDraft(edits, 6, 5, "");
console.log(JSON.stringify([a, b, c, edits.get(5).aliasDraft, edits.get(6).aliasDraft]));"""
    out = subprocess.run(["node", "-e", script, str(JS)], capture_output=True, text=True, check=True).stdout
    assert json.loads(out) == ["", "", "阿嬤", "阿嬤", ""]


@NODE
def test_js_cleared_name_is_validated_not_skipped():
    """名字被清空、其他欄位沒改：仍算有改（rename＝""），整體驗證會擋住（checkPerson 說請填名字），不被默默跳過。"""
    data = {"rules": {"maxName": 20, "maxAliases": 5, "maxBatch": 4, "maxMembers": 12,
                      "reserved": sorted(RESERVED_NAMES), "currency": sorted(ALIAS_CURRENCY)},
            "taken": [["奶奶", 5]], "people": [{"id": 5, "name": "奶奶", "aliases": [], "inDefault": True,
                                                 "active": True}]}
    script = """
const f = require(process.argv[1]); const d = JSON.parse(process.argv[2]); const p = d.people[0];
const e = {name: "  ", aliases: [], inDefault: true};
const c = f.diffPerson(p, e);
let built = "";
try { f.buildFamilyEdit({tr: "ab12cd", changes: [c]}); built = "ok"; } catch (x) { built = x.message; }
console.log(JSON.stringify([c, f.checkPerson(p, e, d), built, f.diffPerson(p, {name: "奶奶", aliases: [], inDefault: true})]));"""
    out = subprocess.run(["node", "-e", script, str(JS), json.dumps(data, ensure_ascii=False)],
                         capture_output=True, text=True, check=True).stdout
    got = json.loads(out)
    assert got[0] is not None and got[0]["rename"] == ""
    assert got[1] == "請填名字" and got[2] == "新名字不能是空的" and got[3] is None


def _set_legacy(bot) -> None:
    with bot.db() as conn:
        conn.execute("UPDATE groups SET trip_ref='legacy' WHERE group_id=?", (GROUP,))
        conn.commit()


def test_legacy_group_page_trip_is_group_specific(ready, client, settings):
    """舊群組（trip_ref＝legacy）：訊息上的旅程碼改成由群組 id 決定的短碼，不是共通的 'legacy'。"""
    from app.commands import liff_family
    _set_legacy(ready)
    tr = api(client, settings).json()["tr"]
    assert tr == liff_family._legacy_code(GROUP) and tr != "legacy" and tr != liff_family._legacy_code("Cother")
    assert len(tr) <= 16 and tr.isalnum()


def test_legacy_group_rejects_shared_legacy_code(ready):
    """兩個舊群組之間把 A 群的訊息貼到 B 群：帶 'legacy' 或別群的短碼都不做；帶自己群組的短碼才做。"""
    from app.commands import liff_family
    _set_legacy(ready)
    assert "上一趟" in all_text(say(ready, add_msg(ready, "小宇", tr="legacy")))
    assert "上一趟" in all_text(say(ready, add_msg(ready, "小宇", tr=liff_family._legacy_code("Cother"))))
    assert not ready.rows("SELECT 1 FROM members WHERE nickname='小宇'")
    assert "已加入" in all_text(say(ready, add_msg(ready, "小宇", tr=liff_family._legacy_code(GROUP))))
    mid = ready.member_id("小宇")
    msg = edit_msg(ready, FamilyChange(mid, "小宇", "小雨"), tr="legacy")
    assert "上一趟" in all_text(say(ready, msg))
    msg = edit_msg(ready, FamilyChange(mid, "小宇", "小雨"), tr=liff_family._legacy_code(GROUP))
    assert "✅ 已更新" in all_text(say(ready, msg)) and row(ready, mid)["nickname"] == "小雨"


def test_non_legacy_group_trip_unchanged(ready, client, settings):
    assert api(client, settings).json()["tr"] == ready.tr
    assert "已加入" in all_text(say(ready, add_msg(ready, "小宇")))
