"""一句話多筆：LLM 拆筆 → 程式護欄 → 預覽卡（按鈕）→ 同一交易全部寫入。"""

from __future__ import annotations

import dataclasses

import pytest

from .conftest import ADMIN, intent, post_events
from .test_choices_flex import choice_buttons, expenses, tap
from .test_flex import texts

SENTENCE = "午餐480 酒1200 飲料30 烤肉330 以上 酒錢算 @Uuser1 飲料錢是我的 其他全部分"


def item(desc, amount, parts=None, payer=None, exclude=None):
    return {"description": desc, "amount": amount, "payer": payer, "participants": parts, "exclude": exclude or []}


def multi(*items, **kw):
    return {**intent("expense", **kw), "items": list(items)}


MARK_ITEMS = (item("午餐", "480"), item("酒", "1200", ["m1"]), item("飲料", "30", ["m2"]), item("烤肉", "330"))


@pytest.fixture
def settings(settings):
    return dataclasses.replace(settings, settle_flex=True)


@pytest.fixture
def ready(bot):
    bot.setup_roster()        # m1 Remus(Uuser1) m2 阿明(Uming) m3 小王 m4 阿傑
    bot.n = 100
    return bot


def preview(bot, fake_extractor, *items, user="Uming", text=SENTENCE, **kw):
    fake_extractor.text_results = [multi(*items, **kw)]
    return bot.send(text, user=user)


def test_marks_sentence_preview_then_confirm(ready, fake_line, fake_extractor):
    out = preview(ready, fake_extractor, *MARK_ITEMS)
    assert out.startswith("🧾 一次記 4 筆（共 MYR 2,040.00）")
    card = " ".join(texts(fake_line.replies[-1]))
    assert "阿明 付｜Remus、阿明、小王、阿傑 分，每人 120.00" in card
    assert "阿明 付｜Remus 分，每人 1,200.00" in card and "阿明 自己負擔" in card
    assert expenses(ready) == []                                              # 預覽不寫帳
    bs = choice_buttons(fake_line)
    assert list(bs) == ["全部記下（4 筆）", "取消"]
    tap(ready, bs["全部記下（4 筆）"], user="Uming")
    rows = ready.rows("SELECT seq_no, amount_minor, description, source_item_index, source_event_id, payer_member_id "
                      "FROM expenses ORDER BY seq_no")
    assert [(r["amount_minor"], r["description"], r["source_item_index"]) for r in rows] == [
        (48000, "午餐", 0), (120000, "酒", 1), (3000, "飲料", 2), (33000, "烤肉", 3)]
    assert len({r["source_event_id"] for r in rows}) == 1 and {r["payer_member_id"] for r in rows} == {2}
    shares = {r[0]: r[1] for r in ready.rows(
        "SELECT e.description, group_concat(s.member_id) FROM expenses e JOIN expense_shares s USING (expense_id) "
        "GROUP BY e.expense_id")}
    assert shares["酒"] == "1" and shares["飲料"] == "2" and len(shares["午餐"].split(",")) == 4
    msg = fake_line.replies[-1]["messages"][0]
    assert len(msg["contents"]["contents"]) == 4
    assert "自己負擔（不影響誰欠誰，只算進花費總額）" in texts(msg)
    assert tap(ready, bs["全部記下（4 筆）"], user="Uming") == "這題已經處理過了"
    out = ready.send("結算", user="Uming")
    assert "Remus → 阿明 MYR 1,402.50" in out and "小王 → 阿明 MYR 202.50" in out


def test_typed_confirm(ready, fake_extractor):
    preview(ready, fake_extractor, *MARK_ITEMS)
    ready.send("全部記下", user="Uming")
    assert len(expenses(ready)) == 4


def test_amounts_must_match_text(ready, fake_extractor):
    out = preview(ready, fake_extractor, *MARK_ITEMS[:3])                      # 少一筆
    assert "金額跟你寫的數字對不上" in out
    out = preview(ready, fake_extractor, item("午餐", "480"), item("酒", "1200", ["m1"]), item("飲料", "30"),
                  item("烤肉", "333"))                                         # 改了數字
    assert "金額跟你寫的數字對不上" in out
    assert ready.rows("SELECT count(*) FROM pending_choices")[0][0] == 0 and expenses(ready) == []


