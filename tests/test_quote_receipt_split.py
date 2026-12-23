"""IS-04 引用收據＋一句：入帳與驗算（image-custom-split §5.2、§8「引用收據」對得上入帳的部分）。

名單（setup_roster）：m1 Remus(Uuser1) m2 阿明(Uming) m3 小王(Uwang) m4 阿傑(Ujie)；名單已確認。
讀圖模型用假的（conftest.FakeExtractor）：每個測試給它「模型會怎麼理解這句」，驗程式的事實檢查與入帳。
"""

from __future__ import annotations

import json

import pytest

from app.extractor import ExtractorError
from app.worker import TIMEOUT_TEXT
from app.worker.events import RETRY_IMAGE_HINT

from .conftest import GROUP, image_at, post_events, receipt, result

T0 = 1_700_000_000_000
MIN = 60_000
NONE_LEFT = {"members": [], "weights": []}


def portion(amount: str, *keys: str, text: str | None = None, per_member=False, weights=None) -> dict:
    return {"amount": amount, "amount_text": text, "members": list(keys), "per_member": per_member,
            "weights": weights or []}


def rest(*keys: str, weights=None) -> dict:
    return {"members": list(keys), "weights": weights or []}


@pytest.fixture
def ready(bot):
    bot.setup_roster()
    return bot


def upload(bot, mid="501", user="Uuser1", ts=T0):
    post_events(bot.client, [image_at(f"I{mid}", mid, user=user, ts=ts)])
    bot.drain()


def quote(bot, fake_extractor, text: str, res, mid="501", **kw) -> str:
    upload(bot, mid)
    fake_extractor.results = [res]
    return bot.send(text, quoted=mid, **kw)


def shares(bot, seq=1) -> dict[str, int]:
    return {r[0]: r[1] for r in bot.rows(
        "SELECT m.nickname, s.share_minor FROM expense_shares s JOIN expenses e USING (expense_id) "
        "JOIN members m ON m.member_id=s.member_id WHERE e.seq_no=?", (seq,))}


def expenses(bot) -> list:
    return bot.rows("SELECT * FROM expenses WHERE group_id=? ORDER BY seq_no", (GROUP,))


def linked(bot) -> dict:
    return {r[0]: r[1] for r in bot.rows(
        "SELECT i.message_id, e.seq_no FROM images i LEFT JOIN expenses e USING (expense_id)")}


def open_choices(bot, kind: str) -> list:
    return bot.rows("SELECT choice_id, payload FROM pending_choices WHERE kind=? AND state='open'", (kind,))


OWNER = {"R 230, M 160": None, "全部我付，R分230，M分160": "m1", "R 230 M 160": None}


# ---- 擁有者那三句：對得上直接入帳、記帳卡顯示自訂分攤；不再「金額寫了不只一個」----

@pytest.mark.parametrize("text", list(OWNER))
def test_owner_sentences_match_commit(ready, fake_extractor, text):
    res = result(receipt(total="390.00"), payer=OWNER[text],
                 portions=[portion("230", "m1"), portion("160", "m2")], rest=NONE_LEFT)
    out = quote(ready, fake_extractor, text, res)
    assert out.startswith("✅ #1") and "金額寫了不只一個" not in out
    assert "Remus 230.00；阿明 160.00" in out                         # 記帳卡（文字）照 split_note 顯示
    assert shares(ready) == {"Remus": 23000, "阿明": 16000}
    [e] = expenses(ready)
    assert (e["amount_minor"], e["needs_review"]) == (39000, 0) and json.loads(e["split_spec"])["rest"] == []
    assert linked(ready) == {"501": 1}
    c = fake_extractor.calls[0]["constraints"]
    assert (c.amount, c.payer_key, c.participant_keys, c.description) == (None, None, None, None)


