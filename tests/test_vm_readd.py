"""VM-10 結束這趟與加回上次的家人朋友（virtual-members §5.12、§5.3 入口二「上次同行的人」、§5.5、§8.2「旅程與刪除」）。

上一趟（trip2 fixture）：m1 Remus(Uuser1) m2 阿明(Uming) m3 小王(Uwang) m4 阿傑(Ujie) 名單已確認；
阿明加了奶奶（之後全部分也算）與小宇（只在指定時才算，別名「宇宇」）→ 管理員按〔結束這趟〕→ Remus、阿明重新加入。
新增一律走真正的入口（Bot.add_family），結束這趟走真正的按鈕（cmd=purge&step=end → end_yes）。
"""

from __future__ import annotations

import dataclasses
import json
import shutil
import subprocess

import httpx
import pytest

from app import deletion, group_conf, learn, liff, purge
from app.commands import readd
from app.fx_rates import FxClient
from app.liff import FamilyReadd, FormatError
from app.line_client import LineClient
from app.main import create_app
from app.worker.events import postback_command

from .conftest import ADMIN, GROUP, post_events
from .test_flex import postback_event
from .test_group_deletion import rows_of, worker
from .test_liff import CHANNEL, LIFF_ID, FakeVerifier
from .test_vm_add import acts
from .test_vm_family_web import JS, all_text, say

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
    v.users.update({"tok-ming": "Uming", "tok-wang": "Uwang", "tok-admin": ADMIN, "tok-user1": "Uuser1"})
    return v


@pytest.fixture
def make_app(settings, fake_line, fake_extractor, fake_fx, verifier):
    def _make():
        return create_app(settings, LineClient("test-token", transport=httpx.MockTransport(fake_line.handler)),
                          start_worker=False, extractor=fake_extractor,
                          fx=FxClient(transport=httpx.MockTransport(fake_fx.handler)), liff_verifier=verifier)
    return _make


def tap(bot, data: str, user: str = ADMIN) -> str:
    bot.n += 1
    before = len(bot.line.replies)
    post_events(bot.client, [postback_event(f"P{bot.n}", data, user=user)])
    bot.drain()
    return bot.line.texts()[-1] if len(bot.line.replies) > before else ""


def end_trip(bot) -> str:
    """管理員按〔結束這趟〕→〔確定結束這趟〕（真正的按鈕）。回傳確認卡的字（end_card）。"""
    tr = bot.tr
    card = tap(bot, f"cmd=purge&step=end&tr={tr}")
    at = next(d for d in all_data(bot) if "step=end_yes" in d).split("at=")[1].split("&")[0]
    assert "上一趟已結束" in tap(bot, f"cmd=purge&step=end_yes&tr={tr}&at={at}")
    with bot.db() as c:
        c.execute("UPDATE group_settings SET setup_step='done' WHERE group_id=?", (GROUP,))
        c.commit()
    return card


def all_data(bot) -> list[str]:
    """最後一次回覆裡所有 postback 的 data（卡片按鈕＋quick reply）。"""
    out: list[str] = []

    def walk(node):
        if isinstance(node, dict):
            if node.get("type") == "postback" and isinstance(node.get("data"), str):
                out.append(node["data"])
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)
    walk(bot.line.replies[-1]["messages"])
    return out


def row(bot, mid: int):
    return bot.rows("SELECT * FROM members WHERE member_id=?", (mid,))[0]


def mid_of(bot, name: str) -> int:
    return bot.rows("SELECT member_id FROM members WHERE group_id=? AND nickname=? ORDER BY member_id DESC",
                    (GROUP, name))[0][0]


def go(bot, *mids: int, user="Uuser1", tr: str | None = None) -> str:
    return bot.press(f"cmd=vm_readd_go&ms={','.join(map(str, mids))}&tr={tr or bot.tr}", user=user)


def no(bot, *mids: int, user="Uuser1") -> str:
    return bot.press(f"cmd=vm_readd_no&ms={','.join(map(str, mids))}&tr={bot.tr}", user=user)


@pytest.fixture
def trip1(bot):
    bot.setup_roster()
    bot.n = 100
    assert bot.add_family("奶奶", user="Uming").startswith("✅ 奶奶已加入")
    assert bot.add_family("小宇", user="Uming", in_all=False).startswith("✅ 小宇已加入")
    assert "宇宇" in bot.send("別名 小宇 宇宇", user="Uming")
    return bot