@pytest.mark.parametrize("bad", [["m3"], ["m9"], ["x"]])
def test_unmentioned_or_unknown_member_asks(ready, fake_line, fake_extractor, bad):
    # 小王（m3）沒被 @、句子也沒寫到 → 不信 LLM；m9 不存在
    preview(ready, fake_extractor, item("午餐", "480"), item("酒", "1200", bad), item("飲料", "30", ["m2"]),
            item("烤肉", "330"))
    bs = choice_buttons(fake_line)
    assert list(bs) == ["全部分", "只有我", "取消"]
    assert "第 2 筆「酒」要誰分？" in texts(fake_line.replies[-1])
    tap(ready, bs["只有我"], user="Uming")
    assert list(choice_buttons(fake_line)) == ["全部記下（4 筆）", "取消"]
    tap(ready, choice_buttons(fake_line)["全部記下（4 筆）"], user="Uming")
    assert ready.rows("SELECT group_concat(member_id) FROM expense_shares JOIN expenses USING (expense_id) "
                      "WHERE description='酒'")[0][0] == "2"


def test_named_member_in_text_is_trusted(ready, fake_extractor, fake_line):
    preview(ready, fake_extractor, item("早餐", "120"), item("咖啡", "90", ["m2"]), user="Uuser1",
            text="早餐 120 咖啡 90 咖啡是阿明的 其他我跟小王分", participants=["m1", "m3"])
    tap(ready, choice_buttons(fake_line)["全部記下（2 筆）"])
    shares = {r[0]: r[1] for r in ready.rows(
        "SELECT e.description, group_concat(s.member_id) FROM expenses e JOIN expense_shares s USING (expense_id) "
        "GROUP BY e.expense_id")}
    assert shares == {"早餐": "1,3", "咖啡": "2"}


def test_list_plus_exclude_subtracts(ready, fake_extractor, fake_line):
    """名單＋排除（codex 第 2 點）：頂層與單筆都扣掉排除的人（同單筆記帳）。"""
    preview(ready, fake_extractor, item("早餐", "120"), item("酒", "90", ["m1", "m2", "m3"], exclude=["m2"]),
            user="Uuser1", text="早餐 120 酒 90 我阿明小王分 阿明沒喝 其他我跟阿明小王分但小王沒吃",
            participants=["m1", "m2", "m3"], exclude=["m3"])
    tap(ready, choice_buttons(fake_line)["全部記下（2 筆）"])
    shares = {r[0]: r[1] for r in ready.rows(
        "SELECT e.description, group_concat(s.member_id) FROM expenses e JOIN expense_shares s USING (expense_id) "
        "GROUP BY e.expense_id")}
    assert shares == {"早餐": "1,2", "酒": "1,3"}


def test_cancel_expiry_and_permissions(ready, fake_line, fake_extractor):
    preview(ready, fake_extractor, *MARK_ITEMS)
    bs = choice_buttons(fake_line)
    confirm = bs["全部記下（4 筆）"]
    assert tap(ready, confirm, user="Uwang") == "只有發問的人或管理員可以選"
    assert tap(ready, bs["取消"], user="Uming") == "好，已取消，沒有記帳"
    assert tap(ready, confirm, user="Uming") == "這題已經取消了"
    preview(ready, fake_extractor, *MARK_ITEMS)
    confirm = choice_buttons(fake_line)["全部記下（4 筆）"]
    with ready.db() as conn:
        conn.execute("UPDATE pending_choices SET expires_at='2000-01-01T00:00:00.000Z' WHERE state='open'")
        conn.commit()
    assert tap(ready, confirm, user="Uming") == "這題已過期，請重新傳一次"
    assert expenses(ready) == []


