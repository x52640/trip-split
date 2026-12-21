"""image-custom-split IS-01：表單「分：」每人一段（指定金額／份數）、版本記號、共用分法驗證、停用成員與舊帳人數上限、
edit_data／form_data 多給的資料、打字改金額撞指定金額附〔✏️ 修改〕。網頁（add.js）在 IS-02。"""

from __future__ import annotations

import json

import pytest

from app import flex, ledger, liff
from app.liff import EditEntry, FormEntry, SplitPart, format_edit, format_message, parse_edit, parse_message
from tests.test_liff import (TODAY, _footer_actions, api, edit_api, expenses, form, last_card,  # noqa: F401
                             make_app, settings, verifier)


def shares_by_name(bot, seq=1) -> dict[str, int]:
    e = bot.rows("SELECT expense_id FROM expenses WHERE seq_no=?", (seq,))[0][0]
    return dict(bot.rows("SELECT m.nickname, s.share_minor FROM expense_shares s JOIN members m USING (member_id) "
                         "WHERE s.expense_id=?", (e,)))


def edit_with(bot, client, settings, body: str, eid: str, seq=1, ver="open", user="Uuser1"):
    """修改表單送出。ver＝"open"：現在打開表單拿到的版本記號；字串：用這個；None：舊表單（不帶）。"""
    if ver == "open":
        ver = edit_api(client, settings, seq).json()["edit"]["ver"]
    text = f"✏️ 修改 #{seq}：{body}" + (f"{liff.VERSION_WORD}{ver}" if ver else "") + f"{liff.TRIP_WORD}{bot.tr}"
    form(bot, text, eid, user)


# ---- 固定格式 ----

def test_split_parts_format_and_parse():
    parts = [liff.split_part("阿明", amount="100"), liff.split_part("阿傑", weight=2), liff.split_part("小王")]
    assert parts == ["阿明 100", "阿傑 x2", "小王"]
    e = FormEntry("380", "MYR", "Remus", tuple(parts), "2026-12-08", "晚餐")
    text = format_message(e)
    assert text == "📝 記帳：晚餐 380 MYR｜付：Remus｜分：阿明 100、阿傑 x2、小王｜日期：2026-12-08"
    assert parse_message(text) == e
    with pytest.raises(liff.FormatError):
        liff.split_part("阿明", amount="100", weight=2)
    with pytest.raises(liff.FormatError):
        liff.split_part("阿明", amount="1,000")


def test_read_part_whole_name_first_then_last_space():
    names = {"阿明", "Rex", "John x2", "Mary 100"}
    is_name = names.__contains__
    assert liff.read_part("阿明", is_name) == SplitPart("阿明")
    assert liff.read_part("Rex x3", is_name) == SplitPart("Rex", weight=3)          # 名字含 x
    assert liff.read_part("John x2", is_name) == SplitPart("John x2")               # 整段就是名字（顯示名稱有空白）
    assert liff.read_part("John x2 x4", is_name) == SplitPart("John x2", weight=4)  # 最後一個空白
    assert liff.read_part("Mary 100", is_name) == SplitPart("Mary 100")
    assert liff.read_part("Mary 100 25.5", is_name) == SplitPart("Mary 100", amount="25.5")
    assert liff.read_part("阿明 abc", is_name) == SplitPart("阿明 abc")             # 都不是 → 整段（找不到成員）
    assert liff.read_part("阿明 X2", is_name) == SplitPart("阿明 X2")               # 格式只認小寫 x


def test_edit_version_roundtrip_and_old_message():
    e = EditEntry(12, FormEntry("380", "MYR", "Remus", ("阿明 230", "小王"), "2026-12-08"), tr="ab12", ver="0123456789")
    text = format_edit(e)
    assert text == "✏️ 修改 #12：380 MYR｜付：Remus｜分：阿明 230、小王｜日期：2026-12-08｜版本 0123456789｜旅程碼 ab12"
    assert parse_edit(text) == e
    old = "✏️ 修改 #12：380 MYR｜付：Remus｜分：Remus、阿明｜日期：2026-12-08｜旅程碼 ab12"
    assert parse_edit(old).ver is None
    with pytest.raises(liff.FormatError):
        format_edit(EditEntry(12, e.entry, ver="XYZ"))


# ---- 共用分法驗證（§5.0）：名字對到成員之後的每一條 ----