@pytest.fixture
def trip2(trip1):
    end_trip(trip1)
    trip1.send("我是 Remus", user="Uuser1")
    trip1.send("我是 阿明", user="Uming")
    return trip1


# ---- 結束這趟 ----

def test_end_trip_clears_caretaker_keeps_names_and_card_line(trip1):
    bot = trip1
    nana, yu = mid_of(bot, "奶奶"), mid_of(bot, "小宇")
    gone = bot.add_virtual("外婆", caretaker="阿明")
    bot.void_member(gone)
    void_before = dict(row(bot, gone))
    with bot.db() as c:                          # 一起結算、接手快照（第二期才會寫）也要清掉
        c.execute("UPDATE members SET settle_joint=1, claim_info='{\"x\":1}' WHERE member_id=?", (nana,))
        c.commit()
    bot.send("加成員 阿公", user="Uwang")          # 開著的題目（打字新增卡）
    assert bot.rows("SELECT COUNT(*) FROM pending_choices WHERE group_id=?", (GROUP,))[0][0] >= 1
    card = end_trip(bot)
    assert purge.FAMILY_LINE in card and "代加入" not in card
    for mid, in_default, aliases in ((nana, 1, []), (yu, 0, ["宇宇"])):
        r = row(bot, mid)
        assert (r["kind"], r["registered"], r["active"], r["caretaker_id"], r["settle_joint"], r["claim_info"]) == \
            ("virtual", 0, 0, None, 0, None)
        assert r["in_default"] == in_default and json.loads(r["aliases"] or "[]") == aliases
    assert row(bot, nana)["nickname"] == "奶奶"
    assert dict(row(bot, gone)) == void_before                                  # 作廢列不動
    assert bot.rows("SELECT COUNT(*) FROM pending_choices WHERE group_id=?", (GROUP,))[0][0] == 0
    # 沒有人按，上一趟的人就不會被算進新旅程
    for uid, name in (("Uuser1", "Remus"), ("Uming", "阿明")):
        bot.send(f"我是 {name}", user=uid)
    from app import ledger
    with bot.db() as c:
        assert set(ledger.active_ids(c, GROUP)) == {1, 2}
        assert ledger.default_ids(c, GROUP) == {1, 2}


def test_end_card_without_family_has_no_line(bot):
    bot.setup_roster()
    bot.n = 100
    card = tap(bot, f"cmd=purge&step=end&tr={bot.tr}")
    assert "結束這趟" in card and purge.FAMILY_LINE not in card


def test_end_trip_inline_add_card_cleared(trip1):
    """記帳當下的卡（pending_choices 裡規則路徑／接著記這筆的題目）跟其他題目一起清。"""
    from app import choices
    from app.context import Ctx
    with trip1.db() as c:
        for i, kind in enumerate(("member", "vm_go", "vm_add")):
            choices.create(c, Ctx(group_id=GROUP, event_id=f"Ex{i}", user_id=f"U{i}", text=""), kind, {}, [])
        c.commit()
    assert trip1.rows("SELECT COUNT(*) FROM pending_choices WHERE group_id=? AND state='open'", (GROUP,))[0][0] == 3
    end_trip(trip1)
    assert trip1.rows("SELECT COUNT(*) FROM pending_choices WHERE group_id=?", (GROUP,))[0][0] == 0


# ---- 入口按鈕 ----

def test_readd_button_on_members_and_join_card(trip2):
    trip2.send("成員")
    assert ("加回上次的 2 位家人朋友", "cmd=vm_readd") in acts(trip2)
    trip2.send("加入", user="Uming")                                          # 已加入 → 進度卡（加入卡）
    assert ("加回上次的 2 位家人朋友", "cmd=vm_readd") in acts(trip2)
    go(trip2, mid_of(trip2, "奶奶"))
    trip2.send("成員")
    assert ("加回上次的 1 位家人朋友", "cmd=vm_readd") in acts(trip2)


def test_readd_button_absent_without_stale(bot):
    bot.setup_roster()
    bot.send("成員")
    assert not [d for _, d in acts(bot) if d.startswith("cmd=vm_readd")]


