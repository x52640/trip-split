"""IS-05 收據分攤提問卡（image-custom-split §5.4、擁有者裁決 Q2、§8「引用收據」提問卡那幾項）。

名單（setup_roster）：m1 Remus(Uuser1) m2 阿明(Uming) m3 小王(Uwang) m4 阿傑(Ujie)；名單已確認。
讀圖、收據接續的模型都用假的（conftest.FakeExtractor）：results＝讀圖，followup_results＝長按回覆後的再理解。
"""

from __future__ import annotations

import json

import pytest

from app import intent
from app.entries import receipt_ask
from app.extractor import ExtractorError

from .conftest import ADMIN, GROUP, image_at, post_events, receipt, result, text_event

T0 = 1_700_000_000_000
NONE_LEFT = {"members": [], "weights": []}
KIND = receipt_ask.KIND


def portion(amount: str, *keys: str) -> dict:
    return {"amount": amount, "amount_text": None, "members": list(keys), "per_member": False, "weights": []}


def rest(*keys: str) -> dict:
    return {"members": list(keys), "weights": []}


def follow(*portions, rest_=None, total=None, needs=False, reason=None, options=None, payer=None) -> dict:
    """收據接續的模型輸出（RECEIPT_FOLLOWUP_SCHEMA：沒有 receipts）。"""
    sp = {"payer": payer, "participants": None, "exclude": [], "portions": list(portions), "rest": rest_,
          "total_override": {"amount": total, "amount_text": None} if total else None, "description": None}
    return {"split": sp, "needs_clarification": needs, "clarification_reason": reason, "options": options or []}


@pytest.fixture
def ready(bot):
    bot.setup_roster()
    return bot


def upload(bot, mid="501", user="Uuser1"):
    post_events(bot.client, [image_at(f"I{mid}", mid, user=user, ts=T0)])
    bot.drain()


def card(bot, fake_extractor, text: str, res, mid="501", **kw) -> str:
    upload(bot, mid)
    fake_extractor.results = [res]
    return bot.send(text, quoted=mid, **kw)


def mismatch(bot, fake_extractor, a="230", b="160", total="380.00", rest_=None, text=None, **kw) -> str:
    text = text or f"R {a}, M {b}"
    res = result(receipt(total=total, **kw), portions=[portion(a, "m1"), portion(b, "m2")],
                 rest=rest_ if rest_ is not None else NONE_LEFT)
    return card(bot, fake_extractor, text, res)


def last_card_msg(bot) -> str:
    """最後一張卡送出的訊息 id（假 LINE 回的 sentMessages）。"""
    return bot.line.sent_ids[-1][0]


def long_press(bot, text: str, quoted: str | None = None, user="Uuser1") -> str:
    """不用 @，長按回覆 quoted 那則訊息（預設：最後一則機器人訊息）。"""
    bot.n += 1
    ev = text_event(eid=f"L{bot.n}", text=text, user=user)
    ev["message"]["quotedMessageId"] = quoted or last_card_msg(bot)
    post_events(bot.client, [ev])
    bot.drain()
    return bot.line.texts()[-1]


def token(bot, state="open") -> str | None:
    rows = bot.rows("SELECT choice_id FROM pending_choices WHERE kind=? AND state=? ORDER BY created_at DESC, "
                    "rowid DESC LIMIT 1", (KIND, state))
    return rows[0][0] if rows else None


def payload(bot, tok: str) -> dict:
    return json.loads(bot.rows("SELECT payload FROM pending_choices WHERE choice_id=?", (tok,))[0][0])


def state(bot, tok: str) -> str:
    return bot.rows("SELECT state FROM pending_choices WHERE choice_id=?", (tok,))[0][0]


def press(bot, tok: str, opt: str, user="Uuser1") -> str:
    return bot.press(f"cmd=choice&id={tok}&opt={opt}", user=user)


def labels(bot, tok: str) -> list[str]:
    return [label for _, label in payload(bot, tok)["options"]]


def opt_of(bot, tok: str, label: str) -> str:
    return next(o for o, x in payload(bot, tok)["options"] if x == label)


def shares(bot, seq=1) -> dict[str, int]:
    return {r[0]: r[1] for r in bot.rows(
        "SELECT m.nickname, s.share_minor FROM expense_shares s JOIN expenses e USING (expense_id) "
        "JOIN members m ON m.member_id=s.member_id WHERE e.seq_no=?", (seq,))}


def expenses(bot) -> list:
    return bot.rows("SELECT * FROM expenses WHERE group_id=? ORDER BY seq_no", (GROUP,))


