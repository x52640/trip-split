"""@ 引用已經記過帳的收據＝引用那筆記帳卡；確認卡要一次改金額和分法 → 改給表單（image-custom-split §5.2、§8，IS-07）。"""

from __future__ import annotations

import dataclasses

import pytest

from .conftest import intent, receipt, result
from .test_choices_flex import choice_buttons, send_image, tap
from .test_clarify import LIFF_ID
from .test_entry_ux import last_id, plain
from .test_flex import walk

RECORDED = "這張圖已記為 #1"
FORM = "一次改金額和分法請用表單"


@pytest.fixture
def settings(settings, request):
    s = dataclasses.replace(settings, settle_flex=True, liff_id=LIFF_ID, line_login_channel_id="1234567890")
    if "plain_text" in request.node.name:                # 純文字模式（LIFF 有開、Flex 關）
        s = dataclasses.replace(s, settle_flex=False)
    if "slots_full" in request.node.name:
        s = dataclasses.replace(s, llm_slots=1)
    return s


@pytest.fixture
def ready(bot, fake_extractor):
    bot.setup_roster()        # m1 Remus(Uuser1) m2 阿明(Uming) m3 小王(Uwang) m4 阿傑(Ujie)
    bot.n = 100
    out = send_image(bot, fake_extractor, result(receipt()), mid="500", text="全部分")
    assert "#1" in out
    bot.card_id = last_id(bot.line)                 # 原本那張記帳卡
    return bot


def command(*cmds) -> dict:
    return {**intent("command"), "commands": [{"name": n, "args": a} for n, a in cmds]}


def amount(bot) -> int:
    return bot.rows("SELECT amount_minor FROM expenses WHERE seq_no=1")[0][0]


def shares(bot) -> dict[str, int]:
    return {r[0]: r[1] for r in bot.rows(
        "SELECT m.nickname, s.share_minor FROM expense_shares s JOIN members m USING (member_id) "
        "JOIN expenses e USING (expense_id) WHERE e.seq_no=1")}


def edit_uris(fake_line) -> list[str]:
    msg = fake_line.replies[-1]["messages"][0]
    return [n["uri"] for n in walk(msg) if n.get("type") == "uri" and n.get("label") == "✏️ 修改"]


def assert_entry_card(bot, fake_line):
    """回的是這筆的記帳卡：Flex、帶〔✏️ 修改〕（開 #1 的表單），沒有新帳、沒有再讀圖。"""
    msg = fake_line.replies[-1]["messages"][0]
    assert msg["type"] == "flex" and RECORDED in msg["altText"]
    uris = edit_uris(fake_line)
    assert len(uris) == 1 and "&e=1&" in uris[0]
    assert bot.rows("SELECT COUNT(*) FROM expenses")[0][0] == 1


# ---- 句子是要改這筆 → 確認卡 ----

def test_quoted_receipt_edit_goes_through_confirm_card(ready, fake_line, fake_extractor):
    reads = len(fake_extractor.calls)
    fake_extractor.text_results = [command(("改", "分 Remus 50 阿明"))]
    out = ready.send("R 50 阿明出剩下的", quoted="500")
    assert "要這樣改 #1 嗎" in out and "改 #1 分 Remus 50 阿明" in out
    assert fake_extractor.text_calls[-1]["quoted_entry"]["seq"] == 1          # 走引用記帳卡改帳那條路
    assert len(fake_extractor.calls) == reads                                  # 不再讀圖
    assert shares(ready) == {"Remus": 2160, "阿明": 2160, "小王": 2160, "阿傑": 2160}   # 還沒改
    tap(ready, choice_buttons(fake_line)["✅ 執行"])
    assert shares(ready) == {"Remus": 5000, "阿明": 3640}


def test_quoted_receipt_fixed_form_edits_directly(ready, fake_line, fake_extractor):
    n = len(fake_extractor.text_calls)
    assert "✏️ 已修改" in ready.send("金額 50", quoted="500")
    assert amount(ready) == 5000 and len(fake_extractor.text_calls) == n       # 固定格式不問模型


def test_quoted_receipt_fixed_command_still_routed(ready, fake_line, fake_extractor):
    """固定指令（結算）照一般指令路由，不會被當成改這筆。"""
    n = len(fake_extractor.text_calls)
    out = ready.send("結算", quoted="500")
    assert RECORDED not in out and "要這樣改" not in out
    assert len(fake_extractor.text_calls) == n


# ---- 空句子、閒聊、模型忙 → 回這筆的記帳卡 ----

