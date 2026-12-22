"""設定網頁的「結算後 @」與「共同管理員」（設定卡整理規格 §2、§6、§8，原文未收錄在公開版）：
只帶有變的、對現在的名單加減；共同管理員只有管理員本人改得到；有一項不對整句不改。"""

from __future__ import annotations

import json
import subprocess

import pytest

from app import liff, setup
from app.liff import FormatError, SetupEntry, format_setup, parse_setup

from .conftest import ADMIN, GROUP, post_events
from .test_liff_setup import (JS, NEW, NODE, PH, _code_settings, acts, all_text, api, enable, gconf,  # noqa: F401
                              is_setup_uri, make_app, msg, say, settings, tap, uris, verifier)

CASES = [
    (SetupEntry("K7Q2", mentions=True), "⚙️ 設定：結算後@ 開｜群組碼 K7Q2"),
    (SetupEntry("K7Q2", mentions=False), "⚙️ 設定：結算後@ 關｜群組碼 K7Q2"),
    (SetupEntry("K7Q2", add_admins=((3, "小美"), (5, "阿傑")), remove_admins=((4, "小安"),)),
     "⚙️ 設定：加共同管理員 小美(3)、阿傑(5)｜移除共同管理員 小安(4)｜群組碼 K7Q2"),
    (SetupEntry("K7Q2", remove_admins=((4, "👨‍👩‍👧 A b"),)), "⚙️ 設定：移除共同管理員 👨‍👩‍👧 A b(4)｜群組碼 K7Q2"),
    (SetupEntry("K7Q2", "日本", "2027-01-10", None, 5, True, "original", True, ((3, "同名"), (4, "同名"))),
     "⚙️ 設定：國家 日本｜出發 2027-01-10｜回程 未定｜人數 5｜結算 原幣分開｜結算後@ 開｜加共同管理員 同名(3)、同名(4)｜群組碼 K7Q2"),
]


def conf_row(bot, group=GROUP) -> dict:
    return dict(gconf(bot, group))


def co(bot, group=GROUP) -> list[str]:
    return json.loads(gconf(bot, group)["co_admin_user_ids"] or "[]")


def set_co(bot, *uids: str) -> None:
    with bot.db() as conn:
        conn.execute("UPDATE group_settings SET country='MY', co_admin_user_ids=? WHERE group_id=?",
                     (json.dumps(sorted(uids)), GROUP))


def audits(bot, group=GROUP) -> list[tuple]:
    return [(r["by_user"], json.loads(r["before_json"]), json.loads(r["after_json"])) for r in bot.rows(
        "SELECT * FROM audit_log WHERE group_id=? AND action='member' AND after_json LIKE '%co_admin%' ORDER BY id",
        (group,))]


def who(bot, *names: str) -> tuple:
    return tuple((bot.member_id(n), n) for n in names)


def line(add=(), remove=(), **kw) -> str:
    return format_setup(SetupEntry(PH, add_admins=tuple(add), remove_admins=tuple(remove), **kw))


# ---- 固定格式 ----

@pytest.mark.parametrize("entry,text", CASES)
def test_format_round_trip(entry, text):
    assert format_setup(entry) == text and parse_setup(text) == entry


@pytest.mark.parametrize("body", [
    "結算後@ 好", "結算後@開", "加共同管理員 小美", "加共同管理員 小美(0)", "加共同管理員 小美(3)、", "加共同管理員 (3)",
    "加共同管理員 小美(3),阿傑(5)", "加共同管理員 小美(3)x", "加共同管理員 小美(3)、小美(3)",
    "加共同管理員 小美(3)｜移除共同管理員 小美(3)", "移除共同管理員 小安(4)｜加共同管理員 小美(3)",
    "加共同管理員 小美(3)｜結算後@ 開", "結算後@ 開｜結算 TWD", "共同管理員 小美(3)", "加共同管理員 小美(9999999999)",
])
def test_bad_format_rejected(body):
    with pytest.raises(FormatError):
        parse_setup(f"⚙️ 設定：{body}｜群組碼 K7Q2")


def test_format_refuses_bad_people():
    for people in (((3, "a、b"),), ((3, ""),), ((3, "a(b"),), ((0, "a"),), ((3, "a"), (3, "a"))):
        with pytest.raises(FormatError):
            format_setup(SetupEntry("K7Q2", add_admins=people))
    with pytest.raises(FormatError):
        format_setup(SetupEntry("K7Q2", add_admins=((3, "a"),), remove_admins=((3, "a"),)))