def test_readd_button_on_members_card_flex_on(trip2):
    trip2.send("成員")
    assert ("加回上次的 2 位家人朋友", "cmd=vm_readd") in acts(trip2)


def test_readd_card_lists_names_and_buttons(trip2):
    nana, yu = mid_of(trip2, "奶奶"), mid_of(trip2, "小宇")
    out = trip2.press("cmd=vm_readd", user="Uming")
    assert "上次有奶奶、小宇同行" in out and "不代表替他們付錢" in out
    assert "奶奶：之後全部分也算" in out and "小宇：只在指定小宇時才算；別名：宇宇" in out
    tr = trip2.tr
    assert acts(trip2) == [("加回 奶奶", f"cmd=vm_readd_go&ms={nana}&tr={tr}"),
                           ("加回 小宇", f"cmd=vm_readd_go&ms={yu}&tr={tr}"),
                           ("兩位都同行", f"cmd=vm_readd_go&ms={nana},{yu}&tr={tr}"),
                           ("這次都不同行（之後不再問）", f"cmd=vm_readd_no&ms={nana},{yu}&tr={tr}")]
    for word in ("虛擬", "代加入"):
        assert word not in out
    go(trip2, nana)
    trip2.press("cmd=vm_readd", user="Uming")
    assert [lab for lab, _ in acts(trip2)] == ["加回 小宇", "這次都不同行（之後不再問）"]   # 1 位：只有個人那顆


def test_readd_card_flex_on_valid(trip2):
    from .test_flex import valid
    trip2.press("cmd=vm_readd", user="Uming")
    msg = trip2.line.replies[-1]["messages"][0]
    assert msg["type"] == "flex"
    valid(msg)
    assert all(len(lab) <= 20 for lab, _ in acts(trip2))


# ---- 加回 ----

def test_readd_one_becomes_caretaker_keeps_setting_and_aliases(trip2):
    yu = mid_of(trip2, "小宇")
    out = go(trip2, yu, user="Uuser1")
    assert out.startswith("✅ 小宇已加回，由你負責（幫小宇處理帳款，不代表替小宇付錢）")
    assert "小宇：只在指定小宇時才算；別名：宇宇" in out and "「全部分」的名單不變" in out
    r = row(trip2, yu)
    assert (r["kind"], r["registered"], r["active"], r["caretaker_id"], r["in_default"], r["settle_joint"]) == \
        ("virtual", 1, 1, trip2.member_id("Remus"), 0, 0)
    assert json.loads(r["aliases"]) == ["宇宇"] and r["nickname_norm"] == "小宇"
    after = [json.loads(a[0]) for a in trip2.rows("SELECT after_json FROM audit_log WHERE action='member'")]
    assert any(a.get("member_id") == yu and a.get("readd") and a.get("caretaker_id") == 1 for a in after)
    assert ("小宇的設定", f"cmd=vm_card&m={yu}") in acts(trip2)


def test_readd_in_default_follows_last_trip_and_roster_changes(trip2):
    nana = mid_of(trip2, "奶奶")
    trip2.send("名單確認", user=ADMIN)                                          # 2 人、確認（人數設定照舊或改）
    with trip2.db() as c:
        c.execute("UPDATE group_settings SET expected_members=2 WHERE group_id=?", (GROUP,))
        c.execute("UPDATE groups SET roster_ready=1 WHERE group_id=?", (GROUP,))
        c.commit()
    out = go(trip2, nana, user="Uming")
    assert "奶奶：之後全部分也算" in out and "之後「全部分」是這 3 人：Remus、阿明、奶奶" in out
    assert row(trip2, nana)["in_default"] == 1
    assert trip2.rows("SELECT expected_members FROM group_settings")[0][0] == 3       # 名單變動表：變多 → 人數跟著改
    assert trip2.rows("SELECT roster_ready FROM groups")[0][0] == 1


def test_readd_alias_taken_by_other_not_brought_back(trip2):
    yu = mid_of(trip2, "小宇")
    assert "宇宇" in trip2.send("別名 宇宇", user="Uming")                    # 阿明自己拿去當別名
    out = go(trip2, yu)
    assert "沒帶回的別名：宇宇（已經是 阿明 的名字或別名）" in out
    assert json.loads(row(trip2, yu)["aliases"] or "[]") == []


