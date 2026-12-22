"""MP-04 記帳網頁填「不只一人付」：訊息格式（Python＝JS）、伺服器全部重驗、一位付款人一筆同一個交易、
網頁的每人負擔＝寫進資料庫的各筆加總、畫面行為（tests/js_page.js 用最小假畫面跑整頁 add.html＋add.js）。"""

from __future__ import annotations

import json
import subprocess

import pytest

from app import ledger, liff
from app.commands import liff_form
from app.context import Ctx, JobClosed
from app.liff import EditEntry, FormatError, FormEntry, format_edit, format_message, parse_edit, parse_message
from tests.conftest import GROUP, post_events, text_event
from tests.test_liff import JS, TODAY, api, expenses, form, make_app, settings, verifier  # noqa: F401
from tests.test_liff_split import _deactivate, shares_by_name
from tests.test_split_preview import CASES, base, edit, js, js_many, needs_node

MULTI = CASES["multi"]
PAGE = JS.parent.parent.parent.parent / "tests" / "js_page.js"


def msg(pay="Remus 2000、阿明 1000", split="Remus、阿明、小王", total="3000 TWD", day=TODAY) -> str:
    return f"📝 記帳：晚餐 {total}｜付：{pay}｜分：{split}｜日期：{day}"


def paid(bot) -> list[tuple]:
    return [tuple(r) for r in bot.rows("SELECT m.nickname, e.amount_minor FROM expenses e JOIN members m "
                                       "ON m.member_id=e.payer_member_id ORDER BY e.seq_no")]


# ---- 訊息格式 ----

ENTRY = FormEntry("3000", "TWD", "", ("小美", "阿明 x2"), "2026-12-08", "晚餐", ("小美 2000", "阿明 1000"))
TEXT = "📝 記帳：晚餐 3000 TWD｜付：小美 2000、阿明 1000｜分：小美、阿明 x2｜日期：2026-12-08"


def test_format_round_trip_and_single_unchanged():
    assert format_message(ENTRY) == TEXT and parse_message(TEXT) == ENTRY
    one = "📝 記帳：晚餐 3000 TWD｜付：小美｜分：小美、阿明｜日期：2026-12-08"
    e = parse_message(one)
    assert (e.payer, e.payers) == ("小美", ()) and format_message(e) == one


@needs_node
def test_js_message_matches_python():
    case = {"description": "晚餐", "amount": "3000", "currency": "TWD", "payer": "小美", "splitters": ["小美", "阿明 x2"],
            "date": "2026-12-08"}
    assert js("buildMessage", {**case, "payers": ["小美 2000", "阿明 1000"]})["ok"] == format_message(ENTRY)
    assert js("buildMessage", {**case, "payers": None})["ok"] == TEXT.replace("小美 2000、阿明 1000", "小美")
    for payers in (["小美 2000"], ["小美 2000", "阿：明 1000"], ["小美 2000", ""]):
        assert "error" in js("buildMessage", {**case, "payers": payers}), payers
        with pytest.raises(FormatError):
            format_message(FormEntry("3000", "TWD", "", ("小美",), "2026-12-08", "晚餐", tuple(payers)))


@pytest.mark.parametrize("pay", ["小美 2000、", "、小美 2000", "小美 2000、、阿明 1000"])
def test_parse_refuses_empty_payer(pay):
    with pytest.raises(FormatError):
        parse_message(msg(pay))


def test_edit_message_takes_one_payer_only(bot, fake_line):
    with pytest.raises(FormatError):
        format_edit(EditEntry(1, ENTRY))
    text = TEXT.replace("📝 記帳：", "✏️ 修改 #1：")
    with pytest.raises(FormatError):
        parse_edit(text)
    bot.setup_roster()
    bot.send("晚餐 300 全部分")
    before = dict(expenses(bot)[0])
    form(bot, msg().replace("📝 記帳：", "✏️ 修改 #1：") + f"{liff.TRIP_WORD}{bot.tr}", "F1")
    reply = fake_line.texts()[-1]
    assert "只能填一位付款人" in reply and "&e=1" in reply
    assert [dict(e) for e in expenses(bot)] == [before]


