"""按鈕選擇題（pending_choices）、打字回答、多日期清單、各種結果卡片、到期刪除。"""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import pytest

from app import flex
from app.extractor import parse_result
from app.extractor.base import ExtractorError
from app.worker import postback_command

from .conftest import ADMIN, GROUP, image_at, intent, post_events, receipt, result
from .test_flex import buttons, postback_event, texts, valid
from .test_fx_receipt import fxr

ITEMS = [{"date": "2023-11-13", "merchant": "全家", "amount": "102"},
         {"date": "2023-11-13", "merchant": "7-ELEVEN", "amount": "35"},
         {"date": "2023-11-12", "merchant": "樂家康", "amount": "96"},
         {"date": "2023-11-12", "merchant": "娜塔亞", "amount": "65"}]


@pytest.fixture
def settings(settings):
    return dataclasses.replace(settings, settle_flex=True)


@pytest.fixture
def ready(bot):
    bot.setup_roster()
    bot.n = 100
    return bot


def list_receipt(currency="TWD", items=ITEMS, **kw):
    return receipt(total=None, currency=currency, line_items=items, **kw)


def send_image(bot, fake_extractor, res, mid="500", user="Uuser1", text="全部分"):
    post_events(bot.client, [image_at("I" + mid, mid, user=user)])
    bot.drain()
    fake_extractor.results = [res]
    return bot.send(text, user=user, quoted=mid)


def tap(bot, data, user="Uuser1") -> str:
    bot.n += 1
    post_events(bot.client, [postback_event(f"P{bot.n}", data, user=user)])
    bot.drain()
    return bot.line.texts()[-1]


def choice_buttons(fake_line):
    msg = fake_line.replies[-1]["messages"][0]
    valid(msg)
    return {b["action"]["label"]: b["action"]["data"] for b in buttons(msg)}


def expenses(bot):
    return [dict(r) for r in bot.rows(
        "SELECT seq_no, amount_minor, currency, occurred_on, description, merchant, payer_member_id, status "
        "FROM expenses ORDER BY seq_no")]


# ---- 多筆清單圖片 ----

def test_list_image_asks_merge_or_split_without_reasking_payer(ready, fake_line, fake_extractor):
    # 沒寫字才略過模型的疑問出清單卡；有寫字（「全部分」）時疑問可能是分法 → 先問（IS-04 Codex r1）
    out = send_image(ready, fake_extractor, result(list_receipt(), needs_clarification=True,
                                                   reason="要合併還是分開？誰付的？"), text="")
    assert out.startswith("🧾 這張圖有 4 筆消費")
    assert "付款人：Remus" in out and "分攤：全部 4 人" in out          # 已知的不再問
    bs = choice_buttons(fake_line)
    assert list(bs) == ["合併成一筆 TWD 298.00", "分開記 4 筆", "取消"]
    assert all(d.startswith("cmd=choice&id=") for d in bs.values())
    assert expenses(ready) == []
    assert ready.rows("SELECT kind, state FROM pending_choices")[0][:] == ("list", "open")


def test_list_merge_uses_latest_date_and_merchants(ready, fake_line, fake_extractor):
    send_image(ready, fake_extractor, result(list_receipt()))
    merge = choice_buttons(fake_line)["合併成一筆 TWD 298.00"]
    out = tap(ready, merge)
    (e,) = expenses(ready)
    assert (e["amount_minor"], e["currency"], e["occurred_on"]) == (29800, "TWD", "2023-11-13")
    assert e["description"] == "全家、7-ELEVEN、樂家康、娜塔亞 11/12–11/13"
    assert "記帳：#1 TWD 298.00" in out
    assert ready.rows("SELECT expense_id FROM images WHERE message_id='500'")[0][0] is not None
    assert tap(ready, merge) == "這題已經處理過了"                     # 冪等
    assert len(expenses(ready)) == 1