def test_readd_name_taken_skipped_others_done(trip2):
    nana, yu = mid_of(trip2, "奶奶"), mid_of(trip2, "小宇")
    trip2.send("我是 奶奶", user="Ujie")                                        # 真人用了「奶奶」
    out = go(trip2, nana, yu)
    assert "奶奶：名單上已經有奶奶了，沒有加回；要加請用〔幫家人或朋友加入〕換個名字" in out
    assert out.startswith("✅ 小宇已加回")
    assert row(trip2, nana)["registered"] == 0 and row(trip2, yu)["registered"] == 1
    only = go(trip2, nana)                                                       # 只剩被擋的那位：說明、不寫
    assert "名單上已經有奶奶了" in only and row(trip2, nana)["registered"] == 0


def test_readd_twelve_limit_whole_batch(trip2):
    nana, yu = mid_of(trip2, "奶奶"), mid_of(trip2, "小宇")
    for n in ["甲", "乙", "丙", "丁", "戊", "己", "庚", "辛", "壬"]:
        trip2.add_virtual(n, caretaker="阿明")                                   # 2＋9＝11 人
    out = go(trip2, nana, yu)
    assert "已有 11 人，再加 2 位會超過 12 人" in out
    assert row(trip2, nana)["registered"] == 0 and row(trip2, yu)["registered"] == 0
    assert ("👥 看成員名單", "cmd=members") in acts(trip2)
    assert go(trip2, nana).startswith("✅ 奶奶已加回")                         # 一位可以


def test_readd_blocked_when_not_joined_or_inactive(trip2):
    nana = mid_of(trip2, "奶奶")
    assert go(trip2, nana, user="Uwang").startswith("先加入記帳才能幫別人加入")   # 上一趟的人還沒重新加入
    assert trip2.press("cmd=vm_readd", user="Uwang").startswith("先加入記帳")
    assert no(trip2, nana, user="Uwang").startswith("先加入記帳")
    trip2.send("成員停用 阿明", user=ADMIN)
    assert "被管理員停用了" in go(trip2, nana, user="Uming")
    assert row(trip2, nana)["registered"] == 0 and row(trip2, nana)["kind"] == "virtual"


def test_readd_repress_and_second_presser_do_not_change_caretaker(trip2):
    nana, yu = mid_of(trip2, "奶奶"), mid_of(trip2, "小宇")
    assert go(trip2, nana, user="Uuser1").startswith("✅")
    n_audit = trip2.rows("SELECT COUNT(*) FROM audit_log")[0][0]
    assert go(trip2, nana, user="Uming") == "奶奶已經加回了，由Remus負責"
    assert go(trip2, nana, user="Uuser1") == "奶奶已經加回了，由Remus負責"
    assert trip2.rows("SELECT COUNT(*) FROM audit_log")[0][0] == n_audit
    out = go(trip2, nana, yu, user="Uming")                                      # 〔兩位都同行〕晚按：只加還沒回的
    assert out.startswith("✅ 小宇已加回") and "奶奶已經加回了，由Remus負責" in out
    assert row(trip2, nana)["caretaker_id"] == 1 and row(trip2, yu)["caretaker_id"] == 2


def test_readd_stale_trip_button(trip2):
    nana = mid_of(trip2, "奶奶")
    old = trip2.tr
    assert go(trip2, nana, tr="zzzzzz") == group_conf.STALE_BUTTON
    assert trip2.press(f"cmd=vm_readd_no&ms={nana}&tr=zzzzzz") == group_conf.STALE_BUTTON
    assert row(trip2, nana)["registered"] == 0 and row(trip2, nana)["kind"] == "virtual"
    end_trip(trip2)                                                              # 再結束一趟：上一趟的按鈕失效
    trip2.send("我是 Remus", user="Uuser1")
    assert go(trip2, nana, tr=old) == group_conf.STALE_BUTTON
    assert row(trip2, nana)["registered"] == 0


def test_readd_forged_real_member_id(trip2):
    out = go(trip2, 3)                                                           # 小王：真人，不是上次同行的家人朋友
    assert "不是上次同行的家人朋友" in out and row(trip2, 3)["registered"] == 0


# ---- 這次都不同行 ----