def test_owner_sentence_card_flex_shows_custom_split(ready, fake_extractor, settings):
    import dataclasses
    ready.client.app_state.settings = dataclasses.replace(settings, settle_flex=True)
    ready.client.app_state.worker.settings = ready.client.app_state.settings
    res = result(receipt(total="390.00"), portions=[portion("230", "m1"), portion("160", "m2")], rest=NONE_LEFT)
    quote(ready, fake_extractor, "R 230 M 160", res)
    msg = ready.line.replies[-1]["messages"][0]
    assert msg["type"] == "flex" and "Remus 230.00；阿明 160.00" in json.dumps(msg, ensure_ascii=False)


@pytest.mark.parametrize("text,wrote,diff", [("R 230, M 160", ("230", "160"), "多了 10"),
                                              ("R 230, M 140", ("230", "140"), "少了 10")])
def test_owner_sentence_mismatch_asks_not_commit(ready, fake_extractor, text, wrote, diff):
    res = result(receipt(total="380.00"), portions=[portion(wrote[0], "m1"), portion(wrote[1], "m2")], rest=NONE_LEFT)
    out = quote(ready, fake_extractor, text, res)
    total = int(wrote[0]) + int(wrote[1])
    assert f"收據總額 380，你寫的 Remus {wrote[0]}＋阿明 {wrote[1]}＝{total}，{diff}" in out
    assert expenses(ready) == [] and linked(ready) == {"501": None}
    assert len(open_choices(ready, "receipt_split")) == 1              # 收據分攤提問卡（IS-05）


def test_rest_but_already_used_up_asks(ready, fake_extractor):
    res = result(receipt(total="380.00"), portions=[portion("230", "m1"), portion("150", "m2")], rest=rest("m3", "m4"))
    out = quote(ready, fake_extractor, "R 230 M 150 其他平分", res)
    assert "收據總額 380，你寫的 Remus 230＋阿明 150＝380，已經分完，其他人分不到" in out
    assert expenses(ready) == []


# ---- 單一數字：「我 100 其他平分」是我的份；「380」是補總額 ----

def test_my_part_then_rest_is_not_total(ready, fake_extractor):
    res = result(receipt(total="400.00"), portions=[portion("100", "m1")], rest=rest("m2", "m3", "m4"))
    out = quote(ready, fake_extractor, "我 100 其他平分", res)
    assert out.startswith("✅ #1") and "手動指定" not in out
    assert shares(ready) == {"Remus": 10000, "阿明": 10000, "小王": 10000, "阿傑": 10000}
    assert expenses(ready)[0]["amount_minor"] == 40000                # 總額用收據的，不是 100


def test_single_number_is_total_override(ready, fake_extractor):
    out = quote(ready, fake_extractor, "380", result(receipt(total="86.40"), total_override={"amount": "380", "amount_text": None}))
    assert "金額為手動指定（OCR：MYR 86.40）" in out
    [e] = expenses(ready)
    assert e["amount_minor"] == 38000 and e["split_spec"] is None and '"override"' in e["raw_extraction"]


def test_total_override_chinese_numeral(ready, fake_extractor):
    res = result(receipt(total="86.40"), total_override={"amount": "150", "amount_text": "一百五"})
    assert "手動指定" in quote(ready, fake_extractor, "實付一百五", res)
    assert expenses(ready)[0]["amount_minor"] == 15000


def test_total_override_skips_low_confidence_and_arith(ready, fake_extractor):
    res = result(receipt(total="86.40", subtotal="10.00", confidence="low"),
                 total_override={"amount": "90", "amount_text": None})
    out = quote(ready, fake_extractor, "90", res)
    assert out.startswith("✅ #1") and expenses(ready)[0]["needs_review"] == 0


# ---- 份數；lookback 兩句 ----

def test_weights_two_shares(ready, fake_extractor):
    res = result(receipt(total="500.00"), rest=rest("m1", "m2", "m3", "m4", weights=[{"member": "m2", "weight": 2}]))
    out = quote(ready, fake_extractor, "阿明兩份", res)
    assert out.startswith("✅ #1")
    assert shares(ready) == {"Remus": 10000, "阿明": 20000, "小王": 10000, "阿傑": 10000}