# ---- 記帳：一位付款人一筆 ----

def test_records_one_bill_per_payer(bot, fake_line):
    bot.setup_roster()
    form(bot, msg("Remus 2000、阿明 1000", "Remus、阿明 x2、小王"), "F1")
    rows = expenses(bot)
    assert paid(bot) == [("Remus", 200000), ("阿明", 100000)]
    assert [r["source_item_index"] for r in rows] == [0, 1]
    for k in ("description", "currency", "occurred_on", "source", "source_event_id", "split_spec"):
        assert rows[0][k] == rows[1][k]
    assert (rows[0]["description"], rows[0]["currency"], rows[0]["occurred_on"]) == ("晚餐", "TWD", TODAY)
    assert shares_by_name(bot, 1) == {"Remus": 50000, "阿明": 100000, "小王": 50000}
    assert shares_by_name(bot, 2) == {"Remus": 25000, "阿明": 50000, "小王": 25000}
    reply = "\n".join(fake_line.texts())
    assert "#1" in reply and "#2" in reply


def test_three_payers_flex_on(bot, fake_line):
    bot.setup_roster()
    form(bot, msg("Remus 1000、阿明 1500、小王 500"), "F1")
    card = fake_line.replies[-1]["messages"][0]
    assert len(card["contents"]["contents"]) == 3
    assert paid(bot) == [("Remus", 100000), ("阿明", 150000), ("小王", 50000)]


def test_all_and_virtual_member_can_pay(bot):
    bot.setup_roster()
    bot.add_virtual("奶奶", caretaker="阿明", in_default=False)
    form(bot, msg("奶奶 2000、阿明 1000", "全部"), "F1")
    assert paid(bot) == [("奶奶", 200000), ("阿明", 100000)]
    assert set(shares_by_name(bot, 1)) == {"Remus", "阿明", "小王", "阿傑"}


def test_redelivery_records_once(bot, fake_line):
    bot.setup_roster()
    ev = text_event(eid="F1", text=msg(), user="Uuser1")
    post_events(bot.client, [ev, ev])
    bot.drain()
    post_events(bot.client, [ev])
    bot.drain()
    assert len(expenses(bot)) == 2
    assert len([r for r in fake_line.replies if r["replyToken"] == "rt-F1"]) == 1


def test_already_closed_event_cannot_write_again(bot):
    """同一個事件又跑一次（worker 重跑、超時後才寫完）：寫入交易裡看到事件已結束就停，不靠 webhook 那層去重。"""
    bot.setup_roster()
    form(bot, msg(), "F1")
    state = bot.client.app_state
    ctx = Ctx(group_id=GROUP, event_id="F1", user_id="Uuser1", text=msg())
    item = ledger.NewExpense(payer_member_id=1, participant_ids=[1], amount_minor=100, currency="TWD",
                             occurred_on=TODAY, source="text", source_item_index=5)
    with pytest.raises(JobClosed):
        liff_form._commit_payers(state.db, state.settings, ctx, [item])
    assert len(expenses(bot)) == 2


