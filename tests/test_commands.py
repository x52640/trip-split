"""成員、權限、文字記帳、明細、確認（SPEC §7、§8.4–§8.6、§15.1、§15.3a）。"""

from __future__ import annotations

import threading

import pytest

from app.context import Ctx
from app.ledger import NewExpense, create_expense

from .conftest import ADMIN, GROUP, receipt, result


def shares(bot, seq):
    return bot.rows(
        "SELECT m.nickname, s.share_minor FROM expense_shares s JOIN expenses e USING (expense_id) "
        "JOIN members m ON m.member_id=s.member_id WHERE e.seq_no=? ORDER BY s.member_id", (seq,))


def expense(bot, seq):
    return bot.rows("SELECT * FROM expenses WHERE seq_no=?", (seq,))[0]


# ---- 成員與名單 ----

def test_help_and_empty(bot):
    bot.setup_roster()                                   # 名單已確認：空白／說明就是說明（沒確認時另見 test_onboarding）
    assert "記帳機器人用法" in bot.send("")
    assert "記帳機器人用法" in bot.send("說明")


def test_register_and_members(bot, fake_line):
    assert "已登記：Remus" in bot.send("我是 Remus")
    assert "已被使用" in bot.send("我是 remus", user="Uming")      # casefold 唯一
    assert "不能當暱稱" in bot.send("我是 全部", user="Uming")
    assert "數字" in bot.send("我是 阿明2", user="Uming")
    bot.send("我是 阿明", user="Uming")
    fake_line.profiles["Uwang"] = "Wang LINE"
    bot.send("說明", user="Uwang")   # 觀察到但未登記
    out = bot.send("成員")
    assert "1. Remus" in out and "2. 阿明" in out and "未登記：Wang LINE" in out
    assert "名單未確認" in out
    assert "暱稱已改為：明哥" in bot.send("我是 明哥", user="Uming")


def test_roster_confirm_admin_only_and_count(bot):
    bot.setup_roster(confirm=False)
    assert "只有管理員" in bot.send("名單確認", user="Uuser1")
    assert "名單已確認" in bot.send("名單確認", user=ADMIN)
    # 新登記撤銷名單確認
    bot.send("我是 小美", user="Umei")
    assert bot.rows("SELECT roster_ready FROM groups")[0][0] == 0
    assert "目前 5 人，人數設定是 4 人" in bot.send("名單確認", user=ADMIN)


def test_disable_enable_member(bot):
    bot.setup_roster()
    assert "只有管理員" in bot.send("成員停用 阿傑")
    assert "已停用 阿傑" in bot.send("成員停用 阿傑", user=ADMIN)
    assert bot.rows("SELECT roster_ready FROM groups")[0][0] == 0
    assert "已停用" in bot.send("晚餐 90 我跟阿傑分")
    assert "已啟用 阿傑" in bot.send("成員啟用 @Ujie", user=ADMIN)
    assert "找不到已登記的成員" in bot.send("成員停用 小李", user=ADMIN)


# ---- 文字記帳 ----

def test_text_entry_payer_all(bot):
    bot.setup_roster()
    out = bot.send("晚餐 120 阿明付 全部分")
    assert out.startswith("✅ #1 晚餐")
    assert "MYR 120.00｜阿明 付" in out
    assert "分攤：阿明、Remus、小王、阿傑（每人 30.00）" in out
    e = expense(bot, 1)
    assert (e["amount_minor"], e["currency"], e["source"], e["needs_review"]) == (12000, "MYR", "text", 0)
    assert sum(s for _, s in shares(bot, 1)) == 12000
    assert bot.rows("SELECT ledger_version FROM groups")[0][0] > 0
    assert bot.rows("SELECT action FROM audit_log WHERE expense_id IS NOT NULL")[0][0] == "create"


@pytest.mark.parametrize("text, names", [
    ("咖啡 100 我跟阿明分", {"Remus", "阿明"}),
    ("咖啡 100 阿明 小王 分", {"阿明", "小王"}),
    ("咖啡 100 Remus 阿明 小王 分", {"Remus", "阿明", "小王"}),
    ("咖啡 100 除了阿傑", {"Remus", "阿明", "小王"}),
    ("咖啡 100 4人分", {"Remus", "阿明", "小王", "阿傑"}),
    ("咖啡 RM100", {"Remus", "阿明", "小王", "阿傑"}),   # 有幣別、沒分法 → 全員
])
def test_split_variants(bot, text, names):
    bot.setup_roster()
    assert bot.send(text).startswith("✅ #1")
    rows = shares(bot, 1)
    assert {n for n, _ in rows} == names
    assert sum(s for _, s in rows) == 10000


def test_remainder_shows_actual_shares(bot):
    bot.setup_roster()
    out = bot.send("咖啡 100 Remus 阿明 小王 分")
    assert "Remus 33.34、阿明 33.33、小王 33.33" in out


def test_twd_and_payer_not_in_split(bot):
    bot.setup_roster()
    out = bot.send("伴手禮 NT$500 阿明付 小王 阿傑 分")
    assert "TWD 500.00｜阿明 付" in out
    assert {n for n, _ in shares(bot, 1)} == {"小王", "阿傑"}


