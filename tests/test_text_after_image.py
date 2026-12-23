"""IS-09 傳完圖直接打字、沒有引用（image-custom-split §5.2 Q5、§8「傳圖後直接打字」）。

條件只看事實：文字理解成一筆記帳、總額不是獨立寫出（金額 null，或有 portion 且總額＝portion 加總）、
發話者 IMAGE_LOOKBACK_MIN 內有未記帳的圖（含下載中）→ 先問「剛才傳的收據（HH:MM）要用這組分法嗎？」。
名單（setup_roster）：m1 Remus(Uuser1) m2 阿明(Uming) m3 小王(Uwang) m4 阿傑(Ujie)；名單已確認。
"""

from __future__ import annotations

import dataclasses
import json
from datetime import UTC, datetime, timedelta

import pytest

from app import intent as intent_mod
from app.context import tz
from app.db import utc_iso

from .conftest import GROUP, image_at, intent, post_events, receipt, result
from .test_custom_split import custom
from .test_quote_receipt_split import NONE_LEFT, portion

T0 = 1_700_000_000_000
MIN = 60_000
ALL = ["m1", "m2", "m3", "m4"]
KIND = "recent_receipt"
OWNER = custom(amount="390", portions=[("230", ["m1"]), ("160", ["m2"])], rest=[])


@pytest.fixture
def ready(bot):
    bot.setup_roster()
    return bot


def upload(bot, mid="501", user="Uuser1", ts=T0):
    post_events(bot.client, [image_at(f"I{mid}", mid, user=user, ts=ts)])
    bot.drain()


def hhmm(settings, ts=T0) -> str:
    return datetime.fromtimestamp(ts / 1000, UTC).astimezone(tz(settings)).strftime("%H:%M")


def say(bot, fake_extractor, text: str, ti: dict, ts=T0 + MIN, user="Uuser1") -> str:
    fake_extractor.text_results = [ti]
    return bot.send(text, ts=ts, user=user)


def card(bot, user="Uuser1"):
    rows = bot.rows("SELECT choice_id, payload FROM pending_choices WHERE kind=? AND state='open' AND user_id=?",
                    (KIND, user))
    return (rows[0][0], json.loads(rows[0][1])) if rows else (None, None)


def labels(payload) -> dict[str, str]:
    return dict(payload["options"])


def expenses(bot) -> list:
    return bot.rows("SELECT * FROM expenses WHERE group_id=? ORDER BY seq_no", (GROUP,))


def linked(bot) -> dict:
    return {r[0]: r[1] for r in bot.rows(
        "SELECT i.message_id, e.seq_no FROM images i LEFT JOIN expenses e USING (expense_id)")}


def shares(bot, seq=1) -> dict[str, int]:
    return {r[0]: r[1] for r in bot.rows(
        "SELECT m.nickname, s.share_minor FROM expense_shares s JOIN expenses e USING (expense_id) "
        "JOIN members m ON m.member_id=s.member_id WHERE e.seq_no=?", (seq,))}


def downloading(bot, mid="777", ts=T0, user="Uuser1", state="processing"):
    """模擬還在下載的圖片事件（同 test_image_selection）。"""
    at = utc_iso(datetime.fromtimestamp(ts / 1000, UTC))
    now = utc_iso()
    payload = json.dumps({"message": {"id": mid}, "source": {"userId": user}})
    with bot.db() as conn:
        conn.execute(
            "INSERT INTO event_jobs (webhook_event_id, group_id, event_type, payload_json, event_at, "
            "first_received_at, deadline_at, state, updated_at) VALUES (?, ?, 'message.image', ?, ?, ?, ?, ?, ?)",
            ("IMG" + mid, GROUP, payload, at, now, utc_iso(datetime.now(UTC) + timedelta(seconds=40)), state, now))
        conn.commit()


# ---- 出卡：有未記帳的圖＋總額不是獨立寫出 ----

@pytest.mark.parametrize("text", ["R 230 M 160", "總共 390，R 230 M 160"])
def test_portions_total_asks_before_commit(ready, fake_extractor, settings, text):
    upload(ready)
    out = say(ready, fake_extractor, text, OWNER)
    assert f"剛才傳的收據（{hhmm(settings)}）要用這組分法嗎？" in out
    token, payload = card(ready)
    assert token is not None and payload["image"] == "501"
    assert list(labels(payload).values()) == ["用剛才的收據", "另記一筆 390", "取消"]   # 文字意圖完整 → 另記一筆 390
    assert expenses(ready) == [] and linked(ready) == {"501": None}