@pytest.mark.parametrize("amount,ids,split,cur,needle", [
    (1000, [], None, "MYR", "不可為空"),
    (1000, [1, 1], None, "MYR", "重複"),
    (0, [1], None, "MYR", "大於 0"),
    (150, [1, 2], None, "JPY", "沒有小數"),
    (1000, [1, 2], {"portions": [{"amount": 0, "members": [1]}], "rest": [2]}, "MYR", "大於 0"),
    (100000, [1, 2], {"portions": [{"amount": 150, "members": [1]}], "rest": [2]}, "JPY", "沒有小數"),
    (1000, [1, 2], {"portions": [{"amount": 100, "members": [1, 1]}], "rest": [2]}, "MYR", "不能空白或重複"),
    (1000, [1, 2], {"portions": [], "rest": [1, 2], "rest_weights": {2: 21}}, "MYR", "1–20"),
    (1000, [1, 2], {"portions": [], "rest": [1, 2], "rest_weights": {2: 0}}, "MYR", "1–20"),
    (1000, [1, 2], {"portions": [{"amount": 100, "members": [1]}], "rest": [2, 2]}, "MYR", "重複"),
    (1000, [1, 2, 3], {"portions": [{"amount": 100, "members": [1]}], "rest": [2]}, "MYR", "必須是分攤者"),
    (1000, [1, 2], {"portions": [{"amount": 1000, "members": [1]}], "rest": [2]}, "MYR", "其他人分不到"),
    (1000, [1, 2], {"portions": [{"amount": 300, "members": [1]}, {"amount": 600, "members": [2]}], "rest": []},
     "MYR", "跟總額"),
])
def test_check_split_rules(amount, ids, split, cur, needle):
    with pytest.raises(ledger.LedgerError, match=needle):
        ledger.check_split(amount, ids, split, cur)


def test_check_split_accepts_valid():
    ledger.check_split(1000, [1, 2], {"portions": [{"amount": 300, "members": [1]}], "rest": [1, 2]}, "MYR")
    ledger.check_split(1000, [1, 2], {"portions": [{"amount": 300, "members": [1]},
                                                  {"amount": 700, "members": [2]}], "rest": []}, "MYR")
    ledger.check_split(1000, [1, 2], None, "MYR")


# ---- 新增表單（📝 記帳）：三種分法 ----

def test_form_entry_amounts_weights_equal(bot, fake_line):
    bot.setup_roster()
    form(bot, f"📝 記帳：晚餐 380 MYR｜付：Remus｜分：阿明 230、小王 100、Remus｜日期：{TODAY}", "F1")
    assert shares_by_name(bot, 1) == {"阿明": 23000, "小王": 10000, "Remus": 5000}
    e = expenses(bot)[0]
    assert json.loads(e["split_spec"])["rest"] == [bot.member_id("Remus")]
    form(bot, f"📝 記帳：包車 300 MYR｜付：Remus｜分：Remus、阿傑 x2｜日期：{TODAY}", "F2")
    assert shares_by_name(bot, 2) == {"Remus": 10000, "阿傑": 20000}
    form(bot, f"📝 記帳：午餐 90 MYR｜付：阿明｜分：阿明、小王、阿傑｜日期：{TODAY}", "F3")
    assert shares_by_name(bot, 3) == {"阿明": 3000, "小王": 3000, "阿傑": 3000}
    assert expenses(bot)[2]["split_spec"] is None
    form(bot, f"📝 記帳：飲料 380 MYR｜付：Remus｜分：阿明 230、小王 150｜日期：{TODAY}", "F4")    # 每人都填、剛好
    assert shares_by_name(bot, 4) == {"阿明": 23000, "小王": 15000}


@pytest.mark.parametrize("split,needle", [
    ("阿明 230、小王 160", "跟總額"),                      # 全部填了但加總≠總額
    ("阿明 400、小王", "其他人分不到"),                    # 加總超過、還有人空著
    ("阿明 230、阿明 100", "重複"),
    ("阿明 x21、小王", "1–20"),
    ("阿明 x0、小王", "1–20"),
    ("阿明 100.123、小王", "兩位小數"),
    ("Nobody 100、小王", "Nobody"),
])
def test_form_entry_split_errors(bot, fake_line, split, needle):
    bot.setup_roster()
    form(bot, f"📝 記帳：晚餐 380 MYR｜付：Remus｜分：{split}｜日期：{TODAY}", "F1")
    reply = fake_line.texts()[-1]
    assert needle in reply and "重新填表：https://liff.line.me/" in reply
    assert not expenses(bot)