def test_lookback_two_sentences(ready, fake_extractor):
    upload(ready, "501", ts=T0)
    fake_extractor.results = [result(receipt(total="40.00"), participants=["m1", "m2"])]
    assert ready.send("我跟阿明分", ts=T0 + MIN).startswith("✅ #1")
    assert shares(ready) == {"Remus": 2000, "阿明": 2000}
    upload(ready, "502", ts=T0 + 2 * MIN)
    fake_extractor.results = [result(receipt(total="50.00"),
                                     rest=rest("m1", "m2", "m3", "m4", weights=[{"member": "m2", "weight": 2}]))]
    assert ready.send("阿明 2 份 全部分", ts=T0 + 3 * MIN).startswith("✅ #2")
    assert shares(ready, 2) == {"Remus": 1000, "阿明": 2000, "小王": 1000, "阿傑": 1000}
    assert linked(ready) == {"501": 1, "502": 2} and len(fake_extractor.calls) == 2


# ---- 事實檢查（§5.0＋文字路徑那幾條）----

def test_portion_amount_must_be_written(ready, fake_extractor):
    res = result(receipt(total="390.00"), portions=[portion("230", "m1"), portion("170", "m2")], rest=NONE_LEFT)
    out = quote(ready, fake_extractor, "R 230 M 160", res)                # 170 不在原文、也不是「總額−其他」
    assert out.startswith("❓ ") and expenses(ready) == []


def test_portion_amount_text_conversion_accepted(ready, fake_extractor):
    res = result(receipt(total="390.00"), portions=[portion("230", "m1", text="兩百三"), portion("160", "m2")],
                 rest=NONE_LEFT)
    assert quote(ready, fake_extractor, "R 兩百三 M 160", res).startswith("✅ #1")


def test_unwritten_remainder_portion_is_rest(ready, fake_extractor):
    """容錯：恰好一個不在原文的 portion 等於「收據總額 − 其他」→ 當成 rest（總額用收據的）。"""
    res = result(receipt(total="390.00"), portions=[portion("230", "m1"), portion("160", "m2")], rest=NONE_LEFT)
    out = quote(ready, fake_extractor, "R 230 其他 M 出", res)
    assert out.startswith("✅ #1") and shares(ready) == {"Remus": 23000, "阿明": 16000}
    assert json.loads(expenses(ready)[0]["split_spec"])["rest"] == [2]


def test_total_override_must_be_written(ready, fake_extractor):
    res = result(receipt(total="86.40"), total_override={"amount": "380", "amount_text": None})
    out = quote(ready, fake_extractor, "記這張", res)
    assert out.startswith("❓ ") and "380" in out and expenses(ready) == []


def test_total_override_is_the_total_for_split_check(ready, fake_extractor):
    res = result(receipt(total="380.00"), total_override={"amount": "390", "amount_text": None},
                 portions=[portion("230", "m1"), portion("160", "m2")], rest=NONE_LEFT)
    out = quote(ready, fake_extractor, "實付 390，R 230 M 160", res)
    assert out.startswith("✅ #1") and "手動指定" in out
    assert expenses(ready)[0]["amount_minor"] == 39000


def test_total_override_mismatch_names_written_total(ready, fake_extractor):
    res = result(receipt(total="380.00"), total_override={"amount": "400", "amount_text": None},
                 portions=[portion("230", "m1"), portion("160", "m2")], rest=NONE_LEFT)
    out = quote(ready, fake_extractor, "實付 400，R 230 M 160", res)
    assert "你寫的實付金額 400，你寫的 Remus 230＋阿明 160＝390，少了 10" in out and expenses(ready) == []


def test_mentioned_person_must_be_in_answer(ready, fake_extractor):
    res = result(receipt(total="390.00"), portions=[portion("230", "m1"), portion("160", "m3")], rest=NONE_LEFT)
    out = quote(ready, fake_extractor, "R 230 @Uming 160", res)
    assert "阿明" in out and "付錢的人還是要一起分" in out and expenses(ready) == []