@pytest.mark.parametrize("pay,split,total,needle", [
    ("Remus 2000、阿明", "Remus、阿明", "3000 TWD", "阿明 沒有寫付多少"),
    ("Remus 2000、阿明 x2", "Remus、阿明", "3000 TWD", "阿明 沒有寫付多少"),
    ("Remus 3000、阿明 0", "Remus、阿明", "3000 TWD", "大於 0"),
    ("Remus 2000、Remus 1000", "Remus、阿明", "3000 TWD", "付款人重複"),
    ("Remus 2000、Nobody 1000", "Remus、阿明", "3000 TWD", "Nobody"),
    ("Remus 2000、阿明 999.99", "Remus、阿明", "3000 TWD", "跟總額"),
    ("Remus 2000、阿明 1000.01", "Remus、阿明", "3000 TWD", "跟總額"),
    ("Remus 1999.5、阿明 1000.5", "Remus、阿明", "3000 JPY", "Remus 付的金額：日圓沒有小數"),
    ("Remus 2000、阿明 999.999", "Remus、阿明", "3000 TWD", "兩位小數"),
    ("Remus 2000、阿明 1000", "Remus 500、阿明", "3000 TWD", "只能平分或照份數分"),
    ("Remus 2000、阿明 1000", "Remus 500、阿明 2500", "3000 TWD", "只能平分或照份數分"),
    ("Remus 2000、阿明 1000", "Remus x21、阿明", "3000 TWD", "1–20"),
    ("Remus 3000", "Remus、阿明", "3000 TWD", "Remus 3000"),
])
def test_server_rechecks_everything(bot, fake_line, pay, split, total, needle):
    bot.setup_roster()
    form(bot, msg(pay, split, total), "F1")
    reply = fake_line.texts()[-1]
    assert needle in reply and "重新填表：https://liff.line.me/" in reply
    assert not expenses(bot)


def test_inactive_payer_refused(bot, fake_line):
    bot.setup_roster()
    _deactivate(bot, "阿明")
    form(bot, msg("Remus 2000、阿明 1000", "Remus、小王"), "F1")
    assert "找不到啟用中的成員「阿明」" in fake_line.texts()[-1] and not expenses(bot)


@pytest.mark.parametrize("fail_at", [1, 2, 3])
def test_failure_midway_leaves_nothing(bot, fake_line, monkeypatch, fail_at):
    """第 n 筆寫入時不過（例：表單送出後成員剛好被停用）→ 前面寫的也收回，回錯誤卡。"""
    bot.setup_roster()
    audits = bot.rows("SELECT COUNT(*) FROM audit_log")[0][0]
    real, calls = ledger.create_expense, []

    def flaky(*a, **kw):
        calls.append(1)
        if len(calls) == fail_at:
            raise ledger.LedgerError("付款人剛被停用")
        return real(*a, **kw)
    monkeypatch.setattr(ledger, "create_expense", flaky)
    form(bot, msg("Remus 1000、阿明 1000、小王 1000"), "F1")
    reply = fake_line.texts()[-1]
    assert "付款人剛被停用" in reply and "重新填表：https://liff.line.me/" in reply
    assert not expenses(bot) and not bot.rows("SELECT * FROM expense_shares")
    assert bot.rows("SELECT COUNT(*) FROM audit_log")[0][0] == audits


def test_names_with_space_and_number(bot, fake_line):
    """有人就叫「Rex 2000」：整段先比名字 →「Rex 2000」沒寫金額（擋下）；「Rex 2000 1000」＝他付 1000。"""
    bot.setup_roster()
    with bot.db() as conn:
        conn.execute("UPDATE members SET nickname=NULL, display_name='Rex 2000' WHERE nickname='阿傑'")
        conn.execute("UPDATE members SET nickname=NULL, display_name='Rex' WHERE nickname='小王'")
        conn.commit()
    form(bot, msg("Rex 2000、阿明 1000", "Remus、阿明"), "F1")
    assert "Rex 2000 沒有寫付多少" in fake_line.texts()[-1] and not expenses(bot)
    form(bot, msg("Rex 2000 1000、阿明 2000", "Remus、阿明"), "F2")
    assert [a for _, a in bot.rows("SELECT m.display_name, e.amount_minor FROM expenses e JOIN members m "
                                   "ON m.member_id=e.payer_member_id WHERE m.display_name='Rex 2000'")] == [100000]


# ---- 重複提醒 ----

DUP = "是不是記了兩次"


def test_same_amounts_in_one_form_not_flagged_but_old_bill_is(bot, fake_line):
    bot.setup_roster()
    form(bot, msg("Remus 1500、阿明 1500"), "F1")
    assert len(expenses(bot)) == 2 and DUP not in "\n".join(fake_line.texts())
    n = len(fake_line.replies)
    form(bot, msg("Remus 1500、阿明 1500"), "F2")               # 真的又送一次：照舊提醒（跟以前的 #1 #2 比）
    text = json.dumps(fake_line.replies[n:], ensure_ascii=False)
    assert len(expenses(bot)) == 4 and text.count(DUP) == 2
    assert "#1（" in text and "#2（" in text and "跟 #3" not in text