def test_form_entry_amount_checked_in_form_currency(bot, fake_line):
    bot.setup_roster()
    form(bot, f"📝 記帳：拉麵 3000 JPY｜付：Remus｜分：阿明 1000.5、小王｜日期：{TODAY}", "F1")
    assert "阿明 的金額：日圓沒有小數" in fake_line.texts()[-1] and not expenses(bot)
    form(bot, f"📝 記帳：拉麵 3000 JPY｜付：Remus｜分：阿明 1001、小王｜日期：{TODAY}", "F2")
    assert shares_by_name(bot, 1) == {"阿明": 100100, "小王": 199900}


def test_form_name_with_space_matched_whole_first(bot, fake_line):
    """沒有暱稱的成員用 LINE 顯示名稱（可能有空白、像「Rex x2」）：整段先比名字。"""
    bot.setup_roster()
    with bot.db() as conn:
        conn.execute("UPDATE members SET nickname=NULL, display_name='Rex x2' WHERE nickname='阿傑'")
        conn.commit()
    form(bot, f"📝 記帳：晚餐 300 MYR｜付：Remus｜分：Remus、Rex x2｜日期：{TODAY}", "F1")
    e = expenses(bot)[0]
    assert e["split_spec"] is None and len(bot.rows("SELECT * FROM expense_shares")) == 2
    form(bot, f"📝 記帳：晚餐 300 MYR｜付：Remus｜分：Remus、Rex x2 x2｜日期：{TODAY}", "F2")
    assert sorted(shares_by_name(bot, 2).values()) == [10000, 20000]


# ---- 修改表單：一次改總額＋分法、分法有沒有變 ----

def test_edit_total_and_split_at_once(bot, client, settings, fake_line):
    bot.setup_roster()
    bot.send("晚餐 300 全部分")
    n_audit = bot.rows("SELECT COUNT(*) FROM audit_log WHERE action='update'")[0][0]
    edit_with(bot, client, settings, f"晚餐 390 MYR｜付：Remus｜分：Remus 230、阿明 160｜日期：{TODAY}", "F1")
    e = expenses(bot)[0]
    assert e["amount_minor"] == 39000 and shares_by_name(bot) == {"Remus": 23000, "阿明": 16000}
    assert bot.rows("SELECT COUNT(*) FROM audit_log WHERE action='update'")[0][0] == n_audit + 1
    # 同樣的人、不同金額 → 有變（不只比名單）
    edit_with(bot, client, settings, f"晚餐 390 MYR｜付：Remus｜分：Remus 200、阿明 190｜日期：{TODAY}", "F2")
    assert shares_by_name(bot) == {"Remus": 20000, "阿明": 19000}
    # 份數改了也算有變
    edit_with(bot, client, settings, f"晚餐 390 MYR｜付：Remus｜分：Remus、阿明 x2｜日期：{TODAY}", "F3")
    assert shares_by_name(bot) == {"Remus": 13000, "阿明": 26000}
    # 完全一樣 → 沒有變更
    edit_with(bot, client, settings, f"晚餐 390.00 MYR｜付：Remus｜分：阿明 x2、Remus｜日期：{TODAY}", "F4")
    assert "沒有變更" in fake_line.texts()[-1]
    # 同樣的人、都只有份數，只是份數換人 → 有變（split_key 要比 rest 的份數）
    edit_with(bot, client, settings, f"晚餐 390 MYR｜付：Remus｜分：Remus x2、阿明｜日期：{TODAY}", "F5")
    assert shares_by_name(bot) == {"Remus": 26000, "阿明": 13000}


def test_edit_new_format_split_error_reopens_form(bot, client, settings, fake_line):
    bot.setup_roster()
    bot.send("晚餐 300 全部分")
    edit_with(bot, client, settings, f"晚餐 390 MYR｜付：Remus｜分：Remus 230、阿明 170｜日期：{TODAY}", "F1")
    reply = fake_line.texts()[-1]
    assert "跟總額" in reply and "&e=1" in reply
    assert expenses(bot)[0]["amount_minor"] == 30000


def test_edit_amounts_in_form_currency(bot, client, settings, fake_line):
    bot.setup_roster()
    bot.send("晚餐 300 全部分")
    edit_with(bot, client, settings, f"晚餐 3000 JPY｜付：Remus｜分：Remus 1000.5、阿明｜日期：{TODAY}", "F1")
    assert "Remus 的金額：日圓沒有小數" in fake_line.texts()[-1] and expenses(bot)[0]["currency"] == "MYR"
    edit_with(bot, client, settings, f"晚餐 3000 JPY｜付：Remus｜分：Remus 1000、阿明｜日期：{TODAY}", "F2")
    assert expenses(bot)[0]["currency"] == "JPY" and shares_by_name(bot) == {"Remus": 100000, "阿明": 200000}
    # 反過來：這筆原本是 JPY、表單改成 MYR → 指定金額照 MYR 驗（可以有小數）
    edit_with(bot, client, settings, f"晚餐 30.5 MYR｜付：Remus｜分：Remus 10.25、阿明｜日期：{TODAY}", "F3")
    assert expenses(bot)[0]["currency"] == "MYR" and shares_by_name(bot) == {"Remus": 1025, "阿明": 2025}