@pytest.mark.parametrize("name,want", [
    ("小美", "小美"), ("a｜b：c、d", "a b c d"), ("小美(媽)（二）", "小美 媽 二"), ("一\r\n二\u2028三\x00四", "一 二 三 四"),
    ("👨‍👩‍👧", "👨‍👩‍👧"), ("｜（）", "?"), ("", "?"), ("\u200b\u202e", "?"), ("\u200d", "?"), ("  a  b ", "a b"),
])
def test_setup_name_is_safe(name, want):
    assert liff.setup_name(name) == want == liff.setup_name(want)
    e = SetupEntry("K7Q2", add_admins=((7, want),), remove_admins=((8, want),))
    assert parse_setup(format_setup(e)) == e


def node(expr: str, arg):
    script = f"const m = require(process.argv[1]); const a = JSON.parse(process.argv[2]); console.log(JSON.stringify({expr}));"
    return json.loads(subprocess.run(["node", "-e", script, str(JS), json.dumps(arg, ensure_ascii=False)],
                                     capture_output=True, text=True, check=True).stdout)


@NODE
def test_js_builder_matches_python():
    people = lambda ps: [{"id": i, "msgName": n, "name": "x"} for i, n in ps]   # noqa: E731
    cases = [{"code": e.code, "country": e.country, "dates": e.dates, "start": e.start, "end": e.end,
              "members": e.members, "settle": e.settle, "mentions": e.mentions, "addAdmins": people(e.add_admins),
              "removeAdmins": people(e.remove_admins)} for e, _ in CASES]
    assert node("a.map(m.buildSetup)", cases) == [t for _, t in CASES]
    bad = [{"code": "K7Q2", "addAdmins": people(ps)} for ps in
           (((3, "a、b"),), ((3, ""),), ((0, "a"),), ((3, "a"), (3, "a")))]
    assert node("a.map((e) => { try { return m.buildSetup(e); } catch (x) { return null; } })", bad) == [None] * 4


@NODE
def test_js_sends_only_changes():
    data = {"groupCode": "K7Q2", "firstTime": False, "countries": [{"code": "MY", "name": "馬來西亞"}],
            "current": {"country": "MY", "start": None, "end": None, "members": 4, "settle": "TWD", "mentions": True},
            "coAdmins": [{"id": 3, "name": "小美", "msgName": "小美", "on": True},
                         {"id": 5, "name": "阿(傑)", "msgName": "阿 傑", "on": False},
                         {"id": 6, "name": "小安", "msgName": "小安", "on": False}]}
    base = {"country": "MY", "start": None, "end": None, "members": 4, "settle": "TWD", "mentions": True,
            "coAdmins": [3]}
    no_list = {k: v for k, v in data.items() if k != "coAdmins"}
    old = {**no_list, "current": {k: v for k, v in data["current"].items() if k != "mentions"}}
    plain = {k: v for k, v in base.items() if k not in ("mentions", "coAdmins")}
    pairs = [[base, data], [{**base, "mentions": False}, data], [{**base, "coAdmins": [6, 5]}, data],
             [{**base, "coAdmins": [3, 5], "members": 5}, data], [{**plain, "mentions": False}, no_list],
             [{**plain, "members": 5}, old], [{**base, "mentions": False, "coAdmins": [5]}, {**data, "firstTime": True}]]
    out = node("a.map(([f, d]) => { try { return m.buildSetup(m.setupEntry(f, d)); } catch (e) { return null; } })", pairs)
    assert out == [None, "⚙️ 設定：結算後@ 關｜群組碼 K7Q2",
                   "⚙️ 設定：加共同管理員 阿 傑(5)、小安(6)｜移除共同管理員 小美(3)｜群組碼 K7Q2",
                   "⚙️ 設定：人數 5｜加共同管理員 阿 傑(5)｜群組碼 K7Q2", "⚙️ 設定：結算後@ 關｜群組碼 K7Q2",
                   "⚙️ 設定：人數 5｜群組碼 K7Q2",
                   "⚙️ 設定：國家 馬來西亞｜出發 未定｜回程 未定｜人數 4｜結算 TWD｜群組碼 K7Q2"]


