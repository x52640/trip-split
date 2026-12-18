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
