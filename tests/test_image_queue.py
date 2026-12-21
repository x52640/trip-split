"""IS-06 好幾張圖都要按按鈕時一題一題問＋一次回覆裡每則訊息各自關聯
（image-custom-split §5.2「好幾張都要按按鈕」的表、§5.4 最後一條、§8「多張排隊」「同一次回覆記帳卡＋下一題」）。

名單（setup_roster）：m1 Remus(Uuser1) m2 阿明(Uming) m3 小王(Uwang) m4 阿傑(Ujie)；名單已確認。
讀圖模型用假的（conftest.FakeExtractor）。幣別讀不到（currency=None）→ 幣別題；一張多筆（line_items）→ 清單題。
"""

from __future__ import annotations

import dataclasses
import json

import pytest

from app import ledger
from app.entries import image_queue, receipt_ask

from .conftest import ADMIN, GROUP, image_at, post_events, receipt, result, text_event

T0 = 1_700_000_000_000          # 2023-11-14
MIN = 60_000
NONE_LEFT = {"members": [], "weights": []}
LINES = [{"date": "2023-11-13", "merchant": "A", "amount": "10.00", "currency": None},
         {"date": "2023-11-14", "merchant": "B", "amount": "20.00", "currency": None}]


@pytest.fixture
def ready(bot):
    bot.setup_roster()
    return bot


def flex_on(bot, settings):
    bot.client.app_state.settings = dataclasses.replace(settings, settle_flex=True)
    bot.client.app_state.worker.settings = bot.client.app_state.settings


def upload(bot, *mids: str):
    for i, mid in enumerate(mids):
        post_events(bot.client, [image_at(f"I{mid}", mid, ts=T0 + i * MIN)])
        bot.drain()


def recent(bot, fake_extractor, *receipts, text="全部分", **split) -> str:
    """傳 len(receipts) 張圖（501、502…），再「記最近 N 張 …」。"""
    mids = [str(501 + i) for i in range(len(receipts))]
    upload(bot, *mids)
    fake_extractor.results = [result(*(dict(r, image_index=i) for i, r in enumerate(receipts)), **split)]
    return bot.send(f"記最近 {len(receipts)} 張 {text}", ts=T0 + len(receipts) * MIN)


def open_q(bot) -> dict | None:
    rows = bot.rows("SELECT choice_id, user_id, kind, payload FROM pending_choices WHERE state='open' "
                    "ORDER BY created_at DESC, rowid DESC")
    if not rows:
        return None
    assert len(rows) == 1                       # 一次只有一題開著
    tok, user, kind, pl = rows[0]
    return {"id": tok, "user": user, "kind": kind, **json.loads(pl)}


def press(bot, q: dict, opt: str, user="Uuser1") -> str:
    return bot.press(f"cmd=choice&id={q['id']}&opt={opt}", user=user)


def labels(q: dict) -> list[str]:
    return [label for _, label in q["options"]]


def expenses(bot) -> list:
    return bot.rows("SELECT * FROM expenses WHERE group_id=? ORDER BY seq_no", (GROUP,))


def linked(bot) -> dict:
    return {r[0]: r[1] for r in bot.rows(
        "SELECT i.message_id, e.seq_no FROM images i LEFT JOIN expenses e USING (expense_id)")}


def sent(bot, k=-1) -> list[str]:
    """第 k 次回覆送出的訊息 id（假 LINE 回的 sentMessages）。"""
    return bot.line.sent_ids[k]


def mapped(bot) -> dict[str, list[int]]:
    out: dict[str, list[int]] = {}
    for mid, seq in bot.rows("SELECT message_id, seq_no FROM bot_messages ORDER BY seq_no"):
        out.setdefault(mid, []).append(seq)
    return out


def asked_ids(bot) -> set[str]:
    return {r[0] for r in bot.rows("SELECT message_id FROM clarify_messages")}


NO_CURRENCY = dict(currency=None)


# ---- 一題一題問：能入帳的照記＋第一題；答完自動出下一題 ----