def linked(bot) -> dict:
    return {r[0]: r[1] for r in bot.rows(
        "SELECT i.message_id, e.seq_no FROM images i LEFT JOIN expenses e USING (expense_id)")}


# ---- 卡片：第一行講清楚對不上在哪，接著每個選項的每人金額、按鈕、取消、長按提示 ----

def test_over_card_text_and_buttons(ready, fake_extractor):
    out = mismatch(ready, fake_extractor)
    lines = out.split("\n")
    assert lines[0] == "❓ 收據總額 380，你寫的 Remus 230＋阿明 160＝390，多了 10"
    assert lines[1] == "實付 390，照你寫的分：Remus 230、阿明 160"
    assert lines[-1] == receipt_ask.LONG_PRESS
    tok = token(ready)
    assert labels(ready, tok) == ["實付 390，照你寫的分", "取消"]           # 不給「差額由付款人吸收」
    assert expenses(ready) == [] and linked(ready) == {"501": None}


def test_under_card_has_q2_buttons_with_amounts(ready, fake_extractor):
    out = mismatch(ready, fake_extractor, b="140", text="R 230, M 140")
    assert out.startswith("❓ 收據總額 380，你寫的 Remus 230＋阿明 140＝370，少了 10\n")
    assert "實付 370，照你寫的分：Remus 230、阿明 140" in out
    assert "剩下 10 由付款人出：Remus 240、阿明 140" in out
    assert "剩下 10 由 Remus、阿明 平分：Remus 235、阿明 145" in out
    assert labels(ready, token(ready)) == ["實付 370，照你寫的分", "剩下 10 由付款人出", "剩下 10 由 Remus、阿明 平分", "取消"]


def test_rest_used_up_card(ready, fake_extractor):
    out = mismatch(ready, fake_extractor, b="150", rest_=rest("m3", "m4"), text="R 230 M 150 其他平分")
    assert out.startswith("❓ 收據總額 380，你寫的 Remus 230＋阿明 150＝380，已經分完，其他人分不到\n")
    assert labels(ready, token(ready)) == ["只有 Remus、阿明 分", "取消"]
    assert "只有 Remus、阿明 分：Remus 230、阿明 150" in out


def test_rest_used_up_and_over_card(ready, fake_extractor):
    out = mismatch(ready, fake_extractor, rest_=rest("m3", "m4"), text="R 230 M 160 其他平分")
    assert out.split("\n")[0] == "❓ 收據總額 380，你寫的 Remus 230＋阿明 160＝390，已經分完，其他人分不到"
    assert labels(ready, token(ready)) == ["實付 390，只有 Remus、阿明 分", "取消"]


def test_card_flex_has_buttons_and_hint(ready, fake_extractor, settings):
    import dataclasses
    ready.client.app_state.settings = dataclasses.replace(settings, settle_flex=True)
    ready.client.app_state.worker.settings = ready.client.app_state.settings
    mismatch(ready, fake_extractor, b="140")
    msg = ready.line.replies[-1]["messages"][0]
    body = json.dumps(msg, ensure_ascii=False)
    assert msg["type"] == "flex" and "❓ 收據總額 380" in body and receipt_ask.LONG_PRESS in body
    datas = [n["action"]["data"] for n in _walk(msg) if n.get("type") == "button"]
    assert len(datas) == 4 and datas[-1].endswith("opt=cancel")


def _walk(node):
    if isinstance(node, dict):
        yield node
        for v in node.values():
            yield from _walk(v)
    elif isinstance(node, list):
        for v in node:
            yield from _walk(v)


def test_invalid_reading_gets_no_button(ready, fake_extractor):
    """〔實付 1,100,000〕超過每筆上限：驗不過就不做按鈕；全部驗不過 → 只剩〔取消〕＋長按說明。"""
    out = mismatch(ready, fake_extractor, a="600000", b="500000", text="R 600000 M 500000")
    assert labels(ready, token(ready)) == ["取消"]
    assert out.split("\n")[1] == receipt_ask.NO_BUTTONS


def test_every_button_is_a_validated_full_entry(ready, fake_extractor):
    mismatch(ready, fake_extractor, b="140")
    pl = payload(ready, token(ready))
    from app import ledger
    from app.choices import item_from
    for opt, b in pl["buttons"].items():
        item, _ = item_from(b["item"])
        assert item.image_message_id == "501" and item.amount_minor in (37000, 38000)
        ledger.check_split(item.amount_minor, item.participant_ids, item.split, item.currency)
    assert pl["receipt"]["total"] == "380.00" and pl["image"]["message_id"] == "501"
    assert pl["text"] == "R 230, M 140" and pl["history"] == [] and pl["currency"] == "MYR"


