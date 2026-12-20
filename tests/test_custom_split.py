"""指定金額分攤（SPEC §8.4a，2026-12-10 通用格式）：portions（這筆錢由這些人平分）＋rest（剩下的由誰平分）。
份額計算、LLM 路徑的事實檢查與提問、改帳、結算、卡片、v14 migration。

起因：「臭豆腐 280元 M付的, R 只需要給我 100 就可」記成 140/140；「晚餐2000, 酒500 M 喝的，其他平分」被拆成兩筆；
「晚餐一共8000, 酒錢2000 阿明,小王平分，剩下大家均分」舊格式（total／item）裝不下只能反問。
"""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import pytest

from app import intent as intent_mod
from app.commands.expenses import quote_form
from app.db import MIGRATIONS, connect, migrate
from app.extractor import ExtractorError
from app.extractor.base import parse_text_intent
from app.ledger import LedgerError, compute_shares

from .conftest import intent
from .test_choices_flex import choice_buttons, tap
from .test_clarify import answer, clarify_rows
from .test_entry_ux import plain
from .test_flex import walk


@pytest.fixture
def settings(settings):
    return dataclasses.replace(settings, settle_flex=True)


@pytest.fixture
def ready(bot):
    bot.setup_roster()        # m1 Remus(Uuser1) m2 阿明(Uming) m3 小王(Uwang) m4 阿傑(Ujie)
    bot.n = 100
    return bot


def shares(bot, seq=1) -> dict[str, int]:
    return {r[0]: r[1] for r in bot.rows(
        "SELECT m.nickname, s.share_minor FROM expense_shares s JOIN expenses e USING (expense_id) "
        "JOIN members m ON m.member_id=s.member_id WHERE e.seq_no=?", (seq,))}


def spec(bot, seq=1) -> dict | None:
    row = bot.rows("SELECT split_spec FROM expenses WHERE seq_no=?", (seq,))[0]
    return json.loads(row[0]) if row[0] else None


def expenses(bot):
    return bot.rows("SELECT * FROM expenses ORDER BY seq_no")


def custom(amount=None, portions=(), rest=None, **kw) -> dict:
    """portions：[(金額, [key…])]；rest：剩下的錢由誰平分（[]＝沒有剩下）。"""
    r = intent(amount=amount, **kw)
    r["portions"] = [{"amount": a, "members": list(ms)} for a, ms in portions]
    r["rest"] = {"members": list(rest)} if rest is not None else None
    return r


def opt(label, amount, portions=(), rest=None, **kw) -> dict:
    return {"label": label, "resolved": {"intent": "expense", "amount": amount,
                                         "portions": [{"amount": a, "members": list(ms)} for a, ms in portions],
                                         "rest": {"members": list(rest)} if rest is not None else None, **kw}}


def texts_of(fake_line) -> str:
    return json.dumps(fake_line.replies[-1]["messages"], ensure_ascii=False)


# ---- 份額計算（ledger.compute_shares）----

def sp(portions, rest):
    return {"portions": [{"amount": a, "members": ms} for a, ms in portions], "rest": rest}


def test_portion_plus_rest_rounding():
    # 100.00：阿明 10.00，剩 90.00 由其他 3 人平分
    assert compute_shares(10000, [1, 2, 3, 4], 1, sp([(1000, [2])], [1, 3, 4])) == \
        [(1, 3000), (2, 1000), (3, 3000), (4, 3000)]
    # 剩 100.00 分給 3 人：零頭照 §8.4（付款人先）
    assert compute_shares(10100, [1, 2, 3, 4], 3, sp([(100, [2])], [1, 3, 4])) == \
        [(3, 3334), (1, 3333), (2, 100), (4, 3333)]


def test_no_split_is_split_equal():
    assert compute_shares(10000, [1, 2], 1, None) == compute_shares(10000, [1, 2], 1, {}) == [(1, 5000), (2, 5000)]


def test_two_people_portion_and_everyone_rest():
    """酒 2000 阿明、小王平分，剩 6000 四人平分 → 阿明 2500、小王 2500、其他 1500。"""
    assert compute_shares(800000, [1, 2, 3, 4], 1, sp([(200000, [2, 3])], [1, 2, 3, 4])) == \
        [(1, 150000), (2, 250000), (3, 250000), (4, 150000)]
    # 酒 500 在 2000 裡面歸 M，剩 1500 兩人平分 → M 1250、R 750
    assert compute_shares(200000, [1, 2], 1, sp([(50000, [2])], [1, 2])) == [(1, 75000), (2, 125000)]


def test_portion_rounding_per_portion():
    # 100.00 由 3 人分（33.34／33.33／33.33，付款人 2 先），剩 0.01 給 4
    assert compute_shares(10001, [1, 2, 3, 4], 2, sp([(10000, [1, 2, 3])], [4])) == \
        [(2, 3334), (1, 3333), (3, 3333), (4, 1)]


def test_no_rest_must_sum_exactly():
    assert compute_shares(28000, [1, 2], 2, sp([(10000, [1]), (18000, [2])], [])) == [(2, 18000), (1, 10000)]
    with pytest.raises(LedgerError, match="跟總額"):
        compute_shares(28000, [1, 2], 2, sp([(10000, [1]), (17000, [2])], []))