def test_queue_one_by_one(ready, fake_extractor):
    out = recent(ready, fake_extractor, receipt(total="10.00", **NO_CURRENCY), receipt(total="20.00"),
                 receipt(total="30.00", **NO_CURRENCY))
    assert "#1" in out and "看不出幣別（第 1 張）" in out
    assert "請再引用" not in out and "請單獨引用" not in out
    assert linked(ready) == {"501": None, "502": 1, "503": None}
    q = open_q(ready)
    assert q["kind"] == "currency" and labels(q)[-1] == "跳過這張" and "@我 跳過" in out
    assert [e["image"] for e in q["queue"]] == ["503"]
    out = press(ready, q, "MYR")
    assert "#2" in out and "看不出幣別（第 3 張）" in out
    q = open_q(ready)
    assert labels(q)[-1] == "取消" and "queue" not in q                   # 最後一張：〔取消〕
    assert "#3" in press(ready, q, "MYR")
    assert open_q(ready) is None
    assert linked(ready) == {"501": 2, "502": 1, "503": 3}


def test_only_questions_no_entry(ready, fake_extractor):
    """全部都要問：第一題，不記帳；不再回「選完這題後請再引用那幾張」。"""
    out = recent(ready, fake_extractor, receipt(total="10.00", **NO_CURRENCY), receipt(total="20.00", **NO_CURRENCY))
    assert out.startswith("💱 看不出幣別（第 1 張）") and "請再引用" not in out and expenses(ready) == []
    assert [e["n"] for e in open_q(ready)["queue"]] == [2]


def test_skip_then_last_is_cancel(ready, fake_extractor):
    recent(ready, fake_extractor, receipt(total="10.00", **NO_CURRENCY), receipt(total="20.00", **NO_CURRENCY))
    out = press(ready, open_q(ready), "skip")
    assert out.startswith("好，第 1 張先不記") and "看不出幣別（第 2 張）" in out
    q = open_q(ready)
    assert labels(q)[-1] == "取消"
    assert press(ready, q, "cancel") == "好，已取消，沒有記帳"
    assert expenses(ready) == [] and linked(ready) == {"501": None, "502": None} and open_q(ready) is None


def test_typed_skip(ready, fake_extractor):
    recent(ready, fake_extractor, receipt(total="10.00", **NO_CURRENCY), receipt(total="20.00", **NO_CURRENCY))
    assert ready.send("跳過").startswith("好，第 1 張先不記")
    assert open_q(ready)["n"] == 2


# ---- 輪到的圖不能用：說明、接著下一張（每輪到一張都重查）----

def take(bot, fake_extractor, mid: str, user="Uming") -> str:
    """別人引用同一張圖直接記走。"""
    fake_extractor.results = [result(receipt(total="99.00"))]
    return bot.send("全部分", quoted=mid, user=user)


def test_taken_by_other_then_next(ready, fake_extractor):
    recent(ready, fake_extractor, *(receipt(total=f"{t}.00", **NO_CURRENCY) for t in (10, 20, 30)))
    q = open_q(ready)
    assert take(ready, fake_extractor, "502").startswith("✅ #1")
    out = press(ready, q, "MYR")
    assert "#2" in out and "第 2 張已記為 #1（已入帳）" in out and "看不出幣別（第 3 張）" in out
    assert open_q(ready)["n"] == 3 and len(expenses(ready)) == 2


def test_purged_then_next(ready, fake_extractor):
    recent(ready, fake_extractor, *(receipt(total=f"{t}.00", **NO_CURRENCY) for t in (10, 20, 30)))
    with ready.db() as conn:
        conn.execute("UPDATE images SET purged_at='2026-01-01T00:00:00Z' WHERE message_id='502'")
        conn.commit()
    out = press(ready, open_q(ready), "skip")
    assert f"第 2 張：{receipt_ask.PURGED}" in out and "看不出幣別（第 3 張）" in out


def test_all_left_unusable_no_question(ready, fake_extractor):
    recent(ready, fake_extractor, receipt(total="10.00", **NO_CURRENCY), receipt(total="20.00", **NO_CURRENCY))
    q = open_q(ready)
    take(ready, fake_extractor, "502")
    out = press(ready, q, "skip")
    assert out == "好，第 1 張先不記\n\n第 2 張已記為 #1（已入帳）" and open_q(ready) is None