# ---- 版本記號 ----

STALE = "#1 在你打開表單之後被改過，請重新打開修改"


@pytest.mark.parametrize("change", ["amount", "payer", "rename", "confirm", "delete"])
@pytest.mark.parametrize("keep", [False, True])
def test_edit_version_blocks_stale_form(bot, client, settings, fake_line, change, keep):
    bot.setup_roster()
    bot.send("晚餐 300 全部分")
    if change == "confirm":
        with bot.db() as conn:
            conn.execute("UPDATE expenses SET needs_review=1")
            conn.commit()
    ver = edit_api(client, settings, 1).json()["edit"]["ver"]
    before = dict(expenses(bot)[0])
    if change == "amount":
        bot.send("改 #1 金額 310")
    elif change == "payer":
        bot.send("改 #1 付款人 阿明")
    elif change == "rename":
        with bot.db() as conn:
            conn.execute("UPDATE members SET nickname='小明', nickname_norm='小明' WHERE nickname='小王'")
            conn.commit()
    elif change == "confirm":
        bot.send("確認 #1")
    else:
        bot.send("刪 #1")
    after_other = dict(expenses(bot)[0])
    split = "不變" if keep else "Remus、阿明"
    edit_with(bot, client, settings, f"宵夜 999 MYR｜付：Remus｜分：{split}｜日期：{TODAY}", "F1", ver=ver)
    reply = fake_line.texts()[-1]
    assert reply.startswith(STALE) and f"{flex.LIFF_REOPEN_LABEL}：https://liff.line.me/" in reply and "&e=1" in reply
    assert dict(expenses(bot)[0]) == after_other                   # 什麼都沒改
    assert before["description"] == after_other["description"] == "晚餐"


def test_edit_version_stale_card_flex_on(bot, client, settings, fake_line):
    bot.setup_roster()
    bot.send("晚餐 300 全部分")
    ver = edit_api(client, settings, 1).json()["edit"]["ver"]
    bot.send("改 #1 金額 310")
    edit_with(bot, client, settings, f"晚餐 300 MYR｜付：Remus｜分：不變｜日期：{TODAY}", "F1", ver=ver)
    card = last_card(fake_line)
    assert STALE in json.dumps(card, ensure_ascii=False)
    buttons = [a for a in _footer_actions(card) if a["type"] == "uri"]
    assert [b["label"] for b in buttons] == ["重新開啟修改"] and "&e=1&tr=" in buttons[0]["uri"]
    assert expenses(bot)[0]["amount_minor"] == 31000


def test_edit_version_current_passes_and_old_form_keeps_custom_guard(bot, client, settings, fake_line):
    bot.setup_roster()
    bot.send("晚餐 300 我付 全部分")
    bot.send("改 #1 分 阿明 100 我 小王")
    # 舊表單（沒帶記號）送一般名單 → 照舊擋
    edit_with(bot, client, settings, f"晚餐 300 MYR｜付：Remus｜分：Remus、阿明｜日期：{TODAY}", "F1", ver=None)
    assert "自訂分攤" in fake_line.texts()[-1] and expenses(bot)[0]["split_spec"] is not None
    # 新表單（帶記號、沒被改過）：可以把自訂分攤改回平分
    edit_with(bot, client, settings, f"晚餐 300 MYR｜付：Remus｜分：Remus、阿明｜日期：{TODAY}", "F2")
    assert expenses(bot)[0]["split_spec"] is None and shares_by_name(bot) == {"Remus": 15000, "阿明": 15000}


# ---- 停用成員、舊帳人數上限（§5.0 的表）----

def _deactivate(bot, name):
    with bot.db() as conn:
        conn.execute("UPDATE members SET active=0 WHERE nickname=?", (name,))
        conn.commit()