@pytest.mark.parametrize("split, msg", [
    (sp([(28000, [1])], [2]), "其他人分不到"),          # 剩下的人分到 0
    (sp([(30000, [1])], [2]), "其他人分不到"),          # 加總 > 總額
    (sp([(100, [9])], [1, 2]), "必須是分攤者"),
    (sp([(0, [1])], [2]), "大於 0"),
    (sp([(100, [])], [1, 2]), "寫給誰"),
    (sp([(100, [1, 1])], [2]), "寫給誰"),
])
def test_split_invalid(split, msg):
    with pytest.raises(LedgerError, match=msg):
        compute_shares(28000, [1, 2], 2, split)


# ---- LLM 路徑 ----

def test_stinky_tofu_sentence(ready, fake_extractor, fake_line):
    """事故原句：總額 280、Remus 只出 100、付款人阿明 → 阿明 180。不問、直接記。"""
    fake_extractor.text_results = [custom("280", [("100", ["m1"])], ["m2"], payer="m2", description="臭豆腐")]
    out = ready.send("臭豆腐 280元 阿明付的, Remus 只需要給我 100 就可", user="Uming")
    assert "#1" in out
    e = expenses(ready)[0]
    assert (e["amount_minor"], e["payer_member_id"]) == (28000, 2)
    assert shares(ready) == {"Remus": 10000, "阿明": 18000}
    assert spec(ready) == {"portions": [{"amount": 10000, "members": [1]}], "rest": [2]}
    card = texts_of(fake_line)
    assert "分攤（自訂）" in card and "180.00" in card and "100.00" in card and "每人" not in card
    assert "Remus 100.00；其餘 180.00 由 阿明 平分" in card
    audit = json.loads(ready.rows("SELECT after_json FROM audit_log WHERE action='create'")[0][0])
    assert audit["split"] == {"portions": [{"amount": 10000, "members": [1]}], "rest": [2]}
    assert "Remus → 阿明" in ready.send("結算") and "100.00" in ready.line.texts()[-1]


def test_wine_inside_total_one_expense(ready, fake_extractor, fake_line):
    """「晚餐2000, 酒500 阿明喝的，其他平分」（兩人）：一筆 2000，阿明 1250、Remus 750。"""
    fake_extractor.text_results = [custom("2000", [("500", ["m2"])], ["m1", "m2"], description="晚餐")]
    assert "#1" in ready.send("晚餐2000, 酒500 阿明喝的，其他我跟阿明平分")
    assert len(expenses(ready)) == 1 and expenses(ready)[0]["amount_minor"] == 200000
    assert shares(ready) == {"Remus": 75000, "阿明": 125000}


def test_pair_portion_rest_everyone(ready, fake_extractor, fake_line):
    """「晚餐一共8000, 酒錢2000 阿明,小王平分，剩下大家均分」：阿明 2500、小王 2500、其他各 1500。"""
    fake_extractor.text_results = [custom("8000", [("2000", ["m2", "m3"])], ["m1", "m2", "m3", "m4"],
                                          description="晚餐")]
    assert "#1" in ready.send("晚餐一共8000, 酒錢2000 阿明,小王平分，剩下大家均分")
    assert shares(ready) == {"Remus": 150000, "阿明": 250000, "小王": 250000, "阿傑": 150000}
    assert "阿明、小王 分 2,000.00；其餘 6,000.00 由 4 人平分" in texts_of(fake_line)


def test_text_reply_lists_each_amount():
    from app import format as fmt
    assert fmt.shares_text([("阿明", 18000), ("Remus", 10000)]) == "阿明 180.00、Remus 100.00"


def test_llm_computed_remainder_accepted(ready, fake_extractor):
    """LLM 把 180 自己算出來（原文沒有）、沒給 rest：正好是剩下的錢 → 當成 rest，結果一樣。"""
    fake_extractor.text_results = [custom("280", [("100", ["m1"]), ("180", ["m2"])], [], payer="m2")]
    assert "#1" in ready.send("臭豆腐 280 阿明付 Remus 只要出 100", user="Uming")
    assert shares(ready) == {"Remus": 10000, "阿明": 18000}
    assert spec(ready) == {"portions": [{"amount": 10000, "members": [1]}], "rest": [2]}


def test_all_explicit_without_total(ready, fake_extractor):
    """「我 180、阿明 100」：沒寫總額，每筆都寫了、沒有剩下 → 總額＝加總。"""
    fake_extractor.text_results = [custom("280", [("180", ["m1"]), ("100", ["m2"])], [], description="宵夜")]
    assert "#1" in ready.send("宵夜 我 180、阿明 100")
    assert expenses(ready)[0]["amount_minor"] == 28000
    assert shares(ready) == {"Remus": 18000, "阿明": 10000}


def test_derived_total_needs_every_amount_written(ready, fake_extractor):
    fake_extractor.text_results = [custom("280", [("180", ["m1"])], ["m2"])]
    assert intent_mod.ASK_AMOUNT in ready.send("宵夜 我 180")
    assert expenses(ready) == []