def test_list_split_each_item_own_date(ready, fake_line, fake_extractor):
    send_image(ready, fake_extractor, result(list_receipt()))
    tap(ready, choice_buttons(fake_line)["分開記 4 筆"])
    rows = expenses(ready)
    assert [(r["amount_minor"], r["occurred_on"], r["merchant"]) for r in rows] == [
        (10200, "2023-11-13", "全家"), (3500, "2023-11-13", "7-ELEVEN"),
        (9600, "2023-11-12", "樂家康"), (6500, "2023-11-12", "娜塔亞")]
    msg = fake_line.replies[-1]["messages"][0]
    valid(msg)
    assert len(msg["contents"]["contents"]) == 4                       # 一筆一張卡


def test_typed_answer_resolves_choice_not_description(ready, fake_extractor):
    send_image(ready, fake_extractor, result(list_receipt()))
    out = ready.send("合併 全部分")
    (e,) = expenses(ready)
    assert "合併" not in (e["description"] or "") and e["amount_minor"] == 29800
    assert "記帳：#1" in out


def test_cancel_by_button_and_by_text(ready, fake_line, fake_extractor):
    send_image(ready, fake_extractor, result(list_receipt()))
    assert tap(ready, choice_buttons(fake_line)["取消"]) == "好，已取消，沒有記帳"
    send_image(ready, fake_extractor, result(list_receipt()), mid="501")
    assert ready.send("取消") == "好，已取消，沒有記帳"
    assert expenses(ready) == []


def test_only_creator_or_admin_may_choose(ready, fake_line, fake_extractor):
    send_image(ready, fake_extractor, result(list_receipt()))
    merge = choice_buttons(fake_line)["合併成一筆 TWD 298.00"]
    assert tap(ready, merge, user="Uming") == "只有發問的人或管理員可以選"
    assert expenses(ready) == []
    tap(ready, merge, user=ADMIN)
    assert len(expenses(ready)) == 1


def test_expired_choice(ready, fake_line, fake_extractor):
    send_image(ready, fake_extractor, result(list_receipt()))
    merge = choice_buttons(fake_line)["合併成一筆 TWD 298.00"]
    with ready.db() as conn:
        conn.execute("UPDATE pending_choices SET expires_at='2000-01-01T00:00:00.000Z'")
        conn.commit()
    assert tap(ready, merge) == "這題已過期，請重新傳一次"
    assert tap(ready, "cmd=choice&id=nosuchtoken&opt=merge") == "找不到這個問題（可能已過期），請重新傳一次"
    assert expenses(ready) == []


def test_list_without_dates_uses_today_and_says_so(ready, fake_line, fake_extractor):
    items = [dict(x, date=None) for x in ITEMS[:2]] + [dict(ITEMS[2], date=None, merchant="Other")]
    send_image(ready, fake_extractor, result(list_receipt(items=items)))
    tap(ready, choice_buttons(fake_line)["合併成一筆 TWD 233.00"])
    assert "日期用今天（清單上沒讀到日期）" in texts(fake_line.replies[-1]) and expenses(ready)[0]["occurred_on"] == "2023-11-15"


def test_list_unknown_currency_asks_currency_next(ready, fake_line, fake_extractor):
    send_image(ready, fake_extractor, result(list_receipt(currency=None)))
    assert "合併成一筆 298.00" in choice_buttons(fake_line)
    tap(ready, choice_buttons(fake_line)["合併成一筆 298.00"])
    assert list(choice_buttons(fake_line)) == ["MYR 令吉", "TWD 台幣", "取消"]
    tap(ready, choice_buttons(fake_line)["TWD 台幣"])
    (e,) = expenses(ready)
    assert (e["currency"], e["amount_minor"]) == ("TWD", 29800)


def test_single_item_list_is_normal_receipt(ready, fake_extractor):
    send_image(ready, fake_extractor, result(receipt(total="10.00", line_items=ITEMS[:1])))
    assert len(expenses(ready)) == 1


# ---- 幣別 ----

def test_unknown_currency_buttons_and_typed(ready, fake_line, fake_extractor):
    out = send_image(ready, fake_extractor, result(receipt(currency=None)))
    assert out.startswith("💱 看不出幣別")
    tap(ready, choice_buttons(fake_line)["TWD 台幣"])
    assert expenses(ready)[0]["currency"] == "TWD"
    send_image(ready, fake_extractor, result(receipt(currency=None)), mid="501")
    ready.send("MYR")
    assert expenses(ready)[1]["currency"] == "MYR"


