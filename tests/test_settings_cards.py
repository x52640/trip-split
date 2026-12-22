"""設定卡整理（設定卡整理規格 §3～§6，原文未收錄在公開版）：三種人看到的設定卡、〔停用或刪除〕卡、
結束這趟的確認卡，以及「卡片是管理員叫出來的，但全群組都按得到」的權限——按鈕一律從真的卡片抽出來再給別人按。"""

from __future__ import annotations

import dataclasses
import json
import re
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from app import card_samples, flex, group_conf, purge, setup
from app.fx_rates import FxClient
from app.line_client import LineClient
from app.main import create_app

from .conftest import ADMIN
from .test_flex import texts, valid, walk
from .test_hosts import AMY, FG, FRIEND, friend_group
from .test_liff import CHANNEL, LIFF_ID, FakeVerifier
from .test_m4d import Tapper

LEDGER_ID = "2001234567-LeDgErXx"
BOB, NOBODY = "Ubob", "Unobody"             # 一般成員、沒加入的人
OWNERS = {"擁有者": ADMIN, "群組管理者": FRIEND}
TRIP = ("2027-01-09", "2027-01-16")


@pytest.fixture
def settings(settings, request):
    """預設：Flex 開、設定網頁與網頁帳本開、到期刪除 on。測試名字帶 plain／liff_off／no_report 各關一項。"""
    name = request.node.name
    return dataclasses.replace(
        settings, settle_flex="plain" not in name, group_deletion="on",
        **({} if "liff_off" in name else {"liff_id": LIFF_ID, "line_login_channel_id": CHANNEL}),
        liff_ledger_id="" if "no_report" in name or "liff_off" in name else LEDGER_ID)


@pytest.fixture
def make_app(settings, fake_line, fake_extractor, fake_fx):
    def _make():
        return create_app(settings, LineClient("test-token", transport=httpx.MockTransport(fake_line.handler)),
                          start_worker=False, extractor=fake_extractor,
                          fx=FxClient(transport=httpx.MockTransport(fake_fx.handler)), liff_verifier=FakeVerifier())
    return _make


@pytest.fixture
def tap(bot):
    return Tapper(bot)


@pytest.fixture
def group(bot, tap):
    """群組管理者 FRIEND 啟用的群組：Amy＝共同管理員、Bob＝一般成員；一筆沒結清的帳＋一張收據。"""
    friend_group(bot, tap)
    bot.send("名單確認", user=FRIEND, group=FG)
    amy = bot.member_id("Amy", FG)
    assert "設為共同管理員" in tap(f"cmd=setup&step=coadmin_toggle&m={amy}", user=FRIEND, group=FG)
    bot.send("晚餐 300 全部分", user=AMY, group=FG)
    with bot.db() as c:
        eid = c.execute("SELECT expense_id FROM expenses WHERE group_id=?", (FG,)).fetchone()[0]
        c.execute("INSERT INTO images VALUES ('img-1', ?, ?, 'x.jpg', 'image/jpeg', 'x', 'x', ?, NULL)", (FG, AMY, eid))
        c.execute("UPDATE group_settings SET trip_start=?, trip_end=?, retention_until='2027-02-06' WHERE group_id=?",
                  (*TRIP, FG))
    return bot


def snapshot(bot) -> dict:
    """整個資料庫（除了每按一次就多一列的 event_jobs）。"""
    with bot.db() as c:
        names = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table' "
                                         "AND name NOT LIKE 'sqlite_%' AND name<>'event_jobs'")]
        out = {n: sorted(repr(tuple(r)) for r in c.execute(f"SELECT * FROM {n}")) for n in names}
    assert all(out[n] for n in ("group_settings", "expenses", "expense_shares", "members", "images", "audit_log"))
    return out


def actions(bot) -> list[dict]:
    """最後一次回覆的按鈕（卡片上的＋quick reply），照出現順序。"""
    return [n["action"] for n in walk(bot.line.replies[-1]["messages"]) if isinstance(n.get("action"), dict)]


