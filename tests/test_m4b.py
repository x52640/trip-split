"""M4b：還款登記、結算明細（推演）。"""

from __future__ import annotations

import json

import pytest

from .conftest import ADMIN, intent


@pytest.fixture
def ready(bot):
    bot.setup_roster()           # A=Remus(Uuser1) B=阿明(Uming) C=小王(Uwang) D=阿傑(Ujie)
    bot.n = 100
    return bot


def four_person(bot):
    bot.send("晚餐 4000 全部分")                         # A
    bot.send("計程車 1200 我跟小王分", user="Uming")      # B：B+C
    bot.send("宵夜 800 全部分", user="Uwang")             # C
    bot.send("水果 400 全部分", user="Ujie")              # D


def test_four_person_example_and_repayment(ready):
    four_person(ready)
    out = ready.send("結算 原幣")
    assert out.splitlines()[:5] == ["💰 結算（MYR，4 筆）", "Remus +2,700.00", "阿明 −700.00", "阿傑 −900.00",
                                    "小王 −1,100.00"]
    assert "👉 小王 → Remus 1,100.00\n👉 阿傑 → Remus 900.00\n👉 阿明 → Remus 700.00" in out
    v = ready.rows("SELECT ledger_version FROM groups")[0][0]
    rep = ready.send("還款 小王 給 Remus 1100", user="Uwang")
    assert rep.startswith("✅ 已登記 💸 還款 #5") and "MYR 1,100.00｜小王 → Remus" in rep
    assert ready.rows("SELECT ledger_version FROM groups")[0][0] == v + 1
    (after,), = ready.rows("SELECT after_json FROM audit_log WHERE action='create' ORDER BY id DESC LIMIT 1")
    assert json.loads(after)["kind"] == "repayment"
    out = ready.send("結算 原幣")
    assert out.startswith("💰 結算（MYR，5 筆，含 1 筆還款）") and "小王" not in out.split("👉")[0]
    assert "👉 阿傑 → Remus 900.00\n👉 阿明 → Remus 700.00" in out and "小王 →" not in out


def test_settle_detail_numbers(ready):
    four_person(ready)
    ready.send("還款 小王 給 Remus 1100", user="Uwang")
    texts = ready.line.replies[-1]["messages"]
    out = ready.send("結算 明細")
    assert "Remus：#1 1,000.00 + #3 200.00 + #4 100.00 = 1,300.00" in out
    assert "阿明：#1 1,000.00 + #2 600.00 + #3 200.00 + #4 100.00 = 1,900.00" in out
    assert "Remus：#1 4,000.00；− 還款收到 #5 1,100.00｜合計 2,900.00" in out
    assert "小王：#3 800.00；還款付出 #5 1,100.00｜合計 1,900.00" in out
    assert "Remus：2,900.00 − 1,300.00 = +1,600.00" in out and "小王：1,900.00 − 1,900.00 = 0.00" in out
    assert "④ 驗算：加總 = 0.00 ✅" in out and "👉 阿傑 → Remus 900.00" in out
    assert texts                                                          # 上一則仍在
    ready.send("匯率 7", user=ADMIN)
    assert "匯率 1 MYR = 7 TWD（管理員設定），MYR 逐筆換算" in ready.send("結算 台幣 明細")


def test_repay_parsing(ready):
    assert "TWD 300.00｜Remus → 阿明" in ready.send("還款 我 給 阿明 300 TWD")
    assert "MYR 50.50｜Remus → 小王" in ready.send("還款 我 給 @Uwang RM 50.50")
    assert "MYR 1,234.00｜Remus → 阿明" in ready.send("還款 我給阿明 1,234")
    for bad in ("還款", "還款 我 給 阿明", "還款 我 阿明 300", "還款 我 給 阿明 300 RM TWD"):
        assert "還款格式" in ready.send(bad)
    assert "不同的人" in ready.send("還款 我 給 Remus 10")
    assert "找不到" in ready.send("還款 我 給 小李 10")
    assert "金額" in ready.send("還款 我 給 阿明 0")
    assert ready.rows("SELECT count(*) FROM expenses")[0][0] == 3