def test_r_pays_380_read_as_portion_asks(ready, fake_extractor):
    upload(ready)
    ti = custom(amount="380", portions=[("380", ["m2"])], rest=["m1", "m3", "m4"])
    out = say(ready, fake_extractor, "R 出 380", ti)
    assert "要用這組分法嗎？" in out and card(ready)[0] is not None
    assert expenses(ready) == []


def test_amount_null_asks_card_first_not_amount(ready, fake_extractor):
    """「我 100 其他平分」（金額 null）：先出卡、不先問「這筆的金額是多少？」；〔不是，另外記〕再照文字流程問金額。"""
    upload(ready)
    ti = custom(amount=None, portions=[("100", ["m1"])], rest=["m2", "m3", "m4"])
    out = say(ready, fake_extractor, "我 100 其他平分", ti)
    assert "要用這組分法嗎？" in out and intent_mod.ASK_AMOUNT not in out
    token, payload = card(ready)
    assert list(labels(payload).values()) == ["用剛才的收據", "不是，另外記", "取消"]
    out = ready.press(f"cmd=choice&id={token}&opt=text")
    assert intent_mod.ASK_AMOUNT in out and "要用這組分法嗎？" not in out
    assert card(ready)[0] is None and len(fake_extractor.text_calls) == 1
    assert expenses(ready) == []


def test_downloading_image_also_asks(ready, fake_extractor, settings):
    downloading(ready, "777", ts=T0)
    out = say(ready, fake_extractor, "R 230 M 160", OWNER)
    assert f"剛才傳的收據（{hhmm(settings)}）要用這組分法嗎？" in out
    assert card(ready)[1]["image"] == "777"
    with ready.db() as conn:
        conn.execute("UPDATE event_jobs SET state='failed' WHERE webhook_event_id='IMG777'")
        conn.commit()


def test_most_recent_image_used(ready, fake_extractor, settings):
    upload(ready, "501", ts=T0)
    upload(ready, "502", ts=T0 + MIN)
    out = say(ready, fake_extractor, "R 230 M 160", OWNER, ts=T0 + 2 * MIN)
    assert f"（{hhmm(settings, T0 + MIN)}）" in out and card(ready)[1]["image"] == "502"


def test_most_recent_between_saved_and_downloading(ready, fake_extractor, settings):
    """已存好的圖和下載中的圖一起比：用最近的那張。"""
    upload(ready, "501", ts=T0)
    downloading(ready, "777", ts=T0 + MIN)
    out = say(ready, fake_extractor, "R 230 M 160", OWNER, ts=T0 + 2 * MIN)
    assert f"（{hhmm(settings, T0 + MIN)}）" in out and card(ready)[1]["image"] == "777"
    with ready.db() as conn:
        conn.execute("UPDATE event_jobs SET state='failed' WHERE webhook_event_id='IMG777'")
        conn.commit()


# ---- 按鈕 ----

def test_use_receipt_goes_quote_path(ready, fake_extractor):
    upload(ready)
    say(ready, fake_extractor, "R 230 M 160", OWNER)
    token, _ = card(ready)
    fake_extractor.results = [result(receipt(total="390.00"), portions=[portion("230", "m1"), portion("160", "m2")],
                                     rest=NONE_LEFT)]
    out = ready.press(f"cmd=choice&id={token}&opt=receipt")
    assert out.startswith("✅ #1")
    assert len(fake_extractor.calls) == 1 and fake_extractor.calls[0]["text"] == "R 230 M 160"   # 重新讀圖、原句
    assert linked(ready) == {"501": 1} and len(expenses(ready)) == 1
    assert shares(ready) == {"Remus": 23000, "阿明": 16000}
    assert ready.rows("SELECT state FROM pending_choices WHERE choice_id=?", (token,))[0][0] == "done"