def test_first_in_queue_rechecked_in_write_transaction(ready, fake_extractor):
    """原本那一次：要問的那張在讀圖期間被清掉 → 寫入交易內重查，說明、接著下一張。"""
    upload(ready, "501", "502")

    def meanwhile(images):
        with ready.db() as conn:
            conn.execute("UPDATE images SET purged_at='2026-01-01T00:00:00Z' WHERE message_id='501'")
            conn.commit()
        return result(receipt(total="10.00", **NO_CURRENCY), receipt(total="20.00", image_index=1, **NO_CURRENCY))
    fake_extractor.results = [meanwhile]
    out = ready.send("記最近 2 張 全部分", ts=T0 + 2 * MIN)
    assert out.startswith(f"第 1 張：{receipt_ask.PURGED}") and "看不出幣別（第 2 張）" in out
    q = open_q(ready)
    assert q["n"] == 2 and labels(q)[-1] == "取消"


# ---- 管理員代按：持有人、記帳者、付款人都不換 ----

def test_admin_press_keeps_holder_creator_payer(ready, fake_extractor):
    recent(ready, fake_extractor, receipt(total="10.00", **NO_CURRENCY), receipt(total="20.00", **NO_CURRENCY),
           text="阿明付 全部分", payer="m2")
    press(ready, open_q(ready), "MYR", user=ADMIN)
    [e] = expenses(ready)
    assert e["created_by"] == "Uuser1" and e["payer_member_id"] == ready.member_id("阿明")
    q = open_q(ready)
    assert q["user"] == "Uuser1" and q["n"] == 2                       # 下一題的持有人仍是原發話者
    assert "只有發問的人" in press(ready, q, "MYR", user="Uwang")
    press(ready, q, "MYR")
    assert expenses(ready)[1]["payer_member_id"] == ready.member_id("阿明")


def test_admin_skip_keeps_holder(ready, fake_extractor):
    recent(ready, fake_extractor, receipt(total="10.00", **NO_CURRENCY), receipt(total="20.00", **NO_CURRENCY))
    press(ready, open_q(ready), "skip", user=ADMIN)
    assert open_q(ready)["user"] == "Uuser1"


# ---- 一題答完又要問：新題繼續帶著後面的排隊 ----

def test_list_then_currency_keeps_queue_and_index(ready, fake_extractor):
    """第 1 張一張多筆（幣別也讀不到）：選〔分開記〕→ 先問幣別（仍帶著第 2 張）→ 記 2 筆 → 第 2 張。
    分開記的幾筆仍找得回同一張圖（ledger.image_seqs），跟別張圖的帳不撞號。"""
    out = recent(ready, fake_extractor, receipt(total=None, line_items=LINES, **NO_CURRENCY),
                 receipt(total="30.00", **NO_CURRENCY))
    assert "（第 1 張）" in out
    q = open_q(ready)
    assert q["kind"] == "list" and labels(q)[-1] == "跳過這張"
    out = press(ready, q, "split")
    q = open_q(ready)
    assert q["kind"] == "currency" and q["n"] == 1 and [e["n"] for e in q["queue"]] == [2]
    assert "看不出幣別（第 1 張）" in out and labels(q)[-1] == "跳過這張"
    out = press(ready, q, "MYR")
    assert "#1" in out and "#2" in out and "看不出幣別（第 2 張）" in out
    assert "#3" in press(ready, open_q(ready), "MYR")
    with ready.db() as conn:
        assert ledger.image_seqs(conn, GROUP, "501") == [1, 2]
        assert ledger.image_seqs(conn, GROUP, "502") == [3]
    keys = ready.rows("SELECT source_event_id, source_item_index FROM expenses ORDER BY seq_no")
    assert len(set(map(tuple, keys))) == 3


# ---- 收據分攤提問卡排隊（指定金額跟每張的總額對不上）----
# 記最近 N 張＋每人金額在 IS-08 改成先選一張（recent_pick），多張各自對不上的排隊目前沒有入口；
# 這裡拿掉「先選一張」那道，直接測排隊機制（之後若開放多張各自套金額就會用到）。

@pytest.fixture
def amounts_allowed(monkeypatch):
    from app.entries import commit
    monkeypatch.setattr(commit, "_recent_needs_pick", lambda p, images, r: False)