# ---- 網頁算的＝資料庫寫的 ----

def fields(c: dict) -> dict:
    ids = [str(p[0]) for p in c["people"]]
    return {"amount": c["total"], "currency": c["currency"], "payer": str(c["payer"]), "mode": c["mode"],
            "others": [{"id": str(i), "amount": a} for i, a in c["others"]], "picked": ids, "amounts": {},
            "weights": {str(i): v for i, v in c["people"] if v}, "description": "晚餐", "date": TODAY}


@needs_node
def test_preview_equals_database(bot, client, settings):  # noqa: F811
    """每個案例：網頁組的訊息真的送進機器人 → 每人在各筆的份額加總＝網頁顯示的每人負擔，一分不差。"""
    bot.setup_roster()
    data = api(client, settings).json()
    assert [m["id"] for m in data["members"]] == [1, 2, 3, 4]
    previews = js_many("preview", [[data, fields(c)] for c in MULTI])
    texts = js_many("compose", [[data, fields(c)] for c in MULTI])
    differs = 0
    for n, (c, p, t) in enumerate(zip(MULTI, previews, texts)):
        assert format_message(parse_message(t["ok"])) == t["ok"]
        form(bot, t["ok"], f"F{n}")
        bills = bot.rows("SELECT * FROM expenses WHERE source_event_id=?", (f"F{n}",))
        assert len(bills) == len(c["others"]) + 1, c["name"]
        total = ledger.parse_amount_minor(c["total"], c["currency"])
        assert sum(b["amount_minor"] for b in bills) == total
        db = {r[0]: r[1] for r in bot.rows(
            "SELECT s.member_id, SUM(s.share_minor) FROM expense_shares s JOIN expenses e USING (expense_id) "
            "WHERE e.source_event_id=? GROUP BY s.member_id", (f"F{n}",))}
        assert dict(p["ok"]["shares"]) == db, c["name"]
        assert {int(k): v["minor"] for k, v in p["ok"]["rows"].items()} == db, c["name"]
        single = js("preview", data, {**fields(c), "others": []})["ok"]
        differs += dict(single["shares"]) != db
    assert differs                     # 案例裡真的有「拿總額分一次」會算錯的


# ---- 網頁：能不能送 ----

def two(second="1000", **kw) -> dict:
    return {**fields(MULTI[1]), "payer": "1", "others": [{"id": "2", "amount": second}], **kw}


@needs_node
def test_first_amount_and_reasons():
    p = js("preview", base(), two("1000.1"))["ok"]
    assert p["ok"] and p["pay"]["segments"] == ["阿明 1999.90", "小王 1000.1"]
    p = js("preview", base(), two(""))["ok"]
    assert not p["ok"] and p["quiet"] and p["pay"]["left"] == 300000 and p["rows"]["1"]["minor"] == 75000
    p = js("preview", base(), two("1000", amount=""))["ok"]
    assert not p["ok"] and p["quiet"] and p["pay"]["left"] is None
    for amount, why in (("3001", "付的錢超過總額 3000"), ("3000", "阿明 沒有付錢，請換人或改金額"),
                        ("0", "小王 付的金額要大於 0"), ("1,000", "小王 付的金額格式不對")):
        p = js("preview", base(), two(amount))["ok"]
        assert not p["ok"] and not p.get("quiet") and why in p["reason"], amount
        assert why in js("compose", base(), two(amount))["error"]
    assert "小王 付的金額有小數，日圓沒有小數" == js("compose", base(), two("1000.5", currency="JPY"))["error"]
    assert "付款人重複" == js("compose", base(), two(others=[{"id": "1", "amount": "5"}]))["error"]
    assert "平分或照份數" in js("compose", base(), two(mode="amounts"))["error"]