def test_portion_amount_not_in_text_asks_long_press(ready, fake_extractor, fake_line):
    """金額不是原文的數字 → 問（模型沒給選項：問題＋長按回覆，程式不自己補分法按鈕）。"""
    fake_extractor.text_results = [custom("280", [("120", ["m1"])], ["m2"], payer="m2")]
    out = ready.send("臭豆腐 280 阿明付 Remus 只要出 100", user="Uming")
    assert intent_mod.ASK_SHARES in out and intent_mod.ASK_HINT in out
    assert len(clarify_rows(ready)) == 1 and expenses(ready) == []


def test_sum_over_total_asks(ready, fake_extractor):
    fake_extractor.text_results = [custom("280", [("200", ["m2"]), ("100", ["m3"])], ["m1"], description="晚餐")]
    out = ready.send("晚餐 280 阿明 200 小王 100")
    assert intent_mod.ASK_SHARES_SUM.format(fixed="300", total="280") in out
    assert expenses(ready) == []


def test_portion_equal_to_total_with_rest_asks(ready, fake_extractor):
    fake_extractor.text_results = [custom("280", [("280", ["m1"])], ["m2"], payer="m2")]
    assert "要怎麼分" in ready.send("臭豆腐 280 阿明付", user="Uming")
    assert expenses(ready) == []


def test_portion_member_not_active_asks(ready, fake_extractor):
    fake_extractor.text_results = [custom("280", [("100", ["m9"])], ["m1", "m2"])]
    assert intent_mod.ASK_SPLIT in ready.send("臭豆腐 280 小王 100 我跟阿明分")
    assert expenses(ready) == []


def test_ratio_question_long_press(ready, fake_extractor, fake_line):
    """比例（「阿明出兩份」）存不了：LLM 問、沒給選項 → 問題＋長按回覆；回答金額後記帳。"""
    fake_extractor.text_results = [
        intent(amount="300", payer="m1", participants=["m1", "m2"], clarify="阿明要出多少錢？"),
        custom("300", [("200", ["m2"])], ["m1"], payer="m1")]
    out = ready.send("晚餐 300 我付 阿明出兩份")
    assert "阿明要出多少" in out and intent_mod.ASK_HINT in out
    assert "#1" in answer(ready, "阿明 200")
    assert fake_extractor.text_calls[-1]["followup"][0]["a"] == "阿明 200"
    assert shares(ready) == {"Remus": 10000, "阿明": 20000}


def test_llm_options_show_computed_amounts(ready, fake_extractor, fake_line):
    """分法說不準：模型每種解讀給一個完整意圖 → 按鈕；卡片內文列每個解讀算出來的每人金額。"""
    r = intent(amount="1500", payer="m1", description="晚餐", clarify="600 是阿明點的，還是阿明總共只出 600？")
    r["options"] = [opt("600 是阿明點的", "1500", [("600", ["m2"])], ["m1", "m2"], payer="m1"),
                    opt("阿明總共出 600", "1500", [("600", ["m2"])], ["m1"], payer="m1")]
    fake_extractor.text_results = [r]
    ready.send("晚餐 1500 我付，阿明 600")
    btns = choice_buttons(fake_line)
    assert set(btns) == {"600 是阿明點的", "阿明總共出 600", "取消"}
    body = texts_of(fake_line)
    assert "600 是阿明點的：Remus 450、阿明 1,050" in body and "阿明總共出 600：Remus 900、阿明 600" in body
    assert intent_mod.SPLIT_HINT in body
    assert "#1" in tap(ready, btns["阿明總共出 600"])
    assert shares(ready) == {"Remus": 90000, "阿明": 60000}


def test_single_split_option_still_card(ready, fake_extractor, fake_line):
    r = intent(amount="280", payer="m2", clarify="Remus 出 100 嗎？")
    r["options"] = [opt("Remus 出 100", "280", [("100", ["m1"])], ["m2"], payer="m2")]
    fake_extractor.text_results = [r]
    ready.send("臭豆腐 280 阿明付 Remus 100", user="Uming")
    assert set(choice_buttons(fake_line)) == {"Remus 出 100", "取消"}


def test_llm_option_amount_not_in_text_rejected_on_press(ready, fake_extractor, fake_line):
    r = intent(amount="280", payer="m2", clarify="怎麼分？")
    r["options"] = [opt("Remus 出 90", "280", [("90", ["m1"])], ["m2"], payer="m2"),
                    opt("平分", "280", payer="m2", participants=["m1", "m2"])]
    fake_extractor.text_results = [r]
    ready.send("臭豆腐 280 阿明付 Remus 100", user="Uming")
    out = tap(ready, choice_buttons(fake_line)["Remus 出 90"], user="Uming")
    assert intent_mod.ASK_SHARES in out and expenses(ready) == []


def test_multi_items_with_portions_not_split_silently(ready, fake_extractor):
    r = custom(None, [("100", ["m2"])], ["m1"])
    r["items"] = [{"description": "午餐", "amount": "480", "payer": None, "participants": None, "exclude": []},
                  {"description": "酒", "amount": "300", "payer": None, "participants": None, "exclude": []}]
    fake_extractor.text_results = [r]
    assert ready.send("午餐480 酒300 阿明只出 100") == intent_mod.MULTI_SHARES
    assert expenses(ready) == []


