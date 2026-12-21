"""IS-08 記最近 N 張＋分法（image-custom-split §5.2「記最近 N 張」、擁有者裁決 Q3 (a)、§8「記最近 N 張＋份數／＋每人金額」）。

名單（setup_roster）：m1 Remus(Uuser1) m2 阿明(Uming) m3 小王(Uwang) m4 阿傑(Ujie)；名單已確認。
讀圖模型用假的（conftest.FakeExtractor）。
"""

from __future__ import annotations

import dataclasses
import json

import pytest

from app.entries import receipt_ask, recent_pick

from .conftest import ADMIN, GROUP, image_at, post_events, receipt, result, text_event

T0 = 1_700_000_000_000          # 2023-11-14 06:13（測試設定的顯示時區）
MIN = 60_000
NONE_LEFT = {"members": [], "weights": []}


@pytest.fixture
def ready(bot):
    bot.setup_roster()
    return bot


def portion(amount: str, *keys: str) -> dict:
    return {"amount": amount, "amount_text": None, "members": list(keys), "per_member": False, "weights": []}


def upload(bot, n: int):
    for i in range(n):
        post_events(bot.client, [image_at(f"I{501 + i}", str(501 + i), ts=T0 + i * MIN)])
        bot.drain()


def recent(bot, fake_extractor, receipts: list[dict], text: str, user="Uuser1", **split) -> str:
    upload(bot, len(receipts))
    fake_extractor.results = [result(*(dict(r, image_index=i) for i, r in enumerate(receipts)), **split)]
    return bot.send(f"記最近 {len(receipts)} 張 {text}", user=user, ts=T0 + len(receipts) * MIN)


THREE = [receipt(total="380.00", merchant="Nasi Kandar Pelita Restaurant"), receipt(total="390.00", merchant="Kopitiam"),
         receipt(total="25.50", merchant=None)]
RM = dict(portions=[portion("230", "m1"), portion("160", "m2")], rest=NONE_LEFT)


def amounts(bot, fake_extractor, receipts=THREE) -> str:
    return recent(bot, fake_extractor, receipts, "R 230 M 160", **RM)


def open_q(bot) -> dict | None:
    rows = bot.rows("SELECT choice_id, user_id, kind, payload, state FROM pending_choices WHERE state='open' "
                    "ORDER BY created_at DESC, rowid DESC")
    if not rows:
        return None
    tok, user, kind, pl, _ = rows[0]
    return {"id": tok, "user": user, "kind": kind, **json.loads(pl)}


def press(bot, q: dict, opt: str, user="Uuser1") -> str:
    return bot.press(f"cmd=choice&id={q['id']}&opt={opt}", user=user)


def expenses(bot) -> list:
    return bot.rows("SELECT * FROM expenses WHERE group_id=? ORDER BY seq_no", (GROUP,))


def linked(bot) -> dict:
    return {r[0]: r[1] for r in bot.rows(
        "SELECT i.message_id, e.seq_no FROM images i LEFT JOIN expenses e USING (expense_id)")}


def shares(bot, seq=1) -> dict[str, int]:
    return {r[0]: r[1] for r in bot.rows(
        "SELECT m.nickname, s.share_minor FROM expense_shares s JOIN expenses e USING (expense_id) "
        "JOIN members m ON m.member_id=s.member_id WHERE e.seq_no=?", (seq,))}


# ---- 份數：每張各自套用，不出卡 ----

def test_weights_apply_to_each_image(ready, fake_extractor):
    w = {"members": ["m1", "m2"], "weights": [{"member": "m2", "weight": 2}]}
    out = recent(ready, fake_extractor, [receipt(total="30.00"), receipt(total="60.00"), receipt(total="90.00")],
                 "我跟阿明分 阿明兩份", rest=w)
    assert "#1" in out and "#2" in out and "#3" in out and open_q(ready) is None
    assert shares(ready, 1) == {"Remus": 1000, "阿明": 2000}
    assert shares(ready, 2) == {"Remus": 2000, "阿明": 4000}
    assert shares(ready, 3) == {"Remus": 3000, "阿明": 6000}
    assert linked(ready) == {"501": 1, "502": 2, "503": 3}


# ---- 每人金額／總額：出卡列出這 N 張，不記帳 ----