def test_decline_voids_and_stops_asking(trip2):
    nana, yu = mid_of(trip2, "奶奶"), mid_of(trip2, "小宇")
    out = no(trip2, nana, yu)
    assert out.startswith("好，這次不加回奶奶、小宇。之後要再加，用〔幫家人或朋友加入〕重新加就好")
    assert row(trip2, nana)["kind"] == "void" and row(trip2, yu)["kind"] == "void"
    assert json.loads(row(trip2, yu)["aliases"]) == ["宇宇"]                   # 文字留著（舊資料顯示）
    after = [json.loads(a[0]) for a in trip2.rows("SELECT after_json FROM audit_log WHERE action='member'")]
    assert {"member_id": nana, "kind": "void", "declined": True} in after
    trip2.send("成員")
    assert not [d for _, d in acts(trip2) if d.startswith("cmd=vm_readd")]   # 之後不再問
    assert "已經加回或不再同行" in trip2.press("cmd=vm_readd")
    assert "已經不在名單上了" in go(trip2, nana)
    assert row(trip2, nana)["kind"] == "void"
    with trip2.db() as c:
        names = {n for _, n in learn.member_names(c, GROUP)}
    assert not {"奶奶", "小宇", "宇宇"} & names


def test_decline_after_some_readded_leaves_them(trip2):
    nana, yu = mid_of(trip2, "奶奶"), mid_of(trip2, "小宇")
    go(trip2, nana, user="Uming")
    out = no(trip2, nana, yu)
    assert "這次不加回小宇" in out and "奶奶已經加回了，由阿明負責（沒有動）" in out
    assert row(trip2, nana)["kind"] == "virtual" and row(trip2, nana)["registered"] == 1
    assert row(trip2, yu)["kind"] == "void"


# ---- 學到的說法、整群刪除 ----

def test_learn_member_names_only_readded(trip2):
    nana, yu = mid_of(trip2, "奶奶"), mid_of(trip2, "小宇")
    with trip2.db() as c:
        ids = {m for m, _ in learn.member_names(c, GROUP)}
    assert nana not in ids and yu not in ids                                    # 還沒加回
    go(trip2, yu)
    with trip2.db() as c:
        names = learn.member_names(c, GROUP)
    assert (yu, "小宇") in names and (yu, "宇宇") in names and nana not in {m for m, _ in names}


def test_delete_group_after_readd_all_tables_empty(trip2):
    go(trip2, mid_of(trip2, "奶奶"), mid_of(trip2, "小宇"))
    trip2.send("晚餐 120 全部分", user="Uming")
    s = trip2.client.app_state.settings
    assert deletion.delete_group(s, worker(trip2).db, GROUP, "manual") is not None
    assert {t: n for t, v in rows_of(trip2, GROUP).items() if (n := len(v))} == {}
    assert trip2.rows("PRAGMA foreign_key_check") == []


# ---- postback 解析 ----

def test_postback_parse():
    def p(data):
        return postback_command({"postback": {"data": data}})
    assert p("cmd=vm_readd") == ("vm_readd", None, {})
    assert p("cmd=vm_readd_go&ms=5,6,5&tr=ab") == ("vm_readd_go", None, {"ms": [5, 6], "tr": "ab"})
    assert p("cmd=vm_readd_no&ms=7") == ("vm_readd_no", None, {"ms": [7]})
    assert p("cmd=vm_readd_go&ms=") is None and p("cmd=vm_readd_go&ms=0") is None
    assert p("cmd=vm_readd_go&ms=" + ",".join(map(str, range(1, 14)))) is None


# ---- 家人朋友頁 ----

READD_CASES = [
    (FamilyReadd(((5, "小宇"), (6, "小安")), "ab12cd"), "👪 加回上次同行的人：小宇（成員5）、小安（成員6）｜旅程碼 ab12cd"),
    (FamilyReadd(((12, "阿明的老婆"),), "lg1234abcd"), "👪 加回上次同行的人：阿明的老婆（成員12）｜旅程碼 lg1234abcd"),
]


@pytest.mark.parametrize("entry,text", READD_CASES)
def test_readd_format_round_trip(entry, text):
    assert liff.format_family_readd(entry) == text
    assert liff.parse_family_readd(text) == entry
    assert liff.is_family_message(text) and liff.is_family_readd(text) and not liff.is_family_add(text)