def test_multi_items_with_portions_and_question_still_fixed_message(ready, fake_extractor):
    """多筆＋指定金額，模型又設了 needs_clarification → 還是固定請拆開，不出答不了的 ❓ 提問。"""
    r = custom(None, [("300", ["m2", "m3"])], ["m1", "m2", "m3", "m4"])
    r["items"] = [{"description": "超市", "amount": "1500", "payer": None, "participants": None, "exclude": []},
                  {"description": "水", "amount": "120", "payer": None, "participants": None, "exclude": []}]
    r.update(needs_clarification=True, clarification_reason="請分開記")
    fake_extractor.text_results = [r]
    assert ready.send("超市1500 其中零食300給阿明小王 另外買水120大家分") == intent_mod.MULTI_SHARES
    assert expenses(ready) == []


def test_ordinary_sentence_unchanged(ready, fake_extractor):
    fake_extractor.text_results = [intent(amount="120", description="晚餐")]
    assert "#1" in ready.send("晚餐 120 全部分")
    assert shares(ready) == {"Remus": 3000, "阿明": 3000, "小王": 3000, "阿傑": 3000} and spec(ready) is None


def test_llm_unavailable_rule_path_unchanged(ready, fake_extractor):
    """LLM 不可用：規則不解析指定金額（兩個數字 → 照舊回規則的錯誤，不記成平分）。"""
    fake_extractor.text_results = [ExtractorError("timeout")]
    out = ready.send("臭豆腐 280 阿明付 Remus 只要出 100")
    assert expenses(ready) == [] and "❓" not in out


def test_schema_portions_parsing():
    ti = parse_text_intent(custom("280", [("100", ["m1"])], ["m2"]))
    assert ti.portions == [("100", ["m1"])] and ti.rest_keys == ["m2"]
    old = parse_text_intent(intent(amount="280"))                # 舊輸出沒有 portions／rest／understanding 也可以
    assert old.portions == [] and old.rest_keys == [] and old.understanding is None
    with pytest.raises(ExtractorError):
        parse_text_intent(custom("280", [("1.234", ["m1"])], []))
    with pytest.raises(ExtractorError):
        parse_text_intent(custom("280", [("100", [])], []))


def test_understanding_first_and_kept():
    from app.extractor.schemas import TEXT_SCHEMA
    assert TEXT_SCHEMA["required"][0] == "understanding" and next(iter(TEXT_SCHEMA["properties"])) == "understanding"
    r = {**custom("280", [("100", ["m1"])], ["m2"]), "understanding": "阿明付 280；Remus 出 100；剩下阿明"}
    ti = parse_text_intent(r)
    assert ti.understanding == "阿明付 280；Remus 出 100；剩下阿明" and ti.raw["understanding"] == ti.understanding


def test_understanding_not_shown_to_user(ready, fake_extractor, fake_line):
    r = {**intent(amount="120", description="晚餐"), "understanding": "秘密理解句"}
    fake_extractor.text_results = [r]
    ready.send("晚餐 120 全部分")
    assert "秘密理解句" not in texts_of(fake_line)


def test_understanding_stored_with_event_and_purged(ready, fake_extractor, caplog):
    """理解（含訊息內容）存在事件原文 payload_json 旁邊、不進 app log、不進 result_json；
    到期整群刪除時跟原文一起刪掉。"""
    import logging
    caplog.set_level(logging.INFO)
    fake_extractor.text_results = [{**intent(amount="120", description="晚餐"), "understanding": "祕密理解句"}]
    ready.send("晚餐 120 全部分", eid="U1")
    payload, result = ready.rows("SELECT payload_json, result_json FROM event_jobs WHERE webhook_event_id='U1'")[0]
    assert json.loads(payload)["llm_understanding"] == "祕密理解句"
    assert "祕密" not in (result or "")
    assert "祕密" not in caplog.text and "understanding=有" in caplog.text
    from .test_group_deletion import make_due, set_mode, tick
    set_mode(ready, "on")
    make_due(ready)
    assert len(tick(ready)["deleted"]) == 1                                  # 到期整群刪除：事件原文跟著刪
    assert ready.rows("SELECT COUNT(*) FROM event_jobs WHERE webhook_event_id='U1'")[0][0] == 0


# ---- 改帳 ----

def record(ready, fake_extractor):
    fake_extractor.text_results = [custom("280", [("100", ["m1"])], ["m2"], payer="m2")]
    assert "#1" in ready.send("臭豆腐 280 阿明付 Remus 只要出 100", user="Uming")


def test_edit_set_custom_and_reset(ready, fake_extractor, fake_line):
    fake_extractor.text_results = [intent(amount="300", payer="m2", participants=["m1", "m2", "m3"])]
    ready.send("晚餐 300 阿明付 我 阿明 小王分")
    assert shares(ready) == {"Remus": 10000, "阿明": 10000, "小王": 10000}
    out = ready.send("改 #1 分 小王 60 我 阿明")
    assert shares(ready) == {"Remus": 12000, "阿明": 12000, "小王": 6000}
    assert spec(ready) == {"portions": [{"amount": 6000, "members": [3]}], "rest": [1, 2]}
    assert "✏️ 已修改" in out and "分攤（自訂）" in texts_of(fake_line)
    ready.send("改 #1 分 我150 阿明150")                      # 名字黏著金額、全部指定
    assert shares(ready) == {"Remus": 15000, "阿明": 15000} and spec(ready)["rest"] == []
    ready.send("改 #1 分 平分")                                # 改回平分（原本的人）
    assert shares(ready) == {"Remus": 15000, "阿明": 15000} and spec(ready) is None
    ready.send("改 #1 分 全部 平分")
    assert shares(ready) == {"Remus": 7500, "阿明": 7500, "小王": 7500, "阿傑": 7500}


