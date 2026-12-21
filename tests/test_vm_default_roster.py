"""VM-02 人數與「全部分」名單拆開（virtual-members §5.5）：啟用成員 vs 預設名單（啟用而且 in_default=1）、
max_split、12 人上限、名單變動表、兩處文案。

名單：m1 Remus(Uuser1) m2 阿明(Uming) m3 小王(Uwang) m4 阿傑(Ujie)；m5＝管理員（沒登記，只是被看到）；
m6 小宇＝代加入、只在指定時才算（in_default=0）。
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import sys
import tempfile
from pathlib import Path

import pytest

from app import entries, group_conf, ledger
from app.commands import command_lines, common, members, onboarding
from app.context import Ctx
from app.entries import Roster
from app.entries.commit import _card, _people
from app.entries.model import EntryPlan
from app.extractor import parse_result
from app.ledger import NewExpense
from tests.conftest import ADMIN, GROUP, image_at, intent, post_events, receipt, result, text_event

from .test_flex import postback_event, texts
from .test_m4d import NEW, Tapper
from .test_twelve_members import NAMES, UIDS, twelve

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import regress_real as rr  # noqa: E402

TODAY = "2023-11-15"          # 測試事件 timestamp 在 Asia/Kuala_Lumpur 的日期
FOUR = {"Remus", "阿明", "小王", "阿傑"}
CTX = Ctx(group_id=GROUP, event_id="T", user_id=ADMIN, text="")


@pytest.fixture
def settings(settings, request):
    if "flex_on" in request.node.name:                 # 測試名稱含 flex_on → 回覆用卡片
        settings = dataclasses.replace(settings, settle_flex=True)
    if "liff" in request.node.name:                    # 測試名稱含 liff → 開表單（才收「📝 記帳：…」）
        settings = dataclasses.replace(settings, liff_id="2001234567-AbCdEfGh", line_login_channel_id="1234567890")
    return settings


@pytest.fixture
def ready(bot):
    """4 位真人、名單已確認（人數設定 4）＋小宇（只在指定時才算）。"""
    bot.setup_roster()
    assert bot.add_virtual("小宇", caretaker="Remus", in_default=False) == 6
    bot.n = 100
    return bot


def shares(bot, seq=1) -> dict[str, int]:
    """這筆實際入帳的分攤：{暱稱: 份額}。"""
    return {r[0]: r[1] for r in bot.rows(
        "SELECT m.nickname, s.share_minor FROM expense_shares s JOIN expenses e USING (expense_id) "
        "JOIN members m ON m.member_id=s.member_id WHERE e.seq_no=?", (seq,))}


def payer(bot, seq=1) -> str:
    return bot.rows("SELECT m.nickname FROM expenses e JOIN members m ON m.member_id=e.payer_member_id "
                    "WHERE e.seq_no=?", (seq,))[0][0]


def count(bot) -> int:
    return bot.rows("SELECT COUNT(*) FROM expenses")[0][0]


def flag(bot, group=GROUP) -> int:
    return bot.rows("SELECT roster_ready FROM groups WHERE group_id=?", (group,))[0][0]


def expected(bot, group=GROUP) -> int:
    return bot.rows("SELECT expected_members FROM group_settings WHERE group_id=?", (group,))[0][0]


def sql(bot, statement: str, args=()) -> None:
    with bot.db() as conn:
        conn.execute(statement, args)
        conn.commit()


def event(bot) -> None:
    """audit_log.source_event_id 要對得到事件：先送一則不寫任何東西的指令當 CTX 的事件「T」。"""
    if not bot.rows("SELECT 1 FROM event_jobs WHERE webhook_event_id='T'"):
        bot.send("成員", eid="T")


def tap(bot, data: str, user="Uuser1") -> str:
    bot.n += 1
    post_events(bot.client, [postback_event(f"P{bot.n}", data, user=user)])
    bot.drain()
    return bot.line.texts()[-1]


def quick(bot) -> dict[str, str]:
    last = bot.line.replies[-1]["messages"][-1]
    return {i["action"]["label"]: i["action"]["data"] for i in last.get("quickReply", {}).get("items", [])}


# ---- 兩個集合的單一來源 ----

def test_two_sets_single_source(ready):
    ready.add_virtual("停用的", in_default=True, active=False)
    with ready.db() as conn:
        roster = Roster(conn, GROUP)
        assert [r["nickname"] for r in ledger.active_roster(conn, GROUP)] == ["Remus", "阿明", "小王", "阿傑", "小宇"]
        assert [r["nickname"] for r in ledger.default_roster(conn, GROUP)] == ["Remus", "阿明", "小王", "阿傑"]
        assert ledger.active_ids(conn, GROUP) == {1, 2, 3, 4, 6} and ledger.default_ids(conn, GROUP) == {1, 2, 3, 4}
        assert [r["member_id"] for r in roster.active] == [1, 2, 3, 4, 6]
        assert [r["member_id"] for r in roster.default] == [1, 2, 3, 4]


def test_void_row_never_in_default(ready):
    v = ready.add_virtual("作廢的")
    ready.void_member(v)
    with ready.db() as conn:
        assert v not in ledger.default_ids(conn, GROUP) and v not in {r["member_id"] for r in Roster(conn, GROUP).default}


# ---- 規則路徑（模型不可用 → entries.roster.resolve_split）----

@pytest.mark.parametrize("text", ["晚餐 400 全部分", "晚餐 400 阿明付", "晚餐 400 4人分", "晚餐 400 除了小宇"])
def test_rule_everyone_is_default_roster(ready, text):
    assert ready.send(text).startswith("✅ #1")
    assert shares(ready) == dict.fromkeys(FOUR, 10000)


def test_rule_count_matches_default_roster_size(ready):
    out = ready.send("晚餐 500 5人分")
    assert "名單目前 4 人" in out and count(ready) == 0


def test_rule_exclude_from_default_roster(ready):
    assert ready.send("晚餐 300 除了阿傑").startswith("✅ #1")
    assert shares(ready) == {"Remus": 10000, "阿明": 10000, "小王": 10000}


def test_rule_named_only_member_can_pay_and_be_named(ready):
    assert ready.send("晚餐 400 小宇付 全部分").startswith("✅ #1")
    assert payer(ready) == "小宇" and shares(ready) == dict.fromkeys(FOUR, 10000)
    assert ready.send("午餐 500 Remus 阿明 小王 阿傑 小宇 分").startswith("✅ #2")       # 明寫五個人：不被上限擋
    assert shares(ready, 2) == dict.fromkeys(FOUR | {"小宇"}, 10000)
    assert ready.send("飲料 100 我跟小宇分").startswith("✅ #3")
    assert shares(ready, 3) == {"Remus": 5000, "小宇": 5000}


# ---- 模型路徑（intent._expense／_llm_ids）----

def test_llm_null_participants_is_default_roster(ready, fake_extractor):
    fake_extractor.text_results = [intent(amount="400")]
    assert ready.send("晚餐 400 大家一起").startswith("✅ #1")
    assert shares(ready) == dict.fromkeys(FOUR, 10000)


def test_llm_exclude_from_default_roster(ready, fake_extractor):
    fake_extractor.text_results = [intent(amount="300", exclude=["m4"]), intent(amount="400", exclude=["m6"])]
    assert ready.send("晚餐 300 阿傑不算").startswith("✅ #1")
    assert shares(ready) == {"Remus": 10000, "阿明": 10000, "小王": 10000}
    assert ready.send("午餐 400 小宇不算").startswith("✅ #2")
    assert shares(ready, 2) == dict.fromkeys(FOUR, 10000)


def test_llm_named_only_member_pays_and_everyone_plus_him(ready, fake_extractor):
    fake_extractor.text_results = [intent(amount="400", payer="m6"),
                                   intent(amount="500", participants=["m1", "m2", "m3", "m4", "m6"])]
    assert ready.send("晚餐 400 小宇付").startswith("✅ #1")
    assert payer(ready) == "小宇" and shares(ready) == dict.fromkeys(FOUR, 10000)
    assert ready.send("晚餐 500 全部加小宇").startswith("✅ #2")                        # 4 人設定＋小宇：上限是 5
    assert shares(ready, 2) == dict.fromkeys(FOUR | {"小宇"}, 10000)


def test_llm_rest_list_is_what_gets_split(ready, fake_extractor):
    """「剩下全部分」：模型把剩下的人逐一列出（預設名單）；程式照列的人算，小宇不在裡面。"""
    r = intent(amount="2000")
    r["portions"] = [{"amount": "400", "members": ["m2"]}]
    r["rest"] = {"members": ["m1", "m2", "m3", "m4"]}
    fake_extractor.text_results = [r]
    assert ready.send("晚餐 2000 酒 400 阿明出 剩下全部分").startswith("✅ #1")
    assert shares(ready) == {"Remus": 40000, "阿明": 80000, "小王": 40000, "阿傑": 40000}


def test_llm_multi_default_and_exclude(ready, fake_extractor):
    item = {"description": "午餐", "amount": "480", "payer": None, "participants": None, "exclude": []}
    fake_extractor.text_results = [{**intent("expense"), "items": [
        item, {**item, "description": "酒", "amount": "300", "exclude": ["m4"]},
        {**item, "description": "車", "amount": "500", "payer": "m6"}]}]
    out = ready.send("午餐480 酒300 阿傑不喝 車500 小宇付", user="Uming")
    assert out.startswith("🧾 一次記 3 筆")
    tap(ready, quick(ready)["全部記下（3 筆）"], user="Uming")
    assert count(ready) == 3
    assert shares(ready, 1) == dict.fromkeys(FOUR, 12000)
    assert shares(ready, 2) == {"Remus": 10000, "阿明": 10000, "小王": 10000}
    assert payer(ready, 3) == "小宇" and shares(ready, 3) == dict.fromkeys(FOUR, 12500)


def _unresolved(bot, fake_extractor) -> dict[str, str]:
    item = {"description": "午餐", "amount": "480", "payer": None, "participants": None, "exclude": []}
    fake_extractor.text_results = [{**intent("expense"), "items": [
        item, {**item, "description": "酒", "amount": "300", "participants": ["m9"]}]}]
    assert "要誰分" in bot.send("午餐480 酒300 那個誰", user="Uming")
    return quick(bot)


def test_multi_all_button_is_default_roster(ready, fake_extractor):
    buttons = _unresolved(ready, fake_extractor)
    tap(ready, buttons["全部分"], user="Uming")
    tap(ready, quick(ready)["全部記下（2 筆）"], user="Uming")
    assert shares(ready, 2) == dict.fromkeys(FOUR, 7500)


def test_multi_all_button_rechecks_roster_confirmed(ready, fake_extractor):
    buttons = _unresolved(ready, fake_extractor)
    sql(ready, "UPDATE groups SET roster_ready=0")                 # 出卡之後名單被撤銷確認
    out = tap(ready, buttons["全部分"], user="Uming")
    assert out.startswith(members.ROSTER_GATE) and count(ready) == 0
    assert ready.rows("SELECT state FROM pending_choices ORDER BY created_at DESC")[0][0] == "open"   # 題目留著
    sql(ready, "UPDATE groups SET roster_ready=1")
    tap(ready, buttons["全部分"], user="Uming")
    tap(ready, quick(ready)["全部記下（2 筆）"], user="Uming")
    assert shares(ready, 2) == dict.fromkeys(FOUR, 7500)


def test_fact_options_payer_buttons_and_default_minus_excluded(ready, fake_extractor):
    """模型沒給付款人 → 程式列付款人按鈕；選項裡「除了小王」的名單＝預設名單扣掉小王（不含小宇）。"""
    fake_extractor.text_results = [intent(amount="300", exclude=["m3"])]
    ready.send("水果300 老大付 除了小王")
    buttons = quick(ready)
    tap(ready, buttons["阿明 付"])
    assert payer(ready) == "阿明" and shares(ready) == {"Remus": 10000, "阿明": 10000, "阿傑": 10000}


def test_fact_options_excluding_whole_default_roster_never_becomes_everyone(ready, fake_extractor):
    """預設名單的人全被排除（名單上還有只在指定時才算的小宇）：付款人按鈕按下去不能變成「沒寫誰分」＝全部分。"""
    fake_extractor.text_results = [intent(amount="300", exclude=["m1", "m2", "m3", "m4"])]
    ready.send("水果300 老大付 除了Remus 阿明 小王 阿傑")
    assert "阿明 付" not in quick(ready) and count(ready) == 0              # 不給付款人按鈕（改成問題＋長按回覆）


def test_old_entry_stays_editable_after_limit_shrinks(ready):
    """5 人分的舊帳（4 位＋小宇），之後小宇停用、每筆上限降回 4：改金額仍然可以（分攤者不動）；改分攤名單才套新上限。"""
    assert ready.send("晚餐 500 Remus 阿明 小王 阿傑 小宇 分").startswith("✅ #1")
    ready.send("成員停用 小宇", user=ADMIN)
    with ready.db() as conn:
        assert group_conf.max_split(conn, ready.client.app_state.settings, GROUP) == 4
    out = ready.send("改 #1 金額 1000")
    assert "每筆限" not in out
    assert shares(ready) == dict.fromkeys([*FOUR, "小宇"], 20000)


def test_extra_split_never_negative(ready):
    with ready.db() as conn:
        assert group_conf.extra_split(conn, GROUP) == 1
        conn.execute("UPDATE members SET in_default=1")
        assert group_conf.extra_split(conn, GROUP) == 0


# ---- 圖片路徑（commit._people＝intent.resolve_people：key 看啟用成員、排除從預設名單扣）----

def _quote_image(bot, fake_extractor, res, text="記這張"):
    post_events(bot.client, [image_at("I500", "500")])
    bot.drain()
    fake_extractor.results = [res]
    return bot.send(text, quoted="500")


def test_image_named_only_member_is_valid_payer(ready, fake_extractor):
    out = _quote_image(ready, fake_extractor, result(receipt(total="400", currency="TWD"), payer="m6"))
    assert out.startswith("✅ #1")
    assert payer(ready) == "小宇" and shares(ready) == dict.fromkeys(FOUR, 10000)


def test_image_exclude_uses_default_roster(ready, fake_extractor):
    out = _quote_image(ready, fake_extractor, result(receipt(total="300", currency="TWD"), exclude=["m4"]))
    assert out.startswith("✅ #1")
    assert shares(ready) == {"Remus": 10000, "阿明": 10000, "小王": 10000}


def test_llm_split_plan_has_two_lists(ready, settings):
    ctx = Ctx(group_id=GROUP, event_id="X", user_id="Uuser1", text="記這張", quoted_id="500",
              event_at="2023-11-14T22:13:20Z")
    post_events(ready.client, [image_at("I500", "500")])
    ready.drain()
    p = entries.plan(ready.client.app_state.db, settings, ctx)
    assert isinstance(p, EntryPlan)
    res = parse_result(result(receipt(total="300", currency="TWD"), payer="m6", exclude=["m1", "m6"]), 1)
    with ready.db() as conn:
        roster = Roster(conn, GROUP)
    # 只指定時才算的小宇（m6）是合法的付款人；「除了 Remus、小宇」從預設名單扣（participants 與 exclude 合併同文字路徑）
    assert _people(settings, ctx, p, res, roster, 30000, "TWD", False) == (6, [2, 3, 4], None)
    res = parse_result(result(receipt(total="300", currency="TWD"), participants=["m1", "m2", "m6"],
                              exclude=["m6"]), 1)
    assert _people(settings, ctx, p, res, roster, 30000, "TWD", False) == (1, [1, 2], None)


# ---- 固定指令（commands.members._members）與表單訊息（commands.liff_form）----

def test_command_everyone_is_default_roster(ready):
    ready.send("飲料 100 我跟小宇分")
    assert "✅" in ready.send("改 #1 分 全部")
    assert shares(ready) == dict.fromkeys(FOUR, 2500)
    with ready.db() as conn:
        ctx = Ctx(group_id=GROUP, event_id="X", user_id="Uuser1", text="")
        assert members._members(conn, ctx, ["全部"]) == [1, 2, 3, 4]
        assert members._members(conn, ctx, ["全部", "小宇"]) == [1, 2, 3, 4, 6]


def test_liff_form_everyone_is_default_roster(ready):
    post_events(ready.client, [text_event(eid="F1", text=f"📝 記帳：晚餐 1200 TWD｜付：小宇｜分：全部｜日期：{TODAY}")])
    ready.drain()
    assert payer(ready) == "小宇" and shares(ready) == dict.fromkeys(FOUR, 30000)
    post_events(ready.client, [text_event(
        eid="F2", text=f"📝 記帳：午餐 500 TWD｜付：Remus｜分：Remus、阿明、小王、阿傑、小宇｜日期：{TODAY}")])
    ready.drain()
    assert shares(ready, 2) == dict.fromkeys(FOUR | {"小宇"}, 10000)                   # 表單勾了第五人：五人


def test_liff_edit_everyone_is_default_roster(ready):
    ready.send("飲料 100 TWD 我跟小宇分")
    text = f"✏️ 修改 #1：飲料 100.00 TWD｜付：Remus｜分：全部｜日期：{TODAY}｜旅程碼 {ready.tr}"
    post_events(ready.client, [text_event(eid="F1", text=text)])
    ready.drain()
    assert shares(ready) == dict.fromkeys(FOUR, 2500)


def test_liff_form_everyone_needs_confirmed_roster(ready):
    sql(ready, "UPDATE groups SET roster_ready=0")
    post_events(ready.client, [text_event(eid="F1", text=f"📝 記帳：晚餐 1200 TWD｜付：Remus｜分：全部｜日期：{TODAY}")])
    ready.drain()
    assert count(ready) == 0 and members.ROSTER_GATE in ready.line.texts()[-1]


# ---- 卡片：人數門檻用啟用成員、「是不是全部」用預設名單 ----

def test_card_group_size_and_everyone(ready):
    def item(ids):
        return NewExpense(payer_member_id=1, participant_ids=ids, amount_minor=40000, currency="TWD",
                          occurred_on=TODAY, source="text", source_item_index=0)
    with ready.db() as conn:
        roster = Roster(conn, GROUP)
        card = _card(roster, 1, item([1, 2, 3, 4]), [])
        assert card["group_size"] == 5 and card["everyone"] is True
        assert _card(roster, 1, item([1, 2, 3, 4, 6]), [])["everyone"] is False
        assert _card(roster, 1, item([1, 2, 3]), [])["everyone"] is False
        # 交易內重讀的兩份（commit_text）：各用各的
        fresh = _card(roster, 1, item([1, 2, 3, 4]), [], active={1, 2, 3, 4, 6, 7}, default={1, 2, 3, 4})
        assert fresh["group_size"] == 6 and fresh["everyone"] is True
        assert common.compact_info(conn, GROUP, [1, 2, 3, 4]) == {"group_size": 5, "everyone": True}
        assert common.compact_info(conn, GROUP, [1, 2, 3, 4, 6]) == {"group_size": 5, "everyone": False}


def test_compact_card_flex_on(bot, fake_line):
    """5 位算進全部分＋小宇＝6 位啟用成員 → 精簡卡（門檻看啟用成員）；五個人分＝全部，不另外列名字。"""
    bot.setup_roster()
    bot.add_virtual("奶奶", caretaker="Remus")
    bot.add_virtual("小宇", caretaker="Remus", in_default=False)
    sql(bot, "UPDATE group_settings SET expected_members=5")
    bot.send("晚餐 500 全部分")
    assert shares(bot) == dict.fromkeys(FOUR | {"奶奶"}, 10000)
    body = texts(fake_line.replies[-1]["messages"][0])
    assert any(t.startswith("5 人平分") for t in body) and not any(t.startswith("分：") for t in body)
    bot.send("午餐 600 Remus 阿明 小王 阿傑 奶奶 小宇 分")
    body = texts(fake_line.replies[-1]["messages"][0])
    assert any(t.startswith("6 人平分") for t in body) and any(t.startswith("分：") and "小宇" in t for t in body)


def test_asks_everyone_label_uses_default_roster(ready):
    from app.entries.asks import _split_text
    with ready.db() as conn:
        roster = Roster(conn, GROUP)
        assert _split_text(roster, 1, [1, 2, 3, 4])[1] == "分攤：全部 4 人"
        assert _split_text(roster, 1, [1, 2, 3, 4, 6])[1] == "分攤：Remus、阿明、小王、阿傑、小宇"


# ---- max_split ----

@pytest.mark.parametrize("people, extra, want", [(2, 0, 4), (2, 1, 4), (4, 0, 4), (4, 1, 5), (5, 0, 5), (11, 3, 12),
                                                 (12, 0, 12), (12, 4, 12)])
def test_split_limit_formula(people, extra, want):
    assert group_conf.split_limit(people, extra) == want


def test_max_split_counts_named_only_members(ready, settings):
    with ready.db() as conn:
        assert group_conf.extra_split(conn, GROUP) == 1
        assert group_conf.max_split(conn, settings, GROUP) == 5
        assert group_conf.load(conn, GROUP, settings).max_split == 5
        assert Roster(conn, GROUP).max_split(settings) == 5
        assert group_conf.apply(settings, group_conf.load(conn, GROUP, settings)).max_split == 5
    ready.add_virtual("小安", in_default=False, active=False)              # 停用的不算
    with ready.db() as conn:
        assert group_conf.max_split(conn, settings, GROUP) == 5


def test_max_split_blocks_above_limit(bot):
    """4 人設定、沒有只在指定時才算的人 → 上限 4；兩位都是預設名單外的人各 +1。"""
    bot.setup_roster()
    bot.add_virtual("小宇", in_default=False)
    bot.add_virtual("小安", in_default=False)
    assert bot.send("午餐 600 Remus 阿明 小王 阿傑 小宇 小安 分").startswith("✅ #1")        # 4＋2＝6
    sql(bot, "UPDATE members SET active=0 WHERE nickname='小安'")
    out = bot.send("午餐 600 Remus 阿明 小王 阿傑 小宇 小安 分")
    assert count(bot) == 1 and "小安" in out
    sql(bot, "UPDATE members SET in_default=1 WHERE nickname='小宇'")        # 5 人都在預設名單、設定還是 4 → 上限 4
    assert "每筆最多 4 人" in bot.send("午餐 500 Remus 阿明 小王 阿傑 小宇 分") and count(bot) == 1


def test_max_split_updates_within_one_event(ready, settings):
    """同一個事件（同一個交易）裡名單與人數設定變了，接著的改帳用的是當下資料庫的上限，不是事件開始時載入的。"""
    ready.send("飲料 100 我跟阿明分")
    sql(ready, "UPDATE members SET active=0 WHERE nickname='小宇'")
    db = ready.client.app_state.db
    gs = group_conf.for_group(db, settings, GROUP)                          # 事件開始時的設定：4 人、上限 4
    assert gs.max_split == 4
    ctx = Ctx(group_id=GROUP, event_id="C101", user_id=ADMIN, text="", event_at="2023-11-14T22:13:20Z")
    with db.write() as conn:
        reply = command_lines.run_lines(conn, gs, ctx, ["成員啟用 小宇", "改 #1 分 Remus 阿明 小王 阿傑 小宇"])
    assert "找不到" not in reply.texts[0] and "每筆限" not in reply.texts[0], reply.texts
    assert shares(ready) == dict.fromkeys(FOUR | {"小宇"}, 2000)
    # 人數設定在同一個交易裡改成 6：接著的「全部」六個人也寫得進去
    ready.add_virtual("奶奶")
    ready.add_virtual("爺爺")
    with db.write() as conn:
        fixed = members.fix_roster(conn, gs, ctx, 6)
        assert "每筆最多 7 人分" in fixed.texts[0]                          # 6 人設定＋小宇
        reply = command_lines.run_lines(conn, gs, ctx, ["改 #1 分 全部"])
    assert expected(ready) == 6 and flag(ready) == 1, reply.texts
    assert set(shares(ready)) == FOUR | {"奶奶", "爺爺"} and sum(shares(ready).values()) == 10000


@pytest.fixture
def stale(monkeypatch):
    """事件開始時載入的 settings.max_split 是舊值（故意放 1）：記帳／改帳的路都要讀當下資料庫的上限，不能讀它。"""
    real = group_conf.apply
    monkeypatch.setattr(group_conf, "apply", lambda s, conf: dataclasses.replace(real(s, conf), max_split=1))


def test_liff_write_paths_ignore_stale_settings_max_split(ready, stale, fake_extractor):
    five = dict.fromkeys(FOUR | {"小宇"}, 10000)
    assert ready.send("晚餐 500 Remus 阿明 小王 阿傑 小宇 分").startswith("✅ #1")            # 規則路徑
    assert shares(ready, 1) == five
    fake_extractor.text_results = [intent(amount="500", participants=["m1", "m2", "m3", "m4", "m6"])]
    assert ready.send("晚餐 500 全部加小宇").startswith("✅ #2")                              # 模型路徑
    assert shares(ready, 2) == five
    item = {"description": "午餐", "amount": "480", "payer": None, "participants": None, "exclude": []}
    fake_extractor.text_results = [{**intent("expense"), "items": [item, {**item, "description": "酒", "amount": "300"}]}]
    assert ready.send("午餐480 酒300", user="Uming").startswith("🧾 一次記 2 筆")              # 多筆
    assert "要誰分" not in ready.line.texts()[-1]
    tap(ready, quick(ready)["全部記下（2 筆）"], user="Uming")
    assert shares(ready, 3) == dict.fromkeys(FOUR, 12000) and shares(ready, 4) == dict.fromkeys(FOUR, 7500)
    assert _quote_image(ready, fake_extractor, result(receipt(total="400", currency="TWD"))).startswith("✅ #5")   # 圖片
    assert shares(ready, 5) == dict.fromkeys(FOUR, 10000)
    post_events(ready.client, [text_event(eid="F1", text=f"📝 記帳：晚餐 1200 TWD｜付：Remus｜分：全部｜日期：{TODAY}")])
    ready.drain()                                                                           # 表單訊息
    assert shares(ready, 6) == dict.fromkeys(FOUR, 30000)
    text = f"✏️ 修改 #6：晚餐 1200.00 TWD｜付：Remus｜分：Remus、阿明、小王｜日期：{TODAY}｜旅程碼 {ready.tr}"
    post_events(ready.client, [text_event(eid="F2", text=text)])
    ready.drain()                                                                           # 修改表單
    assert shares(ready, 6) == {"Remus": 40000, "阿明": 40000, "小王": 40000}
    assert "✅" in ready.send("改 #6 分 全部")                                               # 固定指令
    assert shares(ready, 6) == dict.fromkeys(FOUR, 30000)


def test_setup_members_line_shows_live_limit(ready, settings):
    from app import setup
    event(ready)
    with ready.db() as conn:
        conf = group_conf.load(conn, GROUP, settings)
        done, _ = setup.apply_members(conn, settings, CTX, conf, 6)
        assert done.startswith("✅ 人數：6 人（每筆最多 7 人分）")
        assert setup.view_of(conn, group_conf.load(conn, GROUP, settings))["max_split"] == 7


# ---- 名單變動表（members.roster_changed）----

def change(bot, settings, mutate: list[str], ready: bool, people: int | None = None):
    """照 mutate 改成員列，跑名單變動表；回 (RosterChange, 這次寫的 audit action)。"""
    event(bot)
    with bot.db() as conn:
        conn.execute("UPDATE groups SET roster_ready=?", (int(ready),))
        if people is not None:
            conn.execute("UPDATE group_settings SET expected_members=?", (people,))
        before = members.roster_sets(conn, GROUP)
        for statement in mutate:
            conn.execute(statement)
        out = members.roster_changed(conn, settings, CTX, before, members.roster_sets(conn, GROUP))
        conn.commit()
    audits = bot.rows("SELECT action, before_json, after_json FROM audit_log WHERE source_event_id='T' ORDER BY id")
    return out, [(a["action"], json.loads(a["before_json"] or "null"), json.loads(a["after_json"])) for a in audits]


IN = "UPDATE members SET in_default=1 WHERE nickname='{}'"
OUT = "UPDATE members SET in_default=0 WHERE nickname='{}'"


@pytest.fixture
def five(bot):
    """4 位真人已確認＋奶奶（代加入，先放在預設名單外）。"""
    bot.setup_roster()
    bot.add_virtual("奶奶", caretaker="阿明", in_default=False)
    return bot


def test_table_more_confirmed(five, settings):
    out, audits = change(five, settings, [IN.format("奶奶")], ready=True)
    assert (out.kind, out.confirmed, out.expected, out.count, out.auto) == ("more", True, 5, 5, None)
    assert out.lines == ["之後「全部分」是這 5 人：Remus、阿明、小王、阿傑、奶奶"]
    assert expected(five) == 5 and flag(five) == 1
    assert audits == [("setting", {"expected_members": 4}, {"expected_members": 5}),
                      ("roster", None, {"members": [1, 2, 3, 4, 6]})]
    assert "✅ #1" in five.send("晚餐 500 全部分") and shares(five) == dict.fromkeys(FOUR | {"奶奶"}, 10000)


def test_table_more_unconfirmed_auto_confirms_when_count_matches(five, settings):
    out, audits = change(five, settings, [IN.format("奶奶")], ready=False, people=5)
    assert (out.kind, out.confirmed, out.expected, out.count) == ("more", True, 5, 5) and out.lines == []
    assert [r["nickname"] for r in out.auto] == ["Remus", "阿明", "小王", "阿傑", "奶奶"]
    assert expected(five) == 5 and flag(five) == 1
    assert audits == [("roster", None, {"members": [1, 2, 3, 4, 6], "auto": True})]


def test_table_more_unconfirmed_no_match(five, settings):
    out, audits = change(five, settings, [IN.format("奶奶")], ready=False)
    assert (out.kind, out.confirmed, out.expected, out.count, out.auto, out.lines) == ("more", False, 4, 5, None, [])
    assert expected(five) == 4 and flag(five) == 0 and audits == []


def test_table_fewer_confirmed(five, settings):
    out, audits = change(five, settings, [OUT.format("阿傑")], ready=True)
    assert (out.kind, out.confirmed, out.expected, out.count) == ("fewer", True, 3, 3)
    assert out.lines == ["之後「全部分」是這 3 人：Remus、阿明、小王"]
    assert expected(five) == 3 and flag(five) == 1
    assert [a[0] for a in audits] == ["setting", "roster"] and audits[1][2] == {"members": [1, 2, 3]}


@pytest.mark.parametrize("people, confirmed", [(3, True), (4, False)])
def test_table_fewer_unconfirmed(five, settings, people, confirmed):
    out, audits = change(five, settings, [OUT.format("阿傑")], ready=False, people=people)
    assert (out.kind, out.confirmed, out.expected, out.count, out.lines) == ("fewer", confirmed, people, 3, [])
    assert expected(five) == people and flag(five) == int(confirmed)
    assert [a[0] for a in audits] == (["roster"] if confirmed else [])


@pytest.mark.parametrize("was_ready", [True, False])
def test_table_down_to_one(five, settings, was_ready):
    out, audits = change(five, settings, [OUT.format("阿明"), OUT.format("小王"), OUT.format("阿傑")], ready=was_ready)
    assert (out.kind, out.confirmed, out.expected, out.count) == ("low", False, 4, 1)
    assert out.lines == ["現在只有Remus一個人算進全部分。阿明、小王、阿傑仍然可以付錢、分指定的帳。"]
    assert expected(five) == 4 and flag(five) == 0 and audits == []          # 人數設定不動（最低是 2）、一定未確認


@pytest.mark.parametrize("was_ready", [True, False])
def test_table_down_to_zero(five, settings, was_ready):
    out, audits = change(five, settings, ["UPDATE members SET in_default=0"], ready=was_ready)
    assert (out.kind, out.confirmed, out.expected, out.count) == ("low", False, 4, 0)
    assert out.lines == ["現在沒有人算進全部分。大家照樣可以付錢、分指定的帳。"]
    assert expected(five) == 4 and flag(five) == 0 and audits == []


def test_table_low_line_variants(bot, settings):
    """剩 1 人：被停用（不在名單上了）的人不點名；整個名單只剩一個人就只講第一句。"""
    bot.setup_roster((("Uuser1", "阿明"),), confirm=False)
    bot.add_virtual("奶奶", caretaker="阿明")
    out, _ = change(bot, settings, [OUT.format("奶奶")], ready=True, people=2)        # 規格的例句
    assert out.lines == ["現在只有阿明一個人算進全部分。奶奶仍然可以付錢、分指定的帳。"] and flag(bot) == 0
    sql(bot, IN.format("奶奶"))
    out, _ = change(bot, settings, ["UPDATE members SET active=0 WHERE nickname='奶奶'"], ready=True)
    assert out.lines == ["現在只有阿明一個人算進全部分。"]
    bot.add_virtual("小宇", in_default=False)
    sql(bot, "UPDATE members SET active=1 WHERE nickname='奶奶'")
    out, _ = change(bot, settings, ["UPDATE members SET active=0 WHERE nickname='奶奶'"], ready=False)
    assert out.lines == ["現在只有阿明一個人算進全部分。其他人仍然可以付錢、分指定的帳。"]


@pytest.mark.parametrize("was_ready", [True, False])
def test_table_same_count_different_people(five, settings, was_ready):
    out, audits = change(five, settings, [OUT.format("阿傑"), IN.format("奶奶")], ready=was_ready)
    assert (out.kind, out.confirmed, out.expected, out.count, out.auto) == ("same", was_ready, 4, 4, None)
    assert out.lines == ["之後「全部分」是這 4 人：Remus、阿明、小王、奶奶"]
    assert expected(five) == 4 and flag(five) == int(was_ready) and audits == []


@pytest.mark.parametrize("was_ready", [True, False])
@pytest.mark.parametrize("statement", ["UPDATE members SET active=0 WHERE nickname='奶奶'",
                                       "INSERT INTO members (group_id, line_user_id, display_name, nickname, "
                                       "nickname_norm, registered, active, kind, in_default) "
                                       f"VALUES ('{GROUP}', 'virtual:x', '', '小宇', '小宇', 1, 1, 'virtual', 0)"])
def test_table_only_named_only_members_touched(five, settings, was_ready, statement):
    out, audits = change(five, settings, [statement], ready=was_ready)
    assert (out.kind, out.confirmed, out.expected, out.count, out.lines) == ("same", was_ready, 4, 4, [])
    assert expected(five) == 4 and flag(five) == int(was_ready) and audits == []


def test_table_back_from_one_auto_confirms(bot, settings):
    """從 1 人加回來：走「變多」的未確認欄，對上人數設定就自動確認。"""
    bot.setup_roster((("Uuser1", "阿明"),), confirm=False)
    bot.add_virtual("奶奶", caretaker="阿明", in_default=False)
    out, audits = change(bot, settings, [IN.format("奶奶")], ready=False, people=2)
    assert (out.kind, out.confirmed, out.count) == ("more", True, 2) and flag(bot) == 1
    assert [a[0] for a in audits] == ["roster"]


def test_table_never_confirms_above_twelve(bot, settings):
    """保險：呼叫端沒擋、名單已確認卻變成 13 人 → 撤銷確認，人數設定不寫成 13。"""
    tap_ = Tapper(bot)
    twelve(bot, tap_)
    v = bot.add_virtual("小宇", in_default=False, group=NEW)
    event(bot)
    with bot.db() as conn:
        before = members.roster_sets(conn, NEW)
        conn.execute("UPDATE members SET in_default=1 WHERE member_id=?", (v,))
        out = members.roster_changed(conn, settings, dataclasses.replace(CTX, group_id=NEW), before,
                                     members.roster_sets(conn, NEW))
        conn.commit()
    assert (out.kind, out.confirmed, out.expected, out.count) == ("more", False, 12, 13)
    assert expected(bot, NEW) == 12 and flag(bot, NEW) == 0


# ---- 預設名單 0 人或 1 人 ----

@pytest.mark.parametrize("left", [0, 1])
def test_low_default_roster_blocks_everyone_but_named_entries_work(five, settings, fake_extractor, left):
    keep = "''" if left == 0 else "'Remus'"
    change(five, settings, [f"UPDATE members SET in_default=0 WHERE nickname<>{keep}"], ready=True)
    assert flag(five) == 0
    assert five.send("晚餐 400 全部分").startswith(members.ROSTER_GATE) and count(five) == 0
    fake_extractor.text_results = [intent(amount="400")]
    assert members.ROSTER_GATE in five.send("晚餐 400 大家一起") and count(five) == 0
    assert "名單已確認" not in five.send("名單確認", user=ADMIN) and flag(five) == 0       # 0／1 人確認不了
    tap(five, f"cmd=roster_fix&n={max(left, 2)}&tr={five.tr}", user=ADMIN)
    assert flag(five) == 0 and expected(five) == 4
    assert five.send("晚餐 400 阿明付 阿明 小王 奶奶 Remus 分").startswith("✅ #1")       # 明寫的名單照常能記
    assert payer(five) == "阿明" and shares(five) == dict.fromkeys({"Remus", "阿明", "小王", "奶奶"}, 10000)
    fake_extractor.text_results = [intent(amount="300", participants=["m1", "m2", "m3"])]
    assert five.send("午餐 300 我跟阿明小王分").startswith("✅ #2")
    assert shares(five, 2) == {"Remus": 10000, "阿明": 10000, "小王": 10000}             # 不會被當成「全部」


# ---- 管理員停用／啟用 ----

def test_toggle_named_only_member_keeps_confirmation(ready):
    out = ready.send("成員停用 小宇", user=ADMIN)
    assert out.startswith("✅ 已停用 小宇；舊帳不變。") and "「全部分」的名單不變" in out
    assert flag(ready) == 1 and expected(ready) == 4
    assert ready.rows("SELECT active FROM members WHERE nickname='小宇'")[0][0] == 0
    out = ready.send("成員啟用 小宇", user=ADMIN)
    assert out.startswith("✅ 已啟用 小宇") and flag(ready) == 1 and expected(ready) == 4
    assert ready.send("晚餐 400 全部分").startswith("✅ #1") and shares(ready) == dict.fromkeys(FOUR, 10000)
    actions = [r[0] for r in ready.rows("SELECT action FROM audit_log WHERE action IN ('roster', 'setting', 'member') "
                                        "ORDER BY id")][-2:]
    assert actions == ["member", "member"]                                    # 只記成員異動，沒有 roster／setting


def test_toggle_named_only_member_when_unconfirmed_stays_unconfirmed(ready):
    sql(ready, "UPDATE groups SET roster_ready=0")
    ready.send("成員停用 小宇", user=ADMIN)
    assert flag(ready) == 0 and expected(ready) == 4                           # 人數沒變：都不動（不自動確認）


def test_toggle_default_member_still_revokes(ready):
    out = ready.send("成員停用 阿傑", user=ADMIN)
    assert flag(ready) == 0 and "目前 3 人，人數設定 4 人" in out
    out = ready.send("成員啟用 阿傑", user=ADMIN)                              # 人數對上：照舊自動確認
    assert flag(ready) == 1 and "名單已自動確認：Remus、阿明、小王、阿傑" in out
    assert "由這 4 人平分" in out


def test_enable_blocked_when_it_would_exceed_twelve(bot):
    tap_ = Tapper(bot)
    twelve(bot, tap_)
    bot.send(f"成員停用 {NAMES[11]}", user=ADMIN, group=NEW)                   # 12 → 11
    bot.add_virtual("小宇", in_default=False, group=NEW)                       # 啟用成員 12（預設名單 11）
    out = bot.send(f"成員啟用 {NAMES[11]}", user=ADMIN, group=NEW)
    assert "最多 12 人" in out and "請先停用沒同行的人" in out
    assert bot.rows("SELECT active FROM members WHERE nickname=?", (NAMES[11],))[0][0] == 0
    with bot.db() as conn:
        assert ledger.active_count(conn, NEW) == 12
    bot.send("成員停用 小宇", user=ADMIN, group=NEW)                           # 停用不增加人數：不受限
    out = bot.send(f"成員啟用 {NAMES[11]}", user=ADMIN, group=NEW)             # 騰出位置就能啟用
    assert out.startswith(f"✅ 已啟用 {NAMES[11]}") and flag(bot, NEW) == 1


def test_thirteenth_real_member_joins_roster_cannot_confirm(bot):
    """真人自己加入不擋；但啟用成員超過 12 人的期間名單不能確認——預設名單沒超過 12 人也一樣。"""
    tap_ = Tapper(bot)
    twelve(bot, tap_, 11)
    bot.add_virtual("小宇", in_default=False, group=NEW)                       # 啟用 12、預設名單 11、設定 12
    out = bot.send(f"我是 {NAMES[11]}", user=UIDS[11], group=NEW)              # 第 13 位（真人）：照舊能加入
    assert out.startswith(f"✅ 已登記：{NAMES[11]}（目前 12／12 人）") and "超過 12 人上限" in out
    assert "名單已自動確認" not in out and flag(bot, NEW) == 0                 # 人數對上了也不自動確認
    out = bot.send("名單確認", user=ADMIN, group=NEW)
    assert "名單上有 13 人（12 人算進全部分、1 人只在指定時才算）" in out and "最多 12 人" in out
    assert flag(bot, NEW) == 0
    tr = bot.rows("SELECT trip_ref FROM groups WHERE group_id=?", (NEW,))[0][0]
    assert "名單上有 13 人" in tap_(f"cmd=roster_fix&n=12&tr={tr}")
    assert flag(bot, NEW) == 0
    assert "名單尚未確認" in bot.send("晚餐 1200 全部分", user=UIDS[1], group=NEW)
    assert quick(bot) == {}                                                    # 全部分被擋：不給確認按鈕
    bot.send("成員停用 小宇", user=ADMIN, group=NEW)
    assert "名單已確認" in bot.send("名單確認", user=ADMIN, group=NEW) and flag(bot, NEW) == 1


def test_thirteen_default_members_cannot_confirm(bot):
    tap_ = Tapper(bot)
    twelve(bot, tap_, 13)
    assert flag(bot, NEW) == 0
    out = bot.send("名單確認", user=ADMIN, group=NEW)
    assert "目前 13 人，人數設定是 12 人" in out and "最多 12 人" in out and flag(bot, NEW) == 0


# ---- register()：新登記把 in_default 設回 1 ----

def test_register_resets_in_default(bot):
    bot.setup_roster()
    sql(bot, "UPDATE members SET in_default=0 WHERE nickname='阿傑'")
    bot.send("我是 傑哥", user="Ujie")                                         # 改名不是新登記：不動
    assert bot.rows("SELECT in_default FROM members WHERE line_user_id='Ujie'")[0][0] == 0
    sql(bot, "UPDATE members SET registered=0, active=0 WHERE line_user_id='Ujie'")   # 結束這趟後的樣子
    out = bot.send("我是 傑哥", user="Ujie")
    assert out.startswith("✅ 已登記：傑哥（目前 4／4 人）")
    assert tuple(bot.rows("SELECT registered, active, in_default FROM members WHERE line_user_id='Ujie'")[0]) == (1, 1, 1)


def test_register_counts_default_roster(ready):
    out = ready.send("我是 新人", user="Unew")
    assert out.startswith("✅ 已登記：新人（目前 5／4 人）") and "改成 5 人並確認名單" in out      # 不是 6
    tap(ready, f"cmd=roster_fix&n=5&tr={ready.tr}", user=ADMIN)
    assert flag(ready) == 1 and expected(ready) == 5
    assert ready.send("晚餐 500 全部分").startswith("✅ #1")
    assert shares(ready) == dict.fromkeys(FOUR | {"新人"}, 10000)


def test_setup_member_count_checks_default_roster(ready, settings):
    from app import setup
    import importlib
    liff_setup = importlib.import_module("app.commands.liff_setup")
    event(ready)
    with ready.db() as conn:
        conf = group_conf.load(conn, GROUP, settings)
        _, confirmed = setup.apply_members(conn, settings, CTX, conf, 4)       # 4＝預設名單人數：不撤銷確認
        assert confirmed is None and ledger.roster_ready(conn, GROUP)
        conn.execute("UPDATE groups SET roster_ready=0")
        _, confirmed = setup.apply_members(conn, settings, CTX, conf, 4)
        assert [r["nickname"] for r in confirmed] == ["Remus", "阿明", "小王", "阿傑"]   # 對上預設名單 → 自動確認
        conn.commit()
    data = liff_setup.setup_data(ready.client.app_state.db, settings, GROUP, ADMIN)
    assert data["rules"]["registered"] == 4


def test_setup_buttons_and_liff_setup_message_count_default_roster(ready, settings):
    """人數設成 4：預設名單就是 4 人（啟用成員 5 人）→ 可以設、名單不用重新確認。"""
    from app import liff
    sql(ready, "UPDATE group_settings SET expected_members=5")
    out = tap(ready, "cmd=setup&step=members&v=4", user=ADMIN)
    assert expected(ready) == 4 and flag(ready) == 1 and "需重新確認" not in out and "不能設成" not in out
    sql(ready, "UPDATE group_settings SET expected_members=5")
    code = liff.group_code(settings, GROUP)
    post_events(ready.client, [text_event(eid="S1", text=f"⚙️ 設定：人數 4｜群組碼 {code}", user=ADMIN)])
    ready.drain()
    out = ready.line.texts()[-1]
    assert expected(ready) == 4 and flag(ready) == 1 and "需重新確認" not in out and "不能設成" not in out
    event(ready)
    with ready.db() as conn:                                                  # 4≠原設定 5，但＝預設名單 → 不撤銷
        sql_conf = dataclasses.replace(group_conf.load(conn, GROUP, settings), expected_members=5)
        from app import setup
        done, confirmed = setup.apply_members(conn, settings, CTX, sql_conf, 4)
        assert confirmed is None and "需重新確認" not in done and ledger.roster_ready(conn, GROUP)


def test_confirm_roster_compares_default_roster(ready):
    sql(ready, "UPDATE groups SET roster_ready=0")
    out = ready.send("名單確認", user=ADMIN)
    assert "名單已確認：Remus、阿明、小王、阿傑" in out and "由這 4 人平分" in out and flag(ready) == 1


# ---- 文案：名單卡、加入卡 ----

def test_members_list_title_and_named_only_section(ready):
    ready.add_virtual("小安", in_default=False, active=False)
    ready.send("別名 宇宙", user="Uuser1")
    out = ready.send("成員")
    assert out.splitlines()[0] == "👥 成員（全部分 4 人／設定 4 人，名單已確認）"
    assert out.splitlines()[1:5] == ["1. Remus（別名：宇宙）", "2. 阿明", "3. 小王", "4. 阿傑"]
    assert out.splitlines()[5] == "只在指定時才算：小宇（Remus負責）、小安（沒有人負責）（停用）"   # VM-05：負責人標示


def test_members_list_without_named_only_members(bot):
    bot.setup_roster()
    out = bot.send("成員")
    assert out.splitlines()[0] == "👥 成員（全部分 4 人／設定 4 人，名單已確認）" and "只在指定時才算" not in out


def test_members_list_flex_on(ready, fake_line):
    ready.send("成員")
    body = texts(fake_line.replies[-1]["messages"][0])
    assert body[0] == "👥 成員（全部分 4 人／設定 4 人，名單已確認）"
    assert [t for t in body if t[:2] in ("1.", "2.", "3.", "4.", "5.")] == ["1. Remus", "2. 阿明", "3. 小王", "4. 阿傑"]
    assert "只在指定時才算" in body and "小宇（Remus負責）" in body       # VM-05：另一段、每人一列（可以點）


def test_join_view_progress_line():
    line = onboarding.join_view(["A", "B", "C", "D"], 6, False, False)[1][1]
    assert line == "已加入 4／6 人，還差 2 人：A、B、C、D"
    assert onboarding.join_view(["A", "B"], 2, True, False)[1][1] == "已加入 2／2 人：A、B"
    assert onboarding.join_view(["A", "B", "C"], 2, False, False)[1][1] == "已加入 3／2 人：A、B、C"
    assert onboarding.join_view(["A"], None, False, False)[1][1] == "已加入 1 人：A"
    assert onboarding.join_view([], 4, False, False)[1][1] == "還沒有人加入（0／4）"
    over = onboarding.join_view(["A", "B"], 4, False, True, over=True)
    assert "・超過 12 人上限：請管理員停用不一起分帳的成員" in over[1] and len(over[2]) == 2      # 不給名單按鈕（加入＋〔👪〕）


def test_join_card_counts_default_roster(ready):
    sql(ready, "UPDATE groups SET roster_ready=0")
    sql(ready, "UPDATE group_settings SET expected_members=6")
    out = ready.send("加入", user="Uuser1")
    assert "已加入 4／6 人，還差 2 人：Remus、阿明、小王、阿傑" in out
    assert "只在指定時才算：小宇（Remus負責）" in out                     # VM-05（ISS-0003 第 4 點）：另列一行、不算進度


def test_join_card_flex_on(ready, fake_line):
    sql(ready, "UPDATE groups SET roster_ready=0")
    sql(ready, "UPDATE group_settings SET expected_members=6")
    ready.send("加入", user="Uuser1")
    assert "已加入 4／6 人，還差 2 人：Remus、阿明、小王、阿傑" in texts(fake_line.replies[-1]["messages"][0])


def test_add_guide_and_roster_gate_count_default_roster(ready):
    assert "全部分 4 人，人數設定 4 人，名單已確認" in ready.send("加人")      # VM-05（ISS-0003 第 1 點）
    sql(ready, "UPDATE groups SET roster_ready=0")
    ready.send("晚餐 400 全部分")
    assert list(quick(ready)) == ["✅ 確認名單"]                                # 4＝設定：確認，不是「人數改成 5」


# ---- 真模型回歸的 seed ----

def _seed(seed: dict):
    async def go():
        with tempfile.TemporaryDirectory() as tmp:
            env = rr.Env(Path(tmp), rr.Config(offline=True), None)
            try:
                await env.seed(seed)
                with env.db.read() as conn:
                    return (conn.execute("SELECT expected_members FROM group_settings").fetchone()[0],
                            conn.execute("SELECT roster_ready FROM groups").fetchone()[0],
                            group_conf.max_split(conn, env.settings, rr.GROUP),
                            len(ledger.default_ids(conn, rr.GROUP)))
            finally:
                await env.aclose()
    return asyncio.run(go())


def test_regress_seed_counts_cared_members():
    cared = [{"name": "奶奶", "by": "帥哥馬克"}, {"name": "外婆", "by": "Remus"}, {"name": "阿公", "by": "Remus"},
             {"name": "小宇", "by": "Remus", "in_all": False}]
    assert _seed({"cared": cared}) == (5, 1, 6, 5)                             # 2 真人＋3 位算進全部分；小宇只加上限
    assert _seed({"cared": cared, "roster_confirmed": False}) == (5, 0, 6, 5)  # 照舊未確認
    assert _seed({"cared": cared[3:]}) == (2, 1, 4, 2)
    assert _seed({}) == (2, 1, 4, 2)


def test_regress_observe_all_means_default_roster():
    """回歸腳本比對 participants "all" 用的名單＝預設名單（不含只在指定時才算的人）。"""
    async def go():
        with tempfile.TemporaryDirectory() as tmp:
            env = rr.Env(Path(tmp), rr.Config(offline=True), None)
            try:
                await env.seed({"cared": [{"name": "奶奶", "by": "Remus"}, {"name": "小宇", "by": "Remus",
                                                                           "in_all": False}]})
                return rr.observe(env.db, "none", [])["active"]
            finally:
                await env.aclose()
    assert asyncio.run(go()) == sorted(["Remus", "帥哥馬克", "奶奶"])