def test_inactive_splitter_keep_change_remove_but_not_add(bot, client, settings, fake_line):
    bot.setup_roster()
    bot.send("晚餐 300 我付 Remus 阿明 小王 分")
    _deactivate(bot, "小王")
    ed = edit_api(client, settings, 1).json()["edit"]
    assert ed["inactive"] == [{"id": bot.member_id("小王"), "name": "小王"}]
    # 保留停用的人、改他的份額
    edit_with(bot, client, settings, f"晚餐 300 MYR｜付：Remus｜分：Remus、阿明、小王 50｜日期：{TODAY}", "F1")
    assert shares_by_name(bot) == {"Remus": 12500, "阿明": 12500, "小王": 5000}
    # 移除停用的人
    edit_with(bot, client, settings, f"晚餐 300 MYR｜付：Remus｜分：Remus、阿明｜日期：{TODAY}", "F2")
    assert shares_by_name(bot) == {"Remus": 15000, "阿明": 15000}
    # 再加回來＝新加停用的人 → 不行
    edit_with(bot, client, settings, f"晚餐 300 MYR｜付：Remus｜分：Remus、阿明、小王｜日期：{TODAY}", "F3")
    assert "小王" in fake_line.texts()[-1] and shares_by_name(bot) == {"Remus": 15000, "阿明": 15000}


def test_inactive_payer_kept_but_not_switched_to(bot, client, settings, fake_line):
    bot.setup_roster()
    bot.send("晚餐 300 阿明付 全部分")
    bot.send("宵夜 100 全部分")
    _deactivate(bot, "阿明")
    edit_with(bot, client, settings, f"晚餐 400 MYR｜付：阿明｜分：Remus、阿明 x2｜日期：{TODAY}", "F1")
    e = expenses(bot)[0]
    assert e["amount_minor"] == 40000 and shares_by_name(bot) == {"Remus": 13333, "阿明": 26667}
    edit_with(bot, client, settings, f"宵夜 100 MYR｜付：阿明｜分：Remus、小王｜日期：{TODAY}", "F2", seq=2)
    assert "啟用中" in fake_line.texts()[-1] and expenses(bot)[1]["payer_member_id"] == bot.member_id("Remus")


def test_update_expense_new_member_rules_direct(bot):
    """ledger 層：新加的人要啟用；保留的停用者可以；付款人換成停用的不行。"""
    bot.setup_roster()
    bot.send("晚餐 300 我付 Remus 阿明 分")
    _deactivate(bot, "阿明")
    _deactivate(bot, "小王")
    r, m, w = (bot.member_id(n) for n in ("Remus", "阿明", "小王"))
    with bot.db() as conn:
        exp = conn.execute("SELECT * FROM expenses WHERE seq_no=1").fetchone()
        gid, ev = exp["group_id"], exp["source_event_id"]
        ledger.update_expense(conn, gid, ev, "Uuser1", exp, {}, [r, m],
                              split=ledger.person_split([r, m], {m: 10000}, {}))
        exp = conn.execute("SELECT * FROM expenses WHERE seq_no=1").fetchone()
        assert json.loads(exp["split_spec"])["portions"] == [{"amount": 10000, "members": [m]}]
        with pytest.raises(ledger.LedgerError, match="啟用中"):
            ledger.update_expense(conn, gid, ev, "Uuser1", exp, {}, [r, m, w])
        with pytest.raises(ledger.LedgerError, match="啟用中"):
            ledger.update_expense(conn, gid, ev, "Uuser1", exp, {"payer_member_id": m})


def test_old_bill_over_current_limit_subset_ok_new_person_capped(bot, client, settings, fake_line):
    bot.setup_roster()
    v1, v2 = bot.add_virtual("小宇", in_default=False), bot.add_virtual("小安", in_default=False)   # 上限 4＋2＝6
    form(bot, f"📝 記帳：晚餐 600 MYR｜付：Remus｜分：Remus、阿明、小王、阿傑、小宇、小安｜日期：{TODAY}", "F0")
    assert len(shares_by_name(bot)) == 6
    with bot.db() as conn:
        conn.execute("UPDATE members SET active=0 WHERE member_id IN (?,?)", (v1, v2))     # 上限回到 4
        conn.commit()
    # 名單是原本的子集（同樣 6 人、改成份數）→ 不套目前上限
    edit_with(bot, client, settings,
              f"晚餐 600 MYR｜付：Remus｜分：Remus x2、阿明、小王、阿傑、小宇、小安｜日期：{TODAY}", "F1")
    assert shares_by_name(bot)["Remus"] == 17143 and len(shares_by_name(bot)) == 6
    # 減少到 5 人（仍超過 4）也可以
    edit_with(bot, client, settings, f"晚餐 600 MYR｜付：Remus｜分：Remus、阿明、小王、阿傑、小宇｜日期：{TODAY}", "F2")
    assert len(shares_by_name(bot)) == 5
    # 新加一個人 → 照目前上限
    bot.add_virtual("小米", in_default=False)                                              # 上限 5
    edit_with(bot, client, settings,
              f"晚餐 600 MYR｜付：Remus｜分：Remus、阿明、小王、阿傑、小宇、小米｜日期：{TODAY}", "F3")
    assert "每筆限 1–5 人" in fake_line.texts()[-1] and len(shares_by_name(bot)) == 5