def test_amounts_card_lists_images(ready, fake_extractor):
    out = amounts(ready, fake_extractor)
    assert out.split("\n") == [
        recent_pick.TITLE, recent_pick.EXPLAIN, "這句：R 230 M 160",
        "第 1 張（06:13）Nasi Kandar Pelita Restaurant MYR 380.00",
        "第 2 張（06:14）Kopitiam MYR 390.00",
        "第 3 張（06:15）（無店名） MYR 25.50",
        recent_pick.QUESTION, "・第 1 張 Nasi Kand… 380", "・第 2 張 Kopitiam 390", "・第 3 張 25.50",
        recent_pick.NOTE]
    q = open_q(ready)
    assert q["kind"] == recent_pick.KIND and [o for o, _ in q["options"]] == ["i1", "i2", "i3", "cancel"]
    assert all(len(label) <= 20 for _, label in q["options"])
    assert [c["image"]["message_id"] for c in q["candidates"]] == ["501", "502", "503"]
    assert q["text"] == "R 230 M 160" and q["split"]["portions"] == [["230", ["m1"]], ["160", ["m2"]]]
    assert expenses(ready) == []


def test_press_records_only_that_image(ready, fake_extractor):
    amounts(ready, fake_extractor)
    out = press(ready, open_q(ready), "i2")
    assert out.startswith("✅ #1") and "Kopitiam" in out
    [e] = expenses(ready)
    assert e["amount_minor"] == 39000 and e["created_by"] == "Uuser1"
    assert shares(ready) == {"Remus": 23000, "阿明": 16000}
    assert linked(ready) == {"501": None, "502": 1, "503": None} and open_q(ready) is None
    assert fake_extractor.calls and len(fake_extractor.calls) == 1             # 按下不再讀圖


def test_total_override_card(ready, fake_extractor):
    out = recent(ready, fake_extractor, THREE[:2], "實付 400 全部分",
                 total_override={"amount": "400", "amount_text": None})
    assert out.startswith(recent_pick.TITLE) and expenses(ready) == []
    press(ready, open_q(ready), "i1")
    [e] = expenses(ready)
    assert e["amount_minor"] == 40000 and linked(ready) == {"501": 1, "502": None}


def test_press_mismatch_gives_receipt_card_then_long_press(ready, fake_extractor):
    """按的那張總額對不上 → 收據分攤提問卡（單張）；長按回覆照那張的收據欄位接續。"""
    amounts(ready, fake_extractor)
    out = press(ready, open_q(ready), "i1")
    assert out.startswith("❓ 收據總額 380，你寫的 Remus 230＋阿明 160＝390，多了 10")
    q = open_q(ready)
    assert q["kind"] == receipt_ask.KIND and q["image"]["message_id"] == "501" and q["text"] == "R 230 M 160"
    fake_extractor.followup_results = [{"split": {"payer": None, "participants": None, "exclude": [],
                                                  "portions": [portion("230", "m1"), portion("150", "m2")],
                                                  "rest": NONE_LEFT, "total_override": None, "description": None},
                                        "needs_clarification": False, "clarification_reason": None, "options": []}]
    ready.n += 1
    ev = text_event(eid=f"L{ready.n}", text="M 改 150")
    ev["message"]["quotedMessageId"] = ready.line.sent_ids[-1][0]
    post_events(ready.client, [ev])
    ready.drain()
    assert ready.line.texts()[-1].startswith("✅ #1")
    assert fake_extractor.followup_calls[0]["receipts"][0]["total"] == "380.00"
    assert shares(ready) == {"Remus": 23000, "阿明": 15000} and linked(ready)["501"] == 1


def test_press_currency_unknown_asks_currency_with_split(ready, fake_extractor):
    amounts(ready, fake_extractor, [receipt(total="390.00", currency=None), receipt(total="10.00")])
    out = press(ready, open_q(ready), "i1")
    q = open_q(ready)
    assert q["kind"] == "currency" and "Remus 230" in out
    press(ready, q, "MYR")
    assert shares(ready) == {"Remus": 23000, "阿明": 16000} and linked(ready) == {"501": 1, "502": None}


# ---- 候選檢查、圖已不能用、權限 ----

def test_forged_option_rejected(ready, fake_extractor):
    amounts(ready, fake_extractor)
    q = open_q(ready)
    assert press(ready, q, "i9") == "這個選項不存在，請按卡片上的按鈕"
    assert expenses(ready) == [] and open_q(ready)["id"] == q["id"]