def test_unknown_key_asks(ready, fake_extractor):
    res = result(receipt(total="390.00"), portions=[portion("230", "m1"), portion("160", "m99")], rest=NONE_LEFT)
    assert quote(ready, fake_extractor, "R 230 小美 160", res).startswith("❓ ") and expenses(ready) == []


def test_participants_and_exclude_merged(ready, fake_extractor):
    """participants 與 exclude 合併（同文字路徑 intent._llm_ids）：名單扣掉被排除的人。"""
    res = result(receipt(total="300.00"), participants=["m1", "m2", "m3"], exclude=["m3"])
    assert quote(ready, fake_extractor, "我跟阿明小王分，小王不用", res).startswith("✅ #1")
    assert shares(ready) == {"Remus": 15000, "阿明": 15000}


def test_model_asks_or_options_not_commit(ready, fake_extractor):
    opts = [{"label": "R 出 100、其他平分", "resolved": {"payer": None, "participants": None,
                                                    "portions": [portion("100", "m1")], "rest": rest("m2", "m3", "m4"),
                                                    "total_override": None}},
            {"label": "R 付了 100", "resolved": {"payer": "m1", "participants": None, "portions": [], "rest": None,
                                               "total_override": {"amount": "100", "amount_text": None}}}]
    out = quote(ready, fake_extractor, "R 出 100", result(receipt(), needs_clarification=True,
                                                          reason="剩下的錢誰出？", options=opts))
    assert "剩下的錢誰出？" in out and expenses(ready) == []
    fake_extractor.results = [result(receipt(), options=opts)]             # 只給選項、沒標 needs_clarification 也問
    out = ready.send("R 出 100", quoted="501")
    # 收據 86.40 比 100 少：「R 出 100、其他平分」驗不過、不做成按鈕；「R 付了 100」（實付 100）可以
    assert out.startswith("❓ 看不懂這則記帳") and "R 付了 100：" in out and "其他平分：" not in out
    assert expenses(ready) == []


def test_model_unavailable_no_rule_fallback(ready, fake_extractor):
    upload(ready)
    fake_extractor.results = [ExtractorError("timeout"), ExtractorError("timeout")]
    out = ready.send("R 100, M 80", quoted="501")
    assert out == TIMEOUT_TEXT + RETRY_IMAGE_HINT and expenses(ready) == [] and "金額寫了不只一個" not in out


def test_roster_not_ready_only_when_expanding_default(bot, fake_extractor):
    bot.setup_roster(confirm=False)
    res = result(receipt(total="390.00"), portions=[portion("230", "m1"), portion("160", "m2")], rest=NONE_LEFT)
    assert quote(bot, fake_extractor, "R 230 M 160", res).startswith("✅ #1")   # 每人都寫了：不用展開名單
    out = quote(bot, fake_extractor, "全部分", result(receipt()), mid="502")
    assert "名單尚未確認" in out and len(expenses(bot)) == 1


# ---- 收據讀到的不完整 ----

def test_total_unreadable_every_amount_written_uses_sum(ready, fake_extractor):
    res = result(receipt(total=None), portions=[portion("230", "m1"), portion("160", "m2")], rest=NONE_LEFT)
    out = quote(ready, fake_extractor, "R 230 M 160", res)
    assert out.startswith("✅ #1") and "收據總額讀不到，總額用你寫的加總 390" in out
    assert expenses(ready)[0]["amount_minor"] == 39000


@pytest.mark.parametrize("split", [{}, {"portions": [portion("100", "m1")], "rest": rest("m2", "m3")}])
def test_total_unreadable_otherwise_existing_message(ready, fake_extractor, split):
    out = quote(ready, fake_extractor, "我 100 其他平分" if split else "全部分", result(receipt(total=None), **split))
    assert "讀不到總額，請引用這張圖並補" in out and expenses(ready) == []