def test_model_options_card_uses_model_labels(ready, fake_extractor):
    opts = [{"label": "R 出 100、其他平分", "resolved": {"payer": None, "participants": None,
                                                    "portions": [portion("100", "m1")], "rest": rest("m2", "m3", "m4"),
                                                    "total_override": None}},
            {"label": "R 付了 100", "resolved": {"payer": "m1", "participants": None, "portions": [], "rest": None,
                                               "total_override": {"amount": "100", "amount_text": None}}},
            {"label": "R 付 500", "resolved": {"payer": "m1", "participants": None, "portions": [], "rest": None,
                                             "total_override": {"amount": "500", "amount_text": None}}}]   # 500 不在原文
    out = card(ready, fake_extractor, "R 出 100",
               result(receipt(total="400.00"), needs_clarification=True, reason="剩下的錢誰出？", options=opts))
    assert out.startswith("❓ 剩下的錢誰出？\n")
    assert "R 出 100、其他平分：Remus 100、阿明 100、小王 100、阿傑 100" in out
    assert labels(ready, token(ready)) == ["R 出 100、其他平分", "R 付了 100", "取消"]
    press(ready, token(ready), "o2")
    [e] = expenses(ready)
    assert e["amount_minor"] == 10000 and '"override"' in e["raw_extraction"]
    assert shares(ready) == {"Remus": 2500, "阿明": 2500, "小王": 2500, "阿傑": 2500}


def test_model_question_without_options(ready, fake_extractor):
    out = card(ready, fake_extractor, "阿明那份算我的", result(receipt(), needs_clarification=True, reason="阿明那份是多少？"))
    assert out == f"❓ 阿明那份是多少？\n{receipt_ask.NO_BUTTONS}"
    assert labels(ready, token(ready)) == ["取消"]


def test_multi_image_keeps_old_clarify(ready, fake_extractor):
    """記最近 N 張、模型整句要問（不是哪一張的問題）：照舊「需要確認」問一次，不排隊（IS-06）。"""
    upload(ready, "501")
    upload(ready, "502")
    fake_extractor.results = [result(receipt(idx=0), receipt(idx=1), needs_clarification=True, reason="誰付的？")]
    out = ready.send("記最近 2 張 阿明付")
    assert "需要確認" in out and token(ready) is None


# ---- 按按鈕 ----

def test_press_over_records_override_note(ready, fake_extractor):
    mismatch(ready, fake_extractor, confidence="low")
    out = press(ready, token(ready), "o1")
    assert out.startswith("✅ #1") and "金額為手動指定（OCR：MYR 380.00）" in out
    [e] = expenses(ready)
    assert e["amount_minor"] == 39000 and e["needs_review"] == 0             # 略過總額類原因（同補金額）
    assert shares(ready) == {"Remus": 23000, "阿明": 16000} and linked(ready) == {"501": 1}


@pytest.mark.parametrize("label, want", [
    ("實付 370，照你寫的分", {"Remus": 23000, "阿明": 14000}),
    ("剩下 10 由付款人出", {"Remus": 24000, "阿明": 14000}),
    ("剩下 10 由 Remus、阿明 平分", {"Remus": 23500, "阿明": 14500}),
])
def test_press_under_buttons(ready, fake_extractor, label, want):
    mismatch(ready, fake_extractor, b="140")
    tok = token(ready)
    assert press(ready, tok, opt_of(ready, tok, label)).startswith("✅ #1")
    assert shares(ready) == want and sum(want.values()) == expenses(ready)[0]["amount_minor"]
    assert state(ready, tok) == "done"


@pytest.mark.parametrize("b, label, total", [("150", "只有 Remus、阿明 分", 38000),
                                             ("160", "實付 390，只有 Remus、阿明 分", 39000)])
def test_press_rest_used_up(ready, fake_extractor, b, label, total):
    mismatch(ready, fake_extractor, b=b, rest_=rest("m3", "m4"))
    tok = token(ready)
    press(ready, tok, opt_of(ready, tok, label))
    assert expenses(ready)[0]["amount_minor"] == total
    assert shares(ready) == {"Remus": 23000, "阿明": int(b) * 100}


def test_cancel_keeps_image(ready, fake_extractor):
    mismatch(ready, fake_extractor)
    tok = token(ready)
    assert press(ready, tok, "cancel") == "好，已取消，沒有記帳"
    assert expenses(ready) == [] and linked(ready) == {"501": None} and state(ready, tok) == "cancelled"