def test_use_receipt_waits_for_download(ready, fake_extractor):
    """圖還在下載時按〔用剛才的收據〕：照引用收據現有的等待，下載好就讀圖入帳。"""
    import threading
    import time
    from .conftest import JPEG
    downloading(ready, "777", ts=T0)
    say(ready, fake_extractor, "R 230 M 160", OWNER)
    token, _ = card(ready)
    path = ready.client.app_state.settings.images_dir / "777.jpg"
    path.parent.mkdir(parents=True, exist_ok=True)
    at = utc_iso(datetime.fromtimestamp(T0 / 1000, UTC))

    def finish_download():
        time.sleep(0.4)
        path.write_bytes(JPEG)
        with ready.db() as conn:
            conn.execute("INSERT INTO images (message_id, group_id, line_user_id, path, content_type, "
                         "event_at, received_at) VALUES ('777', ?, 'Uuser1', ?, 'image/jpeg', ?, ?)",
                         (GROUP, str(path), at, utc_iso()))
            conn.execute("UPDATE event_jobs SET state='completed' WHERE webhook_event_id='IMG777'")
            conn.commit()

    fake_extractor.results = [result(receipt(total="390.00"), portions=[portion("230", "m1"), portion("160", "m2")],
                                     rest=NONE_LEFT)]
    t = threading.Thread(target=finish_download)
    t.start()
    out = ready.press(f"cmd=choice&id={token}&opt=receipt")
    t.join()
    assert out.startswith("✅ #1") and linked(ready) == {"777": 1}


def test_record_separately_commits_text_no_card_again(ready, fake_extractor):
    upload(ready)
    say(ready, fake_extractor, "R 230 M 160", OWNER)
    token, _ = card(ready)
    out = ready.press(f"cmd=choice&id={token}&opt=text")
    assert out.startswith("✅ #1") and "要用這組分法嗎？" not in out
    [e] = expenses(ready)
    assert (e["amount_minor"], e["source"]) == (39000, "text")
    assert shares(ready) == {"Remus": 23000, "阿明": 16000}
    assert linked(ready) == {"501": None}                     # 圖照樣留著（沒被記走）
    assert len(fake_extractor.text_calls) == 1 and fake_extractor.calls == []
    assert card(ready)[0] is None


def test_cancel_records_nothing(ready, fake_extractor):
    upload(ready)
    say(ready, fake_extractor, "R 230 M 160", OWNER)
    token, _ = card(ready)
    out = ready.press(f"cmd=choice&id={token}&opt=cancel")
    assert "已取消" in out and expenses(ready) == [] and fake_extractor.calls == []


def test_pressed_twice_already_done(ready, fake_extractor):
    upload(ready)
    say(ready, fake_extractor, "R 230 M 160", OWNER)
    token, _ = card(ready)
    ready.press(f"cmd=choice&id={token}&opt=text")
    assert "已經處理過" in ready.press(f"cmd=choice&id={token}&opt=receipt")
    assert len(expenses(ready)) == 1


def test_flex_card_buttons(ready, fake_extractor, settings, fake_line):
    from .test_choices_flex import choice_buttons
    ready.client.app_state.settings = dataclasses.replace(settings, settle_flex=True)
    ready.client.app_state.worker.settings = ready.client.app_state.settings
    upload(ready)
    say(ready, fake_extractor, "R 230 M 160", OWNER)
    assert set(choice_buttons(fake_line)) == {"用剛才的收據", "另記一筆 390", "取消"}


# ---- 不出卡 ----

def test_total_only_commits_as_text(ready, fake_extractor):
    upload(ready)
    out = say(ready, fake_extractor, "晚餐 380 全部分", intent(amount="380", participants=ALL, description="晚餐"))
    assert out.startswith("✅ #1") and card(ready)[0] is None
    assert linked(ready) == {"501": None}


def test_total_differs_from_portions_commits_as_text(ready, fake_extractor):
    upload(ready)
    ti = custom(amount="500", portions=[("230", ["m1"]), ("160", ["m2"])], rest=["m3", "m4"])
    out = say(ready, fake_extractor, "總共 500，R 230 M 160 其他平分", ti)
    assert out.startswith("✅ #1") and card(ready)[0] is None


@pytest.mark.parametrize("setup", ["none", "old", "other_user", "recorded"])
def test_no_unrecorded_image_unchanged(ready, fake_extractor, setup):
    if setup == "old":
        upload(ready, ts=T0 - 20 * MIN)                     # 超過 IMAGE_LOOKBACK_MIN（10 分鐘）
    elif setup == "other_user":
        upload(ready, user="Uming")
    elif setup == "recorded":
        upload(ready)
        assert ready.send("全部分", quoted="501").startswith("✅ #1")
    out = say(ready, fake_extractor, "R 230 M 160", OWNER)
    assert "要用這組分法嗎？" not in out and card(ready)[0] is None
    assert out.startswith("✅ #")


def test_multi_items_no_card(ready, fake_extractor):
    upload(ready)
    ti = {**intent("expense"), "items": [{"description": "午餐", "amount": "200"},
                                         {"description": "晚餐", "amount": "300"}]}
    out = say(ready, fake_extractor, "午餐 200 晚餐 300", ti)
    assert "一次記 2 筆" in out and card(ready)[0] is None