def test_press_image_taken_not_recorded(ready, fake_extractor):
    amounts(ready, fake_extractor)
    q = open_q(ready)
    fake_extractor.results = [result(receipt(total="99.00"))]
    assert ready.send("全部分", quoted="502", user="Uming").startswith("✅ #1")   # 阿明先記走第 2 張
    out = press(ready, q, "i2")
    assert out.startswith("第 2 張已記為 #1") and len(expenses(ready)) == 1
    assert open_q(ready)["id"] == q["id"]                                    # 題目留著，可以改按別張
    assert press(ready, q, "i3").startswith("❓ 收據總額 25.50")                 # 改按第 3 張照常驗算


def test_press_image_purged_not_recorded(ready, fake_extractor):
    amounts(ready, fake_extractor)
    with ready.db() as conn:
        conn.execute("UPDATE images SET purged_at='2026-01-01T00:00:00Z' WHERE message_id='502'")
        conn.commit()
    out = press(ready, open_q(ready), "i2")
    assert out.startswith(f"第 2 張：{receipt_ask.PURGED}") and expenses(ready) == []


def test_admin_press_records_as_asker(ready, fake_extractor):
    amounts(ready, fake_extractor)
    assert "只有發問的人" in press(ready, open_q(ready), "i2", user="Uwang")
    press(ready, open_q(ready), "i2", user=ADMIN)
    [e] = expenses(ready)
    assert e["created_by"] == "Uuser1" and e["payer_member_id"] == ready.member_id("Remus")


def test_cancel_and_typed_cancel(ready, fake_extractor):
    amounts(ready, fake_extractor)
    assert ready.send("取消") == "好，已取消，沒有記帳" and expenses(ready) == [] and open_q(ready) is None


def test_mentions_kept_for_fact_check(ready, fake_extractor):
    """原句 @ 的人照出卡時的 mentions 做事實檢查（@ 的人要出現在答案裡）。"""
    out = recent(ready, fake_extractor, THREE[1:3], "@Uming 160 我 230",
                 portions=[portion("230", "m1"), portion("160", "m2")], rest=NONE_LEFT)
    assert out.startswith(recent_pick.TITLE)
    assert open_q(ready)["mentions"] == ["Uming"]
    assert press(ready, open_q(ready), "i1").startswith("✅ #1")


def test_card_flex(ready, fake_extractor, settings):
    ready.client.app_state.settings = dataclasses.replace(settings, settle_flex=True)
    ready.client.app_state.worker.settings = ready.client.app_state.settings
    amounts(ready, fake_extractor)
    msg = ready.line.replies[-1]["messages"][0]
    assert msg["type"] == "flex"
    body = json.dumps(msg, ensure_ascii=False)
    q = open_q(ready)
    assert all(f"cmd=choice&id={q['id']}&opt={o}" in body for o in ("i1", "i2", "i3", "cancel"))
    assert recent_pick.NOTE in body


def test_press_checks_candidate_itself(settings):
    """按鈕選項之外再擋一層：opt 不是卡上存的候選 → 不記（不只靠 choices.check 的選項表）。"""
    from app.entries.model import _Abort
    with pytest.raises(_Abort, match=recent_pick.NOT_CANDIDATE):
        recent_pick.press(None, settings, None, {"user_id": "Uuser1"}, {"candidates": [{"opt": "i1"}]}, "i2")


# ---- Codex IS-08 第 1 輪 ----

def test_recent_one_same_currency_rule_as_quote(ready, fake_extractor):
    """記最近 1 張＝引用那一張：句子明寫的幣別照樣覆蓋（不會把 TWD 400 記成 MYR 400）。"""
    upload(ready, 1)
    fake_extractor.results = [result(receipt(total="380.00"), total_override={"amount": "400", "amount_text": None})]
    ready.send("記最近 1 張 實付 TWD 400 全部分", ts=T0 + MIN)
    [e] = expenses(ready)
    assert e["currency"] == "TWD" and e["amount_minor"] == 40000
    assert fake_extractor.calls[-1]["constraints"].currency == "TWD"          # 跟引用一樣把幣別當固定約束給模型


