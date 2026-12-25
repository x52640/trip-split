"""M4：結算、匯率、改、刪（SPEC §7.2、§8.4、§8.5、§10）。"""

from __future__ import annotations

import json

import pytest

from .conftest import ADMIN, image_at, intent, post_events, receipt, result


@pytest.fixture
def ready(bot):
    bot.setup_roster()           # Uuser1=Remus, Uming=阿明, Uwang=小王, Ujie=阿傑
    bot.n = 100
    return bot


def version(bot):
    return bot.rows("SELECT ledger_version FROM groups")[0][0]


def shares(bot, seq):
    return dict(bot.rows(
        "SELECT m.nickname, s.share_minor FROM expense_shares s JOIN expenses e USING (expense_id) "
        "JOIN members m ON m.member_id=s.member_id WHERE e.seq_no=?", (seq,)))


def audits(bot, action):
    return bot.rows("SELECT before_json, after_json, by_user FROM audit_log WHERE action=? ORDER BY id",
                    (action,))


# ---- 結算 ----

def test_settle_original_currencies(ready):
    ready.send("晚餐 120 全部分")                          # Remus 付 MYR 120，四人平分
    ready.send("計程車 TWD 300 我跟阿明分", user="Uwang")   # 小王付 TWD 300，小王＋阿明
    out = ready.send("結算 原幣")
    assert out.splitlines()[:5] == ["💰 結算（MYR，1 筆）", "Remus +90.00", "阿明 −30.00", "小王 −30.00",
                                    "阿傑 −30.00"]
    assert "👉 阿明 → Remus 30.00" in out
    assert "💰 結算（TWD，1 筆）" in out and "👉 阿明 → 小王 150.00" in out


def test_settle_twd_needs_fx_then_combines(ready):
    ready.send("晚餐 100 我跟阿明分")
    out = ready.send("結算 台幣")                         # 沒匯率：原幣分開＋提示，不給假總額
    assert "台幣結算需要匯率" in out and "💰 結算（MYR，1 筆）" in out and "TWD" not in out.split("\n\n")[1]
    assert "只有管理員" in ready.send("匯率 7.05")
    v = version(ready)
    assert "1 MYR = 7.05 TWD" in ready.send("匯率 7.05", user=ADMIN)
    assert version(ready) == v + 1
    (before, after, by), = audits(ready, "fx")
    assert before is None and by == ADMIN                                # 新格式：幣別對＋分數（§5.3.2）
    assert json.loads(after) == {"code": "MYR", "base": "TWD", "num": "7.05", "den": "1"}
    out = ready.send("結算 台幣")
    assert "💰 結算（TWD，1 筆，匯率 1 MYR = 7.05 TWD（管理員設定））" in out and "👉 阿明 → Remus 353.00" in out
    ready.send("匯率 8", user=ADMIN)
    assert "👉 阿明 → Remus 400.00" in ready.send("結算 TWD")
    assert "目前結算匯率：1 MYR = 8 TWD" in ready.send("匯率")


@pytest.mark.parametrize("arg", ["abc", "0", "0.000", "123456789", "-3", "7,05"])
def test_fx_validation(ready, arg):
    """多幣別 §5.3.3：格式錯、≤ 0、超過 8 位有效數字擋下；固定 1–20、4 位小數的限制改成兆豐牌價的合理性（見下）。"""
    out = ready.send(f"匯率 {arg}", user=ADMIN)
    assert "匯率" in out and "✅" not in out
    assert ready.rows("SELECT MAX(num) FROM fx_rates_set WHERE code='MYR' AND base='TWD'")[0][0] is None


def test_fx_reasonableness_uses_stored_quote(ready):
    from decimal import Decimal

    from app import fx_rates
    assert "✅ 匯率設為 1 MYR = 7.05123 TWD" in ready.send("匯率 7.05123", user=ADMIN)   # 沒有牌價 → 只檢查 > 0
    with ready.db() as conn:
        conn.execute("BEGIN")
        fx_rates.save_quotes(conn, {"MYR": fx_rates.Quote("MYR", Decimal("6.74"), Decimal("8.515"), "t")}, "f")
        conn.execute("COMMIT")
    out = ready.send("匯率 100", user=ADMIN)                              # 偏離 → 不寫入＋〔仍要設定〕
    assert "差" in out and "✅" not in out
    assert ready.rows("SELECT num FROM fx_rates_set")[0][0] == "7.05123"


def test_needs_review_excluded_until_confirmed(ready, fake_extractor):
    post_events(ready.client, [image_at("I1", "500")])
    ready.drain()
    fake_extractor.results = [result(receipt(total="600.00", subtotal="593.10", tax="33.57", tax_included=True))]
    ready.send("全部分", quoted="500")
    out = ready.send("結算")
    assert out.startswith("目前大家都結清了") and "⚠ 1 筆待確認未計入（MYR 600.00）" in out
    ready.send("確認 #1")
    assert "👉 阿明 → Remus 150.00" in ready.send("結算")


def test_soft_delete_excluded_and_idempotent(ready):
    ready.send("晚餐 120 全部分")
    ready.send("午餐 40 我跟Remus分", user="Uming")
    assert "只有建立者或管理員可以刪除 #1" in ready.send("刪 #1", user="Uming")
    v = version(ready)
    assert "已刪除 #1" in ready.send("刪 #1")
    assert version(ready) == v + 1
    assert ready.send("刪 #1") == "#1 已經刪除過了"
    assert ready.send("刪 #1", user=ADMIN) == "#1 已經刪除過了"
    assert version(ready) == v + 1 and len(audits(ready, "delete")) == 1
    out = ready.send("結算")
    assert "💰 結算（MYR，1 筆）" in out and "👉 Remus → 阿明 20.00" in out
    assert "#1 已刪除，不能修改" == ready.send("改 #1 金額 50")
    ready.send("晚餐 10 全部分")
    assert ready.rows("SELECT max(seq_no) FROM expenses")[0][0] == 3       # 編號不重用