def test_confirm_is_atomic(ready, fake_line, fake_extractor):
    preview(ready, fake_extractor, *MARK_ITEMS)
    confirm = choice_buttons(fake_line)["全部記下（4 筆）"]
    ready.send("成員停用 小王", user=ADMIN)                                   # 第 1、4 筆分攤者之一被停用
    tap(ready, confirm, user="Uming")
    assert expenses(ready) == []                                              # 整批 rollback，一筆都沒寫
    assert ready.rows("SELECT count(*) FROM audit_log WHERE action='create'")[0][0] == 0


def test_rule_fallback_when_llm_down(ready, fake_extractor):
    out = ready.send(SENTENCE, user="Uming")                                 # 沒有預設 LLM 結果 → 規則備援
    assert "金額寫了不只一個" in out and expenses(ready) == []


# ---- MP-01 多人一起付：寫出來的總額＝各筆加總 → 放行 ----

def test_multi_payers_written_total_equals_sum(ready, fake_line, fake_extractor):
    out = preview(ready, fake_extractor, item("住宿", "8000", payer="m2"), item("住宿", "4000", payer="m3"),
                  text="住宿 12000 阿明付 8000 小王付 4000", user="Uuser1")
    assert out.startswith("🧾 一次記 2 筆")
    tap(ready, choice_buttons(fake_line)["全部記下（2 筆）"], user="Uuser1")
    rows = ready.rows("SELECT amount_minor, payer_member_id FROM expenses ORDER BY seq_no")
    assert [(r["amount_minor"], r["payer_member_id"]) for r in rows] == [(800000, 2), (400000, 3)]


def test_multi_payers_total_mismatch_rejected(ready, fake_extractor):
    out = preview(ready, fake_extractor, item("住宿", "8000", payer="m2"), item("住宿", "3000", payer="m3"),
                  text="住宿 12000 阿明付 8000 小王付 3000", user="Uuser1")
    assert "金額跟你寫的數字對不上" in out and expenses(ready) == []


def test_multi_extra_number_not_total_still_rejected(ready, fake_extractor):
    """剩下兩個沒用到的數字（就算其中一個等於加總）→ 照舊擋。"""
    out = preview(ready, fake_extractor, item("午餐", "480"), item("酒", "1200"),
                  text="午餐 480 酒 1200 共 1680 飲料 30", user="Uuser1")
    assert "金額跟你寫的數字對不上" in out and expenses(ready) == []


def test_same_payer_coincident_sum_rejected(ready, fake_extractor):
    """Codex r1：「午餐 480 酒 1200 住宿 1680」漏了住宿，480＋1200 剛好＝1680 → 付款人相同，不當成總額，照舊擋。"""
    out = preview(ready, fake_extractor, item("午餐", "480"), item("酒", "1200"),
                  text="午餐 480 酒 1200 住宿 1680", user="Uuser1")
    assert "金額跟你寫的數字對不上" in out and expenses(ready) == []


def test_different_payers_separate_purchases_rejected(ready, fake_extractor):
    """Codex r2：付款人不同但是獨立的幾筆（描述不同），加總巧合 → 不當成總額。"""
    out = preview(ready, fake_extractor, item("午餐", "480", payer="m2"), item("酒", "1200", payer="m3"),
                  text="午餐 480 阿明付，酒 1200 小王付，住宿 1680", user="Uuser1")
    assert "金額跟你寫的數字對不上" in out and expenses(ready) == []


def test_sender_payer_written_two_ways_is_same_payer(ready, fake_extractor):
    """Codex r2：傳訊的人 m1，一筆寫 m1、一筆沒寫（＝傳訊的人）→ 同一個付款人，不放行。"""
    out = preview(ready, fake_extractor, item("住宿", "8000", payer="m1"), item("住宿", "4000"),
                  text="住宿 12000 我付 8000 4000", user="Uuser1")
    assert "金額跟你寫的數字對不上" in out and expenses(ready) == []