def test_quoted_receipt_empty_returns_entry_card(ready, fake_line, fake_extractor):
    n = len(fake_extractor.text_calls)
    ready.send("", quoted="500")
    assert_entry_card(ready, fake_line)
    assert len(fake_extractor.text_calls) == n                                 # 空句子不問模型
    # 送出的卡記成 #1：長按這張卡改帳＝改 #1
    plain(ready, "金額 60", quoted=last_id(fake_line))
    assert "✏️ 已修改" in fake_line.texts()[-1] and amount(ready) == 6000


def test_quoted_receipt_chat_returns_entry_card(ready, fake_line, fake_extractor):
    fake_extractor.text_results = [intent("chat")]
    n = len(fake_extractor.text_calls)
    ready.send("這張收據算很便宜了吧", quoted="500")
    assert len(fake_extractor.text_calls) == n + 1
    assert_entry_card(ready, fake_line)


def test_quoted_receipt_no_edit_hint_returns_entry_card(ready, fake_line, fake_extractor):
    n = len(fake_extractor.text_calls)
    ready.send("哈哈", quoted="500")                                            # 沒寫要改什麼：不問模型
    assert len(fake_extractor.text_calls) == n
    assert_entry_card(ready, fake_line)


def test_quoted_receipt_model_unavailable_returns_entry_card(ready, fake_line, fake_extractor):
    ready.send("這筆好像不對", quoted="500")                                    # fake 沒預設結果 → ExtractorError
    assert_entry_card(ready, fake_line)
    assert amount(ready) == 8640


def test_quoted_receipt_slots_full_returns_entry_card(ready, fake_line, fake_extractor):
    from datetime import UTC, datetime, timedelta
    from app.db import utc_iso
    with ready.db() as conn:                                                   # 唯一的模型名額被佔走
        conn.execute("INSERT INTO llm_slots VALUES ('busy', ?, ?)",
                     (utc_iso(), utc_iso(datetime.now(UTC) + timedelta(minutes=5))))
    n = len(fake_extractor.text_calls)
    ready.send("其實是阿明付的", quoted="500")
    assert len(fake_extractor.text_calls) == n
    assert_entry_card(ready, fake_line)


def test_quoted_receipt_other_member_sees_card_but_cannot_edit(ready, fake_line, fake_extractor):
    ready.send("", quoted="500", user="Uming")
    assert_entry_card(ready, fake_line)
    fake_extractor.text_results = [command(("改", "金額 50"))]
    assert ready.send("應該是 50", quoted="500", user="Uming") == "只有建立者或管理員可以修改 #1"
    assert ready.send("金額 50", quoted="500", user="Uming") == "只有建立者或管理員可以修改 #1"
    assert amount(ready) == 8640


# ---- 已刪除、沒 @ ----

def test_quoted_receipt_deleted_keeps_text(ready, fake_line, fake_extractor):
    with ready.db() as conn:
        conn.execute("UPDATE expenses SET status='deleted'")
    n, reads = len(fake_extractor.text_calls), len(fake_extractor.calls)
    out = ready.send("金額 50", quoted="500")
    assert out == "這張圖已記為 #1（已刪除）；如要重記請重新傳圖"
    assert ready.send("R 50 阿明出剩下的", quoted="500") == out
    assert (len(fake_extractor.text_calls), len(fake_extractor.calls)) == (n, reads)   # 不進改帳、不重記
    assert ready.rows("SELECT COUNT(*), MIN(amount_minor) FROM expenses")[0][:] == (1, 8640)


def test_quoted_receipt_without_mention_no_reply(ready, fake_line, fake_extractor):
    n = len(fake_extractor.text_calls)
    for text in ("", "金額 50", "R 50 阿明出剩下的"):
        before = plain(ready, text, quoted="500")
        assert len(fake_line.replies) == before, text
    assert amount(ready) == 8640 and len(fake_extractor.text_calls) == n


# ---- 一次改兩個以上欄位而其中有分法 → 給表單 ----

def test_quoted_receipt_amount_and_split_goes_to_form(ready, fake_line, fake_extractor):
    fake_extractor.text_results = [command(("改", "金額 390"), ("改", "分 Remus 230 阿明 160"))]
    out = ready.send("改成 390，R 230 M 160", quoted="500")
    assert out.startswith(FORM) and "要這樣改" not in out
    uris = edit_uris(fake_line)
    assert len(uris) == 1 and "&e=1&" in uris[0]
    assert amount(ready) == 8640