def test_mention_payer_not_participant(bot):
    bot.setup_roster()
    out = bot.send("晚餐 90 @Uming 付 @Uwang @Ujie 分")
    assert "阿明 付" in out
    assert {n for n, _ in shares(bot, 1)} == {"小王", "阿傑"}


def test_roster_not_confirmed_refusals(bot):
    bot.setup_roster(confirm=False)
    for text in ("晚餐 RM 120", "晚餐 120 全部分", "晚餐 120 4人分", "晚餐 120 除了阿傑"):
        assert "名單尚未確認" in bot.send(text)
    assert bot.send("晚餐 120 我跟阿明分").startswith("✅ #1")   # 完整指定仍可記


def test_count_mismatch_unknown_duplicate(bot):
    bot.setup_roster()
    assert "對不上" in bot.send("晚餐 120 3人分")
    # VM-08：名單上沒有的名字出新增卡（不記帳）
    assert "名單上沒有「小李」" in bot.send("晚餐 120 我跟小李分")
    assert "名單上沒有「小李」" in bot.send("晚餐 120 小李付")
    assert "名單上沒有「小李」" in bot.send("晚餐 120 小李 付款 全部分")
    assert "重複" in bot.send("晚餐 120 我 Remus 分")
    assert "最多兩位小數" in bot.send("晚餐 1.005 全部分")
    assert "不只一種" in bot.send("晚餐 120 全部分 我跟阿明分")
    assert bot.rows("SELECT COUNT(*) FROM expenses")[0][0] == 0


def test_unregistered_cannot_record(bot):
    bot.setup_roster()
    assert "請先登記" in bot.send("晚餐 120", user="Ustranger")


def test_seq_ref_and_date_not_amount(bot):
    bot.setup_roster()
    out = bot.send("2027-01-09 午餐 #12 86.40 我跟阿明分")
    assert "MYR 86.40" in out
    assert expense(bot, 1)["occurred_on"] == "2027-01-09"


def test_text_not_using_nearby_image(bot, fake_extractor):
    bot.setup_roster()
    from .conftest import image_at, post_events
    post_events(bot.client, [image_at("I1", "500")])
    bot.drain()
    assert bot.send("晚餐 120 全部分").startswith("✅ #1")
    assert fake_extractor.calls == []
    assert bot.rows("SELECT expense_id FROM images")[0][0] is None


def test_ambiguous_amount_without_llm_asks(bot, fake_extractor):
    # 規則備援（LLM 失敗）：多個金額 → 請使用者只寫一個；不再有舊的「文字交 LLM 讀金額」模式
    bot.setup_roster()
    assert "只寫一個" in bot.send("飲料 12 15 我跟阿明分")
    assert bot.rows("SELECT COUNT(*) FROM expenses")[0][0] == 0
    assert fake_extractor.calls == []


def test_m4_commands_not_bookkeeping(bot, fake_extractor):
    bot.setup_roster()
    assert bot.send("改 #1 金額 84.60") == "找不到 #1"
    assert bot.send("刪 #1") == "找不到 #1"
    assert "只有管理員" in bot.send("匯率 7.05")
    assert bot.send("結算") == "目前大家都結清了 🎉"
    assert bot.rows("SELECT COUNT(*) FROM expenses")[0][0] == 0
    assert fake_extractor.text_calls == []                         # 固定格式指令不走 LLM


def test_unknown_text_replies_help(bot, fake_extractor):
    bot.setup_roster()
    # LLM 不可用時（假 extractor 預設失敗）：不是記帳的訊息回客氣的「晚點再問我」
    assert bot.send("今天天氣好") == "我剛剛有點忙，晚點再問我一次 🙏"
    assert fake_extractor.calls == []


def test_concurrent_text_entries_unique_seq(bot):
    bot.setup_roster()
    db = bot.client.app_state.db
    errors = []

    def write(i):
        try:
            with db.write() as conn:
                create_expense(conn, GROUP, "C1", "Uuser1", NewExpense(
                    payer_member_id=1, participant_ids=[1, 2], amount_minor=100 + i, currency="MYR",
                    occurred_on="2027-01-10", source="text", source_item_index=10 + i))
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=write, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    seqs = sorted(r[0] for r in bot.rows("SELECT seq_no FROM expenses"))
    assert seqs == list(range(1, 7))


# ---- 明細與確認 ----

def _review_expense(bot, fake_extractor):
    from .conftest import image_at, post_events
    post_events(bot.client, [image_at("I1", "500")])
    bot.drain()
    fake_extractor.results = [result(receipt(total="600.00", subtotal="593.10", tax="33.57",
                                             tax_included=True))]
    return bot.send("全部分", quoted="500")