def test_press_expired(ready, fake_extractor):
    mismatch(ready, fake_extractor)
    tok = token(ready)
    with ready.db() as conn:
        conn.execute("UPDATE pending_choices SET expires_at='2000-01-01T00:00:00Z' WHERE choice_id=?", (tok,))
        conn.commit()
    assert "過期" in press(ready, tok, "o1") and expenses(ready) == []


def test_press_image_taken_by_other_shows_that_entry(ready, fake_extractor):
    mismatch(ready, fake_extractor)
    tok = token(ready)
    fake_extractor.results = [result(receipt(total="380.00"))]
    assert ready.send("全部分", quoted="501", user="Uming").startswith("✅ #1")   # 阿明先引用同一張記了
    out = press(ready, tok, "o1")
    assert out.startswith("這張圖已記為 #1") and len(expenses(ready)) == 1


def test_press_image_taken_flex_entry_card(ready, fake_extractor, settings):
    import dataclasses
    ready.client.app_state.settings = dataclasses.replace(settings, settle_flex=True)
    ready.client.app_state.worker.settings = ready.client.app_state.settings
    mismatch(ready, fake_extractor)
    tok = token(ready)
    fake_extractor.results = [result(receipt(total="380.00"))]
    ready.send("全部分", quoted="501", user="Uming")
    press(ready, tok, "o1")
    body = json.dumps(ready.line.replies[-1]["messages"][0], ensure_ascii=False)
    assert "📌 這張圖已記為 #1" in body and "cmd=" in body


def test_press_image_purged(ready, fake_extractor):
    mismatch(ready, fake_extractor)
    with ready.db() as conn:
        conn.execute("UPDATE images SET purged_at='2026-01-01T00:00:00Z' WHERE message_id='501'")
        conn.commit()
    assert press(ready, token(ready), "o1") == receipt_ask.PURGED and expenses(ready) == []


def test_press_member_deactivated_keeps_question(ready, fake_extractor):
    """按下時重驗成員狀態（新增帳：都要啟用）：不合 → 不記、題目留著。"""
    mismatch(ready, fake_extractor)
    tok = token(ready)
    with ready.db() as conn:
        conn.execute("UPDATE members SET active=0 WHERE nickname='阿明'")
        conn.commit()
    out = press(ready, tok, "o1")
    assert "啟用中" in out and expenses(ready) == [] and state(ready, tok) == "open"


def test_admin_press_records_as_asker(ready, fake_extractor):
    mismatch(ready, fake_extractor)
    press(ready, token(ready), "o1", user=ADMIN)
    assert expenses(ready)[0]["created_by"] == "Uuser1"


def test_press_currency_unknown_asks_currency_then_records(ready, fake_extractor):
    mismatch(ready, fake_extractor, currency=None)
    tok = token(ready)
    assert labels(ready, tok) == ["實付 390，照你寫的分", "取消"]
    out = press(ready, tok, "o1")
    assert "看不出幣別" in out and expenses(ready) == []
    cur = ready.rows("SELECT choice_id FROM pending_choices WHERE kind='currency' AND state='open'")[0][0]
    press(ready, cur, "MYR")
    assert shares(ready) == {"Remus": 23000, "阿明": 16000} and expenses(ready)[0]["currency"] == "MYR"


# ---- 長按回覆 ----

def test_long_press_answer_records(ready, fake_extractor):
    mismatch(ready, fake_extractor)
    fake_extractor.followup_results = [follow(portion("230", "m1"), portion("160", "m2"), rest_=NONE_LEFT,
                                              total="390")]
    out = long_press(ready, "實付 390")
    assert out.startswith("✅ #1") and "手動指定" in out
    assert shares(ready) == {"Remus": 23000, "阿明": 16000} and linked(ready) == {"501": 1}
    assert len(fake_extractor.calls) == 1                                    # 不再讀圖
    call = fake_extractor.followup_calls[0]
    assert call["text"] == "R 230, M 160" and call["receipts"][0]["total"] == "380.00"
    assert call["followup"] == [{"q": "收據總額 380，你寫的 Remus 230＋阿明 160＝390，多了 10", "a": "實付 390"}]
    assert state(ready, ready.rows("SELECT choice_id FROM pending_choices WHERE kind=?", (KIND,))[0][0]) == "done"


def test_long_press_partial_change(ready, fake_extractor):
    mismatch(ready, fake_extractor)
    fake_extractor.followup_results = [follow(portion("230", "m1"), portion("150", "m2"), rest_=NONE_LEFT)]
    assert long_press(ready, "M 改 150").startswith("✅ #1")
    assert shares(ready) == {"Remus": 23000, "阿明": 15000} and expenses(ready)[0]["amount_minor"] == 38000