@pytest.mark.parametrize("arg, msg", [
    ("分 小王 300 我", "其他人分不到"),
    ("分 小王 100 我 150", "跟總額"),
    ("分 100 我", "前面要寫是誰的"),
    ("分 全部 100", "前面要寫是誰的"),
    ("分 小王 1.234 我", "兩位小數"),
])
def test_edit_custom_invalid(ready, fake_extractor, arg, msg):
    fake_extractor.text_results = [intent(amount="300", payer="m2", participants=["m1", "m2", "m3"])]
    ready.send("晚餐 300 阿明付 我 阿明 小王分")
    assert msg in ready.send(f"改 #1 {arg}")
    assert shares(ready) == {"Remus": 10000, "阿明": 10000, "小王": 10000}


def test_edit_amount_keeps_portions(ready, fake_extractor):
    """改金額：保留指定的金額，剩下的錢由 rest 重新平分。"""
    record(ready, fake_extractor)
    ready.send("改 #1 金額 300", user="Uming")
    assert shares(ready) == {"Remus": 10000, "阿明": 20000}
    ready.send("改 #1 付款人 Remus", user="Uming")              # 改付款人也保留
    assert shares(ready) == {"Remus": 10000, "阿明": 20000} and spec(ready) is not None
    out = ready.send("改 #1 金額 80", user="Uming")              # 指定的比新金額還多 → 不改，教他一起改分攤
    assert "有指定個人金額" in out and "分 平分" in out
    assert expenses(ready)[0]["amount_minor"] == 30000


def test_edit_amount_pair_portion_recomputes(ready, fake_extractor):
    fake_extractor.text_results = [custom("8000", [("2000", ["m2", "m3"])], ["m1", "m2", "m3", "m4"])]
    ready.send("晚餐一共8000, 酒錢2000 阿明,小王平分，剩下大家均分")
    ready.send("改 #1 金額 10000")                             # 剩 8000 四人平分，阿明、小王再各加 1000
    assert shares(ready) == {"Remus": 200000, "阿明": 300000, "小王": 300000, "阿傑": 200000}


def test_edit_amount_no_rest_must_change_split(ready, fake_extractor):
    fake_extractor.text_results = [custom("280", [("180", ["m1"]), ("100", ["m2"])], [])]
    ready.send("宵夜 我 180、阿明 100")
    assert "有指定個人金額" in ready.send("改 #1 金額 300")
    assert "#1" in ready.send("改 #1 分 平分") and shares(ready) == {"Remus": 14000, "阿明": 14000}
    ready.send("改 #1 金額 300")
    assert shares(ready) == {"Remus": 15000, "阿明": 15000}


def test_quote_reply_reset_and_custom(ready, fake_extractor, fake_line):
    record(ready, fake_extractor)
    card_id = ready.line.sent_ids[-1][0]
    plain(ready, "平分", quoted=card_id, user="Uming")
    assert shares(ready) == {"Remus": 14000, "阿明": 14000} and spec(ready) is None
    plain(ready, "分 Remus 50 阿明", quoted=card_id, user="Uming")
    assert shares(ready) == {"Remus": 5000, "阿明": 23000}
    assert len(fake_extractor.text_calls) == 1                      # 固定格式，不問 LLM


@pytest.mark.parametrize("text, form", [
    ("平分", ("分", "平分")), ("改回平分", ("分", "平分")), ("改成平分", ("分", "平分")),
    ("大家平分", ("分", "全部 平分")), ("分 阿明 100 我", ("分", "阿明 100 我")),
])
def test_quote_forms(text, form):
    assert quote_form(text) == form


def test_quote_plan_shows_custom_shares_to_llm(ready, fake_extractor):
    record(ready, fake_extractor)
    card_id = ready.line.sent_ids[-1][0]
    fake_extractor.text_results = [{**intent("chat")}]
    plain(ready, "Remus 其實要出 120", quoted=card_id, user="Uming")
    entry = fake_extractor.text_calls[-1]["quoted_entry"]
    assert entry["shares"] == {"m1": "100.00", "m2": "180.00"}


# ---- 選擇卡的 payload（JSON 來回）與 migration ----

def test_foreign_currency_keeps_split(ready, fake_extractor, fake_line):
    r = custom("280", [("100", ["m1"])], ["m2"], payer="m2")
    r["currency"] = "ZAR"                       # 不支援的幣別（多幣別 C 批起 USD 直接記）
    fake_extractor.text_results = [r]
    ready.send("臭豆腐 南非幣 280 阿明付 Remus 只要出 100", user="Uming")
    btns = choice_buttons(fake_line)
    assert "分攤：阿明 180.00、Remus 100.00" in texts_of(fake_line)
    tap(ready, next(v for k, v in btns.items() if "TWD" in k), user="Uming")
    assert shares(ready) == {"Remus": 10000, "阿明": 18000} and spec(ready)["rest"] == [2]