def test_quoted_entry_card_amount_and_split_goes_to_form(ready, fake_line, fake_extractor):
    """引用記帳卡（沒 @）的改帳也一樣。"""
    fake_extractor.text_results = [command(("改", "分 Remus 230 阿明 160"), ("改", "金額 390"))]
    plain(ready, "改成 390，R 230 M 160", quoted=ready.card_id)
    assert fake_line.texts()[-1].startswith(FORM)
    assert len(edit_uris(fake_line)) == 1 and amount(ready) == 8640


def test_quoted_entry_two_fields_without_split_still_confirm_card(ready, fake_line, fake_extractor):
    fake_extractor.text_results = [command(("改", "金額 350"), ("改", "付款人 阿明"))]
    plain(ready, "應該是350，阿明付的", quoted=ready.card_id)
    out = fake_line.texts()[-1]
    assert "要這樣改 #1 嗎" in out and "改 #1 金額 350" in out and "改 #1 付款人 阿明" in out


def test_form_only_without_liff_asks_one_by_one(ready, fake_line, fake_extractor, settings, monkeypatch):
    from app.commands import form_only_card
    from app.context import Ctx
    s = dataclasses.replace(settings, liff_id=None)
    with ready.db() as conn:
        reply = form_only_card(conn, s, Ctx(group_id=ready.rows("SELECT group_id FROM groups")[0][0],
                                            event_id="x", user_id="Uuser1", text=""), 1, ["分", "金額"])
    assert reply.texts[0].startswith("一次改金額和分法可能只改到一半") and not reply.messages


def test_form_only_card_deleted_meanwhile_no_edit_button(ready, fake_line, fake_extractor, settings):
    """模型理解期間那筆被刪了（Codex IS-07 第 3 輪）→ 不給修改按鈕，回已刪除。"""
    from app.commands import form_only_card
    from app.context import Ctx
    with ready.db() as conn:
        conn.execute("UPDATE expenses SET status='deleted' WHERE seq_no=1")
        reply = form_only_card(conn, settings, Ctx(group_id=ready.rows("SELECT group_id FROM groups")[0][0],
                                                   event_id="x", user_id="Uuser1", text=""), 1, ["分", "金額"])
    assert reply.texts == ["#1 已刪除，不能修改"] and not reply.messages


# ---- 待確認的帳：自訂標題不蓋掉「⚠ 待確認，未納入結算」；純文字模式給表單連結（Codex IS-07 第 1 輪）----

REVIEW = "⚠ 待確認，未納入結算"


def card_texts(fake_line) -> list[str]:
    return [n["text"] for n in walk(fake_line.replies[-1]["messages"][0]) if n.get("type") == "text"]


def mark_review(bot):
    with bot.db() as conn:
        conn.execute("UPDATE expenses SET needs_review=1 WHERE seq_no=1")


def test_quoted_review_receipt_card_keeps_warning(ready, fake_line):
    mark_review(ready)
    ready.send("", quoted="500")
    assert_entry_card(ready, fake_line)
    assert any(t.startswith(REVIEW) and "這張圖已記為 #1" in t for t in card_texts(fake_line))


def test_quoted_active_receipt_card_has_no_warning(ready, fake_line):
    ready.send("", quoted="500")
    assert not any(REVIEW in t for t in card_texts(fake_line))


def test_form_only_card_review_keeps_warning(ready, fake_line, fake_extractor):
    mark_review(ready)
    fake_extractor.text_results = [command(("改", "金額 390"), ("改", "分 Remus 230 阿明 160"))]
    ready.send("改成 390，R 230 M 160", quoted="500")
    assert any(t.startswith(REVIEW) and FORM in t for t in card_texts(fake_line))
    assert len(edit_uris(fake_line)) == 1


def test_quoted_receipt_card_plain_text_gives_form_link(ready, fake_line):
    out = ready.send("", quoted="500")
    assert out.startswith("這張圖已記為 #1（已入帳）") and "〔✏️ 修改〕" not in out
    assert "或開表單 https://" in out and "&e=1&" in out


# ---- 一張收據分開記成多筆：引用收據＝引用那次的記帳回覆（全部幾筆），不只改第一筆（Codex IS-07 第 2 輪）----

@pytest.fixture
def split4(bot, fake_extractor, fake_line):
    from .test_choices_flex import list_receipt
    bot.setup_roster()
    bot.n = 100
    send_image(bot, fake_extractor, result(list_receipt()), mid="600")
    tap(bot, choice_buttons(fake_line)["分開記 4 筆"])
    assert [r[0] for r in bot.rows("SELECT seq_no FROM expenses WHERE status='active'")] == [1, 2, 3, 4]
    bot.card_id = last_id(fake_line)
    return bot