# ---- 成員 ----

def test_member_typo_buttons_rerun_command(ready, fake_line):
    out = ready.send("晚餐 120 阿名付 全部分")
    assert out.startswith("名單上沒有「阿名」")                  # VM-08：同一張新增卡，候選是〔是名單上的「阿明」〕
    bs = choice_buttons(fake_line)
    assert "是名單上的「阿明」" in bs and "取消" in bs and len(bs) <= 5
    tap(ready, bs["是名單上的「阿明」"])
    (e,) = expenses(ready)
    assert e["payer_member_id"] == ready.rows("SELECT member_id FROM members WHERE nickname='阿明'")[0][0]
    assert tap(ready, bs["是名單上的「阿明」"]) == "這題已經處理過了"


def test_member_typo_typed_name(ready):
    ready.send("晚餐 120 阿名付 全部分")
    ready.send("阿明")
    assert len(expenses(ready)) == 1


def test_member_unknown_without_candidates_gets_add_card(ready, fake_line):
    """VM-08：零候選不再只回文字，出新增卡（〔一起分〕〔只付錢〕〔取消〕）。"""
    out = ready.send("晚餐 120 Zorro付 全部分")
    assert out.startswith("名單上沒有「Zorro」")
    assert list(choice_buttons(fake_line)) == ["一起分（之後全部分也算Zorro）", "只付錢（之後指定Zorro才算）", "取消"]
    assert ready.rows("SELECT count(*) FROM pending_choices WHERE kind='member' AND state='open'")[0][0] == 1


# ---- 一般澄清 ----

def test_generic_clarification_has_cancel_and_example(ready, fake_line, fake_extractor):
    send_image(ready, fake_extractor, result(receipt(), needs_clarification=True, reason="看不出是哪一筆"))
    all_text = texts(fake_line.replies[-1])
    # 引用單張收據：收據分攤提問卡（IS-05）；沒有能記的選項 → 只有取消＋請他長按這張卡回覆
    assert "❓ 看不出是哪一筆" in all_text and any("請長按這則訊息回覆" in t for t in all_text)
    assert list(choice_buttons(fake_line)) == ["取消"]


def test_receipt_without_date_says_today(ready, fake_line, fake_extractor):
    send_image(ready, fake_extractor, result(receipt()))
    assert "日期用今天（收據上沒讀到日期）" in texts(fake_line.replies[-1])


# ---- 明細卡片 ----

def test_details_card_days_markers_and_pages(ready, fake_line, fake_extractor):
    ready.send("晚餐 120 全部分")
    ready.send("還款 阿明 給 Remus 10", user="Uming")
    send_image(ready, fake_extractor, result(receipt(total="600.00", subtotal="593.10", tax="33.57",
                                                     tax_included=True)))
    ready.send("明細")
    msg = fake_line.replies[-1]["messages"][0]
    valid(msg)
    all_text = " ".join(texts(msg))
    assert "📅 11/15" in all_text and "💸 #2 還款" in all_text and "⚠ #3" in all_text
    assert "合計：MYR 120.00（另有 1 筆待確認未計入）" in all_text
    assert not [b for b in buttons(msg) if "下一頁" in b["action"]["label"]]


def test_details_pagination_button(ready, fake_line):
    for i in range(flex.DETAIL_PAGE_ROWS + 2):
        ready.send(f"晚餐 {i + 1} 全部分")
    ready.send("明細")
    msg = fake_line.replies[-1]["messages"][0]
    valid(msg)
    (nxt,) = [b for b in buttons(msg) if "下一頁" in b["action"]["label"]]
    assert nxt["action"]["data"] == "cmd=details&arg=all&page=2"
    tap(ready, nxt["action"]["data"])
    msg = fake_line.replies[-1]["messages"][0]
    assert "第 2/2 頁" in " ".join(texts(msg)) and f"#{flex.DETAIL_PAGE_ROWS + 2} " in " ".join(texts(msg))


# ---- 其他結果卡片 ----