def test_typed_split_edit_subset_of_old_big_bill(bot):
    bot.setup_roster()
    v1 = bot.add_virtual("小宇", in_default=False)
    bot.send("晚餐 500 我付 Remus 阿明 小王 阿傑 小宇 分")
    assert len(shares_by_name(bot)) == 5
    with bot.db() as conn:
        conn.execute("UPDATE members SET active=0 WHERE member_id=?", (v1,))
        conn.commit()
    reply = bot.send("改 #1 分 平分")                            # 原本這些人（含停用的小宇）改回平分：5 人 > 目前上限 4
    assert "已修改" in reply and len(shares_by_name(bot)) == 5
    bot.send("改 #1 分 阿明 100 我 小王 阿傑")                   # 子集 4 人：照改
    assert shares_by_name(bot) == {"阿明": 10000, "Remus": 13334, "小王": 13333, "阿傑": 13333}


# ---- 打字改金額撞到指定金額 → 附〔✏️ 修改〕----

def test_typed_amount_conflict_has_edit_button_flex_on(bot, fake_line):
    bot.setup_roster()
    bot.send("晚餐 300 我付 全部分")
    bot.send("改 #1 分 阿明 100 我 小王")
    bot.send("改 #1 金額 50")
    assert "請一起改分攤" in fake_line.texts()[-1] and expenses(bot)[0]["amount_minor"] == 30000
    card = last_card(fake_line)
    buttons = [a for a in _footer_actions(card) if a["type"] == "uri"]
    assert [b["label"] for b in buttons] == ["✏️ 修改"] and "&e=1&tr=" in buttons[0]["uri"]


def test_typed_amount_conflict_plain_text_has_link(bot, fake_line):
    bot.setup_roster()
    bot.send("晚餐 300 我付 全部分")
    bot.send("改 #1 分 阿明 100 我 小王")
    reply = bot.send("改 #1 金額 50")
    assert "請一起改分攤" in reply and "或用表單一次改：https://liff.line.me/" in reply and "&e=1" in reply
    reply = bot.send("改 #1 金額 abc")                           # 其他錯誤不附
    assert "liff.line.me" not in reply


def test_typed_currency_conflict_has_edit_button_flex_on(bot, fake_line):
    """改成零小數幣別而指定金額有小數（validate_amounts 的「請一起改分攤」）也附按鈕。"""
    bot.setup_roster()
    bot.send("晚餐 300 我付 全部分")
    bot.send("改 #1 分 阿明 100.50 我 小王")
    bot.send("改 #1 金額 JPY 300")
    assert "請一起改分攤" in fake_line.texts()[-1]
    assert [a["label"] for a in _footer_actions(last_card(fake_line)) if a["type"] == "uri"] == ["✏️ 修改"]


# ---- edit_data／form_data 多給的資料 ----

def _ed(bot, client, settings):
    return edit_api(client, settings, 1).json()["edit"]


def test_edit_data_split_form_restorable(bot, client, settings):
    bot.setup_roster()
    r, m, w = (bot.member_id(n) for n in ("Remus", "阿明", "小王"))
    bot.send("晚餐 300 我付 Remus 阿明 小王 分")
    ed = _ed(bot, client, settings)
    assert ed["splitForm"] == {"mode": "equal", "people": [{"id": r}, {"id": m}, {"id": w}]}
    assert ed["splitSpec"] is None and ed["splitLocked"] is False and ed["inactive"] == []
    assert sorted((s["id"], s["minor"]) for s in ed["shares"]) == [(r, 10000), (m, 10000), (w, 10000)]
    assert len(ed["ver"]) == 10

    bot.send("改 #1 分 Remus 阿明x2 小王")                                # 只有份數
    ed = _ed(bot, client, settings)
    assert ed["splitForm"]["mode"] == "weights"
    assert {p["id"]: p["weight"] for p in ed["splitForm"]["people"]} == {r: 1, m: 2, w: 1}

    bot.send("改 #1 分 阿明 100 Remus 小王")                              # 每人一個 portion 或只在 rest
    ed = _ed(bot, client, settings)
    assert ed["splitForm"]["mode"] == "amounts"
    assert {p["id"]: p["minor"] for p in ed["splitForm"]["people"]} == {m: 10000, r: None, w: None}
    assert ed["splitLocked"] is True                                      # 舊網頁照舊鎖住（IS-02 的網頁改看 splitForm）

    bot.send("改 #1 分 阿明 100 Remus 200")                               # 每人都指定、rest 空
    ed = _ed(bot, client, settings)
    assert {p["id"]: p["minor"] for p in ed["splitForm"]["people"]} == {m: 10000, r: 20000}