def portion(amount: str, *keys: str) -> dict:
    return {"amount": amount, "amount_text": None, "members": list(keys), "per_member": False, "weights": []}


def follow(*portions, rest_=None) -> dict:
    sp = {"payer": None, "participants": None, "exclude": [], "portions": list(portions), "rest": rest_,
          "total_override": None, "description": None}
    return {"split": sp, "needs_clarification": False, "clarification_reason": None, "options": []}


def long_press(bot, text: str, quoted: str) -> str:
    bot.n += 1
    ev = text_event(eid=f"L{bot.n}", text=text)
    ev["message"]["quotedMessageId"] = quoted
    post_events(bot.client, [ev])
    bot.drain()
    return bot.line.texts()[-1]


def mismatch_two(bot, fake_extractor, first: dict | None = None) -> str:
    return recent(bot, fake_extractor, receipt(total="380.00", **(first or {})), receipt(total="390.00"),
                  receipt(total="400.00"), text="R 230 M 160",
                  portions=[portion("230", "m1"), portion("160", "m2")], rest=NONE_LEFT)


def test_receipt_cards_queue_long_press_then_next(ready, fake_extractor, amounts_allowed):
    out = mismatch_two(ready, fake_extractor)
    head, question = out.split("\n❓ ", 1)
    assert head.startswith("✅ #1") and "MYR 390.00" in head      # 第 2 張（390）對得上 → 直接入帳
    assert question.startswith("第 1 張：收據總額 380，你寫的 Remus 230＋阿明 160＝390，多了 10")
    first = open_q(ready)
    assert first["kind"] == receipt_ask.KIND and labels(first)[-1] == "跳過這張"
    assert [e["n"] for e in first["queue"]] == [3]
    # 同一次回覆：記帳卡（#1，第 2 張）＋題目 → 各自關聯
    entry_msg, question_msg = sent(ready)
    assert mapped(ready) == {entry_msg: [1]} and asked_ids(ready) == {question_msg}
    fake_extractor.followup_results = [follow(portion("230", "m1"), portion("150", "m2"), rest_=NONE_LEFT)]
    out = long_press(ready, "M 改 150", question_msg)
    assert "#2" in out and "❓ 第 3 張：收據總額 400" in out
    entry2, question2 = sent(ready)
    assert mapped(ready)[entry2] == [2] and question2 in asked_ids(ready) and entry2 not in asked_ids(ready)
    third = open_q(ready)
    assert third["n"] == 3 and labels(third)[-1] == "取消"
    assert linked(ready) == {"501": 2, "502": 1, "503": None}


def test_receipt_card_button_then_next(ready, fake_extractor, amounts_allowed):
    mismatch_two(ready, fake_extractor)
    out = press(ready, open_q(ready), "o1")                    # 〔實付 390，照你寫的分〕
    assert "#2" in out and "❓ 第 3 張：收據總額 400" in out
    assert expenses(ready)[1]["amount_minor"] == 39000


def test_receipt_card_currency_then_next(ready, fake_extractor, amounts_allowed):
    """幣別還沒決定的按鈕：按了先問幣別（一題答完又要問），那題繼續帶著第 3 張。"""
    mismatch_two(ready, fake_extractor, first=NO_CURRENCY)
    out = press(ready, open_q(ready), "o1")
    q = open_q(ready)
    assert q["kind"] == "currency" and q["n"] == 1 and [e["n"] for e in q["queue"]] == [3]
    assert "（第 1 張）" in out
    out = press(ready, q, "MYR")
    assert "#2" in out and "❓ 第 3 張" in out


def test_entry_and_question_flex_each_mapped(ready, fake_extractor, amounts_allowed, settings):
    flex_on(ready, settings)
    mismatch_two(ready, fake_extractor)
    reply = ready.line.replies[-1]["messages"]
    assert [m["type"] for m in reply] == ["flex", "flex"]
    assert "quickReply" in reply[-1] and "quickReply" not in reply[0]          # 按鈕掛在題目那則
    entry_msg, question_msg = sent(ready)
    assert mapped(ready) == {entry_msg: [1]} and asked_ids(ready) == {question_msg}
    # 長按記帳卡 → 對到 #1（改金額撞指定金額的說明），不是回答題目
    n = len(ready.line.replies)
    out = long_press(ready, "金額 400", entry_msg)
    assert len(ready.line.replies) == n + 1 and out.startswith("#1 有指定個人金額") and open_q(ready)["n"] == 1