def test_total_unreadable_with_remainder_tolerance_not_used(ready, fake_extractor):
    """沒有總額可算：不在原文的 portion 不能靠「總額−其他」容錯 → 照現有訊息。"""
    res = result(receipt(total=None), portions=[portion("230", "m1"), portion("160", "m2")], rest=NONE_LEFT)
    out = quote(ready, fake_extractor, "R 230 其他 M 出", res)
    assert "讀不到總額" in out and expenses(ready) == []


# ---- 待確認：信心低例外只在每人都寫了、加總剛好等於讀到的總額；驗算不符照標 ----

def test_low_confidence_not_flagged_when_sum_matches(ready, fake_extractor):
    res = result(receipt(total="390.00", confidence="low"), portions=[portion("230", "m1"), portion("160", "m2")],
                 rest=NONE_LEFT)
    out = quote(ready, fake_extractor, "R 230 M 160", res)
    assert out.startswith("✅ #1") and expenses(ready)[0]["needs_review"] == 0


def test_low_confidence_flagged_when_rest(ready, fake_extractor):
    res = result(receipt(total="400.00", confidence="low"), portions=[portion("100", "m1")], rest=rest("m2", "m3", "m4"))
    out = quote(ready, fake_extractor, "我 100 其他平分", res)
    assert "辨識信心低" in out and expenses(ready)[0]["needs_review"] == 1


def test_low_confidence_flagged_when_tolerance_used(ready, fake_extractor):
    res = result(receipt(total="390.00", confidence="low"), portions=[portion("230", "m1"), portion("160", "m2")],
                 rest=NONE_LEFT)
    out = quote(ready, fake_extractor, "R 230 其他 M 出", res)
    assert "辨識信心低" in out and expenses(ready)[0]["needs_review"] == 1


def test_arith_mismatch_still_flagged_when_sum_matches(ready, fake_extractor):
    res = result(receipt(total="390.00", subtotal="300.00"), portions=[portion("230", "m1"), portion("160", "m2")],
                 rest=NONE_LEFT)
    out = quote(ready, fake_extractor, "R 230 M 160", res)
    assert "驗算不符" in out and expenses(ready)[0]["needs_review"] == 1


# ---- 幣別題帶分法 ----

def test_currency_question_keeps_split_and_revalidates(ready, fake_extractor):
    res = result(receipt(total="390.50", currency=None), portions=[portion("230.50", "m1"), portion("160", "m2")],
                 rest=NONE_LEFT)
    out = quote(ready, fake_extractor, "R 230.50 M 160", res)
    assert "看不出幣別" in out and "Remus 230.50" in out and expenses(ready) == []
    [(tok, pl)] = open_choices(ready, "currency")
    assert json.loads(pl)["items"][0]["item"]["split"]["portions"][0]["amount"] == 23050
    out = ready.press(f"cmd=choice&id={tok}&opt=JPY")
    assert "記成 JPY 不行" in out and "小數" in out and expenses(ready) == []
    assert [r[0] for r in open_choices(ready, "currency")] == [tok]        # 題目留著（沒關）
    out = ready.press(f"cmd=choice&id={tok}&opt=MYR")
    assert out.startswith("✅ #1") and shares(ready) == {"Remus": 23050, "阿明": 16000}


# ---- 混幣：只有使用者寫的總額能略過 ----

def mixed_receipt(**kw):
    return receipt(currency="MYR", line_items=[{"date": None, "merchant": "A", "amount": "10", "currency": "MYR"},
                                               {"date": None, "merchant": "A", "amount": "20", "currency": "THB"}], **kw)


def test_mixed_currency_split_blocked_total_override_passes(ready, fake_extractor):
    res = result(mixed_receipt(), portions=[portion("230", "m1"), portion("160", "m2")], rest=NONE_LEFT)
    assert "不同幣別" in quote(ready, fake_extractor, "R 230 M 160", res)
    fake_extractor.results = [result(mixed_receipt(), total_override={"amount": "390", "amount_text": None})]
    out = ready.send("MYR 390", quoted="501")
    assert out.startswith("✅ #1") and expenses(ready)[0]["amount_minor"] == 39000