@needs_node
def test_minor_units_no_float():
    """0.3 − 0.1 這種：用最小單位整數相減。"""
    assert "｜付：阿明 0.20、小王 0.1｜" in js("compose", base(), two("0.1", amount="0.3"))["ok"]


@needs_node
def test_weights_summary_says_about():
    """總額除得盡、但各付款人那筆除不盡 → 每份寫「約」。"""
    f = two("100", amount="300", mode="weights", picked=["1", "2", "3"], weights={})
    assert js("preview", base(), f)["ok"]["summary"] == "共 3 份，每份約 100.00"
    assert js("preview", base(), {**f, "others": [{"id": "2", "amount": "150"}]})["ok"]["summary"] == "共 3 份，每份 100.00"


@needs_node
def test_payer_name_collision_blocked():
    """組出的一段剛好是另一位成員的名字（第一位算出來的金額也算）→ 不讓送。"""
    data = base(members=[{"id": 1, "name": "John"}, {"id": 2, "name": "John 2000"}, {"id": 3, "name": "Remus"}],
                defaultIds=[1, 3])
    f = {**two(), "picked": ["1", "3"]}
    hit = "John 2000 跟另一位成員的名字一樣，請先幫那位設暱稱"
    assert js("compose", data, {**f, "others": [{"id": "3", "amount": "1000"}]})["error"] == hit
    assert js("compose", data, {**f, "payer": "3", "others": [{"id": "1", "amount": "2000"}]})["error"] == hit
    assert "｜付：John 1999、Remus 1001｜" in js("compose", data, {**f, "others": [{"id": "3", "amount": "1001"}]})["ok"]


# ---- 畫面 ----