def _v13_db(tmp_path: Path) -> Path:
    path = tmp_path / "ledger.db"
    conn = connect(path)
    for sql in MIGRATIONS[:13]:
        for stmt in sql.split(";"):
            if stmt.strip():
                conn.execute(stmt)
    conn.execute("PRAGMA user_version = 13")
    conn.execute("INSERT INTO groups (group_id, created_at) VALUES ('G', 'x')")
    for i in range(1, 5):
        conn.execute("INSERT INTO members (group_id, line_user_id, display_name) VALUES ('G',?,?)",
                     (f"U{i}", f"u{i}"))
    conn.execute("INSERT INTO event_jobs (webhook_event_id, group_id, event_type, payload_json, event_at, "
                 "first_received_at, state, updated_at) VALUES ('E','G','t','{}','x','x','completed','x')")

    def exp(seq, amount, payer, rows):
        eid = conn.execute("INSERT INTO expenses (group_id, seq_no, payer_member_id, amount_minor, currency, "
                           "occurred_on, source, source_event_id, source_item_index, created_by, created_at, "
                           "updated_at) VALUES ('G',?,?,?,'TWD','2027-01-09','text','E',?,'U1','x','x')",
                           (seq, payer, amount, seq)).lastrowid
        conn.executemany("INSERT INTO expense_shares (expense_id, member_id, share_minor, fixed, item_minor) "
                         "VALUES (?,?,?,?,?)", [(eid, *r) for r in rows])
    exp(1, 28000, 2, [(1, 10000, 1, 0), (2, 18000, 0, 0)])                 # total：Remus 總共 100
    exp(2, 150000, 1, [(1, 45000, 0, 0), (2, 105000, 0, 60000)])           # item：酒 600 是阿明的
    exp(3, 100000, 1, [(1, 10000, 1, 0), (2, 60000, 0, 30000), (3, 30000, 0, 0)])   # 混合
    exp(4, 12000, 1, [(1, 6000, 0, 0), (2, 6000, 0, 0)])                   # 平分
    conn.close()
    return path


def test_migration_v14_converts_v13_custom(tmp_path: Path):
    from app import ledger
    path = _v13_db(tmp_path)
    assert migrate(path) == len(MIGRATIONS)
    with connect(path) as c:
        got = {r["seq_no"]: (json.loads(r["split_spec"]) if r["split_spec"] else None, r)
               for r in c.execute("SELECT * FROM expenses")}
        assert got[1][0] == {"portions": [{"amount": 10000, "members": [1]}], "rest": [2]}
        assert got[2][0] == {"portions": [{"amount": 60000, "members": [2]}], "rest": [1, 2]}
        assert got[3][0] == {"portions": [{"amount": 10000, "members": [1]}, {"amount": 30000, "members": [2]}],
                             "rest": [2, 3]}
        assert got[4][0] is None
        for seq, (split, row) in got.items():          # 用新規格重算 = v13 存的份額
            stored = sorted(tuple(r) for r in c.execute(
                "SELECT member_id, share_minor FROM expense_shares WHERE expense_id=?", (row["expense_id"],)))
            ids = [m for m, _ in stored]
            assert sorted(ledger.compute_shares(row["amount_minor"], ids, row["payer_member_id"], split)) == stored
    assert migrate(path) == len(MIGRATIONS)                         # 重跑不動


def test_card_has_no_every_person_line_for_custom():
    from app import flex
    card = {"seq_no": 1, "description": "臭豆腐", "merchant": None, "currency": "TWD", "amount_minor": 28000,
            "payer": "阿明", "shares": [("阿明", 14000), ("Remus", 14000)], "needs_review": False, "notes": [],
            "custom": True, "split_note": "Remus 140.00；其餘 140.00 由 阿明 平分"}
    msg = flex.entry_message([card], "記帳")
    words = [n.get("text") for n in walk(msg) if n.get("type") == "text"]
    assert "分攤（自訂）" in words and not any("每人" in (w or "") for w in words)
    assert "Remus 140.00；其餘 140.00 由 阿明 平分" in words


def test_split_card_button_and_long_press_never_both(ready, fake_extractor, fake_line):
    """分法提問卡：按了按鈕 → 長按回覆的題目作廢；先長按回覆答了 → 按鈕作廢。不會記兩次。"""
    q = intent(amount="300", payer="m1", participants=["m1", "m2"], clarify="阿明要出多少？")
    q["options"] = [opt("平分", "300", payer="m1", participants=["m1", "m2"]),
                    opt("阿明出 200", "300", [("200", ["m2"])], ["m1"], payer="m1")]
    fake_extractor.text_results = [q]
    ready.send("晚餐 300 200 我付 阿明出兩份")
    card = ready.line.sent_ids[-1][0]
    tap(ready, choice_buttons(fake_line)["平分"])
    assert len(expenses(ready)) == 1 and clarify_rows(ready) == []
    plain(ready, "阿明 200", quoted=card)
    assert len(expenses(ready)) == 1

    fake_extractor.text_results = [q, custom("300", [("200", ["m2"])], ["m1"], payer="m1")]
    ready.send("晚餐 300 200 我付 阿明出兩份")
    btn = choice_buttons(fake_line)["平分"]
    assert "#2" in answer(ready, "阿明 200")
    assert "取消" in tap(ready, btn) and len(expenses(ready)) == 2