def labels(bot) -> list[str]:
    return [a["label"] for a in actions(bot)]


def pick(bot, label: str) -> str:
    return next(a["data"] for a in actions(bot) if a["label"] == label)


def card_of(bot, user=FRIEND) -> dict:
    bot.send("設定", user=user, group=FG)
    return bot.line.replies[-1]["messages"][0]


def styles(msg) -> list[tuple[str, str]]:
    return [(n["action"]["label"], n["style"]) for n in walk(msg) if n.get("type") == "button"]


def gs(bot) -> dict:
    return dict(bot.rows("SELECT * FROM group_settings WHERE group_id=?", (FG,))[0])


def set_gs(bot, **kw) -> None:
    with bot.db() as c:
        c.execute(f"UPDATE group_settings SET {', '.join(k + '=?' for k in kw)} WHERE group_id=?", (*kw.values(), FG))


def set_deletion(bot, mode: str) -> None:
    w = bot.client.app_state.worker
    w.settings = dataclasses.replace(w._settings, group_deletion=mode)


def last_result(bot) -> dict:
    return json.loads(bot.rows("SELECT result_json FROM event_jobs ORDER BY rowid DESC LIMIT 1")[0][0] or "{}")


# ---- §6 權限：從管理員叫出來的卡片抽出真的按鈕，再給別人按 ----

BUTTONS = {        # 名稱 → 從設定卡開始要依序按的按鈕字（最後一顆就是要測的）
    "開停用或刪除": ["停用或刪除"],
    "停用": ["停用或刪除", "停用記帳"],
    "確定停用": ["停用或刪除", "停用記帳", "⏸ 確定停用"],
    "現在就刪": ["停用或刪除", "現在就刪"],
    "確定刪除": ["停用或刪除", "現在就刪", "🗑 確定刪除"],
    "結束這趟": ["🏁 結束這趟、開新旅程"],
    "確定結束這趟": ["🏁 結束這趟、開新旅程", "🏁 已下載，確定結束這趟"],
    "延後": ["停用或刪除", "延後 14 天"],
}


def reach(bot, tap, name: str, user: str) -> str:
    """user 從「@我 設定」一路按到那顆按鈕出現（還沒按它），回傳它真的 postback data。"""
    card_of(bot, user)
    *path, target = BUTTONS[name]
    for label in path:
        tap(pick(bot, label), user=user, group=FG)
    return pick(bot, target)


def worked(bot, name: str, out: str) -> None:
    row = gs(bot)
    n = bot.rows("SELECT COUNT(*) FROM expenses WHERE group_id=?", (FG,))[0][0]
    assert "error" not in last_result(bot), out
    assert (row["enabled"] == 0) == (name == "確定停用")
    assert (row["delete_requested_at"] is not None) == (name == "確定刪除")
    assert (n == 0) == (name == "確定結束這趟")
    assert (row["delete_extended"] == 1) == (name == "延後")
    assert {"開停用或刪除": "先不記帳", "停用": "確定停用", "確定停用": "已停用", "現在就刪": "確定現在就刪",
            "確定刪除": "已刪除", "結束這趟": "不能復原", "確定結束這趟": "上一趟已結束", "延後": "⏳ 好，改成 "}[name] in out


@pytest.mark.parametrize("owner", OWNERS)
@pytest.mark.parametrize("name", BUTTONS)
def test_only_the_admin_can_press_the_admins_card(group, tap, name, owner):
    data = reach(group, tap, name, OWNERS[owner])
    before = snapshot(group)
    extend = name == "延後"
    for user in (BOB, NOBODY) if extend else (AMY, BOB, NOBODY):
        assert tap(data, user=user, group=FG) == (purge.NOT_ADMIN if extend else purge.NOT_OWNER), user
        assert last_result(group)["error"] == "forbidden"
        assert snapshot(group) == before, user
        assert group.line.leaves == []
    # 同一顆按鈕（同一個 data）管理員本人按就會動：剛剛擋下的原因只有「誰按的」
    worked(group, name, tap(data, user=OWNERS[owner], group=FG))


