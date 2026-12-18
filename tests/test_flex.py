"""結算 Flex 表格：結構、數字與 derive() 一致、尺寸保護與純文字退回。"""

from __future__ import annotations

import dataclasses
import json
import random
from decimal import Decimal

import pytest

from app import flex
from app.ledger import format_minor, split_equal
from app.settle import Exp, amount, derive, signed

from .conftest import ADMIN, intent

NAMES = {1: "Remus", 2: "阿明", 3: "小王", 4: "帥哥馬克啊", 5: "老陳"}
DESC = {1: "晚餐 Nasi Kandar", 2: "計程車", 3: "宵夜", 4: "水果"}


def exp(seq, cur, amount, payer, ids, review=False):
    return Exp(seq, cur, amount, payer, tuple(sorted(split_equal(amount, ids, payer))), review)


def repay(seq, cur, amount, payer, payee):
    return Exp(seq, cur, amount, payer, ((payee, amount),), False, "repayment")


FOUR = [exp(1, "MYR", 400000, 1, [1, 2, 3, 4]), exp(2, "MYR", 120000, 2, [2, 3]),
        exp(3, "MYR", 80000, 3, [1, 2, 3, 4]), exp(4, "MYR", 40000, 4, [1, 2, 3, 4])]


def walk(node):
    if isinstance(node, dict):
        yield node
        for v in node.values():
            yield from walk(v)
    elif isinstance(node, list):
        for v in node:
            yield from walk(v)


def texts(node) -> list[str]:
    return [n["text"] for n in walk(node) if n.get("type") == "text"]


def rows(bubble) -> list[list[str]]:
    return [[c["text"] for c in b["contents"]] for b in bubble["body"]["contents"]
            if b.get("type") == "box" and b.get("layout") == "horizontal"]


def valid(msg):
    assert msg["type"] == "flex" and 0 < len(msg["altText"]) <= flex.MAX_ALT
    assert all(t for t in texts(msg))                                 # Flex 不接受空字串
    json.dumps(msg)                                                    # 可序列化


def test_summary_bubble_numbers_equal_derive():
    derivs, pending = derive(FOUR)
    msg = flex.settle_message(derivs, pending, NAMES)
    valid(msg)
    bubble = msg["contents"]
    assert bubble["type"] == "bubble"
    assert texts(bubble["header"])[0] == "💰 結算（MYR，4 筆）"
    table = rows(bubble)
    assert table[0] == ["—", "應負擔", "實付", "淨額"]
    d = derivs[0]
    for (name, owed, paid, net), m in zip(table[1:], sorted(d.people), strict=True):
        p = d.people[m]
        assert (name, owed, paid, net) == (NAMES[m], amount("MYR", p.owed), amount("MYR", p.outlay), signed(p.net, "MYR"))
    assert table[1][1:] == ["1,300.00", "4,000.00", "+2,700.00"]          # 千分位（多幣別 §5.2）
    nets = [c for c in walk(bubble) if c.get("text") in ("+2,700.00", "−1,100.00")]
    assert {c["color"] for c in nets} == {flex.GREEN, flex.RED} and not any("weight" in c for c in nets)
    # 數字欄不被切掉：giga＋內距 10px、名字欄窄（會換行）、數字欄寬、全部 shrink-to-fit、不換行、不粗體
    assert bubble["size"] == "giga" and bubble["body"]["paddingAll"] == "10px"
    for row in [b for b in bubble["body"]["contents"] if b.get("layout") == "horizontal"]:
        name, *nums = row["contents"]
        assert name["flex"] == flex.NAME_FLEX < flex.MONEY_FLEX
        assert name.get("wrap") or name["text"] == "—"
        for c in nums:
            assert (c["flex"], c["align"], c["adjustMode"]) == (flex.MONEY_FLEX, "end", "shrink-to-fit")
            assert not c.get("wrap") and "weight" not in c
    assert "👉 小王 → Remus 1,100.00" in texts(bubble) and flex.FOOTER in texts(bubble["footer"])
    assert msg["altText"] == ("結算：小王 → Remus MYR 1,100.00；帥哥馬克啊 → Remus MYR 900.00；"
                              "阿明 → Remus MYR 700.00")