def test_every_ask_card_accepts_long_press(ready, fake_extractor, fake_line):
    """有按鈕的提問卡（不只分法）也能長按回覆回答；答了按鈕作廢。"""
    r = intent(description="水果", clarify="金額是 299 還是 29.9？")
    r["options"] = [{"label": "299", "resolved": {"intent": "expense", "amount": "299"}},
                    {"label": "29.9", "resolved": {"intent": "expense", "amount": "29.9"}}]
    fake_extractor.text_results = [r, intent(amount="29.9", description="水果")]
    ready.send("水果 299 29.9 全部分")
    btn = choice_buttons(fake_line)["299"]
    assert intent_mod.ASK_CARD_HINT in texts_of(fake_line) and len(clarify_rows(ready)) == 1
    assert "#1" in answer(ready, "29.9")
    assert "取消" in tap(ready, btn) and expenses(ready)[0]["amount_minor"] == 2990 and len(expenses(ready)) == 1


@pytest.mark.parametrize("text,numbers", [
    ("12月租金 大家分", []),                  # 「12月」是月份，不是金額（規則解析的數量表照舊）
    ("2包車用濕紙巾 300 全部分", ["300"]),    # 「2包」是數量
    ("買了3瓶水 大家分", []),
    ("KTV 4800 包廂費 3600 大家分", ["3600"]),  # 規則照舊排除；模型選 4800 由 intent._written 認（見上一個測試）
])
def test_rule_quantity_table_unchanged(text, numbers):
    from datetime import date
    from app.text_parser import normalize, parse_entry
    assert parse_entry(normalize(text), ["Remus", "阿明"], date(2026, 12, 17)).numbers == numbers


def test_quantity_from_model_never_auto_recorded(ready, fake_extractor):
    """數量（「2包」「2 碗」）模型拿去當金額 → 不自動記（出按鈕或問題都可以，但不入帳）。"""
    for text in ("2包車用濕紙巾 大家分", "我吃了 2 碗飯 大家分", "12 月租金 大家分"):
        amount = "12" if text.startswith("12") else "2"
        fake_extractor.text_results = [intent(amount=amount, participants=["m1", "m2", "m3", "m4"])]
        assert intent_mod.ASK_AMOUNT_QTY.format(amount=amount) in ready.send(text)   # 按鈕確認，不直接記
        assert expenses(ready) == []
    fake_extractor.text_results = [intent(amount="300", participants=["m1", "m2", "m3", "m4"])]
    assert "#1" in ready.send("2包車用濕紙巾 300 全部分")
    assert expenses(ready)[0]["amount_minor"] == 30000


def test_answer_button_keeps_text_reading_after_new_image(ready, fake_extractor, fake_line):
    """回找圖片落空改當文字記帳 → 出了提問卡；發話者按按鈕前又傳了一張圖 → 按鈕的答案照文字記帳處理
    （已知意圖不回找圖片），不因為現在找得到圖而變成「看不懂」或去讀新圖。"""
    from .conftest import image_at, post_events
    r = intent(clarify="這筆是多少錢？", description="水")
    everyone = ["m1", "m2", "m3", "m4"]
    r["options"] = [opt("一共 3 元", "3", participants=everyone), opt("每瓶 3 元", "9", participants=everyone)]
    fake_extractor.text_results = [r]
    ready.send("買了3瓶水 大家分")
    btns = choice_buttons(fake_line)
    post_events(ready.client, [image_at("I9", "900", ts=1_700_000_000_000 - 1000)])
    ready.drain()
    out = tap(ready, btns["一共 3 元"])
    # 文字記帳路徑照常驗證（3 是數量 → 先確認「金額是 3 嗎？」），不是「看不懂」，也沒有拿新圖去讀
    assert intent_mod.ASK_AMOUNT_QTY.format(amount="3") in out and intent_mod.UNCLEAR not in out
    assert expenses(ready) == [] and fake_extractor.calls == []


# ---- 模型說的金額，原文寫在數量單位前（「4800 包廂費」的包）→ 〔✅ 是〕〔✏️ 不是〕確認 ----

KTV = "KTV 4800 包廂費 3600 大家分，剩下的飲料是阿明小王兩個喝的"


def test_quantity_amount_confirm_yes_records(ready, fake_extractor, fake_line):
    """4800 被規則當數量（包＝量詞）：模型說金額 4800 → 不問開放式「金額是多少」，改按鈕確認；
    按〔✅ 是〕→ 照模型的理解記 4800（3600 全部分、剩下 1200 阿明小王分），不被同一個護欄再擋。"""
    fake_extractor.text_results = [custom("4800", [("3600", ["m1", "m2", "m3", "m4"])], ["m2", "m3"],
                                          description="KTV")]
    out = ready.send(KTV)
    assert intent_mod.ASK_AMOUNT_QTY.format(amount="4800") in out and intent_mod.ASK_AMOUNT not in out
    btns = choice_buttons(fake_line)
    assert set(btns) == {"✅ 是，記 4800", "✏️ 不是", "取消"}
    assert "阿明 1,500" in texts_of(fake_line)                    # 卡上看得到〔是〕的每人金額
    assert expenses(ready) == []
    assert "#1" in tap(ready, btns["✅ 是，記 4800"])
    assert expenses(ready)[0]["amount_minor"] == 480000
    assert shares(ready) == {"Remus": 90000, "阿明": 150000, "小王": 150000, "阿傑": 90000}
    assert len(fake_extractor.text_calls) == 1                     # 按鈕不再問 LLM