def page(data: dict, *steps) -> list[dict]:
    out = subprocess.run(["node", str(PAGE), str(JS.parent), json.dumps(data, ensure_ascii=False),
                          json.dumps(steps, ensure_ascii=False)], capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


ALL_MODES = ["equal", "weights", "amounts"]


@needs_node
def test_page_one_payer_message_unchanged():
    first, _, _, last = page(base(), ["set", "#amount", "3000"], ["set", "#desc", "晚餐"], ["click", "#submit"])
    assert first["add"] and first["modes"] == ALL_MODES and first["button"] == "送出"
    assert first["pays"] == [{"who": "1", "options": ["1", "2", "3", "4", "5"], "amount": None, "bad": False,
                              "labels": ["阿明", "小王", "阿傑", "小美", "小宇"]}]
    assert last["sent"] == ["📝 記帳：晚餐 3000 MYR｜付：阿明｜分：阿明、小王、阿傑、小美｜日期：2026-12-20"]


@needs_node
def test_page_add_fill_remove():
    s = page(base(), ["set", "#amount", "3000"], ["click", "#modeSeg button@2"], ["click", "#addPay"],
             ["set", "#pays input", "1000"], ["set", "#pays input", "3000"], ["set", "#pays input", "4000"],
             ["set", "#pays input", "1000.5"], ["set", "#currency", "JPY", "change"], ["click", "#pays .x"])
    assert s[2]["mode"] == "amounts"
    add = s[3]
    assert add["two"] and not s[0]["two"] and not s[9]["two"]
    assert add["mode"] == "equal" and add["modes"] == ["equal", "weights"]          # 指定金額 → 切回平分、收起來
    assert [p["amount"] for p in add["pays"]] == ["3000", ""] and add["focus"] == "小王 付多少"
    assert add["off"] and add["why"] == "" and add["shares"][0] == "750.00"          # 還沒填：不出紅字、不能送
    assert add["button"] == "送出（記成 2 筆）"
    assert s[4]["pays"][0]["amount"] == "2000" and not s[4]["off"]
    assert s[5]["why"] == "阿明 沒有付錢，請換人或改金額" and s[5]["pays"][0]["bad"] and s[5]["pays"][0]["amount"] == "—"
    assert s[6]["why"] == "付的錢超過總額 3000" and s[6]["off"] and s[6]["pays"][0]["bad"]
    assert s[7]["pays"][0]["amount"] == "1999.50" and not s[7]["pays"][0]["bad"] and not s[7]["off"]
    assert "日圓沒有小數" in s[8]["why"] and s[8]["off"]
    back = s[9]
    assert back["modes"] == ALL_MODES and back["button"] == "送出" and not back["off"] and len(back["pays"]) == 1


@needs_node
def test_page_choose_payers():
    """同一個人不能選兩次；換第一位；人選完就沒有「＋」；三人付送出。"""
    data = base(members=[{"id": 1, "name": "阿明"}, {"id": 2, "name": "小王"}, {"id": 3, "name": "奶奶", "note": "阿明負責"}],
                defaultIds=[1, 2, 3])
    s = page(data, ["set", "#amount", "3000"], ["click", "#addPay"], ["set", "#pays input", "1000"],
             ["set", "#pays select", "3", "change"], ["click", "#addPay"], ["set", "#pays input@1", "500.5"],
             ["click", "#submit"])
    assert [p["options"] for p in s[2]["pays"]] == [["1", "3"], ["2", "3"]] and s[2]["add"]
    assert [p["who"] for p in s[4]["pays"]] == ["3", "2"] and s[4]["pays"][1]["amount"] == "1000"   # 換第一位不清掉金額
    assert [p["options"] for p in s[4]["pays"]] == [["1", "3"], ["1", "2"]]        # 換了人，別行的選單馬上跟著變
    assert [p["options"] for p in s[5]["pays"]] == [["3"], ["2"], ["1"]] and not s[5]["add"]
    assert s[5]["pays"][0]["labels"] == ["奶奶（阿明負責）"]
    assert s[6]["button"] == "送出（記成 3 筆）"
    assert "｜付：奶奶 1499.50、小王 1000、阿明 500.5｜分：阿明、小王、奶奶｜" in s[7]["sent"][0]


@needs_node
def test_page_remove_takes_the_right_person():
    """三人付按中間那行的 × → 少的是那個人，其他人的金額不動；再按 × → 留下第一位。"""
    s = page(base(), ["set", "#amount", "3000"], ["click", "#addPay"], ["set", "#pays input", "1000"], ["click", "#addPay"],
             ["set", "#pays input@1", "500"], ["click", "#pays .x"], ["click", "#pays .x"])
    assert [(p["who"], p["amount"]) for p in s[5]["pays"]] == [("1", "1500"), ("2", "1000"), ("3", "500")]
    assert [(p["who"], p["amount"]) for p in s[6]["pays"]] == [("1", "2500"), ("3", "500")]
    assert [p["who"] for p in s[7]["pays"]] == ["1"]


@needs_node
def test_page_edit_mode_one_payer_only():
    ed = edit(payer={"id": 9, "name": "老王"}, inactive=[])
    s = page(base(edit=ed), ["set", "#pays select", "2", "change"], ["click", "#submit"])
    assert not s[0]["add"] and s[0]["button"] == "送出修改" and s[0]["modes"] == ALL_MODES
    assert s[0]["pays"][0]["who"] == "9" and s[0]["pays"][0]["options"] == ["1", "2", "3", "4", "5", "9"]
    assert "｜付：小王｜分：不變｜" in s[2]["sent"][0]
    assert "只能填一位" in js("compose", base(edit=ed), two(picked=["1", "2", "3", "4"]))["error"]


@needs_node
def test_page_currency_warning_and_sending_label():
    s = page(base(), ["click", "#addPay"], ["set", "#pays input", "1000"], ["set", "#currency", "TWD", "change"],
             ["set", "#amount", "3000"], ["click", "#submit"], ["set", "#desc", "x"])
    assert s[3]["warn"] == "已改用 TWD，金額沒有換算"                 # 只填了付多少也提醒
    assert s[6]["button"] == "送出中…" and s[6]["off"]               # 送出中：不能又變回可以按