def test_forbidden_words_are_the_agreed_ones():
    assert purge.NOT_OWNER == setup.NOT_OWNER == "只有管理員本人可以做這個（共同管理員不行）"


def test_co_admin_can_extend_from_admins_card_and_own_card(group, tap):
    data = reach(group, tap, "延後", FRIEND)
    card_of(group, AMY)
    assert pick(group, "⏳ 延後 14 天") == data
    worked(group, "延後", tap(data, user=AMY, group=FG))


@pytest.mark.parametrize("step", ["disable", "disable_yes", "coadmin", "stop"])
def test_old_setup_buttons_still_work_and_still_check(group, tap, step):
    """以前發出去的卡（〔⏸ 停用記帳〕〔🛡 共同管理員〕直接在設定卡上）：data 沒變。"""
    before = snapshot(group)
    for user in (AMY, BOB, NOBODY):
        assert tap(f"cmd=setup&step={step}", user=user, group=FG) == setup.NOT_OWNER
        assert snapshot(group) == before
    out = tap(f"cmd=setup&step={step}", user=FRIEND, group=FG)
    assert {"disable": "確定停用", "disable_yes": "已停用", "coadmin": "共同管理員可以", "stop": "先不記帳"}[step] in out


def test_old_edit_and_purge_buttons_still_work(group, tap):
    tr = group.rows("SELECT trip_ref FROM groups WHERE group_id=?", (FG,))[0][0]
    for data, word in (("cmd=setup&step=mentions&v=0", "結算後 @ 要付錢的人：關"), ("cmd=setup&step=settle_pick", "要用哪個幣別"),
                       ("cmd=setup&step=edit&v=country", "要去哪個國家"), (f"cmd=purge&step=now&tr={tr}", "確定現在就刪"),
                       (f"cmd=purge&step=end&tr={tr}", "不能復原"), (f"cmd=purge&step=extend&tr={tr}", "改成")):
        before = snapshot(group)
        assert "只有管理員" in tap(data, user=BOB, group=FG) and snapshot(group) == before
        assert word in tap(data, user=FRIEND, group=FG), data


# ---- §3 設定卡 ----

def test_admin_card_three_buttons_one_per_row(group):
    for user in OWNERS.values():
        msg = card_of(group, user)
        valid(msg)
        assert styles(msg) == [("⚙️ 修改設定", "primary"), ("🏁 結束這趟、開新旅程", "secondary"), ("停用或刪除", "secondary")]
        assert all(len(row["contents"]) == 1 for row in msg["contents"]["footer"]["contents"])


def test_co_admin_card_edit_and_extend_only_when_possible(group, tap):
    msg = card_of(group, AMY)
    assert styles(msg) == [("⚙️ 修改設定", "primary"), ("⏳ 延後 14 天", "secondary")]
    tap(pick(group, "⏳ 延後 14 天"), user=AMY, group=FG)
    assert styles(card_of(group, AMY)) == [("⚙️ 修改設定", "primary")]
    set_gs(group, delete_extended=0)
    for mode in ("off", "dry_run"):
        set_deletion(group, mode)
        assert styles(card_of(group, AMY)) == [("⚙️ 修改設定", "primary")], mode


def test_member_card_has_no_buttons(group):
    for user in (BOB, NOBODY):
        msg = card_of(group, user)
        assert styles(msg) == [] and "只有管理員或共同管理員可以修改" in texts(msg)


def test_every_setting_has_an_entry_liff_off(group, tap):
    settings = ["🌏 改國家", "📅 改日期", "👥 改人數", "🔔 結算後@ 關掉", "💱 結算幣別"]
    card_of(group)
    assert labels(group) == [*settings, "🛡 共同管理員", "🏁 結束這趟、開新旅程", "停用或刪除"]
    for label, word in (("🌏 改國家", "要去哪個國家"), ("📅 改日期", "出發日是哪天"), ("👥 改人數", "總共幾個人"),
                        ("🔔 結算後@ 關掉", "：關"), ("💱 結算幣別", "要用哪個幣別"), ("🛡 共同管理員", "共同管理員可以")):
        card_of(group)
        assert word in tap(pick(group, label), user=FRIEND, group=FG)
    set_gs(group, settle_mentions=1)
    card_of(group, AMY)
    assert labels(group) == [*settings, "⏳ 延後 14 天"]
    assert "改成" in tap(pick(group, "⏳ 延後 14 天"), user=AMY, group=FG)
    card_of(group, BOB)
    assert labels(group) == []