def _set_split(bot, split: dict, ids: list[int], amount: int):
    with bot.db() as conn:
        e = conn.execute("SELECT * FROM expenses WHERE seq_no=1").fetchone()
        ledger.update_expense(conn, e["group_id"], e["source_event_id"], "Uuser1", e, {"amount_minor": amount}, ids, split=split,
                              max_split=12)
        conn.commit()


def test_edit_data_split_form_per_member_and_complex(bot, client, settings):
    bot.setup_roster()
    r, m, w = (bot.member_id(n) for n in ("Remus", "阿明", "小王"))
    bot.send("晚餐 300 我付 Remus 阿明 小王 分")
    # per_member：金額 × 他的份數
    _set_split(bot, {"portions": [{"amount": 5000, "members": [m, w], "per_member": True, "weights": {w: 2}}],
                     "rest": [r]}, [r, m, w], 30000)
    ed = _ed(bot, client, settings)
    assert ed["splitForm"]["mode"] == "amounts"
    assert {p["id"]: p["minor"] for p in ed["splitForm"]["people"]} == {m: 5000, w: 10000, r: None}
    # 同一人在 portion 又在 rest → 複雜
    _set_split(bot, {"portions": [{"amount": 5000, "members": [m]}], "rest": [r, m]}, [r, m], 30000)
    ed = _ed(bot, client, settings)
    assert ed["splitForm"] == {"mode": "complex", "people": None} and "阿明" in ed["splitText"]
    # 多人共用一個 portion → 複雜
    _set_split(bot, {"portions": [{"amount": 5000, "members": [m, w]}], "rest": [r]}, [r, m, w], 30000)
    assert _ed(bot, client, settings)["splitForm"]["mode"] == "complex"
    # 有 portion 又有份數 → 複雜
    _set_split(bot, {"portions": [{"amount": 5000, "members": [m]}], "rest": [r, w], "rest_weights": {w: 2}},
               [r, m, w], 30000)
    assert _ed(bot, client, settings)["splitForm"]["mode"] == "complex"


def test_split_form_unit():
    assert liff.split_form(None, [1, 2])["mode"] == "equal"
    assert liff.split_form({"portions": [], "rest": [1, 2], "rest_weights": {2: 3}}, [1, 2]) == \
        {"mode": "weights", "people": [{"id": 1, "weight": 1}, {"id": 2, "weight": 3}]}
    assert liff.split_form({"portions": [{"amount": 100, "members": [1]}, {"amount": 50, "members": [1]}],
                            "rest": [2]}, [1, 2])["mode"] == "complex"           # 同一人在兩個 portion


def test_form_data_currency_rules(bot, client, settings):
    bot.setup_roster()
    rules = api(client, settings).json()["currencyRules"]
    assert rules["JPY"] == {"decimals": 0, "maxMinor": 10_000_000_000}
    assert rules["MYR"] == {"decimals": 2, "maxMinor": settings.max_amount_minor}
    assert set(rules) == set(liff.currency.CODES)


# ---- Codex 第 1 輪：確認卡保留〔✏️ 修改〕、同名不拆份數、開表單時名單與版本記號同一份 ----

def _conflict_via_confirm_card(bot, fake_extractor):
    from app.extractor.base import blank_intent
    bot.setup_roster()
    bot.send("晚餐 300 我付 全部分")
    bot.send("改 #1 分 阿明 100 我 小王")
    fake_extractor.text_results = [{**blank_intent("command"), "commands": [{"name": "改", "args": "#1 金額 50"}]}]
    bot.send("把晚餐改成 50")
    token = bot.choice_token("Uuser1", kind="command")
    assert token
    return bot.press(f"cmd=choice&id={token}&opt=run")


def test_confirm_card_amount_conflict_keeps_link(bot, fake_line, fake_extractor):
    out = _conflict_via_confirm_card(bot, fake_extractor)
    assert "請一起改分攤" in out and "或用表單一次改：https://liff.line.me/" in out and "&e=1" in out
    assert expenses(bot)[0]["amount_minor"] == 30000


def test_confirm_card_amount_conflict_keeps_button_flex_on(bot, fake_line, fake_extractor):
    _conflict_via_confirm_card(bot, fake_extractor)
    msgs = [m for m in fake_line.replies[-1]["messages"] if m["type"] == "flex"]
    assert len(msgs) == 2 and "請用表單一次改" in msgs[1]["altText"]
    assert [a["label"] for a in _footer_actions(msgs[1]) if a["type"] == "uri"] == ["✏️ 修改"]