def test_needs_review_reply_and_confirm_permissions(bot, fake_extractor):
    bot.setup_roster()
    out = _review_expense(bot, fake_extractor)
    assert out.startswith("⚠ 待確認，未納入結算")
    assert "驗算不符" in out and "小計 593.10" in out and "總額 600.00" in out
    assert "確認 #1" in out
    assert expense(bot, 1)["needs_review"] == 1
    assert "只有建立者或管理員" in bot.send("確認 #1", user="Uming")
    assert "已確認 #1" in bot.send("確認 #1")
    assert expense(bot, 1)["needs_review"] == 0
    assert "不需要確認" in bot.send("確認 #1", user=ADMIN)
    assert "找不到 #9" in bot.send("確認 #9")
    assert "格式" in bot.send("確認 abc")


def test_admin_can_confirm(bot, fake_extractor):
    bot.setup_roster()
    _review_expense(bot, fake_extractor)
    assert "已確認 #1" in bot.send("確認 #1", user=ADMIN)


def test_details(bot, fake_extractor):
    bot.setup_roster()
    bot.send("2023-11-15 早餐 20 我跟阿明分")
    bot.send("2023-11-14 宵夜 NT$300 我跟阿明分")
    _review_expense(bot, fake_extractor)
    out = bot.send("明細")
    assert "全部明細（3 筆）" in out
    assert "#1 早餐｜11-15｜MYR 20.00｜Remus 付" in out
    assert "⚠#3" in out and "（待確認）" in out
    assert "合計：MYR 20.00、TWD 300.00（另有 1 筆待確認未計入）" in out
    assert "2023-11-14 明細（1 筆）" in bot.send("明細 2023-11-14")
    # 事件 timestamp 1_700_000_000_000 = 2023-11-14T22:13Z → 當地（UTC+8）2023-11-15
    assert "2023-11-15 明細（2 筆）" in bot.send("明細 今天")
    assert "2023-11-14 明細（1 筆）" in bot.send("明細 昨天")
    assert "格式" in bot.send("明細 明天")
    assert "沒有帳目" in bot.send("明細 2027-01-01")
    assert "請先登記" in bot.send("明細", user="Ustranger")


def test_details_pagination(bot):
    bot.setup_roster()
    for i in range(22):
        bot.send(f"零食 {i + 1} 我跟阿明分")
    out = bot.send("明細")
    assert "第 1/2 頁" in out and "下一頁：明細 第2頁" in out
    assert "#22" in bot.send("明細 第2頁")
    assert all(len(m["text"]) <= 5000 for r in bot.line.replies for m in r["messages"])


def test_reply_limits(bot):
    from app.format import pack
    msgs = pack(["x" * 4000] * 8)
    assert len(msgs) == 5 and all(len(m) <= 5000 for m in msgs)
    assert "截斷" in msgs[-1]


def test_ctx_dataclass_defaults():
    c = Ctx(group_id=GROUP, event_id="e", user_id=None, text="")
    assert c.mentions == [] and c.quoted_id is None


# ---- 閒聊不記帳（需要明確記帳訊號）----

@pytest.mark.parametrize("text", ["明天9點集合", "我吃了2碗飯", "哈哈 3 個人都醉了", "晚餐好好吃，我們分一分",
                                  "晚餐 120", "飲料 12 15"])
def test_casual_chat_not_booked(bot, fake_extractor, text):
    bot.setup_roster()
    from .conftest import image_at, post_events
    post_events(bot.client, [image_at("I1", "500")])      # 附近有圖也不能被拿去記
    bot.drain()
    out = bot.send(text)
    assert "要記帳嗎" in out or "晚點再問我" in out
    assert bot.rows("SELECT COUNT(*) FROM expenses")[0][0] == 0
    assert fake_extractor.calls == []


def test_amount_without_signal_prompts(bot):
    bot.setup_roster()
    assert bot.send("晚餐 120") == "要記帳嗎？請加上分法，例如「晚餐 120 全部分」"


@pytest.mark.parametrize("text, amount, currency, names", [
    ("晚餐 120 全部分", 12000, "MYR", {"Remus", "阿明", "小王", "阿傑"}),
    ("計程車 300 阿明付", 30000, "MYR", {"Remus", "阿明", "小王", "阿傑"}),
    ("午餐 台幣 450", 45000, "TWD", {"Remus", "阿明", "小王", "阿傑"}),
    ("門票 900 除了 小王", 90000, "MYR", {"Remus", "阿明", "阿傑"}),
    ("早餐 2杯咖啡 15 我跟阿明分", 1500, "MYR", {"Remus", "阿明"}),
])
def test_signal_positive_cases(bot, text, amount, currency, names):
    bot.setup_roster()
    assert bot.send(text).startswith("✅ #1")
    e = expense(bot, 1)
    assert (e["amount_minor"], e["currency"]) == (amount, currency)
    assert {n for n, _ in shares(bot, 1)} == names


def test_split_only_uses_lookback(bot, fake_extractor):
    bot.setup_roster()
    from .conftest import image_at, post_events
    post_events(bot.client, [image_at("I1", "500")])
    bot.drain()
    assert bot.send("我跟阿明分").startswith("✅ #1")
    assert len(fake_extractor.calls) == 1
    # 只有付款人、沒有分攤子句 → 不回找圖片
    post_events(bot.client, [image_at("I2", "501")])
    bot.drain()
    assert "晚點再問我" in bot.send("阿明付")
    assert len(fake_extractor.calls) == 1