def test_card_fits_line_limits_with_twelve_long_names():
    view = {**card_samples.SETUP_VIEW, "members": 12, "max_split": 12, "co_admins": ["很長的名字" * 4] * 11}
    web = {"type": "uri", "label": setup.WEB_EDIT_LABEL, "uri": card_samples.SETUP_URL}
    for owner in (True, False):
        for w in (web, None):
            valid(setup.view_card(setup.summary_view(view, True, owner, None, w, card_samples.summary_tail(owner))))
    stress = card_samples.stress_cases()
    for name in ("setup_summary", "setup_summary_coadmin", "setup_summary_web", "setup_summary_web_coadmin", "purge_stop",
                 "purge_stop_no_extend", "purge_end", "purge_end_no_report"):
        valid(stress[name])


# ---- §4 〔停用或刪除〕卡 ----

def stop_sections(bot) -> list[list[str]]:
    """每段 [小標, 說明, 按鈕字]：按鈕要在自己那段裡面。"""
    bubble = bot.line.replies[-1]["messages"][0]["contents"]
    assert "footer" not in bubble
    boxes = [b for b in bubble["body"]["contents"] if b["type"] == "box"]
    return [[c["text"] if c["type"] == "text" else c["action"]["label"] for c in b["contents"]] for b in boxes]


NOW_SECTION = ["🗑 以後都不用了", "刪掉整個帳本和成員名單，我也會退出群組。", "現在就刪"]


def shown(bot):
    with bot.db() as c:
        conf = group_conf.load(c, FG, bot.client.app_state.settings)
    return group_conf.shown_delete_on(conf, purge.today_of(conf))


def test_stop_card_sections(group, tap):
    reach(group, tap, "停用", FRIEND)
    day = shown(group)
    assert stop_sections(group) == [
        ["⏳ 晚一點再刪", f"刪除日從 {purge.md(day)} 延到 {purge.md(day + timedelta(days=14))}，每趟只能延一次。", "延後 14 天"],
        ["⏸ 先不記帳", f"帳本保留到 {purge.md(day)}，之後可以再啟用。", "停用記帳"], NOW_SECTION]
    assert texts(group.line.replies[-1]["messages"][0]["contents"]["header"]) == ["停用或刪除"]


@pytest.mark.parametrize("mode", ["off", "dry_run"])
def test_stop_card_without_scheduled_deletion(group, tap, mode):
    set_deletion(group, mode)
    card_of(group)
    tap(pick(group, "停用或刪除"), user=FRIEND, group=FG)
    assert stop_sections(group) == [["⏸ 先不記帳", "帳本會保留，之後可以再啟用。", "停用記帳"], NOW_SECTION]


def test_stop_card_after_extended_has_no_extend(group, tap):
    tap(reach(group, tap, "延後", FRIEND), user=FRIEND, group=FG)
    card_of(group)
    tap(pick(group, "停用或刪除"), user=FRIEND, group=FG)
    assert [s[2] for s in stop_sections(group)] == ["停用記帳", "現在就刪"]
    assert purge.md(shown(group)) in stop_sections(group)[0][1]              # 停用那段寫的是延後過的日子