def test_quantity_amount_confirm_no_asks_amount(ready, fake_extractor, fake_line):
    """「買了3瓶水 大家分」模型說 3 → 確認卡；按〔✏️ 不是〕→ 回到原本的「這筆的金額是多少？」，沒記帳。"""
    fake_extractor.text_results = [intent(amount="3", participants=["m1", "m2", "m3", "m4"], description="水")]
    assert intent_mod.ASK_AMOUNT_QTY.format(amount="3") in ready.send("買了3瓶水 大家分")
    btns = choice_buttons(fake_line)
    assert intent_mod.ASK_AMOUNT in tap(ready, btns["✏️ 不是"])
    assert expenses(ready) == []
    fake_extractor.text_results = [intent(amount="90", participants=["m1", "m2", "m3", "m4"], description="水")]
    assert "#1" in answer(ready, "90")                             # 長按回覆那則問題回答 → 入帳
    assert expenses(ready)[0]["amount_minor"] == 9000


def test_quantity_confirm_only_for_unit_numbers(ready, fake_extractor):
    """原文完全沒有的數字照舊問「金額是多少」（不出確認卡）。"""
    fake_extractor.text_results = [intent(amount="500", participants=["m1", "m2"])]
    out = ready.send("買了3瓶水 我跟阿明分")
    assert intent_mod.ASK_AMOUNT in out and "嗎？" not in out
    assert expenses(ready) == []


@pytest.mark.parametrize("key", ["amount_confirmed", intent_mod.CONFIRM_MARK])
def test_model_cannot_self_confirm_quantity_amount(ready, fake_extractor, fake_line, key):
    """確認只能來自使用者按程式出的按鈕（伺服器端題目）：模型輸出自己帶確認欄位 → 照樣出確認卡、不記；
    按〔✏️ 不是〕也不會因為模型帶的欄位變成已確認。"""
    r = intent(amount="3", participants=["m1", "m2", "m3", "m4"], description="水")
    r[key] = True
    fake_extractor.text_results = [r]
    assert intent_mod.ASK_AMOUNT_QTY.format(amount="3") in ready.send("買了3瓶水 大家分")
    assert expenses(ready) == []
    assert intent_mod.ASK_AMOUNT in tap(ready, choice_buttons(fake_line)["✏️ 不是"])
    assert expenses(ready) == []


def test_confirmed_amount_carried_to_payer_question(ready, fake_extractor, fake_line):
    """按〔✅ 是〕後還缺付款人 → 付款人按鈕；按了直接入帳，不再問一次金額。"""
    fake_extractor.text_results = [intent(amount="3", payer="m9", participants=["m1", "m2", "m3", "m4"])]
    ready.send("買了3瓶水 大家分")
    assert intent_mod.ASK_PAYER in tap(ready, choice_buttons(fake_line)["✅ 是，記 3"])
    assert "#1" in tap(ready, choice_buttons(fake_line)["阿明 付"])
    e = expenses(ready)[0]
    assert (e["amount_minor"], e["payer_member_id"]) == (300, 2)


def test_confirmed_amount_carried_to_long_press_answer(ready, fake_extractor, fake_line):
    """按〔✅ 是〕後還缺付款人：長按回覆那則問題打字回答（文字追問路徑）→ 金額沒變就沿用確認、直接入帳；
    回答後模型改了金額 → 不沿用（照常驗證）。"""
    from .test_clarify import answer
    fake_extractor.text_results = [intent(amount="3", payer="m9", participants=["m1", "m2", "m3", "m4"])]
    ready.send("買了3瓶水 大家分")
    assert intent_mod.ASK_PAYER in tap(ready, choice_buttons(fake_line)["✅ 是，記 3"])
    assert clarify_rows(ready)[0]["payload"].count('"confirmed_amount": "3"') == 1
    fake_extractor.text_results = [intent(amount="3", payer="m2", participants=["m1", "m2", "m3", "m4"])]
    assert "#1" in answer(ready, "阿明付的")
    e = expenses(ready)[0]
    assert (e["amount_minor"], e["payer_member_id"]) == (300, 2)


def test_long_press_answer_with_changed_amount_not_confirmed(ready, fake_extractor, fake_line):
    from .test_clarify import answer
    fake_extractor.text_results = [intent(amount="3", payer="m9", participants=["m1", "m2", "m3", "m4"])]
    ready.send("買了3瓶 2包 水 大家分")
    tap(ready, choice_buttons(fake_line)["✅ 是，記 3"])
    fake_extractor.text_results = [intent(amount="2", payer="m2", participants=["m1", "m2", "m3", "m4"])]
    assert intent_mod.ASK_AMOUNT_QTY.format(amount="2") in answer(ready, "阿明付的")
    assert expenses(ready) == []