def test_multi_payers_different_split_rejected(ready, fake_extractor):
    """Codex r3：同一筆消費拆成兩個付款人，分攤的人卻不一樣（一筆讀成付款人自己負擔）→ 不放行。"""
    out = preview(ready, fake_extractor, item("計程車", "400", ["m2"], payer="m2"),
                  item("計程車", "200", ["m1", "m2", "m3"], payer="m1"),
                  text="計程車600 阿明付400 我付200 我跟阿明小王分", user="Uuser1")
    assert "金額跟你寫的數字對不上" in out and expenses(ready) == []
    out = preview(ready, fake_extractor, item("計程車", "400", ["m1", "m2", "m3"], payer="m2"),
                  item("計程車", "200", ["m3", "m2", "m1"], payer="m1"),
                  text="計程車600 阿明付400 我付200 我跟阿明小王分", user="Uuser1")
    assert out.startswith("🧾 一次記 2 筆")                                # 順序不同仍是同一組人


# ---- MP-02 名稱結尾的付款人加註「晚餐(我付)」：比對與記帳都去掉 ----

DINNER = "晚餐3000 我付2000 阿明付1000"


def dinner(bot, fake_extractor, mine, ming, payer="m1", text=DINNER):
    return preview(bot, fake_extractor, item(mine, "2000", payer=payer), item(ming, "1000", payer="m2"),
                   text=text, user="Uuser1")


def assert_blocked(bot, out):
    assert "金額跟你寫的數字對不上" in out and expenses(bot) == []
    assert bot.rows("SELECT count(*) FROM pending_choices")[0][0] == 0


@pytest.mark.parametrize("mine, ming, payer", [
    ("晚餐（Remus付）", "晚餐（阿明付）", "m1"),
    ("晚餐(我付)", "晚餐(阿明付)", "m1"),
    ("晚餐(Remus付)", "晚餐(阿明付)", "m1"),
    ("晚餐(我付)", "晚餐(阿明付)", None),            # 付款人沒寫＝傳訊的人
    ("晚餐 (remus 付)", "晚餐", "m1"),               # 大小寫、空白；只有一筆加註
    ("晚餐(R付)", "晚餐(明仔付)", "m1"),             # 別名
    ("晚餐(m1付)", "晚餐(m2付)", "m1"),              # 代號
])
def test_payer_note_dropped(ready, fake_line, fake_extractor, mine, ming, payer):
    ready.send("別名 R")
    ready.send("別名 明仔", user="Uming")
    out = dinner(ready, fake_extractor, mine, ming, payer)
    assert out.startswith("🧾 一次記 2 筆（共 MYR 3,000.00）")
    card = texts(fake_line.replies[-1])
    assert card[1:3] == ["1. 晚餐", "MYR 2,000.00"] and card[4:6] == ["2. 晚餐", "MYR 1,000.00"]
    assert expenses(ready) == []
    tap(ready, choice_buttons(fake_line)["全部記下（2 筆）"])
    rows = ready.rows("SELECT e.description, e.amount_minor, e.payer_member_id, "
                      "(SELECT group_concat(member_id) FROM (SELECT member_id FROM expense_shares s "
                      "WHERE s.expense_id=e.expense_id ORDER BY member_id)) FROM expenses e ORDER BY e.seq_no")
    assert [tuple(r) for r in rows] == [("晚餐", 200000, 1, "1,2,3,4"), ("晚餐", 100000, 2, "1,2,3,4")]


def test_payer_note_uses_whole_sentence_payer(ready, fake_extractor):
    """那筆沒寫付款人 → 用整句的付款人比，不是傳訊的人。"""
    for mine, ok in (("晚餐(小王付)", True), ("晚餐(我付)", False)):
        out = preview(ready, fake_extractor, item(mine, "2000"), item("晚餐(阿明付)", "1000", payer="m2"),
                      text="晚餐3000 小王付2000 阿明付1000", user="Uuser1", payer="m3")
        assert out.startswith("🧾 一次記 2 筆") is ok
        assert ("金額跟你寫的數字對不上" in out) is not ok