def amounts(bot) -> list[int]:
    return [r[0] for r in bot.rows("SELECT amount_minor FROM expenses ORDER BY seq_no")]


MANY = "這則訊息有多筆（#1、#2、#3、#4），請指定編號，例：@我 改 #1 金額 350"


def test_split_receipt_fixed_form_asks_for_number(split4, fake_line):
    before = amounts(split4)
    assert split4.send("金額 50", quoted="600") == MANY
    plain(split4, "金額 50", quoted=split4.card_id)                         # 引用那次的記帳卡：同一句
    assert fake_line.texts()[-1] == MANY
    assert amounts(split4) == before


@pytest.mark.parametrize("text", ["", "R 50 阿明出剩下的", "這筆其實是阿明付的"])
def test_split_receipt_model_path_asks_for_number(split4, fake_line, fake_extractor, text):
    before, n = amounts(split4), len(fake_extractor.text_calls)
    fake_extractor.text_results = [command(("改", "金額 50"))]
    assert split4.send(text, quoted="600") == MANY
    assert len(fake_extractor.text_calls) == n and amounts(split4) == before   # 不猜哪一筆、不問模型


def test_split_receipt_deleted_items_not_counted(split4, fake_line):
    with split4.db() as conn:
        conn.execute("UPDATE expenses SET status='deleted' WHERE seq_no IN (1, 3)")
    assert split4.send("金額 50", quoted="600") == "這則訊息有多筆（#2、#4），請指定編號，例：@我 改 #2 金額 350"
    with split4.db() as conn:
        conn.execute("UPDATE expenses SET status='deleted' WHERE seq_no=4")
    assert "✏️ 已修改" in split4.send("金額 50", quoted="600")              # 只剩 #2：直接改 #2
    assert amounts(split4)[1] == 5000 and amounts(split4)[0] != 5000
    split4.send("", quoted="600")
    assert "這張圖已記為 #2" in fake_line.replies[-1]["messages"][0]["altText"]
    with split4.db() as conn:
        conn.execute("UPDATE expenses SET status='deleted'")
    assert split4.send("金額 60", quoted="600") == "這張圖已記為 #1（已刪除）；如要重記請重新傳圖"


def test_image_seqs_other_images_same_event_not_mixed(ready, fake_extractor):
    """同一事件（記最近 N 張）別張圖的帳不算進來：讀到的收據不同、各自連著自己的圖。"""
    from app import ledger
    from .test_image_selection import upload
    upload(ready, "701", ts=1_700_000_000_000)
    upload(ready, "702", ts=1_700_000_060_000)
    fake_extractor.results = [result(receipt(idx=0), receipt(idx=1, total="20.00"))]
    ready.send("記最近 2 張 全部分", ts=1_700_000_120_000)
    with ready.db() as conn:
        gid = conn.execute("SELECT group_id FROM groups").fetchone()[0]
        got = [ledger.image_seqs(conn, gid, m) for m in ("500", "701", "702")]
    assert got == [[1], [2], [3]]


def test_image_seqs_same_event_two_receipts(bot):
    """同一事件兩張圖：A 分開記成 2 筆（只有第一筆連圖）、B 也分開記成 2 筆；另有一張讀到一模一樣的收據 C。
    A 只拿回自己的兩筆：B 的第二筆沒連圖但收據不同（比 raw）；C 的收據一樣但連著自己的圖（排除連別張圖的）。"""
    from app import ledger
    from app.ledger import NewExpense
    from .conftest import GROUP
    from .test_image_selection import upload
    bot.setup_roster()
    for mid in ("801", "802", "803"):
        upload(bot, mid)

    def add(conn, idx, raw, mid=None):
        return ledger.create_expense(conn, GROUP, "I801", "Uuser1", NewExpense(
            payer_member_id=1, participant_ids=[1, 2], amount_minor=100 + idx, currency="MYR",
            occurred_on="2023-11-15", source="image", source_item_index=idx, raw_extraction=raw,
            image_message_id=mid))
    with bot.db() as conn:
        add(conn, 0, '{"r": "A"}', "801")     # #1 A 第一筆
        add(conn, 1, '{"r": "A"}')            # #2 A 第二筆
        add(conn, 2, '{"r": "B"}', "802")     # #3 B 第一筆
        add(conn, 3, '{"r": "B"}')            # #4 B 第二筆
        add(conn, 4, '{"r": "A"}', "803")     # #5 C：收據跟 A 一樣，連著自己的圖
        got = [ledger.image_seqs(conn, GROUP, m) for m in ("801", "802", "803")]
    assert got == [[1, 2], [3, 4], [5]]