def test_long_press_number_must_be_written(ready, fake_extractor):
    """回答的數字也要寫在原句或回答裡（事實檢查看兩句合起來）。"""
    mismatch(ready, fake_extractor)
    fake_extractor.followup_results = [follow(portion("230", "m1"), portion("140", "m2"), rest_=NONE_LEFT)]
    out = long_press(ready, "M 少一點")                                     # 140 沒寫 → 再問、不記
    assert out.startswith("❓ ") and expenses(ready) == []


def test_long_press_still_mismatch_asks_again_then_stops(ready, fake_extractor):
    mismatch(ready, fake_extractor)
    first = token(ready)
    fake_extractor.followup_results = [follow(portion("230", "m1"), portion("155", "m2"), rest_=NONE_LEFT),
                                       follow(portion("230", "m1"), portion("145", "m2"), rest_=NONE_LEFT)]
    out = long_press(ready, "M 155")
    assert out.startswith("❓ 收據總額 380，你寫的 Remus 230＋阿明 155＝385，多了 5\n")
    second = token(ready)
    assert second != first and state(ready, first) == "done"
    assert payload(ready, second)["history"] == [{"q": "收據總額 380，你寫的 Remus 230＋阿明 160＝390，多了 10",
                                                  "a": "M 155"}]
    out = long_press(ready, "M 145")                                        # 追問用完（同文字路徑最多 2 次）
    assert out.endswith(receipt_ask.STOP) and "少了 5" in out
    assert state(ready, second) == "done" and token(ready) is None and expenses(ready) == []
    assert [len(c["followup"]) for c in fake_extractor.followup_calls] == [1, 2]


def test_long_press_model_timeout_keeps_question(ready, fake_extractor):
    mismatch(ready, fake_extractor)
    tok = token(ready)
    msg = last_card_msg(ready)
    fake_extractor.followup_results = [ExtractorError("timeout")]
    assert long_press(ready, "實付 390", quoted=msg) == intent.BUSY_FOLLOWUP
    assert state(ready, tok) == "open" and expenses(ready) == []
    fake_extractor.followup_results = [follow(portion("230", "m1"), portion("160", "m2"), rest_=NONE_LEFT,
                                              total="390")]
    assert long_press(ready, "實付 390", quoted=msg).startswith("✅ #1")     # 再回覆一次就能記


def test_long_press_no_model_keeps_question(ready, fake_extractor):
    mismatch(ready, fake_extractor)
    tok = token(ready)
    ready.client.app_state.worker.extractor = None
    assert long_press(ready, "實付 390") == intent.BUSY_FOLLOWUP and state(ready, tok) == "open"


def test_long_press_expired(ready, fake_extractor):
    mismatch(ready, fake_extractor)
    with ready.db() as conn:
        conn.execute("UPDATE pending_choices SET expires_at='2000-01-01T00:00:00Z'")
        conn.commit()
    assert long_press(ready, "實付 390") == receipt_ask.EXPIRED and fake_extractor.followup_calls == []


def test_long_press_after_button_is_expired(ready, fake_extractor):
    mismatch(ready, fake_extractor)
    msg = last_card_msg(ready)
    press(ready, token(ready), "o1")
    assert long_press(ready, "M 改 150", quoted=msg) == receipt_ask.EXPIRED and len(expenses(ready)) == 1


def test_old_question_replaced_long_press_expired_new_unaffected(ready, fake_extractor):
    mismatch(ready, fake_extractor)
    old_msg = last_card_msg(ready)
    res = result(receipt(total="200.00"), portions=[portion("100", "m1"), portion("90", "m2")], rest=NONE_LEFT)
    card(ready, fake_extractor, "R 100 M 90", res, mid="502")
    new = token(ready)
    new_msg = last_card_msg(ready)
    assert long_press(ready, "實付 390", quoted=old_msg) == receipt_ask.EXPIRED
    assert state(ready, new) == "open" and fake_extractor.followup_calls == []
    fake_extractor.followup_results = [follow(portion("100", "m1"), portion("100", "m2"), rest_=NONE_LEFT)]
    assert long_press(ready, "M 100", quoted=new_msg).startswith("✅ #1")
    assert linked(ready) == {"501": None, "502": 1}


def test_other_kind_answer_does_not_cancel_receipt_question(ready, fake_extractor):
    """別的題目被長按回答（clarify.hold 依發話者作廢 kind='ask'）不會作廢收據題；收據題長按也不動別的題。"""
    from app import clarify
    mismatch(ready, fake_extractor)
    tok = token(ready)
    with ready.db() as conn:
        clarify.hold(conn, GROUP, "no-such", "e1")
        conn.execute("INSERT INTO clarify_messages (group_id, message_id, user_id, payload, rounds, at) "
                     "VALUES (?,?,?,?,?,?)", (GROUP, "x1", "Uuser1", json.dumps({"user_id": "Uuser1"}), 1,
                                              "2099-01-01T00:00:00Z"))
        assert clarify.hold(conn, GROUP, "x1", "e1")
        conn.commit()
    assert state(ready, tok) == "open"