def test_duplicate_whole_name_not_split_into_weight():
    from app import entries
    from app.commands import liff_form
    names = {"John x2": None, "John": 7}

    def lookup(n):
        if names.get(n, 0) is None:
            raise entries.EntryError(f"有兩位成員都叫「{n}」")
        if n not in names:
            raise entries.EntryError("找不到")
        return names[n]
    with pytest.raises(entries.EntryError, match="兩位成員"):
        liff_form._read_split(("John x2",), lookup, lambda n: n in names, "MYR", type("S", (), {"max_amount_minor": 10**9})())


def test_edit_api_roster_moved_between_reads(bot, client, settings, monkeypatch):
    bot.setup_roster()
    bot.send("晚餐 300 全部分")
    real = liff.edit_data

    def moved(*a, **k):
        out = real(*a, **k)
        name = next(iter(out["nameIds"]))
        out["nameIds"] = {**out["nameIds"], name: 999}          # 兩次讀取之間名字改對到別人
        return out
    monkeypatch.setattr(liff, "edit_data", moved)
    r = edit_api(client, settings, 1)
    assert r.status_code == 409 and "名單剛剛有變動" in r.json()["error"]


def test_edit_api_duplicate_label_still_opens(bot, client, settings, monkeypatch):
    bot.setup_roster()
    bot.send("晚餐 300 全部分")
    real = liff.edit_data

    def dup(*a, **k):
        out = real(*a, **k)
        name = next(iter(out["nameIds"]))
        out["nameIds"] = {**out["nameIds"], name: None}         # 舊資料兩人同名：開表單不擋，送出時才講
        return out
    monkeypatch.setattr(liff, "edit_data", dup)
    assert edit_api(client, settings, 1).status_code == 200


# ---- Codex 第 2 輪 ----

def test_edit_api_reactivated_between_reads(bot, client, settings, monkeypatch):
    """兩次讀取之間有人重新啟用：版本記號裡有他、表單名單上沒有 → 請他重開。"""
    bot.setup_roster()
    bot.send("晚餐 300 全部分")
    real = liff.edit_data

    def back(*a, **k):
        out = real(*a, **k)
        out["nameIds"] = {**out["nameIds"], "回來的人": 999}
        return out
    monkeypatch.setattr(liff, "edit_data", back)
    r = edit_api(client, settings, 1)
    assert r.status_code == 409 and "名單剛剛有變動" in r.json()["error"]


def test_batch_conflict_then_add_member_keeps_button_flex_on(bot, fake_line, fake_extractor):
    from app.extractor.base import blank_intent
    bot.setup_roster()
    bot.send("晚餐 300 我付 全部分")
    bot.send("改 #1 分 阿明 100 我 小王")
    fake_extractor.text_results = [{**blank_intent("command"), "commands": [
        {"name": "改", "args": "#1 金額 50"}, {"name": "加成員", "args": "小宇"}]}]
    bot.send("晚餐改成 50，再加小宇")
    token = bot.choice_token("Uuser1", kind="command")
    assert token
    bot.press(f"cmd=choice&id={token}&opt=run")
    msgs = [m for m in fake_line.replies[-1]["messages"] if m["type"] == "flex"]
    labels = [a["label"] for m in msgs if "footer" in m["contents"] for a in _footer_actions(m) if a["type"] == "uri"]
    assert "✏️ 修改" in labels
    # 加成員卡緊接總結（總結寫「請在下一張卡選」），〔✏️ 修改〕在最後
    assert "請用表單一次改" in msgs[-1]["altText"] and "請用表單一次改" not in msgs[1]["altText"]


# ---- Codex 第 3 輪 ----

def test_edit_api_deactivated_between_reads_only_inactive(bot, client, settings, monkeypatch):
    bot.setup_roster()
    bot.send("晚餐 300 全部分")
    real = liff.edit_data
    ming = bot.rows("SELECT member_id FROM members WHERE nickname='阿明'")[0][0]

    def gone(*a, **k):
        out = real(*a, **k)
        out["inactive"] = [*out["inactive"], {"id": ming, "name": "阿明"}]
        return out
    monkeypatch.setattr(liff, "edit_data", gone)
    body = edit_api(client, settings, 1).json()
    assert ming not in [m["id"] for m in body["members"]] and ming not in body["defaultIds"]
    assert ming in [m["id"] for m in body["edit"]["inactive"]]