def test_two_currencies_carousel_and_notes():
    exps = FOUR + [exp(5, "TWD", 90000, 2, [1, 2]), repay(6, "MYR", 110000, 3, 1),
                   exp(7, "MYR", 100, 1, [1, 2], review=True)]
    derivs, pending = derive(exps)
    msg = flex.settle_message(derivs, pending, NAMES)
    valid(msg)
    assert msg["contents"]["type"] == "carousel" and len(msg["contents"]["contents"]) == 2
    myr, twd = msg["contents"]["contents"]
    assert "含 1 筆還款｜⚠ 1 筆待確認未計入" in texts(myr["header"])
    assert texts(twd["header"])[0] == "💰 結算（TWD，1 筆）"
    derivs, pending = derive(exps, Decimal("7.05"))
    msg = flex.settle_message(derivs, pending, NAMES, Decimal("7.05"))
    assert "匯率 1 MYR = 7.05 TWD" in texts(msg["contents"]["header"])[1]


def test_detail_matrix_four_people_with_repayment():
    exps = FOUR + [repay(5, "MYR", 110000, 3, 1)]
    derivs, pending = derive(exps)
    msg = flex.detail_message(derivs, pending, NAMES, DESC)
    valid(msg)
    bubble = msg["contents"]
    assert bubble["size"] == "giga"
    table = rows(bubble)
    assert table[0] == ["項目", "金額", "Remus", "阿明", "小王", "帥哥馬克"]  # 放得下就全名，放不下（沒別名）截 4 字
    assert table[1][1:] == ["4,000.00", "1,000.00", "1,000.00", "1,000.00", "1,000.00"]
    assert table[1][0].startswith("#1 晚餐")
    assert table[2] == ["#2 計程車", "1,200.00", "—", "600.00", "600.00", "—"]
    assert table[5] == ["#5 💸還款", "1,100.00", "收", "—", "還", "—"]
    body_rows = [b for b in bubble["body"]["contents"] if b.get("type") == "box"]
    payer_cells = [c for c in body_rows[1]["contents"] if c.get("color") == flex.PAYER_COLOR]
    assert len(payer_cells) == 1 and "weight" not in payer_cells[0]            # #1 付款人 Remus：藍字（粗體會被切字）
    assert "★" not in json.dumps(msg, ensure_ascii=False)
    assert "藍字＝付款人" in texts(bubble["header"])[1]
    d = derivs[0]
    people = sorted(d.people)
    assert table[6][1:] == [amount("MYR", d.people[m].owed) for m in people]
    assert table[7][1:] == [amount("MYR", d.people[m].outlay) for m in people]
    assert table[8][1:] == [signed(d.people[m].net, "MYR") or "0.00" for m in people]
    assert table[6][0] == "① 應負擔" and table[8][0] == "③ 淨額" and table[8][3] == "0.00"
    for row in body_rows:                                                      # 欄寬加總一致：項目3＋金額2＋每人2
        assert sum(c.get("flex", 1) for c in row["contents"]) == 3 + 2 + 2 * len(people)
    assert "④ 驗算：加總 = 0.00 ✅" in texts(bubble) and "👉 帥哥馬克啊 → Remus 900.00" in texts(bubble)