@pytest.mark.parametrize("mine, ming", [
    ("晚餐(阿明付)", "晚餐(Remus付)"),                # 括號的人跟那筆的付款人相反
    ("晚餐(我付)", "晚餐(我付)"),                     # 「我」不是阿明那筆的付款人
    ("晚餐(我付)", "晚餐(小王付)"),
    ("晚餐(我付)", "晚餐(路人付)"),                   # 不在名單上
    ("晚餐(我付)", "晚餐(飲料)"),
    ("晚餐(第一攤)", "晚餐(第二攤)"),
    ("晚餐(我)", "晚餐(阿明)"),                       # 沒有「付」
    ("晚餐(我付)加點", "晚餐(阿明付)加點"),           # 不在結尾
    ("晚餐(我付)", "午餐(阿明付)"),                   # 去掉後還是兩件事
    ("(我付)", "(阿明付)"),                           # 去掉後沒有名稱 → 不動
    (None, None),                                     # 兩筆都沒有名稱：看不出是同一筆消費
])
def test_other_notes_still_rejected(ready, fake_extractor, mine, ming):
    assert_blocked(ready, dinner(ready, fake_extractor, mine, ming))


def test_payer_note_keeps_other_guards(ready, fake_extractor):
    """有付款人加註也不放寬 MP-01：漏記一筆、加總不符、付款人相同、分攤不同 → 照舊擋。"""
    assert_blocked(ready, preview(ready, fake_extractor, item("午餐(我付)", "480"), item("酒(我付)", "1200"),
                                  text="午餐 480 酒 1200 住宿 1680", user="Uuser1"))
    assert_blocked(ready, preview(ready, fake_extractor, item("午餐(我付)", "480", payer="m1"),   # 付款人不同、品名不同
                                  item("酒(阿明付)", "1200", payer="m2"),
                                  text="午餐 480 我付 酒 1200 阿明付 住宿 1680", user="Uuser1"))
    assert_blocked(ready, dinner(ready, fake_extractor, "晚餐(我付)", "晚餐(阿明付)",
                                 text="晚餐3500 我付2000 阿明付1000"))
    assert_blocked(ready, preview(ready, fake_extractor, item("晚餐(我付)", "2000", payer="m1"),
                                  item("晚餐(我付)", "1000"), text="晚餐3000 我付2000 1000", user="Uuser1"))
    assert_blocked(ready, preview(ready, fake_extractor, item("晚餐(我付)", "2000", ["m1"], payer="m1"),
                                  item("晚餐(阿明付)", "1000", payer="m2"), text=DINNER, user="Uuser1"))


def test_plain_items_and_single_keep_note(ready, fake_line, fake_extractor):
    """沒用到總額例外的多筆、單筆：名稱一字不變。"""
    preview(ready, fake_extractor, item("晚餐(我付)", "2000", payer="m1"), item("晚餐(阿明付)", "1000", payer="m2"),
            text="晚餐 我付2000 阿明付1000", user="Uuser1")
    tap(ready, choice_buttons(fake_line)["全部記下（2 筆）"])
    fake_extractor.text_results = [intent("expense", amount="500", description="宵夜(我付)", payer="m1")]
    ready.send("宵夜 500 我付", user="Uuser1")
    names = [r[0] for r in ready.rows("SELECT description FROM expenses ORDER BY seq_no")]
    assert names == ["晚餐(我付)", "晚餐(阿明付)", "宵夜(我付)"]


@pytest.mark.parametrize("mine, ming", [("晚餐", "晚餐"), ("晚餐(我付)", "晚餐(阿明付)")])
def test_unmatched_payer_never_becomes_sender(ready, fake_extractor, mine, ming):
    """「明付1000」：模型對到阿明，但原文沒有他的暱稱或別名 → 請他寫清楚，不能記成傳訊的人付。"""
    out = dinner(ready, fake_extractor, mine, ming, text="晚餐3000 我付2000 明付1000")
    assert "第 2 筆「晚餐」看不出是誰付的" in out and expenses(ready) == []
    assert ready.rows("SELECT count(*) FROM pending_choices")[0][0] == 0
    ready.send("別名 明", user="Uming")
    assert dinner(ready, fake_extractor, mine, ming, text="晚餐3000 我付2000 明付1000").startswith("🧾 一次記 2 筆")