def test_followup_answer_does_not_ask(ready, fake_extractor):
    """已經問過一次（長按回覆提問）的再理解：不再出這張卡（只在第一次、任何提問之前判斷）。"""
    from .test_clarify import answer
    ti = custom(amount=None, portions=[("100", ["m1"])], rest=["m2", "m3", "m4"])
    out = say(ready, fake_extractor, "我 100 其他平分", ti)        # 還沒傳圖 → 照文字流程問金額
    assert intent_mod.ASK_AMOUNT in out
    upload(ready, ts=T0 + 2 * MIN)
    fake_extractor.text_results = [custom(amount="400", portions=[("100", ["m1"])], rest=["m2", "m3", "m4"])]
    out = answer(ready, "400")
    assert out.startswith("✅ #1") and card(ready)[0] is None


# ---- Codex 第 2 輪 ----

def test_use_receipt_skips_command_routing(ready, fake_extractor):
    """「我是付錢的，R 230 M 160」第一次經 defers 交給模型（理解成記帳）；按〔用剛才的收據〕直接走引用收據的
    記帳流程，不再經固定指令路由（帶了 quoted_id 時 defers 不看 → 會被當成「我是」改暱稱）。"""
    upload(ready)
    text = "我是付錢的，R 230 M 160"
    out = say(ready, fake_extractor, text, OWNER)
    assert "要用這組分法嗎？" in out
    token, _ = card(ready)
    fake_extractor.results = [result(receipt(total="390.00"), portions=[portion("230", "m1"), portion("160", "m2")],
                                     rest=NONE_LEFT)]
    out = ready.press(f"cmd=choice&id={token}&opt=receipt")
    assert out.startswith("✅ #1") and linked(ready) == {"501": 1}
    assert len(fake_extractor.calls) == 1 and fake_extractor.calls[0]["text"] == text
    assert ready.rows("SELECT nickname FROM members WHERE line_user_id='Uuser1'")[0][0] == "Remus"


def test_use_receipt_image_already_recorded_replies(ready, fake_extractor):
    """按〔用剛才的收據〕時那張圖已經被記走：照引用收據的現有訊息回覆，不重記、不讀圖。"""
    upload(ready)
    say(ready, fake_extractor, "R 230 M 160", OWNER)
    token, _ = card(ready)
    assert ready.send("全部分", quoted="501").startswith("✅ #1")
    calls = len(fake_extractor.calls)
    out = ready.press(f"cmd=choice&id={token}&opt=receipt")
    assert "這張圖已記為 #1" in out
    assert len(fake_extractor.calls) == calls and len(expenses(ready)) == 1


def test_record_separately_new_person_keeps_said_date(ready, fake_extractor):
    """〔不是，另外記〕之後遇到記帳當下加人（新增卡）：跨午夜也照原句那天（virtual-members §5.4-D 1）。
    吉隆坡 12/19 23:45 傳圖、23:50 打字，12/20 00:00 按〔不是，另外記〕、00:10 按加入 → 記在 12/19。"""
    from .test_flex import postback_event
    from .test_vm_inline_add import _ms, person, token as add_token
    upload(ready, ts=_ms(2026, 12, 19, 15, 45))
    ti = {**custom(amount="2000", portions=[("1200", ["m1"]), ("800", ["n1"])], rest=[]),
          "new_people": [person()], "description": "晚餐"}
    out = say(ready, fake_extractor, "我 1200 奶奶 800", ti, ts=_ms(2026, 12, 19, 15, 50))
    assert "要用這組分法嗎？" in out
    tok, _ = card(ready)
    for eid, data, at in (("p1", f"cmd=choice&id={tok}&opt=text", _ms(2026, 12, 19, 16, 0)),
                          ("p2", None, _ms(2026, 12, 19, 16, 10))):
        data = data or f"cmd=choice&id={add_token(ready)}&opt=all"
        ev = postback_event(eid, data)
        ev["timestamp"] = at
        post_events(ready.client, [ev])
        ready.drain()
    [e] = expenses(ready)
    assert e["occurred_on"] == "2026-12-19" and e["amount_minor"] == 200000


def test_mixed_currency_no_card(ready, fake_extractor):
    """混幣（一句話兩種幣別）：不出 Q5 卡，照原本直接回混幣錯誤。"""
    upload(ready)
    out = say(ready, fake_extractor, "R 230 TWD M 160 MYR", OWNER)
    assert "兩種幣別" in out and card(ready)[0] is None and expenses(ready) == []