def test_result_cards(ready, fake_line):
    ready.send("晚餐 120 全部分")
    ready.send("改 #1 金額 100")
    msg = fake_line.replies[-1]["messages"][0]
    assert "✏️ 已修改" in texts(msg) and [b["action"]["data"] for b in buttons(msg)] == [f"cmd=delete&seq=1&tr={ready.tr}"]
    ready.send("還款 阿明 給 Remus 10", user="Uming")
    assert "💸 已登記還款" in texts(fake_line.replies[-1]["messages"][0])
    ready.send("刪 #1")
    assert fake_line.replies[-1]["messages"][0]["type"] == "flex"
    for cmd in ("成員", "名單確認"):
        ready.send(cmd, user=ADMIN)
        valid(fake_line.replies[-1]["messages"][0])
    assert ready.send("改 #9 金額 1") == "找不到 #9"                      # 錯誤訊息維持文字
    assert fake_line.replies[-1]["messages"][0]["type"] == "text"


def test_fx_receipt_card_set_rate_button_admin_only(ready, fake_line, fake_extractor):
    post_events(ready.client, [image_at("I700", "700")])
    ready.drain()
    fake_extractor.fx_results = [fxr()]
    ready.send("匯率", quoted="700")
    msg = fake_line.replies[-1]["messages"][0]
    valid(msg)
    (b,) = buttons(msg)
    assert b["action"]["data"] == f"cmd=fx_set&c=MYR&b=TWD&n=500&d=59&tr={ready.tr}"   # 新格式＋旅程記號（§5.7a）
    assert tap(ready, b["action"]["data"]) == "只有管理員可以設定匯率"
    assert ready.rows("SELECT COUNT(*) FROM fx_rates_set")[0][0] == 0
    tap(ready, b["action"]["data"], user=ADMIN)
    assert ready.rows("SELECT num, den FROM fx_rates_set WHERE code='MYR' AND base='TWD'")[0][:] == ("500", "59")
    assert ready.rows("SELECT fx_rate FROM groups")[0][0] is None          # 不再寫 groups.fx_rate（D11）


def test_old_fx_set_rate_button_means_myr_twd(ready):
    """舊卡的 cmd=fx_set&rate=… 一律當 (MYR, TWD)（§5.9），不套用「匯率 <數字>」的推斷。
    舊卡沒帶旅程記號 → 只在上線前就有的（legacy）群組有效（§5.7a）。"""
    assert tap(ready, "cmd=fx_set&rate=8.4746", user=ADMIN) == "這個按鈕已經停用了。打「@我 選單」看現在能做的事"
    with ready.db() as c:
        c.execute("UPDATE groups SET trip_ref='legacy'")
    assert "1 MYR = 8.4746 TWD" in tap(ready, "cmd=fx_set&rate=8.4746", user=ADMIN)
    assert ready.rows("SELECT code, base, num, den FROM fx_rates_set")[0][:] == ("MYR", "TWD", "8.4746", "1")


def test_chat_stays_text(ready, fake_line, fake_extractor):
    fake_extractor.text_results = [intent("chat")]
    ready.send("雲頂明天會下雨嗎")
    msg = fake_line.replies[-1]["messages"][0]
    assert msg["type"] == "text" and msg["text"] == "我只負責記帳，打「說明」看怎麼用"


def test_text_card_falls_back_when_too_big():
    assert flex.text_card("x\n" + "很長" * 20000) is None


# ---- 解析 ----

def test_postback_params_validated():
    def pb(data):
        return postback_command({"postback": {"data": data}})
    assert pb("cmd=choice&id=abcDEF12&opt=merge") == ("choice", None, {"id": "abcDEF12", "opt": "merge"})
    assert pb("cmd=choice&id=a&opt=merge") is None
    assert pb("cmd=choice&id=abcDEF12&opt=a;b") is None
    assert pb("cmd=details&arg=today&page=2") == ("details", None, {"arg": "today", "page": 2})
    assert pb("cmd=details&arg=drop table&page=2") is None
    assert pb("cmd=fx_set&rate=8.4746") == ("fx_set", None, {"rate": "8.4746"})
    assert pb("cmd=fx_set&rate=abc") is None