# ---- 開頁 API ----

def test_api_coadmins_only_for_owner(bot, client, settings):
    bot.setup_roster()
    bot.add_virtual("奶奶", caretaker="阿明")
    set_co(bot, "Uming")
    r = api(client, settings, group=GROUP)
    want = [{"id": bot.member_id(n), "name": n, "msgName": n, "on": n == "阿明"} for n in ("Remus", "阿明", "小王", "阿傑")]
    assert r.json()["coAdmins"] == want and "奶奶" not in r.text
    assert not [u for u in ("Uuser1", "Uming", "Uwang", "Ujie", ADMIN) if u in r.text]      # 不外洩 userId
    r = api(client, settings, "tok-ming", group=GROUP)                                       # 共同管理員
    assert r.json()["canEdit"] is True and r.json()["current"]["mentions"] is True
    assert "coAdmins" not in r.json() and "阿傑" not in r.text and "小王" not in r.text
    set_co(bot)
    assert api(client, settings, "tok-ming", group=GROUP).json() == {"canEdit": False}       # 一般成員


def test_api_empty_list_and_mentions_off(bot, client, settings):
    set_co(bot)
    with bot.db() as conn:
        conn.execute("UPDATE group_settings SET settle_mentions=0")
    body = api(client, settings, group=GROUP).json()
    assert body["coAdmins"] == [] and body["current"]["mentions"] is False


def test_api_first_time_has_no_list_even_with_members(bot, tap, client, settings):
    enable(bot, tap)
    bot.send("我是 阿明", user="Uming", group=NEW)
    assert "coAdmins" not in api(client, settings).json()


# ---- 套用 ----

def test_owner_adds_and_removes(bot):
    bot.setup_roster()
    set_co(bot, "Uming")
    msgs = say(bot, line(who(bot, "小王", "阿傑"), who(bot, "阿明"), mentions=False), group=GROUP)
    assert co(bot) == ["Ujie", "Uwang"] and gconf(bot, GROUP)["settle_mentions"] == 0
    out = all_text(msgs)
    for want in ("✅ 結算後 @ 要付錢的人：關", "✅ 共同管理員：加入小王、阿傑", "✅ 共同管理員：移除阿明"):
        assert want in out
    ids = {n: bot.member_id(n) for n in ("小王", "阿傑", "阿明")}
    assert audits(bot) == [(ADMIN, {"member_id": ids[n], "co_admin": 1 - on}, {"member_id": ids[n], "co_admin": on})
                           for n, on in (("小王", 1), ("阿傑", 1), ("阿明", 0))]


def test_same_audit_as_card_button(bot, tap):
    """網頁跟卡片按鈕寫的 audit 一樣。"""
    bot.setup_roster()
    set_co(bot)
    say(bot, line(who(bot, "阿明")), group=GROUP)
    say(bot, line((), who(bot, "阿明")), group=GROUP)
    web = audits(bot)
    for _ in range(2):
        tap(f"cmd=setup&step=coadmin_toggle&m={bot.member_id('阿明')}", group=GROUP)
    assert len(web) == 2 and audits(bot) == web * 2


def test_coadmin_can_change_mentions(bot):
    bot.setup_roster()
    set_co(bot, "Uming")
    out = all_text(say(bot, line(mentions=False), user="Uming", group=GROUP))
    assert "✅ 結算後 @ 要付錢的人：關" in out and gconf(bot, GROUP)["settle_mentions"] == 0
    assert "✅ 結算後 @ 要付錢的人：開" in all_text(say(bot, line(mentions=True), user="Uming", group=GROUP))
    assert gconf(bot, GROUP)["settle_mentions"] == 1 and co(bot) == ["Uming"] and audits(bot) == []


@pytest.mark.parametrize("user,words", [("Uming", "只有管理員本人"), ("Uwang", setup.NOT_ADMIN)])
@pytest.mark.parametrize("kind", ["add", "remove"])
def test_not_owner_rejects_whole_message(bot, user, words, kind):
    """共同管理員／一般成員手動送出含共同管理員變動的句子 → 同句的人數、結算後 @ 也不改。"""
    bot.setup_roster()
    set_co(bot, "Uming")
    before = conf_row(bot)
    people = {"add": who(bot, "阿傑")} if kind == "add" else {"remove": who(bot, "阿明")}
    msgs = say(bot, line(**people, members=6, mentions=False, settle="JPY"), user=user, group=GROUP)
    assert words in all_text(msgs) and acts(msgs) == []
    assert conf_row(bot) == before and audits(bot) == []