def test_readd_format_refuses_bad():
    for e in (FamilyReadd((), "ab"), FamilyReadd(((5, "A｜B"),), "ab"), FamilyReadd(((5, "A"),), "AB"),
              FamilyReadd(((5, "A"), (5, "B")), "ab"), FamilyReadd(((0, "A"),), "ab"), FamilyReadd(((5, "A（"),), "ab")):
        with pytest.raises(FormatError):
            liff.format_family_readd(e)
    for bad in ("👪 加回上次同行的人：小宇（成員5）", "👪 加回上次同行的人：小宇｜旅程碼 ab",
                "👪 加回上次同行的人：小宇（成員5）、小宇（成員5）｜旅程碼 ab", "👪 加回上次同行的人：（成員5）｜旅程碼 ab",
                "👪 加回上次同行的人：小宇（成員0）｜旅程碼 ab"):
        with pytest.raises(FormatError):
            liff.parse_family_readd(bad)


@NODE
def test_js_readd_builder_matches_python():
    cases = [{"tr": e.tr, "people": [{"id": m, "name": n} for m, n in e.people]} for e, _ in READD_CASES]
    script = ("const f = require(process.argv[1]); const c = JSON.parse(process.argv[2]);"
              "console.log(JSON.stringify([c.map(f.buildFamilyReadd), f.readdLabel(['A','B'],2), f.readdLabel(['A'],2),"
              "f.readdLabel(['A','B'],3), f.readdLabel(['A','B','C'],3)]));")
    out = subprocess.run(["node", "-e", script, str(JS), json.dumps(cases, ensure_ascii=False)],
                         capture_output=True, text=True, check=True).stdout
    got = json.loads(out)
    assert got[0] == [t for _, t in READD_CASES]
    assert got[1:] == ["兩位都加回", "加回A", "加回勾的 2 位", "3 位都加回"]
    r = subprocess.run(["node", "-e", "const f=require(process.argv[1]);f.buildFamilyReadd({tr:'ab',people:[]})",
                        str(JS)], capture_output=True)
    assert r.returncode != 0


def readd_msg(bot, *people: tuple[int, str], tr: str | None = None) -> str:
    return liff.format_family_readd(FamilyReadd(tuple(people), tr or bot.tr))


def test_api_lists_last_trip(trip2, client, settings):
    nana, yu = mid_of(trip2, "奶奶"), mid_of(trip2, "小宇")
    body = client.post("/liff/api/family", json={"t": liff.make_token(settings, GROUP, purpose="family"),
                                                 "idToken": "tok-ming"}).json()
    assert body["lastTrip"] == [{"id": nana, "name": "奶奶", "aliases": [], "inDefault": True},
                                {"id": yu, "name": "小宇", "aliases": ["宇宇"], "inDefault": False}]
    assert "virtual:" not in json.dumps(body)


def test_page_has_last_trip_section(client):
    r = client.get("/liff/add/family")
    assert "上次同行的人" in r.text and "代加入" not in r.text and "虛擬" not in r.text
    assert "buildFamilyReadd" in client.get("/liff/family.js").text


def test_web_readd_same_function_as_button(trip2):
    nana, yu = mid_of(trip2, "奶奶"), mid_of(trip2, "小宇")
    text = all_text(say(trip2, readd_msg(trip2, (nana, "奶奶"), (yu, "小宇"))))
    assert "✅ 奶奶、小宇已加回，由你負責" in text and "小宇：只在指定小宇時才算；別名：宇宇" in text
    assert row(trip2, nana)["caretaker_id"] == 2 and row(trip2, yu)["caretaker_id"] == 2
    again = all_text(say(trip2, readd_msg(trip2, (nana, "奶奶")), user="Uuser1"))
    assert "奶奶已經加回了，由阿明負責" in again and row(trip2, nana)["caretaker_id"] == 2