def test_repay_permissions(ready):
    assert "只有還錢的人、收錢的人或管理員" in ready.send("還款 小王 給 Remus 10", user="Ujie")
    assert "✅" in ready.send("還款 小王 給 Remus 10")                    # 收款人登記
    assert "✅" in ready.send("還款 小王 給 Remus 10", user=ADMIN)
    assert "請先登記" in ready.send("還款 小王 給 Remus 10", user="Ustranger")
    assert "只有建立者或管理員可以修改 #1" in ready.send("改 #1 金額 5", user="Uwang")


def test_edit_and_delete_repayment(ready):
    ready.send("還款 小王 給 Remus 100", user="Uwang")
    assert "MYR 80.00｜小王 → Remus" in ready.send("改 #1 金額 80", user="Uwang")
    assert "小王 → 阿明" in ready.send("改 #1 收款人 阿明", user="Uwang")
    assert "只有還錢的人、收錢的人或管理員" in ready.send("改 #1 付款人 阿傑", user="Uwang")
    assert "阿傑 → 阿明" in ready.send("改 #1 付款人 阿傑", user=ADMIN)
    assert "TWD 80.00" in ready.send("改 #1 幣別 TWD", user=ADMIN)
    assert "2027-01-12"[5:] in ready.send("改 #1 日期 2027-01-12", user=ADMIN)
    assert "是還款" in ready.send("改 #1 分 阿明 小王", user=ADMIN)
    assert "不同的人" in ready.send("改 #1 付款人 阿明", user=ADMIN)
    ready.send("晚餐 10 全部分")
    assert "不是還款" in ready.send("改 #2 收款人 阿明")
    assert "已刪除 #1" in ready.send("刪 #1", user=ADMIN)
    assert "含" not in ready.send("結算")


def test_details_marks_repayment_and_excludes_from_total(ready):
    ready.send("晚餐 120 全部分")
    ready.send("還款 阿明 給 Remus 30", user="Uming")
    out = ready.send("明細")
    assert "💸 還款 #2｜" in out and "MYR 30.00｜阿明 → Remus" in out
    assert "合計：MYR 120.00" in out
    assert "MYR：Remus +60.00" in out                                  # 餘額含還款


def test_repay_intent_plain_text_card(ready, fake_extractor, fake_line):
    """Flex 關閉：同一張確認卡改成純文字＋quick reply 按鈕；不叫使用者重打指令。"""
    fake_extractor.text_results = [intent("repay", amount="1557", payer="m1", participants=["m2"]),
                                   intent("repay", amount="999", participants=["m2"])]
    out = ready.send("我剛剛轉給阿明 1557 了")
    assert out.startswith("💸 登記還款？") and "Remus → 阿明｜MYR 1,557.00" in out and "請打" not in out
    msg = fake_line.replies[-1]["messages"][-1]
    labels = [i["action"]["label"] for i in msg["quickReply"]["items"]]
    assert labels == ["✅ 登記", "❌ 取消"]
    assert ready.rows("SELECT count(*) FROM expenses")[0][0] == 0
    assert "✅ 已登記 💸 還款 #1" in ready.send("登記")                 # 打字回答也行
    out = ready.send("我剛剛轉給阿明一些了")                              # 金額不在文字裡 → 不出卡、不猜
    assert out == "金額沒寫到，例：Remus給阿明 601"
    assert ready.rows("SELECT count(*) FROM expenses")[0][0] == 1


def test_settle_detail_intent(ready, fake_extractor):
    ready.send("晚餐 120 全部分")
    fake_extractor.text_results = [intent("settle", detail=True), intent("settle")]
    assert "① 每人應負擔" in ready.send("結算是怎麼算出來的")
    assert "① 每人應負擔" in ready.send("這個結果怎麼算的")               # 關鍵字補上 detail