def test_line_items_parsing():
    r = parse_result(result(list_receipt()), 1)
    assert len(r.receipts[0].line_items) == 4 and r.receipts[0].line_items[0]["amount"] == "102"
    assert parse_result(result(receipt()), 1).receipts[0].line_items == []
    with pytest.raises(ExtractorError):
        parse_result(result(list_receipt(items=[{"date": "x", "merchant": None, "amount": "1"}])), 1)
    with pytest.raises(ExtractorError):
        parse_result(result(list_receipt(items=[{"date": None, "merchant": None, "amount": "-1"}])), 1)


# ---- 到期刪除（settlement-report §5.5：整群刪除取代「只刪圖片／原文」）----

def test_retention_before_and_after(ready, fake_line, fake_extractor):
    from .test_group_deletion import make_due, set_mode, tick
    settings = ready.client.app_state.settings
    send_image(ready, fake_extractor, result(receipt()))                     # 入帳圖片 500
    post_events(ready.client, [image_at("I501", "501")])                    # 未入帳圖片 501
    ready.drain()
    paths = {r[0]: Path(r[1]) for r in ready.rows("SELECT message_id, path FROM images")}
    backups = settings.data_dir / "backups"
    (backups / "img").mkdir(parents=True)
    (backups / "img" / "500.jpg").write_bytes(b"x")
    (backups / "ledger-1.db").write_bytes(b"db")
    set_mode(ready, "on")
    make_due(ready)
    with ready.db() as c:
        c.execute("UPDATE group_settings SET delete_announced_on='2027-03-02' WHERE group_id=?", (GROUP,))
    assert tick(ready)["deleted"] == []                                      # 還沒到（公告的是 3/2）
    assert paths["500"].exists() and (backups / "img" / "500.jpg").exists()

    with ready.db() as c:
        c.execute("UPDATE group_settings SET delete_announced_on=NULL WHERE group_id=?", (GROUP,))
    (d,) = tick(ready)["deleted"]
    assert (d["images"], d["files"], d["pending_files"]) == (2, 3, 0)        # 兩張收據＋一張備份圖
    assert not paths["500"].exists() and not paths["501"].exists()
    assert not (backups / "img" / "500.jpg").exists() and (backups / "ledger-1.db").exists()
    assert ready.rows("SELECT COUNT(*) FROM images")[0][0] == 0 and expenses(ready) == []
    assert ready.rows("SELECT COUNT(*) FROM event_jobs WHERE group_id=?", (GROUP,))[0][0] == 0
    assert tick(ready)["deleted"] == []                                      # 可重複執行
    n = len(fake_line.replies)                                               # 重送舊事件：群組已不在、不回覆
    post_events(ready.client, [image_at("I500", "500")])
    ready.drain()
    assert len(fake_line.replies) == n


def test_retention_unlink_failure_retried_next_day(ready, fake_extractor, monkeypatch):
    """刪檔失敗（權限）：資料照刪，檔案路徑記進 pending_file_deletes，下一小時重試。"""
    from .test_group_deletion import make_due, set_mode, tick
    settings = ready.client.app_state.settings
    send_image(ready, fake_extractor, result(receipt()))
    path = Path(ready.rows("SELECT path FROM images WHERE message_id='500'")[0][0])
    backups = settings.data_dir / "backups" / "img"
    backups.mkdir(parents=True)
    (backups / "500.jpg").write_bytes(b"x")
    real_unlink = Path.unlink

    def flaky(self, missing_ok=False):
        if self.name in (path.name, "500.jpg"):
            raise PermissionError("denied")
        return real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", flaky)
    set_mode(ready, "on")
    make_due(ready)
    (d,) = tick(ready)["deleted"]
    assert d["pending_files"] == 2 and expenses(ready) == []                 # 資料照刪
    assert path.exists() and (backups / "500.jpg").exists()
    monkeypatch.setattr(Path, "unlink", real_unlink)
    assert tick(ready)["files_retried"] == 2
    assert not path.exists() and not (backups / "500.jpg").exists()
    assert ready.rows("SELECT COUNT(*) FROM pending_file_deletes WHERE kind='file'")[0][0] == 0