def _rename(bot):
    bot.send("我是 新名", user="Ujie")


def _sql(sql):
    def run(bot):
        with bot.db() as conn:
            conn.execute(sql)
    return run


@pytest.mark.parametrize("change", [
    _rename, _sql("UPDATE members SET active=0 WHERE line_user_id='Ujie'"),
    _sql("UPDATE members SET registered=0 WHERE line_user_id='Ujie'"),
    _sql("UPDATE members SET kind='virtual' WHERE line_user_id='Ujie'"),
], ids=["renamed", "inactive", "unregistered", "virtual"])
@pytest.mark.parametrize("kind", ["add", "remove"])
def test_person_changed_after_open_rejects_all(bot, change, kind):
    bot.setup_roster()
    set_co(bot, *(["Ujie"] if kind == "remove" else []))
    ok, jie = who(bot, "小王"), who(bot, "阿傑")
    text = line(ok + jie, members=6, mentions=False) if kind == "add" else line(ok, jie, members=6, mentions=False)
    change(bot)
    before = conf_row(bot)
    msgs = say(bot, text, group=GROUP)
    assert "找不到「阿傑」" in all_text(msgs) and is_setup_uri(uris(msgs)[0])
    assert conf_row(bot) == before and audits(bot) == []


def test_left_member_rejected(bot):
    bot.setup_roster()
    set_co(bot)
    text = line(who(bot, "阿傑"), members=6)
    post_events(bot.client, [{"type": "memberLeft", "mode": "active", "timestamp": 1_700_000_000_000,
                              "webhookEventId": "LEFT1", "source": {"type": "group", "groupId": GROUP},
                              "left": {"members": [{"type": "user", "userId": "Ujie"}]}}])
    bot.drain()
    before = conf_row(bot)
    assert "找不到「阿傑」" in all_text(say(bot, text, group=GROUP)) and conf_row(bot) == before


def test_people_that_cannot_be_assigned(bot, tap):
    """代加入的人、管理員本人、不存在的編號、別的群組的編號 → 整句不改。"""
    bot.setup_roster()
    set_co(bot)
    bot.send("我是 老大", user=ADMIN)
    grandma = bot.add_virtual("奶奶", caretaker="阿明")
    enable(bot, tap)
    bot.send("我是 外人", user="Uother", group=NEW)
    before = conf_row(bot)
    for person in ((grandma, "奶奶"), (bot.member_id("老大"), "老大"), (99999, "阿明"),
                   (bot.member_id("外人", NEW), "外人")):
        out = all_text(say(bot, line([person], members=7), group=GROUP))
        assert f"找不到「{person[1]}」" in out, person
        assert conf_row(bot) == before and audits(bot) == []


def test_duplicate_person_rejected(bot):
    bot.setup_roster()
    set_co(bot)
    before, m = conf_row(bot), bot.member_id("阿明")
    for body in (f"加共同管理員 阿明({m})、阿明({m})", f"加共同管理員 阿明({m})｜移除共同管理員 阿明({m})"):
        msgs = say(bot, f"⚙️ 設定：人數 6｜{body}｜群組碼 {PH}", group=GROUP)
        assert "同一個人出現兩次" in all_text(msgs) and conf_row(bot) == before


def test_group_host_is_owner_in_his_group(bot, client, settings):
    """群組管理者（啟用這個群組的朋友）也是管理員本人：看得到名單、改得到；名單裡沒有他自己。"""
    bot.setup_roster()
    set_co(bot)
    with bot.db() as conn:
        conn.execute("INSERT INTO hosts (line_user_id, status, created_at, updated_at) VALUES ('Uming','approved','x','x')")
        conn.execute("UPDATE group_settings SET owner_user_id='Uming' WHERE group_id=?", (GROUP,))
    people = api(client, settings, "tok-ming", group=GROUP).json()["coAdmins"]
    assert [p["name"] for p in people] == ["Remus", "小王", "阿傑"]
    say(bot, line(who(bot, "阿傑")), user="Uming", group=GROUP)
    assert co(bot) == ["Ujie"] and audits(bot)[0][0] == "Uming"