@pytest.mark.parametrize("case", ["照保存期限", "已過期還沒預告", "公告過更晚", "沒填回程日"])
def test_extend_date_on_card_is_what_happens(group, tap, case):
    today = datetime.now(UTC).date()
    set_gs(group, **{"照保存期限": {"retention_until": (today + timedelta(days=40)).isoformat()},
                     "已過期還沒預告": {"retention_until": (today - timedelta(days=30)).isoformat()},
                     "公告過更晚": {"retention_until": (today + timedelta(days=10)).isoformat(),
                               "delete_announced_on": (today + timedelta(days=25)).isoformat()},
                     "沒填回程日": {"trip_start": None, "trip_end": None,
                               "retention_until": (today + timedelta(days=60)).isoformat()}}[case])
    data = reach(group, tap, "延後", FRIEND)
    old, new = re.search(r"從 (\S+) 延到 (\S+)，", stop_sections(group)[0][1]).groups()
    assert old == purge.md(shown(group))
    out = tap(data, user=FRIEND, group=FG)
    assert f"改成 {new} 刪除" in out and purge.md(shown(group)) == new
    assert gs(group)["delete_announced_on"] == shown(group).isoformat()


def test_stop_card_plain_text_keeps_everything(group, tap):
    data = reach(group, tap, "停用", FRIEND)
    msg = group.line.replies[-1]["messages"][-1]
    day = shown(group)
    assert msg["type"] == "text" and labels(group) == ["延後 14 天", "停用記帳", "現在就刪"]
    for part in ("停用或刪除", f"⏳ 晚一點再刪：刪除日從 {purge.md(day)} 延到 {purge.md(day + timedelta(days=14))}，每趟只能延一次。",
                 f"⏸ 先不記帳：帳本保留到 {purge.md(day)}，之後可以再啟用。", "：".join(NOW_SECTION[:2])):
        assert part in msg["text"]
    assert "確定停用" in tap(data, user=FRIEND, group=FG)


def test_cards_over_flex_limit_fall_back_to_text(group, tap, monkeypatch):
    monkeypatch.setattr(flex, "MAX_BUBBLE_BYTES", 10)
    reach(group, tap, "停用", FRIEND)
    assert group.line.replies[-1]["messages"][-1]["type"] == "text"
    assert labels(group) == ["延後 14 天", "停用記帳", "現在就刪"]
    reach(group, tap, "確定結束這趟", FRIEND)
    assert group.line.replies[-1]["messages"][-1]["text"].splitlines()[1] == WARN
    assert labels(group) == ["⬇️ 先下載報告", "🏁 已下載，確定結束這趟", "取消"]


def test_old_stop_button_in_disabled_group(group, tap):
    """群組已停用，舊設定卡上的〔停用或刪除〕：管理員看到跟 @我 一樣的卡（有〔🗑 現在就刪〕）；其他人什麼都不會動。"""
    data = reach(group, tap, "開停用或刪除", FRIEND)
    tap("cmd=setup&step=disable_yes", user=FRIEND, group=FG)
    before = snapshot(group)
    for user in (AMY, BOB, NOBODY):
        assert tap(data, user=user, group=FG) == "" and snapshot(group) == before
    assert "要在這個群組啟用記帳嗎？" in tap(data, user=FRIEND, group=FG)
    assert "🗑 現在就刪" in labels(group) and "停用記帳" not in labels(group)


# ---- §5 結束這趟的確認卡 ----

WARN = "⚠ 這趟的帳會全部消失，不能復原。請先下載報告！"
KEEP = "我會留在群組，大家的暱稱也會留著；新旅程每個人再按一下加入就好。"


def test_end_card_with_report(group, tap):
    reach(group, tap, "確定結束這趟", FRIEND)
    msg = group.line.replies[-1]["messages"][0]
    first, *rest = msg["contents"]["body"]["contents"]
    assert (first["text"], first["color"], first["weight"]) == (WARN, flex.RED, "bold")
    assert [r["text"] for r in rest] == ["會清掉 1 筆帳、1 張收據和修改紀錄。", "還有人沒結清，結束後就查不到誰欠誰了。", KEEP]
    assert styles(msg) == [("⬇️ 先下載報告", "primary"), ("🏁 已下載，確定結束這趟", "secondary"), ("取消", "secondary")]
    assert texts(msg["contents"]["footer"]) == ["確定鈕 10 分鐘內有效"]
    assert WARN in msg["altText"]
    assert actions(group)[0]["uri"].endswith("&a=report")