def test_inactive_member_history_kept(ready):
    ready.send("晚餐 120 全部分", user="Ujie")
    ready.send("成員停用 阿傑", user=ADMIN)
    out = ready.send("結算")
    assert "阿傑 +90.00" in out and "👉 Remus → 阿傑 30.00" in out


# ---- 修改 ----

def test_edit_amount_recomputes_audits_and_bumps(ready):
    ready.send("晚餐 120 全部分")
    v = version(ready)
    out = ready.send("改 #1 金額 100.01")
    assert out.startswith("✏️ 已修改") and "MYR 100.01" in out
    assert shares(ready, 1) == {"Remus": 2501, "阿明": 2500, "小王": 2500, "阿傑": 2500}
    assert version(ready) == v + 1
    (before, after, by), = audits(ready, "update")
    assert json.loads(before)["amount_minor"] == 12000 and json.loads(after)["amount_minor"] == 10001
    assert len(json.loads(after)["shares"]) == 4 and by == "Uuser1"
    ready.send("改 #1 金額 abc")
    assert version(ready) == v + 1                                  # 失敗不寫


def test_edit_fields(ready):
    ready.send("晚餐 120 全部分")
    assert "TWD 120.00" in ready.send("改 #1 幣別 TWD")
    ready.send("改 #1 日期 2027-01-12")
    ready.send("改 #1 說明 宵夜")
    out = ready.send("改 #1 付款人 阿明")
    assert "阿明 付" in out
    e = ready.rows("SELECT currency, occurred_on, description, payer_member_id FROM expenses")[0]
    assert tuple(e)[:3] == ("TWD", "2027-01-12", "宵夜")
    out = ready.send("改 #1 分 阿明 @Uwang")
    assert shares(ready, 1) == {"阿明": 6000, "小王": 6000}
    out = ready.send("改 #1 分 我 小李")
    assert "找不到" in out and shares(ready, 1) == {"阿明": 6000, "小王": 6000}
    for bad in ("改 #1 日期 明天", "改 #1 幣別 MXN", "改 #1 分 阿明 阿明", "改 #1 付款人 阿明 小王", "改 #1 顏色 紅"):
        assert "✏️" not in ready.send(bad)
    assert "修改格式" in ready.send("改 一下")


def test_edit_permissions(ready):
    ready.send("晚餐 120 全部分")
    assert "只有建立者或管理員可以修改 #1" in ready.send("改 #1 金額 10", user="Uming")
    assert "✏️ 已修改" in ready.send("改 #1 金額 10", user=ADMIN)
    assert "請先登記" in ready.send("改 #1 金額 10", user="Ustranger")
    assert ready.send("改 #9 金額 10") == "找不到 #9"


def test_edit_keeps_needs_review_and_image_link(ready, fake_extractor):
    post_events(ready.client, [image_at("I1", "500")])
    ready.drain()
    fake_extractor.results = [result(receipt(total="600.00", subtotal="593.10", tax="33.57", tax_included=True))]
    ready.send("全部分", quoted="500")
    out = ready.send("改 #1 金額 593.10")
    assert "仍待確認" in out and out.count("⚠ 待確認") == 1
    eid = ready.rows("SELECT expense_id, needs_review FROM expenses")[0]
    assert eid["needs_review"] == 1
    assert ready.rows("SELECT expense_id FROM images WHERE message_id='500'")[0][0] == eid["expense_id"]


# ---- 明細尾端餘額、口語路由 ----

def test_details_has_balance_summary(ready):
    ready.send("晚餐 120 全部分")
    out = ready.send("明細")
    assert out.splitlines()[-1].startswith("💰 目前餘額｜MYR：Remus +90.00、")


@pytest.mark.parametrize("text", ["那現在誰要給誰多少錢？", "所以是馬克要給我錢還是我要給馬克錢？有做分賬嗎？"])
def test_live_sentences_route_to_settle(ready, fake_extractor, text):
    ready.send("晚餐 120 全部分")
    fake_extractor.text_results = [intent("settle")]
    assert "👉 阿明 → Remus 30.00" in ready.send(text)
    # LLM 判成 query 也改走結算
    fake_extractor.text_results = [intent("query", query="all")]
    assert "👉 阿明 → Remus 30.00" in ready.send(text)
    # LLM 不可用：規則備援看關鍵字
    fake_extractor.text_results = [__import__("app.extractor", fromlist=["x"]).ExtractorError("timeout")]
    assert "👉 阿明 → Remus 30.00" in ready.send(text)
    assert ready.rows("SELECT count(*) FROM expenses")[0][0] == 1


def test_settle_intent_twd_and_plain_query_still_details(ready, fake_extractor):
    ready.send("晚餐 100 我跟阿明分")
    ready.send("匯率 7", user=ADMIN)
    fake_extractor.text_results = [intent("settle", settle_currency="TWD"), intent("query", query="all")]
    assert "匯率 1 MYR = 7 TWD" in ready.send("用台幣算誰欠誰")
    assert ready.send("看一下所有帳").startswith("📋 全部明細")


def test_edit_intent_only_replies_format(ready, fake_extractor):
    ready.send("晚餐 120 全部分")
    v = version(ready)
    fake_extractor.text_results = [intent("edit", amount="150")]
    assert "修改格式：改 #12 金額" in ready.send("剛剛那筆晚餐打錯了，應該是 150")
    assert version(ready) == v and ready.rows("SELECT amount_minor FROM expenses")[0][0] == 12000