def test_button_wins_while_model_thinking(ready, fake_extractor):
    """按鈕與長按同時來只有一個生效：模型理解期間按鈕先記了 → 長按不寫、回過期。"""
    mismatch(ready, fake_extractor)
    tok = token(ready)

    def button_first():
        with ready.db() as conn:                     # 等同按鈕那個交易先提交（choices.close）
            assert conn.execute("UPDATE pending_choices SET state='done' WHERE choice_id=? AND state='open'",
                                (tok,)).rowcount == 1
            conn.commit()
        return follow(portion("230", "m1"), portion("150", "m2"), rest_=NONE_LEFT)
    fake_extractor.followup_results = [button_first]
    assert long_press(ready, "M 改 150") == receipt_ask.EXPIRED and expenses(ready) == []


def test_long_press_wins_then_button_already_done(ready, fake_extractor):
    mismatch(ready, fake_extractor)
    tok = token(ready)
    fake_extractor.followup_results = [follow(portion("230", "m1"), portion("150", "m2"), rest_=NONE_LEFT)]
    long_press(ready, "M 改 150")
    assert press(ready, tok, "o1") == "這題已經處理過了" and len(expenses(ready)) == 1


def test_long_press_image_taken_meanwhile(ready, fake_extractor):
    mismatch(ready, fake_extractor)
    msg = last_card_msg(ready)
    fake_extractor.results = [result(receipt(total="380.00"))]
    ready.send("全部分", quoted="501", user="Uming")
    fake_extractor.followup_results = [follow(portion("230", "m1"), portion("150", "m2"), rest_=NONE_LEFT)]
    # 阿明直接記走了那張圖；Remus 的收據題還開著，長按回答時才發現
    out = long_press(ready, "M 改 150", quoted=msg)
    assert out.startswith("這張圖已記為 #1") and len(expenses(ready)) == 1


def test_long_press_image_purged(ready, fake_extractor):
    mismatch(ready, fake_extractor)
    with ready.db() as conn:
        conn.execute("UPDATE images SET purged_at='2026-01-01T00:00:00Z' WHERE message_id='501'")
        conn.commit()
    fake_extractor.followup_results = [follow(portion("230", "m1"), portion("150", "m2"), rest_=NONE_LEFT)]
    assert long_press(ready, "M 改 150") == receipt_ask.PURGED and expenses(ready) == []


def test_long_press_by_someone_else_is_ignored(ready, fake_extractor):
    mismatch(ready, fake_extractor)
    n = len(ready.line.replies)
    long_press(ready, "實付 390", user="Uming")                             # 不是原發話者：照一般訊息（沒 @ 不回）
    assert len(ready.line.replies) == n and fake_extractor.followup_calls == []


def test_long_press_model_asks_with_options(ready, fake_extractor):
    mismatch(ready, fake_extractor)
    opts = [{"label": "M 150", "resolved": {"payer": None, "participants": None,
                                            "portions": [portion("230", "m1"), portion("150", "m2")],
                                            "rest": NONE_LEFT, "total_override": None}},
            {"label": "實付 390", "resolved": {"payer": None, "participants": None,
                                             "portions": [portion("230", "m1"), portion("160", "m2")],
                                             "rest": NONE_LEFT, "total_override": {"amount": "390", "amount_text": None}}}]
    fake_extractor.followup_results = [follow(needs=True, reason="是 M 改 150 還是實付 390？", options=opts)]
    out = long_press(ready, "150 或 390")
    assert out.startswith("❓ 是 M 改 150 還是實付 390？\n")
    assert labels(ready, token(ready)) == ["M 150", "實付 390", "取消"]


# ---- 收據接續的模型輸入輸出（正式 extractor；假的 claude 執行檔）----