def test_detail_splits_many_rows_and_falls_back_to_summary():
    rng = random.Random(7)
    many = [exp(i, rng.choice(["MYR", "TWD"]), rng.randint(100, 90000), rng.randint(1, 4), [1, 2, 3, 4])
            for i in range(1, 41)]
    derivs, pending = derive(many)
    msg = flex.detail_message(derivs, pending, NAMES, DESC)
    valid(msg)
    bubbles = msg["contents"]["contents"]
    per_cur = {d.currency: -(-d.count // flex.ROWS_PER_BUBBLE) for d in derivs}
    assert len(bubbles) == sum(per_cur.values())
    titles = [texts(b["header"])[0] for b in bubbles]
    assert all("（" in t for t in titles if per_cur[t.split()[2][:3]] > 1)
    seqs = [r[0].split()[0] for b in bubbles for r in rows(b) if r[0].startswith("#")]
    assert sorted(seqs, key=lambda s: int(s[1:])) == sorted({f"#{i}" for i in range(1, 41)}, key=lambda s: int(s[1:]))
    huge = [exp(i, "MYR", 100 + i, 1 + i % 4, [1, 2, 3, 4]) for i in range(1, 400)]
    derivs, pending = derive(huge)
    msg = flex.detail_message(derivs, pending, NAMES, DESC)
    valid(msg)
    assert msg["contents"]["type"] == "bubble" and flex.WEB_NOTE in texts(msg["contents"]["header"])[1]
    assert "驗算：淨額加總 = 0.00 ✅" in texts(msg)


def test_detail_more_than_four_people_uses_list_layout():
    """5 人以上：不用每人一欄的矩陣（太窄），改清單版：每筆「#N 項目 金額」＋「付：X｜分：…」，最後每人一列 ①②③。"""
    exps = FOUR + [exp(5, "MYR", 500, 5, [5, 1])]
    derivs, pending = derive(exps)
    msg = flex.detail_message(derivs, pending, NAMES, DESC)
    valid(msg)
    t = texts(msg)
    assert flex.WEB_NOTE not in t and "#1 晚餐 Nasi Kandar" in t
    assert "付：Remus｜分：Remus、阿明、小王、帥哥馬克啊（每人 1,000.00）" in t
    assert "付：老陳｜分：Remus、老陳｜Remus 2.50、老陳 2.50" not in t        # 平分只寫一次每人金額
    assert "付：老陳｜分：Remus、老陳（每人 2.50）" in t
    people = [r for r in rows(msg["contents"]) if len(r) == 4]
    assert len(people) == 1 + 5                                              # 標題列＋每人一列
    assert any("驗算" in x and "✅" in x for x in t)


def test_size_guard_returns_none(monkeypatch):
    derivs, pending = derive(FOUR)
    monkeypatch.setattr(flex, "MAX_MESSAGE_BYTES", 500)
    assert flex.settle_message(derivs, pending, NAMES) is None
    monkeypatch.setattr(flex, "MAX_MESSAGE_BYTES", 45_000)
    monkeypatch.setattr(flex, "MAX_BUBBLE_BYTES", 500)
    assert flex.settle_message(derivs, pending, NAMES) is None
    assert flex.message([{"type": "bubble"}] * 13, "x") is None


# ---- 經 bot 實際回覆 ----

@pytest.fixture
def settings(settings):
    return dataclasses.replace(settings, settle_flex=True)


@pytest.fixture
def ready(bot):
    bot.setup_roster()
    bot.n = 100
    return bot


def test_bot_replies_flex_for_settle_and_detail(ready, fake_line):
    ready.send("晚餐 120 全部分")
    ready.send("還款 阿明 給 Remus 10", user="Uming")
    assert ready.send("原幣結算").startswith("結算：小王 → Remus MYR 30.00；阿傑 → Remus MYR 30.00；阿明 → Remus MYR 20.00\n")
    msg = fake_line.replies[-1]["messages"][0]
    valid(msg)
    assert "含 1 筆還款" in texts(msg["contents"]["header"])[1]
    ready.send("結算 明細 原幣")
    msg = fake_line.replies[-1]["messages"][0]
    valid(msg)
    assert msg["altText"].startswith("結算明細｜") and any(t.startswith("#2 ") for t in texts(msg))
    assert ready.send("明細").startswith("📋 全部明細")                  # 明細也是卡片（altText）
    assert fake_line.replies[-1]["messages"][0]["type"] == "flex"


def test_bot_all_settled_is_card(ready, fake_line):
    assert ready.send("結算") == "目前大家都結清了 🎉"
    assert fake_line.replies[-1]["messages"][0]["type"] == "flex"


def test_bot_falls_back_to_text_when_too_big(ready, fake_line, monkeypatch):
    monkeypatch.setattr(flex, "MAX_MESSAGE_BYTES", 300)
    ready.send("晚餐 120 全部分")
    out = ready.send("結算 原幣")
    assert out.startswith("💰 結算（MYR，1 筆）") and fake_line.replies[-1]["messages"][0]["type"] == "text"
    row = ready.rows("SELECT result_json FROM event_jobs ORDER BY rowid DESC LIMIT 1")[0][0]
    assert json.loads(row)["flex"] is False


def test_admin_fx_then_twd_flex(ready, fake_line):
    ready.send("晚餐 100 我跟阿明分")
    ready.send("匯率 7", user=ADMIN)
    ready.send("結算 台幣")
    msg = fake_line.replies[-1]["messages"][0]
    assert texts(msg["contents"]["header"]) == ["💰 結算（TWD，1 筆）", "匯率 1 MYR = 7 TWD（管理員設定）"]
    assert "👉 阿明 → Remus 350.00" in texts(msg)



# ---- 使用說明卡片、按鈕（postback）、測試數據 ----

from app import demo  # noqa: E402

from .conftest import GROUP, post_events  # noqa: E402


def postback_event(eid, data, user="Uuser1", group=GROUP):
    return {"type": "postback", "mode": "active", "timestamp": 1_700_000_000_000, "webhookEventId": eid,
            "deliveryContext": {"isRedelivery": False}, "replyToken": "rt-" + eid,
            "source": {"type": "group", "groupId": group, "userId": user},
            "postback": {"data": data}}


def buttons(node):
    return [n for n in walk(node) if n.get("type") == "button"]


def test_help_card_structure():
    msg = flex.help_message("MYR", 10)
    valid(msg)
    assert msg["altText"] == flex.HELP_ALT and msg["contents"]["type"] == "carousel"
    bubbles = msg["contents"]["contents"]
    assert [texts(b["header"])[0] for b in bubbles] == ["① 開始", "② 記帳", "③ 記帳（收據）",
                                                        "④ 查詢與結算", "⑤ 直接問", "⑥ 改帳、刪帳、還款",
                                                        "⑦ 匯率"]
    all_text = texts(msg)
    for chip in ("@我 加入 → 叫出加入按鈕", "@我 我是 阿明（想用別的暱稱）", "晚餐 1200 全部分", "傳完 10 分鐘內：@我 我跟阿明分", "結算（預設合併成台幣）／原幣結算／結算 明細",
                 "還款 我 給 阿明 700", "匯率 JPY 0.21（管理員設結算匯率）", "我只負責記帳：記帳、查帳、結算 🙂",
                 "匯率 平均／匯率 清單"):
        assert chip in all_text
    assert "沒寫幣別就當 MYR" in " ".join(all_text)
    chips = [n for n in walk(msg) if n.get("backgroundColor") == flex.CHIP_BG]
    for chip in ("金額 350／分 阿明 小王", "付款人 阿明／日期 2026-12-08", "說明 宵夜／確認／刪", "改 #2 金額 300／刪 #2"):
        assert chip in all_text
    joined = " ".join(all_text)
    assert "✅ 確認" in joined and "🗑 刪除" in joined and "回覆" in joined
    assert "按鈕讓你選" in joined and "合併成一筆" in joined and "下一頁" in joined
    assert "管理員設定 → 換匯單據平均 → 兆豐現鈔賣出" in joined
    assert "匯率 7.05（管理員）" not in all_text
    for chip in ("今天花了多少／吃的花了多少", "我要收或付多少錢／阿明花了多少", "還有哪些帳沒確認",
                 "不是這個（我剛剛理解錯時）", "學到的／忘記 3（管理員）"):
        assert chip in all_text
    assert "選了就記住" in joined and "見 ⑥" in joined and "⑧" not in joined
    assert len(bubbles) == 7 and len(bubbles) <= flex.MAX_BUBBLES and flex._size(msg) <= flex.MAX_MESSAGE_BYTES
    assert all(len([n for n in walk(b) if n.get("backgroundColor") == flex.CHIP_BG]) <= 6 for b in bubbles)
    assert len(chips) == 30 and all(c["cornerRadius"] == "md" for c in chips)
    assert "表單" not in joined and "分帳" not in joined and "liff" not in json.dumps(msg)   # 沒 LIFF：不提表單
    bs = buttons(msg)
    assert [b["action"]["data"] for b in bs] == ["cmd=join", "cmd=settle", "cmd=settle_detail", "cmd=today",
                                                 "cmd=help"]                         # ① 開始：〔🙋 我要加入記帳〕
    for b in bs:
        assert b["action"]["type"] == "postback" and b["action"]["displayText"].startswith("（")
        assert len(b["action"]["label"]) <= 20


def test_help_card_multi_entry_example_is_tested_phrasing():
    """② 的一句多筆例子要是 test_multi_items 真的測過的句子。"""
    from .test_multi_items import test_named_member_in_text_is_trusted
    import inspect
    example = "早餐 120 咖啡 90 咖啡是阿明的 其他我跟小王分"
    assert example in texts(flex.help_message("MYR", 10)) and example in inspect.getsource(
        test_named_member_in_text_is_trusted)


def test_help_card_with_liff():
    url = "https://liff.line.me/123-abc?t=xyz"
    msg = flex.help_message("MYR", 10, form_url=url)
    valid(msg)
    bubbles = msg["contents"]["contents"]
    assert len(bubbles) == 7 and flex._size(msg) <= flex.MAX_MESSAGE_BYTES
    entry = texts(bubbles[1])
    assert entry[1:3] == ["沒寫幣別就當 MYR；口語也可以。有疑問我會給按鈕讓你選。", "@我 記帳 → 開表單（最簡單）"]
    assert "分帳（選填表記帳或看結算）" in texts(bubbles[3])
    assert all(len([n for n in walk(b) if n.get("backgroundColor") == flex.CHIP_BG]) <= 6 for b in bubbles)
    uri = [b["action"] for b in buttons(msg) if b["action"]["type"] == "uri"]
    assert uri == [{"type": "uri", "label": "📝 填表記帳", "uri": url}]


def test_help_query_examples_are_real_prompt_phrasings():
    """說明卡上的問句例子要是 prompt 裡真的有教的說法（模型才會穩定認得）。"""
    from pathlib import Path
    prompt = Path("app/extractor/prompt_text.md").read_text()
    for s in ("今天花了多少", "吃的花了多少", "我要收或付多少錢", "阿明花了多少", "還有哪些帳沒確認"):
        assert s in prompt, s


def _learned(n):
    return [{"id": i, "text": f"說法{i}", "resolved": "花了多少", "hits": i, "disabled": int(i == 2),
             "executable": int(i != 3)} for i in range(1, n + 1)]


def test_learned_message_rows_and_cap():
    from app import learn
    assert flex.learned_message([], "x") is None
    one = flex.learned_message(_learned(1), "🧠 學到的說法")
    valid(one)
    assert "1. 說法1" in texts(one) and "→ 花了多少｜1 次" in texts(one)
    assert [b["action"]["data"] for b in buttons(one)] == ["cmd=forget&id=1"]
    many = flex.learned_message(_learned(3), "alt")
    assert "→ 花了多少｜2 次｜停用" in texts(many) and "→ 花了多少｜3 次｜只當參考" in texts(many)
    capped = flex.learned_message(_learned(40), "alt", learn.MAX_LIST)
    valid(capped)
    assert len(buttons(capped)) == learn.MAX_LIST
    assert flex._size(capped) <= flex.MAX_MESSAGE_BYTES


def test_settle_card_has_postback_buttons():
    derivs, pending = derive(FOUR)
    msg = flex.settle_message(derivs, pending, NAMES)
    assert [b["action"]["data"] for b in buttons(msg)] == ["cmd=settle_detail", "cmd=today"]
    assert all(b["action"]["type"] == "postback" for b in buttons(msg))


def test_help_command_and_unknown_use_card(ready, fake_line):
    assert ready.send("說明") == flex.HELP_ALT
    msg = fake_line.replies[-1]["messages"][0]
    valid(msg)


def test_postback_buttons(ready, fake_line, fake_extractor):
    ready.send("晚餐 120 全部分")
    before_v = ready.rows("SELECT ledger_version FROM groups")[0][0]
    n = len(fake_line.replies)
    llm_before = (len(fake_extractor.text_calls), len(fake_extractor.calls))
    post_events(ready.client, [postback_event("P1", "cmd=settle")])
    ready.drain()
    assert len(fake_line.replies) == n + 1 and fake_line.replies[-1]["replyToken"] == "rt-P1"
    assert fake_line.replies[-1]["messages"][0]["type"] == "flex"
    post_events(ready.client, [postback_event("P1", "cmd=settle")])          # 重送：不重複回覆
    ready.drain()
    assert len(fake_line.replies) == n + 1
    for eid, data, kind in (("P2", "cmd=settle_detail", "flex"), ("P3", "cmd=today", "flex"),
                            ("P4", "cmd=help", "flex")):
        post_events(ready.client, [postback_event(eid, data)])
        ready.drain()
        assert fake_line.replies[-1]["replyToken"] == "rt-" + eid
        assert fake_line.replies[-1]["messages"][0]["type"] == kind
    assert "結算明細｜" in fake_line.texts()[-3]          # 預設台幣但沒有匯率：前面多一句提示
    for eid, data in (("P5", "cmd=delete&seq=x"), ("P6", "foo"), ("P7", "cmd=" + "x" * 400)):
        post_events(ready.client, [postback_event(eid, data)])                 # 不認得：忽略、不回
        ready.drain()
    assert len(fake_line.replies) == n + 4
    rows = ready.rows("SELECT webhook_event_id, state, reply_status FROM event_jobs WHERE webhook_event_id "
                      "IN ('P5','P6','P7') ORDER BY 1")
    assert [tuple(r) for r in rows] == [(e, "completed", "skipped") for e in ("P5", "P6", "P7")]
    # 唯讀：沒有任何寫帳
    assert ready.rows("SELECT ledger_version FROM groups")[0][0] == before_v
    assert ready.rows("SELECT count(*) FROM expenses")[0][0] == 1
    assert (len(fake_extractor.text_calls), len(fake_extractor.calls)) == llm_before


def test_postback_unregistered_gets_hint(ready, fake_line):
    post_events(ready.client, [postback_event("PU", "cmd=settle", user="Ustranger")])
    ready.drain()
    assert fake_line.texts()[-1] == "想用按鈕，請先 @我 我是 你的暱稱 登記\n或按下面〔🙋 我要加入記帳〕，用 LINE 名稱加入"
    assert [i["action"]["data"] for i in fake_line.replies[-1]["messages"][-1]["quickReply"]["items"]] == ["cmd=join"]
    post_events(ready.client, [postback_event("PO", "cmd=settle", group="Cother")])   # 非白名單群組
    ready.drain()
    assert ready.rows("SELECT count(*) FROM event_jobs WHERE webhook_event_id='PO'")[0][0] == 0


def counts(bot):
    return [bot.rows(f"SELECT count(*) FROM {t}")[0][0]
            for t in ("expenses", "expense_shares", "audit_log", "images")] + \
        [bot.rows("SELECT ledger_version FROM groups")[0][0]]


def test_demo_dataset_shape_and_zero_sum():
    exps, names, desc = demo.dataset()
    assert len(exps) == 50 and sum(e.kind == "repayment" for e in exps) == 3
    assert sum(e.currency == "TWD" for e in exps) == 8 and sum(e.needs_review for e in exps) == 2
    sizes = [len(e.shares) for e in exps if e.kind == "expense"]
    assert sizes.count(1) == 2 and all(e.payer_id not in dict(e.shares) for e in exps if len(e.shares) == 1)
    assert any(e.amount_minor % len(e.shares) for e in exps if e.kind == "expense")       # 有零頭
    derivs, pending = derive(exps)
    assert [d.currency for d in derivs] == ["MYR", "TWD"] and pending == 2
    assert all(sum(d.balances.values()) == 0 for d in derivs)
    assert demo.dataset() == (exps, names, desc)                       # 固定種子
    msg = flex.detail_message(derivs, pending, names, desc, note=demo.NOTE)
    valid(msg)
    bubbles = msg["contents"]["contents"]
    assert len(bubbles) == 4                                           # MYR 3 張＋TWD 1 張（矩陣，沒有退回摘要）
    assert flex._size(msg) <= flex.MAX_MESSAGE_BYTES and all(flex._size(b) <= flex.MAX_BUBBLE_BYTES
                                                            for b in bubbles)
    assert all(texts(b["header"])[1].startswith(demo.NOTE) for b in bubbles)


def test_demo_command_admin_only_no_writes(ready, fake_line, fake_extractor):
    ready.send("晚餐 120 全部分")
    before = counts(ready)
    ready.send("給我測試數據", user=ADMIN, eid="D1")
    msg = fake_line.replies[-1]["messages"][0]
    valid(msg)
    assert msg["altText"].startswith(demo.NOTE + "結算明細｜")
    assert counts(ready) == before
    (res,) = ready.rows("SELECT result_json FROM event_jobs WHERE webhook_event_id='D1'")[0]
    assert json.loads(res)["command"] == "demo"
    fake_extractor.text_results = [intent("chat")]
    assert ready.send("給我測試數據") == "我只負責記帳，打「說明」看怎麼用"                # 非管理員：當一般文字
    assert counts(ready) == before


def test_card_check_command_admin_only_reply_only_no_writes(ready, fake_line, fake_extractor):
    from app import card_samples
    ready.send("晚餐 120 全部分")
    before = counts(ready)
    pushes = len(getattr(fake_line, "pushes", []))
    ready.send("卡片檢查", user=ADMIN, eid="K1")
    msgs = fake_line.replies[-1]["messages"]
    assert 1 <= len(msgs) <= 5
    total = 0
    for msg in msgs:
        valid(msg)
        assert msg["altText"].startswith(card_samples.CHECK_ALT)
        bs = msg["contents"]["contents"] if msg["contents"]["type"] == "carousel" else [msg["contents"]]
        assert len(bs) <= flex.MAX_BUBBLES and flex._size(msg) <= flex.MAX_MESSAGE_BYTES
        assert all(flex._size(b) <= flex.MAX_BUBBLE_BYTES for b in bs)
        assert all(b["header"]["contents"][0]["text"].startswith("🔎 ") for b in bs)   # 每張都標卡片名稱
        total += len(bs)
    assert 20 <= total <= card_samples.CHECK_MAX_BUBBLES
    labels = {b["header"]["contents"][0]["text"] for m in msgs
              for b in (m["contents"]["contents"] if m["contents"]["type"] == "carousel" else [m["contents"]])}
    assert {"🔎 settle", "🔎 settle_detail", "🔎 spending", "🔎 details 1/2"} <= labels    # 真實情況：表格類一定在
    assert not any("_8" in x or "_12" in x or "wide" in x for x in labels)            # 8／12 人、極端值只在 pytest
    assert counts(ready) == before and len(getattr(fake_line, "pushes", [])) == pushes
    (res,) = ready.rows("SELECT result_json FROM event_jobs WHERE webhook_event_id='K1'")[0]
    assert json.loads(res)["command"] == "card_check"
    fake_extractor.text_results = [intent("chat")]
    assert ready.send("卡片檢查").startswith("我只負責記帳，打「說明」看怎麼用")                       # 非管理員：當一般文字
    fake_extractor.text_results = [intent("chat")]
    assert ready.send("卡片檢查一下", user=ADMIN).startswith("我只負責記帳，打「說明」看怎麼用")   # 多一個字就不是指令（走一般文字）
    assert counts(ready) == before


def _bubbles_of(msg):
    return msg["contents"]["contents"] if msg["contents"]["type"] == "carousel" else [msg["contents"]]


@pytest.mark.parametrize("word", ["卡片檢查 12人", "卡片檢查 12", "卡片檢查 １２人", "卡片檢查12人"])
def test_card_check12_owner_only_all_twelve_cards_no_writes(ready, fake_line, fake_extractor, word):
    from app import card_samples
    ready.send("晚餐 120 全部分")
    before = counts(ready)
    pushes = len(getattr(fake_line, "pushes", []))
    ready.send(word, user=ADMIN, eid="K12")
    msgs = fake_line.replies[-1]["messages"]
    assert 1 <= len(msgs) <= 5
    labels = set()
    for msg in msgs:
        valid(msg)
        assert msg["altText"].startswith(card_samples.CHECK12_ALT)
        bs = _bubbles_of(msg)
        assert len(bs) <= flex.MAX_BUBBLES and flex._size(msg) <= flex.MAX_MESSAGE_BYTES
        assert len({b.get("size", "mega") for b in bs}) == 1                       # carousel 不混 size
        assert all(flex._size(b) <= flex.MAX_BUBBLE_BYTES for b in bs)
        for b in bs:
            tag = b["header"]["contents"][0]["text"]
            assert tag.startswith("🔎 ")
            labels.add(tag[2:].split(" ")[0])
    want = {*card_samples.twelve_cases(), *(f"setup_{k}_12" for k in card_samples.CHECK12_SETUP)}
    assert {"setup_members_12", "setup_coadmin_12", "pending_12", "member_join_ready_12"} <= want
    assert labels == want                                                             # 每種 12 人卡都在
    assert counts(ready) == before and len(getattr(fake_line, "pushes", [])) == pushes
    (res,) = ready.rows("SELECT result_json FROM event_jobs WHERE webhook_event_id='K12'")[0]
    assert json.loads(res)["command"] == "card_check12" and json.loads(res)["left_out"] == []
    fake_extractor.text_results = [intent("chat")]
    assert ready.send(word).startswith("我只負責記帳，打「說明」看怎麼用")             # 非擁有者：當一般文字
    assert "card_check12" not in (ready.rows("SELECT result_json FROM event_jobs ORDER BY rowid DESC LIMIT 1")[0][0]
                                  or "")
    assert counts(ready) == before


def test_card_check_sample_buttons_do_nothing():
    """樣本卡上的按鈕（設定、加入、還款選人…）在真的群組按下去不能有作用：postback 一律換成不是 cmd=… 的 data。"""
    from app import card_samples
    from app.worker.events import postback_command, stale_postback
    msgs = card_samples.check12_messages()[0] + card_samples.check_messages()
    acts = [n["action"] for m in msgs for b in _bubbles_of(m) for n in card_samples._walk(b)
            if isinstance(n.get("action"), dict)]
    pbs = [a for a in acts if a["type"] in ("postback", "datetimepicker")]
    assert pbs and all(a["data"] == card_samples.SAMPLE_DATA and "displayText" not in a for a in pbs)
    assert all(a["type"] in ("postback", "datetimepicker", "uri") for a in acts)
    ev = {"postback": {"data": card_samples.SAMPLE_DATA}}
    assert postback_command(ev) is None and not stale_postback(ev)       # worker 直接忽略（不回、不寫）


def test_card_check12_drops_big_detail_pages_first(monkeypatch):
    """5 則裝不下時先丟 settle_detail_12_big 第 2 頁以後（不丟整種卡），並留一則給文字說明。
    這裡把上限縮小來模擬：只放結算＋極端明細、每則 25 KB、最多 2 則。"""
    from app import card_samples
    from app.commands.help_menu import card_check12_reply
    full = card_samples.twelve_cases()
    monkeypatch.setattr(card_samples, "check12_cases",
                        lambda: {k: full[k] for k in ("settle_12", "settle_detail_12_big")})
    monkeypatch.setattr(card_samples, "CHECK_MAX_MESSAGES", 2)
    monkeypatch.setattr(flex, "MAX_MESSAGE_BYTES", 25000)
    reply = card_check12_reply()
    msgs = reply.messages
    assert len(msgs) == 2 and msgs[0]["type"] == "flex" and msgs[-1]["type"] == "text" and "略過" in msgs[-1]["text"]
    left = reply.result["left_out"]
    assert left and all(x.startswith("settle_detail_12_big ") and not x.endswith(" 1/5") for x in left)
    assert all(x in msgs[-1]["text"] for x in left)
    labels = {b["header"]["contents"][0]["text"] for b in _bubbles_of(msgs[0])}
    assert {"🔎 settle_12", "🔎 settle_detail_12_big 1/5"} <= labels


def test_card_check_picks_table_heavy_when_over_budget(monkeypatch):
    from app import card_samples
    monkeypatch.setattr(card_samples, "CHECK_MAX_BUBBLES", 5)
    msgs = card_samples.check_messages()
    bs = [b for m in msgs for b in (m["contents"]["contents"] if m["contents"]["type"] == "carousel"
                                    else [m["contents"]])]
    assert len(bs) == 5
    scores = sorted((card_samples.table_score(b) for b in bs), reverse=True)
    all_scores = sorted((card_samples.table_score(b) for m in card_samples.check_cases().values() if m
                         for b in (m["contents"]["contents"] if m["contents"]["type"] == "carousel"
                                   else [m["contents"]])), reverse=True)
    assert scores == all_scores[:5]


def _named(name, *aliases):
    from app.ledger import Name
    n = Name(name)
    n.aliases = aliases
    return n


def test_cell_name_picks_longest_alias_that_fits():
    long = _named("Christopher Alexander", "C", "Chris", "Christopher A")
    assert flex.cell_name(long, 60) == "Chris"                          # 放得下的最長別名
    assert flex.cell_name(long, 400) == "Christopher Alexander"         # 放得下就原名
    assert flex.cell_name(_named("Christopher Alexander", "Christopher A"), 60) == "Christopher Alexander"  # 都放不下
    assert flex.cell_name("Christopher Alexander", 60) == "Christopher Alexander"   # 一般 str：沒有別名
    assert flex.cell_name(long, 5, fallback="Chri") == "Chri"


def test_long_name_uses_alias_only_in_narrow_cells():
    names = {**NAMES, 1: _named("Remy Hsiung Wellington", "Remus", "RH")}
    derivs, pending = derive(FOUR)
    msg = flex.settle_message(derivs, pending, names)
    table = rows(msg["contents"])
    assert table[1][0] == "Remus"                                         # 摘要表名字欄：換別名
    assert any(t.startswith("👉 小王 → Remus ") for t in texts(msg["contents"]))   # 轉帳行
    assert "Remy Hsiung Wellington" in msg["altText"]                     # altText（純文字）照原名
    detail = flex.detail_message(derivs, pending, names, DESC)
    assert rows(detail["contents"])[0][2] == "Remus"                      # 矩陣表頭：也用別名（不是截成 4 字）
    entry = flex.entry_message([{"seq_no": 1, "description": "晚餐", "merchant": None, "currency": "MYR",
                                 "amount_minor": 100, "payer": names[1], "shares": [(names[1], 100)],
                                 "needs_review": False, "notes": []}], "記帳")
    assert "Remy Hsiung Wellington 付" in texts(entry)                    # 記帳卡：全名


def test_settle_card_uses_db_aliases(ready, fake_line):
    ready.send("晚餐 120 全部分")
    with ready.db() as conn:
        conn.execute("UPDATE members SET nickname='Remy Hsiung Wellington', aliases='[\"Remus\"]' "
                     "WHERE nickname='Remus'")
        conn.commit()
    ready.send("結算")
    msg = fake_line.replies[-1]["messages"][0]
    assert "Remus" in [r[0] for r in rows(msg["contents"])]
    assert "Remy Hsiung Wellington" in msg["altText"]