def test_end_card_no_report_link(group, tap):
    card_of(group)
    tap(pick(group, "🏁 結束這趟、開新旅程"), user=FRIEND, group=FG)
    msg = group.line.replies[-1]["messages"][0]
    assert "下載" not in json.dumps(msg, ensure_ascii=False)
    assert texts(msg["contents"]["body"])[0] == "⚠ 這趟的帳會全部消失，不能復原。"
    assert styles(msg) == [("🏁 確定結束這趟", "secondary"), ("取消", "secondary")]
    assert "上一趟已結束" in tap(pick(group, "🏁 確定結束這趟"), user=FRIEND, group=FG)


def test_end_card_plain_text(group, tap):
    reach(group, tap, "確定結束這趟", FRIEND)
    lines = group.line.replies[-1]["messages"][-1]["text"].splitlines()
    assert lines[:3] == ["🏁 結束這趟、開新旅程？", WARN, "會清掉 1 筆帳、1 張收據和修改紀錄。"]
    assert KEEP in lines and "確定鈕 10 分鐘內有效" in lines
    assert labels(group) == ["⬇️ 先下載報告", "🏁 已下載，確定結束這趟", "取消"]


@pytest.mark.parametrize("report", [True, False])
@pytest.mark.parametrize("unsettled", [True, False])
@pytest.mark.parametrize("family", [True, False])
def test_end_card_combinations(report, unsettled, family):
    gs_, conf = card_samples.purge_sample_conf(report=report)
    _, lines, acts, opts = purge.end_card(gs_, conf, 1, 32, 10, unsettled, family)
    assert lines == ["會清掉 32 筆帳、10 張收據和修改紀錄。", *(["還有人沒結清，結束後就查不到誰欠誰了。"] if unsettled else []),
                     KEEP, *([purge.FAMILY_LINE] if family else [])]
    assert (len(acts), opts["primary"], opts["warn"] == WARN) == ((3, 1, True) if report else (2, 0, False))


def test_settled_group_has_no_unsettled_line(group, tap):
    with group.db() as c:
        c.execute("UPDATE expenses SET status='deleted' WHERE group_id=?", (FG,))
    reach(group, tap, "確定結束這趟", FRIEND)
    assert "沒結清" not in json.dumps(group.line.replies[-1], ensure_ascii=False)


# ---- 舊卡：上一趟的、擁有者暫停中的群組 ----

def test_last_trips_cards_do_nothing_to_new_trip(group, tap):
    """上一趟的卡在結束這趟之後：確定鈕連管理員本人按都只回舊按鈕提示；〔停用或刪除〕〔確定停用〕別人按照樣擋下。"""
    purge_yes = [reach(group, tap, n, FRIEND) for n in ("確定刪除", "確定結束這趟")]
    setup_old = [reach(group, tap, n, FRIEND) for n in ("開停用或刪除", "確定停用")]
    tap(purge_yes[1], user=FRIEND, group=FG)
    with group.db() as c:
        before = [tuple(r) for r in c.execute("SELECT * FROM group_settings")]
    for data in purge_yes:
        for user in (FRIEND, AMY, BOB, NOBODY):
            assert tap(data, user=user, group=FG) == group_conf.STALE_BUTTON
    for data in setup_old:
        for user in (AMY, BOB, NOBODY):
            assert tap(data, user=user, group=FG) == setup.NOT_OWNER
    with group.db() as c:
        assert [tuple(r) for r in c.execute("SELECT * FROM group_settings")] == before


def test_suspended_group_old_cards_change_nothing(group, tap):
    data = [reach(group, tap, n, FRIEND) for n in ("開停用或刪除", "停用", "確定停用", "確定結束這趟")]
    set_gs(group, enabled=0, suspended_at="2026-12-22T00:00:00.000Z")
    before = snapshot(group)
    for d in data:
        for user in (FRIEND, AMY, BOB, NOBODY):
            tap(d, user=user, group=FG)
            assert snapshot(group) == before, (d, user)