def test_receipt_followup_extractor_prompt_schema_and_input(tmp_path):
    """讀圖 prompt 原封不動＋接續說明；schema 沒有 receipts；不送圖；收據用存起來的（模型寫的 receipts 不用）。"""
    import asyncio

    from app.extractor import CommandConstraints, MemberRef
    from app.extractor.claude_cli import RECEIPT_FOLLOWUP_PROMPT, SYSTEM_PROMPT
    from app.extractor.schemas import RECEIPT_FOLLOWUP_SCHEMA

    from .test_claude_cli import make_cli, make_extractor
    out = follow(portion("230", "m1"), portion("150", "m2"), rest_=NONE_LEFT)
    out["receipts"] = [receipt(total="999.00")]                      # 模型多寫的：不用
    script, rec = make_cli(tmp_path, output=out)
    ex = make_extractor(tmp_path, script)
    stored = receipt(total="380.00")
    res = asyncio.run(ex.extract_receipt_followup(
        [stored], "R 230, M 160", [MemberRef("m1", "Remus"), MemberRef("m2", "阿明")], "m1",
        CommandConstraints(), [{"q": "收據總額 380，…多了 10", "a": "M 改 150"}], 10))
    assert res.receipts[0].total == "380.00" and res.portions == [("230", ["m1"]), ("150", ["m2"])]
    r = json.loads(rec.read_text())
    argv = r["argv"]
    prompt = argv[argv.index("--system-prompt") + 1]
    assert prompt == RECEIPT_FOLLOWUP_PROMPT and prompt.startswith(SYSTEM_PROMPT.rstrip("\n"))
    assert "context.clarifications" in prompt
    schema = json.loads(argv[argv.index("--json-schema") + 1])
    assert schema == RECEIPT_FOLLOWUP_SCHEMA and "receipts" not in schema["properties"]
    content = r["stdin"]["message"]["content"]
    assert [c["type"] for c in content] == ["text"]                  # 不送圖
    ctx = json.loads(content[0]["text"].split("\n", 1)[1])
    assert ctx["user_text"] == "R 230, M 160" and ctx["receipts"][0]["total"] == "380.00"
    assert "image_index" not in ctx["receipts"][0]
    assert ctx["clarifications"] == [{"bot_question": "收據總額 380，…多了 10", "sender_answer": "M 改 150"}]


def test_under_rest_goes_to_written_payer(ready, fake_extractor):
    """協調者變異 S2：寫了付款人（小王付）→〔剩下由付款人出〕的剩下算給小王，不是發話者。"""
    upload(ready)
    fake_extractor.results = [result(receipt(total="380.00"), payer="m3",
                                     portions=[portion("230", "m1"), portion("140", "m2")], rest=NONE_LEFT)]
    out = ready.send("小王付，R 230, M 140", quoted="501")
    line = next(x for x in out.split("\n") if x.startswith("剩下 10 由付款人出："))
    assert sorted(line.split("：")[1].split("、")) == ["Remus 230", "小王 10", "阿明 140"]


def test_model_options_same_bill_not_duplicated(ready, fake_extractor):
    """協調者變異 S3：模型給的兩個選項是同一筆帳（只有按鈕字不同）→ 只出一顆。"""
    upload(ready)
    def opt(label, b):
        return {"label": label, "resolved": {
            "payer": None, "participants": None, "portions": [portion("230", "m1"), portion(b, "m2")],
            "rest": NONE_LEFT, "total_override": None}}
    fake_extractor.results = [result(receipt(total="380.00"), needs_clarification=True, reason="阿明是多少？",
                                     options=[opt("阿明 150", "150"), opt("阿明一百五", "150"), opt("阿明 140", "140")])]
    ready.send("R 230, M 一百多", quoted="501")
    assert labels(ready, token(ready)) == ["阿明 150", "取消"]


def test_list_receipt_keeps_fill_up_buttons_as_merged_entry(ready, fake_extractor):
    """codex IS-05 r1：一張圖多筆（合計 390）、寫了 R 230 M 150 → 補差額的按鈕不能被丟掉，按了記成合併的一筆。"""
    lines = [{"date": "2023-11-13", "merchant": "A", "amount": "100", "currency": "MYR"},
             {"date": "2023-11-14", "merchant": "B", "amount": "290", "currency": "MYR"}]
    upload(ready)
    fake_extractor.results = [result(receipt(total=None, line_items=lines),
                                     portions=[portion("230", "m1"), portion("150", "m2")], rest=NONE_LEFT)]
    ready.send("R 230, M 150", quoted="501")
    tok = token(ready)
    assert labels(ready, tok) == ["實付 380，照你寫的分", "剩下 10 由付款人出", "剩下 10 由 Remus、阿明 平分", "取消"]
    press(ready, tok, opt_of(ready, tok, "剩下 10 由付款人出"))
    [e] = expenses(ready)
    assert e["amount_minor"] == 39000 and linked(ready) == {"501": 1}
    assert shares(ready) == {"Remus": 24000, "阿明": 15000}