def test_web_readd_rechecks_forged_and_trip(trip2):
    nana, yu = mid_of(trip2, "奶奶"), mid_of(trip2, "小宇")
    with trip2.db() as c:
        c.execute("INSERT INTO groups (group_id, created_at) VALUES ('Cother', '2026-12-20T00:00:00Z')")
        c.commit()
    other = trip2.raw_member(group="Cother", kind="virtual", nickname="小安", registered=0, active=0)   # 別群組的編號
    text = all_text(say(trip2, readd_msg(trip2, (other, "小安"), (yu, "小宇"))))
    assert "小安：對不上上次同行的人，沒有加回" in text and "✅ 小宇已加回" in text
    assert trip2.rows("SELECT registered FROM members WHERE member_id=?", (other,))[0][0] == 0
    assert "對不上上次同行的人" in all_text(say(trip2, readd_msg(trip2, (nana, "阿嬤"))))   # 名字對不上
    assert "對不上上次同行的人" in all_text(say(trip2, readd_msg(trip2, (3, "小王"))))      # 真人的編號
    assert "上一趟" in all_text(say(trip2, readd_msg(trip2, (nana, "奶奶"), tr="abc123")))  # 旅程碼不對
    assert "格式不對" in all_text(say(trip2, "👪 加回上次同行的人：奶奶｜旅程碼 " + trip2.tr))
    assert "先加入記帳" in all_text(say(trip2, readd_msg(trip2, (nana, "奶奶")), user="Uwang"))
    assert row(trip2, nana)["registered"] == 0


def test_web_readd_ignored_liff_off(trip2):
    nana = mid_of(trip2, "奶奶")
    say(trip2, readd_msg(trip2, (nana, "奶奶")))
    assert row(trip2, nana)["registered"] == 0


def test_web_readd_twelve_limit(trip2):
    nana, yu = mid_of(trip2, "奶奶"), mid_of(trip2, "小宇")
    for n in ["甲", "乙", "丙", "丁", "戊", "己", "庚", "辛", "壬", "癸"]:
        trip2.add_virtual(n, caretaker="阿明")                                   # 2＋10＝12 人
    assert "已有 12 人，不能再加" in all_text(say(trip2, readd_msg(trip2, (nana, "奶奶"))))
    assert row(trip2, nana)["registered"] == 0


# ---- Codex 第 1 輪 ----

def test_readd_card_pages_to_older_people(trip2):
    """[P2] 超過 MAX_SHOWN 位：先列最近的，〔更早的 N 位〕翻到其他人，每一位都按得到個別加回。"""
    nana, yu = mid_of(trip2, "奶奶"), mid_of(trip2, "小宇")
    extra = [trip2.add_virtual(n) for n in ("甲甲", "乙乙", "丙丙", "丁丁", "戊戊", "己己", "庚庚", "辛辛", "壬壬")]
    with trip2.db() as c:
        c.execute(f"UPDATE members SET registered=0, active=0 WHERE member_id IN ({','.join(map(str, extra))})")
        c.commit()
    out = trip2.press("cmd=vm_readd", user="Uming")
    assert "還有更早的 2 位" in out and "奶奶" not in out.split("同行")[0]
    first = acts(trip2)
    assert len(first) <= 12 and ("更早的 2 位", f"cmd=vm_readd&b={extra[0]}") in first
    assert sum(lab.startswith("加回 ") for lab, _ in first) == readd.MAX_SHOWN
    assert postback_command(postback_event("pg", f"cmd=vm_readd&b={extra[0]}")) == ("vm_readd", None, {"b": extra[0]})
    trip2.press(f"cmd=vm_readd&b={extra[0]}", user="Uming")
    tr = trip2.tr
    assert ("加回 奶奶", f"cmd=vm_readd_go&ms={nana}&tr={tr}") in acts(trip2)
    assert ("加回 小宇", f"cmd=vm_readd_go&ms={yu}&tr={tr}") in acts(trip2)
    assert not [lab for lab, _ in acts(trip2) if lab.startswith("更早的")]


def test_old_page_button_empty_page_lists_rest(trip2):
    """[P3] 較早那一頁的人都處理完了，再按舊的〔更早的 N 位〕→ 列出還沒加回的人，不誤說「都處理完了」。"""
    nana, yu = mid_of(trip2, "奶奶"), mid_of(trip2, "小宇")
    extra = [trip2.add_virtual(n) for n in ("甲甲", "乙乙", "丙丙", "丁丁", "戊戊", "己己", "庚庚", "辛辛", "壬壬")]
    with trip2.db() as c:
        c.execute(f"UPDATE members SET registered=0, active=0 WHERE member_id IN ({','.join(map(str, extra))})")
        c.commit()
    no(trip2, nana, yu, user="Uming")
    out = trip2.press(f"cmd=vm_readd&b={extra[0]}", user="Uming")
    assert "都已經加回" not in out and "甲甲" in out