# ---- 一張圖多筆 ----

LINES = [{"date": "2023-11-13", "merchant": "A", "amount": "100", "currency": "MYR"},
         {"date": "2023-11-14", "merchant": "B", "amount": "290", "currency": "MYR"}]


def list_receipt(**kw):
    return receipt(total=None, line_items=LINES, **kw)


def test_list_with_total_override_records_one(ready, fake_extractor):
    out = quote(ready, fake_extractor, "390", result(list_receipt(), total_override={"amount": "390", "amount_text": None}))
    assert out.startswith("✅ #1") and len(expenses(ready)) == 1 and open_choices(ready, "list") == []


def test_list_with_weights_merge_and_split_both_apply(ready, fake_extractor):
    w = rest("m1", "m2", "m3", "m4", weights=[{"member": "m2", "weight": 2}])
    out = quote(ready, fake_extractor, "阿明兩份", result(list_receipt(), rest=w))
    assert "還是分開記" in out and "照份數分（阿明 2 份）" in out
    assert "合併：Remus 78.00、阿明 156.00、小王 78.00、阿傑 78.00" in out       # 預覽：兩種都列每人實際金額
    assert "・A MYR 100.00：Remus 20.00、阿明 40.00、小王 20.00、阿傑 20.00" in out
    assert "・B MYR 290.00：Remus 58.00、阿明 116.00、小王 58.00、阿傑 58.00" in out
    [(tok, _)] = open_choices(ready, "list")
    ready.press(f"cmd=choice&id={tok}&opt=split")
    assert [e["amount_minor"] for e in expenses(ready)] == [10000, 29000]
    assert shares(ready, 1) == {"Remus": 2000, "阿明": 4000, "小王": 2000, "阿傑": 2000}
    assert shares(ready, 2)["阿明"] == 11600


def test_list_with_amounts_merge_only(ready, fake_extractor):
    res = result(list_receipt(), portions=[portion("230", "m1"), portion("160", "m2")], rest=NONE_LEFT)
    out = quote(ready, fake_extractor, "R 230 M 160", res)
    assert "只能合併成一筆" in out and "分開記" not in out and "Remus 230.00、阿明 160.00" in out
    [(tok, pl)] = open_choices(ready, "list")
    assert [o for o, _ in json.loads(pl)["options"]] == ["merge", "cancel"]
    assert "這個選項不存在" in ready.press(f"cmd=choice&id={tok}&opt=split")
    out = ready.press(f"cmd=choice&id={tok}&opt=merge")
    assert out.startswith("✅ #1") and shares(ready) == {"Remus": 23000, "阿明": 16000}


def test_list_with_amounts_mismatch_merged_total_asks(ready, fake_extractor):
    res = result(list_receipt(), portions=[portion("230", "m1"), portion("170", "m2")], rest=NONE_LEFT)
    out = quote(ready, fake_extractor, "R 230 M 170", res)
    assert "收據總額 390，你寫的 Remus 230＋阿明 170＝400，多了 10" in out
    assert open_choices(ready, "list") == [] and expenses(ready) == []


def test_list_items_refuses_copying_amount_split():
    from app import choices
    from app.ledger import LedgerError, NewExpense
    split = {"portions": [{"amount": 23000, "members": [1]}, {"amount": 16000, "members": [2]}], "rest": []}
    base = NewExpense(1, [1, 2], 0, "MYR", "2023-11-14", "image", 0, split=split)
    payload = {"base": choices.item_dict(base, []), "notes": [], "date_explicit": False, "description": None,
               "lines": [{"date": None, "merchant": "A", "amount_minor": 10000},
                         {"date": None, "merchant": "B", "amount_minor": 29000}]}
    with pytest.raises(LedgerError):
        choices.list_items(payload, "split")
    [(item, _)] = choices.list_items(payload, "merge")
    assert item.amount_minor == 39000 and item.split == split