def test_model_options_keep_written_exclude(ready, fake_extractor):
    """codex IS-05 r1：「R 出 100，@小王 不用分」→ 選項沒帶 exclude 也照原句排除小王，不因 @小王 沒對到而全被淘汰。"""
    opts = [{"label": "R 出 100、其他平分", "resolved": {"payer": None, "participants": None,
                                                    "portions": [portion("100", "m1")], "rest": rest("m2", "m4"),
                                                    "total_override": None}},
            {"label": "R 付了 100", "resolved": {"payer": "m1", "participants": ["m1", "m2", "m4"], "portions": [],
                                               "rest": None, "total_override": {"amount": "100", "amount_text": None}}}]
    upload(ready)
    fake_extractor.results = [result(receipt(total="400.00"), exclude=["m3"], needs_clarification=True,
                                     reason="剩下的錢誰出？", options=opts)]
    ready.send("R 出 100，@Uwang 不用分", quoted="501")
    tok = token(ready)
    assert labels(ready, tok) == ["R 出 100、其他平分", "R 付了 100", "取消"]
    press(ready, tok, opt_of(ready, tok, "R 付了 100"))
    assert shares(ready) == {"Remus": 3334, "阿明": 3333, "阿傑": 3333}


def test_list_receipt_weights_only_option_keeps_merge_or_split(ready, fake_extractor):
    """codex IS-05 r2：多筆清單＋只有份數的選項不直接合併成按鈕（要留「合併／分開」給使用者選）；指定金額的選項才合併。"""
    lines = [{"date": "2023-11-13", "merchant": "A", "amount": "100", "currency": "MYR"},
             {"date": "2023-11-14", "merchant": "B", "amount": "290", "currency": "MYR"}]
    opts = [{"label": "阿明兩份", "resolved": {"payer": None, "participants": None, "portions": [],
                                           "rest": {"members": ["m1", "m2"], "weights": [{"member": "m2", "weight": 2}]},
                                           "total_override": None}},
            {"label": "R 190 M 200", "resolved": {"payer": None, "participants": None,
                                                 "portions": [portion("190", "m1"), portion("200", "m2")],
                                                 "rest": NONE_LEFT, "total_override": None}}]
    upload(ready)
    fake_extractor.results = [result(receipt(total=None, line_items=lines), needs_clarification=True,
                                     reason="阿明是兩份還是 200？", options=opts)]
    ready.send("阿明兩份還是 200", quoted="501")
    assert labels(ready, token(ready)) == ["R 190 M 200", "取消"]


def test_model_option_naming_excluded_member_is_not_overridden(ready, fake_extractor):
    """codex IS-05 r2：原句排除阿明，但選項明確把阿明寫進名單 → 照選項分（阿明不被扣掉）；沒寫到的小王照原句排除。"""
    opts = [{"label": "阿明也分", "resolved": {"payer": "m1", "participants": ["m1", "m2", "m4"], "portions": [],
                                           "rest": None, "total_override": None}},
            {"label": "阿明不分", "resolved": {"payer": "m1", "participants": ["m1", "m4"], "portions": [],
                                           "rest": None, "total_override": None}}]
    upload(ready)
    fake_extractor.results = [result(receipt(total="300.00"), exclude=["m2", "m3"], needs_clarification=True,
                                     reason="阿明要不要分？", options=opts)]
    ready.send("@Uming @Uwang 不用分？", quoted="501")
    tok = token(ready)
    assert labels(ready, tok) == ["阿明也分", "阿明不分", "取消"]
    press(ready, tok, opt_of(ready, tok, "阿明也分"))
    assert shares(ready) == {"Remus": 10000, "阿明": 10000, "阿傑": 10000}


def test_model_option_everyone_null_keeps_everyone(ready, fake_extractor):
    """codex IS-05 r3：原句排除阿明，選項「全部分」participants null＝整個預設名單（§5.2）→ 阿明也分，不被原句的排除扣掉。"""
    opts = [{"label": "全部分", "resolved": {"payer": "m1", "participants": None, "portions": [],
                                          "rest": None, "total_override": None}},
            {"label": "阿明不分", "resolved": {"payer": "m1", "participants": ["m1", "m3", "m4"], "portions": [],
                                           "rest": None, "total_override": None}}]
    upload(ready)
    fake_extractor.results = [result(receipt(total="400.00"), exclude=["m2"], needs_clarification=True,
                                     reason="阿明要不要分？", options=opts)]
    ready.send("@Uming 不用分嗎", quoted="501")
    tok = token(ready)
    assert labels(ready, tok) == ["全部分", "阿明不分", "取消"]
    press(ready, tok, opt_of(ready, tok, "全部分"))
    assert shares(ready) == {"Remus": 10000, "阿明": 10000, "小王": 10000, "阿傑": 10000}