def test_single_purpose_replies_keep_old_mapping(ready, fake_extractor):
    """只有記帳卡：帳號關聯第一則；只有題目：每一則都是那題（parts 沒有用到）。"""
    upload(ready, "501")
    fake_extractor.results = [result(receipt(total="380.00"), portions=[portion("230", "m1"),
                                                                        portion("160", "m2")], rest=NONE_LEFT)]
    ready.send("R 230 M 160", quoted="501")
    assert asked_ids(ready) == set(sent(ready)) and mapped(ready) == {}
    press(ready, open_q(ready), "o1")
    assert mapped(ready) == {sent(ready)[0]: [1]}


def test_sentence_level_question_asked_once(ready, fake_extractor):
    """模型整句要問（不是哪一張的問題）：好幾張也只問一次、不排隊。"""
    upload(ready, "501", "502")
    fake_extractor.results = [result(receipt(), receipt(image_index=1), needs_clarification=True, reason="誰付的？")]
    out = ready.send("記最近 2 張 阿明付", ts=T0 + 2 * MIN)
    assert "需要確認" in out and open_q(ready)["kind"] == "clarify" and "queue" not in open_q(ready)


def test_combine_caps_messages_question_last():
    from app.context import Reply
    head = Reply(["a"], {"seq_nos": [1]}, messages=[{"type": "text", "text": str(i)} for i in range(5)])
    q = Reply(["q"], {"choice": "currency"}, messages=[{"type": "flex", "altText": "q"}], clarify={"x": 1})
    out = image_queue.combine(head, ["note"], q)
    assert len(out.messages) == 5 and out.messages[-1]["altText"] == "q"
    assert out.parts == [{"seqs": [1]}, {}, {}, {}, {"clarify": True}]


# ---- Codex IS-06 第 1 輪：清單／幣別題按下時重查原圖；純文字回覆逐則關聯 ----

LINES_MYR = [dict(x, currency="MYR") for x in LINES]


def test_queued_list_image_taken_split_writes_nothing_then_next(ready, fake_extractor):
    """排隊中的清單題：出題後那張被別人記走 → 選〔分開記〕不寫任何一筆（不會只略過第一筆、記其他筆），接著下一張。"""
    recent(ready, fake_extractor, receipt(total=None, line_items=LINES_MYR), receipt(total="30.00", **NO_CURRENCY))
    q = open_q(ready)
    assert q["kind"] == "list"
    take(ready, fake_extractor, "501")
    out = press(ready, q, "split")
    assert "第 1 張已記為 #1（已入帳）" in out and "看不出幣別（第 2 張）" in out
    assert len(expenses(ready)) == 1 and open_q(ready)["n"] == 2 and q["id"] != open_q(ready)["id"]


def test_queued_currency_image_purged_writes_nothing_then_next(ready, fake_extractor):
    recent(ready, fake_extractor, receipt(total="10.00", **NO_CURRENCY), receipt(total="20.00", **NO_CURRENCY))
    with ready.db() as conn:
        conn.execute("UPDATE images SET purged_at='2026-01-01T00:00:00Z' WHERE message_id='501'")
        conn.commit()
    out = press(ready, open_q(ready), "MYR")
    assert out.startswith(f"第 1 張：{receipt_ask.PURGED}") and "看不出幣別（第 2 張）" in out
    assert expenses(ready) == [] and open_q(ready)["n"] == 2


def test_single_list_image_taken_writes_nothing(ready, fake_extractor):
    """單張（沒排隊）的清單題也一樣：圖被記走 → 一筆都不寫、題目關掉。"""
    upload(ready, "501")
    fake_extractor.results = [result(receipt(total=None, line_items=LINES_MYR))]
    ready.send("全部分", quoted="501")
    q = open_q(ready)
    take(ready, fake_extractor, "501")
    out = press(ready, q, "split")
    assert out.startswith("這張圖已記為 #1") and len(expenses(ready)) == 1 and open_q(ready) is None