OPTS = [{"label": "總額 100 阿明付", "resolved": {"payer": "m2", "participants": None, "portions": [], "rest": None,
                                             "total_override": {"amount": "100", "amount_text": None}}},
        {"label": "阿明的份 100", "resolved": {"payer": None, "participants": None,
                                            "portions": [portion("100", "m2")],
                                            "rest": {"members": ["m1"], "weights": []}, "total_override": None}}]


def test_options_with_numbers_pick_then_receipt_card(ready, fake_extractor):
    """「記最近 2 張 阿明出 100」模型給兩種讀法：先選一張，按下後照那張的總額出收據分攤提問卡（同引用單張）。"""
    out = recent(ready, fake_extractor, THREE[:2], "阿明出 100", needs_clarification=True,
                 reason="100 是總額還是阿明的份？", options=OPTS)
    assert out.startswith(recent_pick.TITLE) and "需要確認" not in out
    q = open_q(ready)
    assert q["split"]["needs_clarification"] and len(q["split"]["options"]) == 2
    out = press(ready, q, "i1")
    assert out.startswith("❓ 100 是總額還是阿明的份？")
    assert "阿明的份 100：Remus 280、阿明 100" in out                          # 按鈕照第 1 張（380）算
    card = open_q(ready)
    assert card["kind"] == receipt_ask.KIND and [x for _, x in card["options"]] == ["總額 100 阿明付", "阿明的份 100", "取消"]
    press(ready, card, "o2")
    assert shares(ready) == {"Remus": 28000, "阿明": 10000} and linked(ready) == {"501": 1, "502": None}


def test_question_without_numbers_asked_once(ready, fake_extractor):
    """沒寫數字的整句疑問（誰付不清楚）：照舊問一次，不出選圖卡。"""
    out = recent(ready, fake_extractor, THREE[:2], "阿明付", needs_clarification=True, reason="誰付的？")
    assert "需要確認" in out and open_q(ready)["kind"] == "clarify"


def test_press_after_midnight_uses_said_date(ready, fake_extractor):
    """23:50 出卡、隔天 00:10 以後按：收據日期照原句那天驗（60 天邊界的不會被改成當天、標待確認）。"""
    said = T0 - 6 * 3_600_000 - 24 * MIN          # 吉隆坡 2023-11-14 23:49；按鈕事件是 T0＝11-15 06:13
    for i in range(2):
        post_events(ready.client, [image_at(f"I{501 + i}", str(501 + i), ts=said - (2 - i) * MIN)])
        ready.drain()
    edge = [dict(r, image_index=i, date="2023-09-15") for i, r in enumerate(THREE[:2])]   # 11-14 往前 60 天
    fake_extractor.results = [result(*edge, **RM)]
    ready.send("記最近 2 張 R 230 M 160", ts=said)
    press(ready, open_q(ready), "i2")
    [e] = expenses(ready)
    assert e["occurred_on"] == "2023-09-15" and e["needs_review"] == 0


def test_options_with_chinese_amount_pick(ready, fake_extractor):
    """Codex IS-08 第 2 輪：「阿明出 五十」規則解析抓不到數字，但模型的選項裡有金額 → 也先出選圖卡。"""
    out = recent(ready, fake_extractor, THREE[:2], "阿明出 五十", needs_clarification=True,
                 reason="五十是總額還是阿明的份？", options=OPTS)
    assert out.startswith(recent_pick.TITLE) and "需要確認" not in out


def test_weight_only_options_not_pick(ready, fake_extractor):
    """Codex IS-08 第 3 輪：原文有數字（2:1）但模型的選項都只有份數 → 不叫人選一張（份數每張各自套用），照舊問一次。"""
    w = [{"label": "我 2 阿明 1", "resolved": {"payer": None, "participants": None, "portions": [],
                                              "rest": {"members": ["m1", "m2"], "weights": [{"member": "m1", "weight": 2}, {"member": "m2", "weight": 1}]}, "total_override": None}},
         {"label": "我 1 阿明 2", "resolved": {"payer": None, "participants": None, "portions": [],
                                              "rest": {"members": ["m1", "m2"], "weights": [{"member": "m1", "weight": 1}, {"member": "m2", "weight": 2}]}, "total_override": None}}]
    out = recent(ready, fake_extractor, THREE[:2], "我跟阿明 2:1 還是 1:2", needs_clarification=True,
                 reason="誰 2 份？", options=w)
    assert not out.startswith(recent_pick.TITLE)