# ---- 開頁後別人先改了 ----

def test_stale_page_keeps_others_changes(bot, tap):
    """開頁時沒有共同管理員、結算後 @ 開著；別人改了兩項 → 這一份只加阿傑，其他照別人改的。"""
    bot.setup_roster()
    set_co(bot)
    text = line(who(bot, "阿傑"))
    tap(f"cmd=setup&step=coadmin_toggle&m={bot.member_id('阿明')}", group=GROUP)
    tap("cmd=setup&step=mentions&v=0", group=GROUP)
    say(bot, text, group=GROUP)
    assert co(bot) == ["Ujie", "Uming"] and gconf(bot, GROUP)["settle_mentions"] == 0
    say(bot, line(mentions=True), group=GROUP)
    assert co(bot) == ["Ujie", "Uming"] and gconf(bot, GROUP)["settle_mentions"] == 1


def test_already_done_is_not_a_change(bot):
    bot.setup_roster()
    set_co(bot, "Uming")
    out = all_text(say(bot, line(who(bot, "阿明"), who(bot, "阿傑"), mentions=True), group=GROUP))
    assert "設定沒有變動" in out and co(bot) == ["Uming"] and audits(bot) == []
    out = all_text(say(bot, line(who(bot, "阿明", "小王")), group=GROUP))
    assert "✅ 共同管理員：加入小王" in out and len(audits(bot)) == 1 and co(bot) == ["Uming", "Uwang"]


def test_departed_coadmin_kept(bot):
    """名單裡不在頁面上的人（已離開）不動。"""
    bot.setup_roster()
    set_co(bot, "Ugone", "Uming")
    say(bot, line(who(bot, "阿傑"), who(bot, "阿明")), group=GROUP)
    assert co(bot) == ["Ugone", "Ujie"]


# ---- 特殊名字、同名 ----

def test_odd_and_same_names_round_trip(bot, client, settings):
    """API 給的寫法原樣送回就認得；同名的兩個人靠編號分。"""
    bot.setup_roster()
    set_co(bot)
    with bot.db() as conn:
        conn.execute("UPDATE members SET nickname='小(美)｜、：' || char(10) || '👨‍👩‍👧' WHERE line_user_id='Uming'")
        conn.execute("UPDATE members SET nickname='同名' WHERE line_user_id IN ('Uwang','Ujie')")
        conn.execute("UPDATE members SET nickname='（）' WHERE line_user_id='Uuser1'")
    people = api(client, settings, group=GROUP).json()["coAdmins"]
    same = [p for p in people if p["name"] == "同名"]
    odd = [p for p in people if p["name"] != "同名"]
    assert len(same) == 2 and [p["msgName"] for p in odd] == ["?", "小 美 👨‍👩‍👧"]
    say(bot, line([(p["id"], p["msgName"]) for p in (*odd, same[1])]), group=GROUP)
    assert co(bot) == ["Ujie", "Uming", "Uuser1"]
    say(bot, line([(same[0]["id"], "同名")], [(same[1]["id"], "同名")]), group=GROUP)
    assert co(bot) == ["Uming", "Uuser1", "Uwang"]


# ---- 第一次設定不收 ----

def test_first_setup_refuses_new_fields(bot, tap):
    enable(bot, tap)
    bot.send("我是 阿明", user="Uming", group=NEW)
    before = conf_row(bot, NEW)
    full = msg("台灣").rsplit("｜", 1)[0]
    for extra in ("結算後@ 關", f"加共同管理員 阿明({bot.member_id('阿明', NEW)})"):
        msgs = say(bot, f"{full}｜{extra}｜群組碼 {PH}")
        assert "第一次設定只填" in all_text(msgs) and [a["label"] for a in acts(msgs)] == [setup.WEB_START_LABEL]
        assert conf_row(bot, NEW) == before


# ---- 畫面 ----

def test_page_has_hidden_sections(client):
    """⑤⑥ 預設藏著，有資料才由 setup.js 打開（第一次設定、共同管理員看不到）。"""
    html = client.get("/liff/add/setup").text
    assert '<div class="card" id="mentionsCard" hidden>' in html and 'id="coAdminsTitle">⑥ 共同管理員' in html
    assert 'id="coAdminsCard" role="group" aria-labelledby="coAdminsTitle" hidden>' in html