def test_retention_missing_file_still_marked(ready, fake_extractor):
    """檔案本來就不在＝當作已刪（不會留待刪紀錄每小時卡著重試）。"""
    from .test_group_deletion import make_due, set_mode, tick
    send_image(ready, fake_extractor, result(receipt()))
    Path(ready.rows("SELECT path FROM images WHERE message_id='500'")[0][0]).unlink()
    set_mode(ready, "on")
    make_due(ready)
    (d,) = tick(ready)["deleted"]
    assert d["images"] == 1 and d["pending_files"] == 0
    assert ready.rows("SELECT COUNT(*) FROM pending_file_deletes WHERE kind='file'")[0][0] == 0


# ---- 版面：數字不截斷 ----

def _walk(node):
    from .test_flex import walk
    return list(walk(node))


def test_number_cells_fit_or_shrink():
    """所有像金額／百分比的文字：flex 0（靠內容寬）、會換行，或 shrink-to-fit；不可能被截成「…」。"""
    import re as _re
    import subprocess
    import sys
    out = subprocess.run([sys.executable, "scripts/flex_preview.py", "--stress"], capture_output=True, text=True,
                         check=True)
    cases = json.loads(out.stdout)
    assert len(cases) == 139                    # 逐項分結果卡 1 張（LI-02）＋「奶奶 分」先問是不是分的人 1 張（RD-02）＋收款帳號小卡 1 張（RI-01）＋多人一起付的提問卡〔📝 用網頁填〕1 張（MP-03）＋設定卡整理 6 張（ST-02：摘要卡三種、停用或刪除 2 張、沒報告連結的結束這趟）＋一起結算 10 張（JS-02）＋＋等確認的換匯收據卡 1 張（FX-03）＋結算卡〔固定匯率〕6 張（FX-02：完整／明細、8 人、12 人）＋成員卡、沒有人負責小卡、有家人朋友的名單卡 3 張（VM-05）＋幫家人或朋友加入 2 張（VM-04：新增卡、加入後的回覆）＋到期刪除 4 張（settlement-report §5.3–§5.7）＋ 34（含還款卡 4 張、沒 LIFF 的記帳卡 1 張）＋ 自我介紹 2 張 ＋ 8 人版 10 張 ＋ 12 人版 16 張（2026-12-17；群組設定卡的大版本改成 12 人；人多精簡卡＋記帳卡部分人平分／全部不同） ＋ 每人表最壞 3 張 ＋ 驗算摘要／多筆記帳 2 張 ＋ 群組設定 13 張（多幣別：更多國家、結算幣別、其他幣別） ＋ 指定金額分攤 2 張 ＋ 網頁帳本 2 張 ＋ 新朋友入群 9 張 ＋ 加入卡 6 張＋開始使用 2 張 ＋ 擁有者後台 1 張（2026-12-16）＋ 說明「怎麼用」卡 1 張（有說明網頁時）
    wide = next(c["message"] for c in cases if c["name"] == "settle_detail_wide")
    wide_texts = [n["text"] for n in _walk(wide) if n.get("type") == "text"]
    assert "付" in wide_texts and "還" in wide_texts and "收" in wide_texts
    for case in cases:
        valid(case["message"])
        for n in _walk(case["message"]):
            if n.get("type") != "text" or not _re.search(r"\d{3,}\.\d\d|\d+%$", n["text"]):
                continue
            assert n.get("flex") == 0 or n.get("wrap") or n.get("adjustMode") == "shrink-to-fit", \
                (case["name"], n["text"])
            if n.get("adjustMode") == "shrink-to-fit":   # 粗體＋縮字：LINE 量寬不算粗體 → 最後一個字被切掉
                assert not n.get("wrap") and "weight" not in n, (case["name"], n["text"])
        for b in buttons(case["message"]):
            assert len(b["action"]["label"]) <= 20


def test_big_merge_label_keeps_number(ready, fake_line, fake_extractor):
    items = [dict(x, amount="99999.99") for x in ITEMS]
    send_image(ready, fake_extractor, result(list_receipt(items=items)))
    (label,) = [k for k in choice_buttons(fake_line) if k.startswith("合併")]
    assert label.endswith("TWD 399,999.96") and len(label) <= 20
    from app.entries import Ask  # noqa: F401  (長標籤改短：見 entries.ask_reply)