def test_combine_plain_text_each_message_maps_its_own_entries():
    """純文字（沒有卡片）被 pack 成好幾則：每則只關聯它顯示的帳號；對不到的說明那則不關聯。"""
    from app.context import Reply
    long = "x" * 4000
    head = Reply([f"✅ #18 {long}", f"✅ #19 {long}", f"✅ #20 {long}", "第 3 張：看起來不是收據，略過"],
                 {"seq_nos": [18, 19, 20]})
    q = Reply(["q"], {"choice": "currency"})
    out = image_queue.combine(head, [], q)
    assert [m["text"][:5] for m in out.messages[:3]] == ["✅ #18", "✅ #19", "✅ #20"]
    assert out.parts == [{"seqs": [18]}, {"seqs": [19]}, {"seqs": [20]}, {}, {}][:len(out.messages)]
    assert out.parts[-1] == {}


def test_plain_text_reply_long_press_second_message(ready, fake_extractor, monkeypatch):
    """Flex 關閉：記帳文字＋下一題時，長按第二則記帳文字對到它自己那筆（不是只有第一則有關聯）。"""
    from app import format as fmt
    monkeypatch.setattr(fmt, "MAX_CHARS", 60)            # 讓兩筆記帳文字各自一則
    recent(ready, fake_extractor, receipt(total="10.00"), receipt(total="20.00"),
           receipt(total="30.00", **NO_CURRENCY))
    ids = sent(ready)
    rows = mapped(ready)
    second = next(m for m in ids[1:] if rows.get(m) == [2])
    assert rows.get(ids[0]) == [1] and [1, 2] not in rows.values() and ids[-1] not in rows   # 題目那則不關聯帳
    n = len(ready.line.replies)
    out = long_press(ready, "金額 25", second)
    assert len(ready.line.replies) == n + 1 and "#2" in out and expenses(ready)[1]["amount_minor"] == 2500


# ---- Codex IS-06 第 2 輪：關聯照實際裝進去的帳（不從文字猜 #N）；合併上限檢查之前先重查原圖 ----

def test_combine_plain_text_ignores_hash_in_merchant():
    """第 2 筆的店名含「#1」：那則只關聯 #2（照 pack 時每段的來源，不從顯示文字抓 #N）。"""
    from app.context import Reply
    long = "x" * 4000
    head = Reply([f"✅ #1 {long}", f"✅ #2 店名 Bar #1 {long}"], {"seq_nos": [1, 2]})
    out = image_queue.combine(head, [], Reply(["q"], {"choice": "currency"}))
    assert out.parts[:2] == [{"seqs": [1]}, {"seqs": [2]}]


def test_list_merge_over_limit_but_image_purged_moves_on(ready, fake_extractor):
    """清單題（合併會超過上限）出題後圖被清掉：按〔合併〕先回圖已清除、關題，不回上限的提示、題目不留著。"""
    big = [dict(x, amount="600000.00", currency="TWD") for x in LINES]
    upload(ready, "501")
    fake_extractor.results = [result(receipt(total=None, currency="TWD", line_items=big))]
    ready.send("全部分", quoted="501")
    q = open_q(ready)
    assert q["kind"] == "list"
    with ready.db() as conn:
        conn.execute("UPDATE images SET purged_at='2026-01-01T00:00:00Z' WHERE message_id='501'")
        conn.commit()
    out = press(ready, q, "merge")
    assert out.startswith(receipt_ask.PURGED) and open_q(ready) is None and expenses(ready) == []


def test_combine_plain_text_cut_for_question_says_so():
    """Codex IS-06 第 3 輪：純文字記帳結果為下一題讓位被截掉 → 最後一則註明後面也已記好（不默默不見）。"""
    from app.context import Reply
    long = "x" * 4000
    head = Reply([f"✅ #{i} {long}" for i in range(1, 6)], {"seq_nos": [1, 2, 3, 4, 5]})
    out = image_queue.combine(head, [], Reply(["q"], {"choice": "currency"}))
    assert len(out.messages) == 5 and out.messages[-1]["text"] == "q"
    assert out.messages[3]["text"].endswith(image_queue.CUT_NOTE) and len(out.messages[3]["text"]) <= 5000