# ---- 記最近 N 張 ----

def test_recent_one_with_amounts_same_as_quote(ready, fake_extractor):
    """記最近 1 張＋每人金額：只有一張，不用選，跟引用那張一樣驗算（IS-08）。金額不在原文 → 提問卡、不記。"""
    upload(ready, "501", ts=T0)
    fake_extractor.results = [result(receipt(), portions=[portion("100", "m1")], rest=rest("m2"))]
    out = ready.send("記最近 1 張 我請阿明", ts=T0 + MIN)
    assert out.startswith("❓") and "記最近幾張時不能指定金額" not in out and expenses(ready) == []


def test_recent_with_weights_each_image(ready, fake_extractor):
    upload(ready, "501", ts=T0)
    upload(ready, "502", ts=T0 + MIN)
    w = rest("m1", "m2", weights=[{"member": "m2", "weight": 2}])
    fake_extractor.results = [result(receipt(total="30.00"), receipt(total="60.00", idx=1), rest=w)]
    out = ready.send("記最近 2 張 我跟阿明分 阿明兩份", ts=T0 + 2 * MIN)
    assert "#1" in out and "#2" in out
    assert shares(ready, 1) == {"Remus": 1000, "阿明": 2000} and shares(ready, 2) == {"Remus": 2000, "阿明": 4000}


# ---- Codex 第 1 輪 ----

def test_list_preview_remainder_and_more_items(ready, fake_extractor):
    """預覽用入帳同一套算法（零頭一樣）；筆數多只列前 3 筆＋「…另外 N 筆」。"""
    lines = [{"date": f"2023-11-1{i}", "merchant": c, "amount": a, "currency": "MYR"}
             for i, (c, a) in enumerate([("A", "10"), ("B", "20"), ("C", "30"), ("D", "40")])]
    w = rest("m1", "m2", "m3", weights=[{"member": "m2", "weight": 2}])
    out = quote(ready, fake_extractor, "阿明兩份 不含阿傑", result(receipt(total=None, line_items=lines), rest=w))
    assert "合併：Remus 25.00、阿明 50.00、小王 25.00" in out
    assert "・A MYR 10.00：Remus 2.50、阿明 5.00、小王 2.50" in out
    assert "・C MYR 30.00：" in out and "・D MYR" not in out and "・…另外 1 筆也照份數分" in out
    [(tok, _)] = open_choices(ready, "list")
    ready.press(f"cmd=choice&id={tok}&opt=split")
    assert shares(ready, 1) == {"Remus": 250, "阿明": 500, "小王": 250}


def test_list_preview_odd_cents_same_as_commit(ready, fake_extractor):
    lines = [{"date": "2023-11-13", "merchant": "A", "amount": "10.01", "currency": "MYR"},
             {"date": "2023-11-14", "merchant": "B", "amount": "10.00", "currency": "MYR"}]
    w = rest("m1", "m2", "m3", weights=[{"member": "m2", "weight": 2}])
    out = quote(ready, fake_extractor, "阿明兩份 不含阿傑", result(receipt(total=None, line_items=lines), rest=w))
    [(tok, _)] = open_choices(ready, "list")
    ready.press(f"cmd=choice&id={tok}&opt=merge")
    got = shares(ready, 1)
    assert "合併：" + "、".join(f"{n} {v / 100:.2f}" for n, v in [("Remus", got["Remus"]), ("阿明", got["阿明"]),
                                                              ("小王", got["小王"])]) in out


def test_list_receipt_model_question_asks_when_user_wrote(ready, fake_extractor):
    """多筆品項＋使用者有寫字：模型的疑問可能是分法 → 先問、不出合併／分開卡。"""
    out = quote(ready, fake_extractor, "阿明兩份", result(list_receipt(), needs_clarification=True, reason="阿明是哪位？"))
    assert "阿明是哪位？" in out and open_choices(ready, "list") == [] and expenses(ready) == []


def test_list_receipt_mention_only_counts_as_wrote(ready, fake_extractor):
    upload(ready)
    fake_extractor.results = [result(list_receipt(), needs_clarification=True, reason="要算誰？")]
    out = ready.send("@Uming", quoted="501")
    assert "要算誰？" in out and open_choices(ready, "list") == []


def test_list_receipt_no_text_keeps_list_card(ready, fake_extractor):
    """沒寫字：模型的疑問不可能是分法 → 照舊出合併／分開卡。"""
    out = quote(ready, fake_extractor, "", result(list_receipt(), needs_clarification=True, reason="多筆"))
    assert "還是分開記" in out and len(open_choices(ready, "list")) == 1


def test_quote_bad_date_is_fact_error(ready, fake_extractor):
    out = quote(ready, fake_extractor, "2026-02-30 R 100 M 80", result(receipt()))
    assert out == "日期不正確" and fake_extractor.calls == [] and expenses(ready) == []


def test_quote_bad_date_not_hidden_by_structure_error(ready, fake_extractor):
    """付款人寫了兩次（結構，交給模型）在前面也不能把日期錯誤蓋掉。"""
    out = quote(ready, fake_extractor, "我付 阿明付 2/30 100", result(receipt()))
    assert out == "日期不正確" and fake_extractor.calls == []


def test_parser_fact_error_kept_separately():
    from datetime import date
    from app.text_parser import parse_entry
    p = parse_entry("阿明付 小王付 2/30 100", ["阿明", "小王"], date(2026, 12, 21))
    assert p.error == "付款人指定了不只一次" and p.fact_error == "日期不正確"
    assert parse_entry("阿明付 小王付 100", ["阿明", "小王"], date(2026, 12, 21)).fact_error is None


def test_list_validation_failed_total_unreadable_not_sum(ready, fake_extractor):
    """多筆品項清單驗證沒過（同一天同一家）又讀不到總額：不用「你寫的加總」，照舊請補金額。"""
    same = [{"date": "2023-11-13", "merchant": "A", "amount": "230", "currency": "MYR"},
            {"date": "2023-11-13", "merchant": "A", "amount": "160", "currency": "MYR"}]
    res = result(receipt(total=None, line_items=same), portions=[portion("230", "m1"), portion("160", "m2")],
                 rest=NONE_LEFT)
    out = quote(ready, fake_extractor, "R 230 M 160", res)
    assert "讀不到總額，請引用這張圖並補" in out and expenses(ready) == []


def test_total_unreadable_rest_null_not_sum(ready, fake_extractor):
    """rest null（模型沒說剩下的錢誰出）不算「每個人都寫了」：總額讀不到 → 照舊請補金額。"""
    res = result(receipt(total=None), portions=[portion("230", "m1"), portion("160", "m2")], rest=None)
    out = quote(ready, fake_extractor, "R 230 M 160", res)
    assert "讀不到總額，請引用這張圖並補" in out and expenses(ready) == []


def test_low_confidence_rest_null_still_flagged(ready, fake_extractor):
    res = result(receipt(total="390.00", confidence="low"), portions=[portion("230", "m1"), portion("160", "m2")],
                 rest=None)
    out = quote(ready, fake_extractor, "R 230 M 160", res)
    assert "辨識信心低" in out and expenses(ready)[0]["needs_review"] == 1


def test_rest_closed_parsed_only_for_explicit_empty():
    from app.extractor import parse_result
    P = [portion("230", "m1")]
    assert parse_result(result(receipt(), portions=P, rest=NONE_LEFT), 1).rest_closed is True
    assert parse_result(result(receipt(), portions=P, rest=None), 1).rest_closed is False
    assert parse_result(result(receipt(), portions=P, rest=rest("m2")), 1).rest_closed is False
