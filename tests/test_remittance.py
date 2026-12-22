"""RI-01 匯款資訊（remittance-info §8）：誰看得到誰的收款帳號、存檔、入口、刪除、不外洩、網頁行為。

名單（ready）：Remus(Uuser1) 阿明(Uming) 小王(Uwang) 阿傑(Ujie)；群組結算幣別 TWD。小寫的 Uadmin 是還沒登記的管理員。
"""

from __future__ import annotations

import dataclasses
import io
import json
import logging
import shutil
import subprocess
import zipfile

import pytest

from app import card_samples, deletion, flex, remit, report
from app.db import MIGRATIONS, connect, migrate, utc_iso
from app.extractor.parse import parse_text_intent

from .conftest import ADMIN, GROUP, cmd_event, image_at, intent, post_events, text_event
from .test_flex import texts
from .test_joint_settle import _run_steps, _v21_db
from .test_liff_repay import (STATIC, items, last_messages, lunch, make_app, page, post, ready, repay_uris,  # noqa: F401
                              settings as _settings, settle_card, token, verifier)
from .test_multi_currency_b import _walk, add, set_group, store_quotes

NODE = pytest.mark.skipif(shutil.which("node") is None, reason="沒有 node")
BANK, ACCOUNT = "國泰世華 013", "1234-5678-9012"
HINT = "群組裡要轉錢給你的人看得到。帳本刪除時會一起刪掉。"
settings = _settings


def save(bot, settings, bank=BANK, account=ACCOUNT, user="Uming", t=None, **extra):
    return bot.client.post("/liff/api/remit", json={"t": t or token(settings), "idToken": f"tok-{user}", "bank": bank,
                                                    "account": account, **extra})


def fill(bot, name: str, bank: str | None = BANK, account: str | None = ACCOUNT) -> None:
    with bot.db() as c:
        c.execute("UPDATE members SET remit_bank=?, remit_account=? WHERE nickname=?", (bank, account, name))


def stored(bot, name: str) -> tuple:
    return tuple(bot.rows("SELECT remit_bank, remit_account FROM members WHERE nickname=?", (name,))[0])


def sql(bot, text: str, *args) -> None:
    with bot.db() as c:
        c.execute(text, args)


def together(bot, *names: str) -> None:
    ids = sorted(bot.member_id(n) for n in names)
    for i in ids:
        sql(bot, "UPDATE members SET settle_group=? WHERE member_id=?", ids[0], i)


def mine_page(bot, settings, user="Uuser1"):
    return bot.client.post("/liff/api/repay", json={"t": token(settings), "idToken": f"tok-{user}", "mine": True})


def pay(bot, settings, user="Uuser1") -> dict | None:
    (it,) = page(bot, settings, user)["items"]
    return it.get("pay")


# ---- 資料庫 ----

def test_v23_to_v24_keeps_members_and_ledger(tmp_path):
    old = _v21_db(tmp_path / "old.db")
    _run_steps(old, 23, 21)
    tables = ("groups", "members", "expenses", "expense_shares", "audit_log", "event_jobs")
    with connect(old) as c:
        before = {t: [tuple(r) for r in c.execute(f"SELECT * FROM {t}")] for t in tables}
    assert before["members"]
    assert migrate(old) == 24 == len(MIGRATIONS)
    with connect(old) as c:
        after = {t: [tuple(r) for r in c.execute(f"SELECT * FROM {t}")] for t in tables}
    assert after.pop("members") == [r + (None, None) for r in before.pop("members")] and after == before


# ---- 誰看得到 ----

def test_payer_sees_others_do_not_get_the_field(ready, settings):  # noqa: F811
    lunch(ready)
    fill(ready, "阿明")
    fill(ready, "小王", "別家", "999888777")
    assert pay(ready, settings) == {"accounts": [{"who": "阿明", "bank": BANK, "account": ACCOUNT}], "note": ""}
    for user in ("Uming", "Ujie", ADMIN):                      # 收款方、無關的人、管理員：連欄位都沒有
        data = page(ready, settings, user)
        assert all("pay" not in i for i in data.get("items", []))
        if user != "Uming":                                     # 阿明只看得到自己的那塊
            assert ACCOUNT not in json.dumps(data, ensure_ascii=False)
        assert "999888777" not in json.dumps(data, ensure_ascii=False)
    assert {i["say"] for i in page(ready, settings, ADMIN)["items"]} == \
        {"Remus已經把錢轉給阿明了", "小王已經把錢轉給阿明了"}      # 管理員照舊能代為登記
    assert "mine" not in page(ready, settings, ADMIN)           # 還沒登記的管理員沒有「我的收款帳號」


def test_registered_admin_sees_only_own_transfers_account(ready, settings):  # noqa: F811
    """管理員自己也是成員：自己要付的那筆看得到，替別人登記的那筆看不到。"""
    ready.send("我是 老大", user=ADMIN)
    add(ready, "TWD", 60000, "阿明", ["老大", "小王"])
    fill(ready, "阿明")
    got = {i["from"]: "pay" in i for i in page(ready, settings, ADMIN)["items"]}
    assert got == {"你": True, "小王": False}


def test_unit_partner_sees_and_both_payees_listed(ready, settings):  # noqa: F811
    together(ready, "Remus", "小王")
    together(ready, "阿明", "阿傑")
    add(ready, "TWD", 90000, "阿明", ["Remus"])
    fill(ready, "阿明")
    for user in ("Uuser1", "Uwang"):                            # 同一個付款單位的兩個人都看得到；只有一位填
        assert pay(ready, settings, user) == {"accounts": [{"who": "阿明", "bank": BANK, "account": ACCOUNT}], "note": ""}
    fill(ready, "阿傑", None, "mei-0912")
    got = pay(ready, settings)
    assert [(a["who"], a["bank"], a["account"]) for a in got["accounts"]] == \
        [("阿明", BANK, ACCOUNT), ("阿傑", "", "mei-0912")] and got["note"] == "轉給其中一位就好"
    for user in ("Uming", "Ujie"):
        assert pay(ready, settings, user) is None
    fill(ready, "阿明", None, None)
    fill(ready, "阿傑", None, None)
    assert pay(ready, settings) == {"accounts": [], "note": "阿明、阿傑都還沒填收款帳號，請他們其中一位打開這一頁填寫"}


def test_caretaker_of_payer_sees_caretaker_of_payee_does_not(ready, settings):  # noqa: F811
    ready.add_virtual("奶奶", caretaker="小王")
    ready.add_virtual("小宇", caretaker="阿傑")
    add(ready, "TWD", 60000, "小宇", ["奶奶"])
    fill(ready, "阿傑")
    assert pay(ready, settings, "Uwang") == \
        {"accounts": [{"who": "阿傑的帳號（小宇由阿傑負責）", "bank": BANK, "account": ACCOUNT}], "note": ""}
    assert pay(ready, settings, "Ujie") is None                 # 收款方的負責人
    assert pay(ready, settings, ADMIN) is None
    fill(ready, "阿傑", None, None)
    assert pay(ready, settings, "Uwang")["note"] == "阿傑還沒填收款帳號，請他打開這一頁填寫（小宇由阿傑負責）"


def test_on_both_sides_gets_no_field(ready, settings):  # noqa: F811
    """付錢的奶奶由收錢的阿明負責：阿明兩邊都是，不回欄位（帳號本來就是他自己的）。"""
    ready.add_virtual("奶奶", caretaker="阿明")
    add(ready, "TWD", 60000, "阿明", ["奶奶"])
    fill(ready, "阿明")
    assert pay(ready, settings, "Uming") is None


def test_can_see_needs_active_and_registered(ready):  # noqa: F811
    me, payee = ready.member_id("Remus"), ready.member_id("阿明")
    for cols, expect in (("active=1", True), ("active=0", False), ("active=1, registered=0", False)):
        sql(ready, f"UPDATE members SET {cols} WHERE member_id=?", me)
        with ready.db() as c:
            assert remit.can_see(remit.rows_of(c, GROUP), me, (me,), (payee,)) is expect


def test_payee_without_valid_caretaker(ready, settings):  # noqa: F811
    ready.add_virtual("奶奶", caretaker="小王")
    add(ready, "TWD", 60000, "奶奶", ["Remus"])
    fill(ready, "小王")
    sql(ready, "UPDATE members SET active=0 WHERE nickname='小王'")      # 負責人不再有效
    got = pay(ready, settings)
    assert got["accounts"] == [] and got["note"].startswith("奶奶現在沒有人負責，沒有收款帳號")


def test_own_ward_is_not_told_to_fill(ready, settings):  # noqa: F811
    """你欠你負責的奶奶：不叫自己去填、也不把這塊移到最上面。"""
    ready.add_virtual("奶奶", caretaker="Remus")
    add(ready, "TWD", 60000, "奶奶", ["Remus"])
    data = page(ready, settings)
    assert data["items"][0]["pay"] == {"accounts": [], "note": "奶奶由你負責，收款帳號就是你自己的"}
    assert "top" not in data["mine"]


def test_ward_in_same_unit_lists_caretaker_once(ready, settings):  # noqa: F811
    ready.add_virtual("奶奶", caretaker="阿明")
    sql(ready, "UPDATE members SET settle_joint=1 WHERE nickname='奶奶'")
    add(ready, "TWD", 60000, "奶奶", ["Remus"])
    fill(ready, "阿明")
    assert [a["who"] for a in pay(ready, settings)["accounts"]] == ["阿明"]


def test_inactive_payee_still_shown(ready, settings):  # noqa: F811
    lunch(ready)
    sql(ready, "UPDATE members SET active=0 WHERE nickname='阿明'")
    assert pay(ready, settings)["note"] == "阿明沒有填收款帳號，請直接問他"
    fill(ready, "阿明")
    assert pay(ready, settings)["accounts"][0]["account"] == ACCOUNT


def test_inactive_payer_sees_nothing_even_as_admin(ready, settings):  # noqa: F811
    lunch(ready)
    fill(ready, "阿明")
    sql(ready, "UPDATE members SET active=0 WHERE nickname='Remus'")
    assert post(ready, settings).status_code == 403              # 停用、沒填過：照舊
    fill(ready, "Remus", None, "me-1")
    data = page(ready, settings)
    assert data == {"status": "mine", "mine": {"bank": "", "account": "me-1", "edit": False}}
    set_group(ready, co_admin_user_ids='["Uuser1"]')                  # 停用的人剛好是共同管理員：能代登記，看不到帳號
    data = page(ready, settings)
    assert data["status"] == "list" and all("pay" not in i for i in data["items"]) and not data["mine"]["edit"]
    assert ACCOUNT not in json.dumps(data, ensure_ascii=False)


def test_wait_returns_no_accounts(ready, settings):  # noqa: F811
    add(ready, "MYR", 90000, "阿明", ["阿明", "Remus", "小王"])
    store_quotes(ready, {"MYR": ("6.74", "8.5")})
    fill(ready, "阿明")
    data = page(ready, settings)
    assert data["status"] == "wait" and data["mine"] == {"bank": "", "account": "", "edit": True}
    assert ACCOUNT not in json.dumps(data, ensure_ascii=False)
    fill(ready, "阿明", None, None)
    assert page(ready, settings, "Uming")["mine"]["top"] == "填你的收款帳號，要轉錢給你的人才知道轉到哪"


def test_mine_block_top_only_when_receiving_and_empty(ready, settings):  # noqa: F811
    lunch(ready)
    assert page(ready, settings, "Uming")["mine"] == \
        {"bank": "", "account": "", "edit": True, "top": "填你的收款帳號，Remus、小王才知道轉到哪"}
    assert "top" not in page(ready, settings)["mine"]            # 要付錢的人
    assert page(ready, settings, "Ujie")["mine"] == {"bank": "", "account": "", "edit": True}      # none 也有
    fill(ready, "阿明")
    assert page(ready, settings, "Uming")["mine"] == {"bank": BANK, "account": ACCOUNT, "edit": True}


def test_mine_only_page(ready, settings):  # noqa: F811
    lunch(ready)
    fill(ready, "阿明")
    assert mine_page(ready, settings).json() == {"status": "mine", "mine": {"bank": "", "account": "", "edit": True}}
    for user in (ADMIN, "Unew"):
        r = mine_page(ready, settings, user)
        assert r.status_code == 403 and "你還不是這個群組已登記的旅伴" in r.json()["error"]
    r = ready.client.post("/liff/api/repay", json={"t": "x" * 20, "idToken": "tok-Uuser1", "mine": True})
    assert r.status_code == 403 and "@我 收款帳號" in r.json()["error"]


# ---- 存檔 ----

def test_save_update_clear_only_self(ready, settings):  # noqa: F811
    r = save(ready, settings, member_id=ready.member_id("小王"), user_id="Uwang", m=3)
    assert r.status_code == 200 and r.json()["mine"] == {"bank": BANK, "account": ACCOUNT, "edit": True}
    assert r.headers["cache-control"] == "no-store"
    assert stored(ready, "阿明") == (BANK, ACCOUNT)
    assert all(stored(ready, n) == (None, None) for n in ("Remus", "小王", "阿傑"))
    save(ready, settings, "", "mei-0912")
    assert stored(ready, "阿明") == (None, "mei-0912")
    assert save(ready, settings, "  ", "").json()["mine"]["account"] == ""
    assert stored(ready, "阿明") == (None, None)


@pytest.mark.parametrize("bank,account,why", [
    (BANK, "", "請填帳號"), (BANK, " \u200b ", "請填帳號"), ("銀" * 31, "1", "銀行或付款方式最多 30 個字"),
    ("", "1" * 61, "帳號最多 60 個字"), (13, "1", "格式不對"), ("", 123456, "格式不對"), (None, None, "格式不對"),
    ("", ["1"], "格式不對")])
def test_save_rejects_and_keeps_old(ready, settings, bank, account, why):  # noqa: F811
    fill(ready, "阿明", "舊", "old-1")
    r = save(ready, settings, bank, account)
    assert r.status_code == 400 and why in r.json()["error"]
    assert stored(ready, "阿明") == ("舊", "old-1")


def test_save_missing_fields_is_not_clear(ready, settings):  # noqa: F811
    fill(ready, "阿明")
    r = ready.client.post("/liff/api/remit", json={"t": token(settings), "idToken": "tok-Uming"})
    assert r.status_code == 400 and stored(ready, "阿明") == (BANK, ACCOUNT)


def test_save_cleans_to_single_line(ready, settings):  # noqa: F811
    r = ready.client.post("/liff/api/remit", content=json.dumps(
        {"t": token(settings), "idToken": "tok-Uming", "bank": "\u202e國泰\u2066\n013\x00 ", "account": "\ufeff 12\u200b34\r\n56\ud800\x7f\t"}))
    assert r.status_code == 200 and stored(ready, "阿明") == ("國泰 013", "1234  56")
    assert save(ready, settings, "銀" * 30, "1" * 60).status_code == 200      # 剛好上限


def test_save_auth(ready, settings):  # noqa: F811
    assert save(ready, settings, user="nobody").status_code == 401
    assert save(ready, settings, t=token(settings, "form")).status_code == 403
    for user in ("Unew", ADMIN):
        assert save(ready, settings, user=user).status_code == 403
    sql(ready, "UPDATE members SET registered=0, active=0 WHERE nickname='阿明'")      # 上一趟的人
    assert save(ready, settings).status_code == 403 and save(ready, settings, "", "").status_code == 403
    set_group(ready, enabled=0)
    assert save(ready, settings, user="Uwang").status_code == 403
    assert not ready.rows("SELECT 1 FROM members WHERE remit_account IS NOT NULL")


def test_save_404_liff_off(client):
    assert client.post("/liff/api/remit", json={"t": "x", "idToken": "y"}).status_code == 404


def test_inactive_can_only_clear(ready, settings):  # noqa: F811
    fill(ready, "阿明")
    sql(ready, "UPDATE members SET active=0 WHERE nickname='阿明'")
    r = save(ready, settings, "", "new")
    assert r.status_code == 400 and "停用" in r.json()["error"] and stored(ready, "阿明") == (BANK, ACCOUNT)
    r = save(ready, settings, "", "")
    assert r.status_code == 200 and r.json()["mine"] == {"bank": "", "account": "", "edit": False}
    assert stored(ready, "阿明") == (None, None)
    assert mine_page(ready, settings, "Uming").status_code == 403


def test_save_logs_no_content(ready, settings, caplog):  # noqa: F811
    with caplog.at_level(logging.DEBUG):
        save(ready, settings)
        save(ready, settings, "", "")
        save(ready, settings, BANK, ACCOUNT * 9)
    assert "收款帳號已更新" in caplog.text and "收款帳號已清除" in caplog.text
    assert not any(x in caplog.text for x in (ACCOUNT, BANK, "Uming"))


# ---- 不外洩：存進去的走一遍 ----

def test_stored_account_never_leaves_the_page(ready, settings, fake_extractor, caplog):  # noqa: F811
    bank, account = "祕密銀行甲乙丙", "SECRET-7788-XYZ"
    caplog.set_level(logging.DEBUG)
    for user in ("Uming", "Uuser1"):
        assert save(ready, settings, bank, account, user).status_code == 200
    ready.add_virtual("奶奶", caretaker="阿明")
    lunch(ready)
    out = []
    fake_extractor.text_results = [intent("chat"), intent(amount="120", description="晚餐"), spoken(account)]
    for text in ("結算", "結算 明細", "成員", "成員 阿明", "成員 奶奶", "明細", "設定", "選單", "收款帳號", "一起結算", "說明",
                 "我的別名有哪些", "晚餐 120 全部分", "我要填帳號"):
        out.append(ready.send(text))
    out.append(ready.send("阿明是誰"))
    assert len(fake_extractor.text_calls) >= 3
    r = ready.client.post("/liff/api/ledger", json={"t": token(settings, "ledger"), "idToken": "tok-Uuser1"})
    assert r.status_code == 200 and "阿明" in r.text
    link = report.make_link_token(settings, GROUP, ready.tr)
    web = ready.client.get(f"/liff/report/{link}/html")
    book = ready.client.get(f"/liff/report/{link}/xlsx")
    assert web.status_code == book.status_code == 200
    with zipfile.ZipFile(io.BytesIO(book.content)) as z:
        sheets = "".join(z.read(n).decode("utf-8", "ignore") for n in z.namelist())
    others = [ready.client.post(f"/liff/api/{api}", json={"t": token(settings, p), "idToken": "tok-Uming"}).text
              for api, p in (("form", "form"), ("join", "join"), ("family", "family"), ("setup", "setup"))]
    with ready.db() as c:
        tables = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'") if r[0] != "members"]
        rows = json.dumps([[tuple(r) for r in c.execute(f"SELECT * FROM {t}")] for t in tables], ensure_ascii=False,
                          default=str)
    learned = settings.learning_log.read_text(encoding="utf-8") if settings.learning_log.exists() else ""
    everything = {"聊天": json.dumps([out, ready.line.replies], ensure_ascii=False), "帳本": r.text, "報告": web.text,
                  "試算表": sheets, "其他網頁": "".join(others), "模型": repr(fake_extractor.text_calls),
                  "log": caplog.text, "資料表": rows, "學習紀錄": learned}
    for where, text in everything.items():
        assert bank not in text and account not in text, where


# ---- 指令 ----

PASTED = "012 銀行 9876543210"


def spoken(args: str | None) -> dict:
    """模型把口語對應到指令「收款帳號」，還把帳號塞進參數。"""
    return {**intent("command"), "commands": [{"name": "收款帳號", "args": args}]}


def leaked(bot, settings, caplog, fake_extractor, text=PASTED) -> list[str]:
    """貼上來的字在哪裡出現（事件原文照現有規則保留，不算）。"""
    with bot.db() as c:
        out = {t: json.dumps([tuple(r) for r in c.execute(f"SELECT * FROM {t}")], ensure_ascii=False, default=str)
               for t in ("pending_choices", "clarify_messages", "learned_phrases", "learned_messages", "audit_log", "members",
                         "expenses")}
        out["result"] = json.dumps([r[0] for r in c.execute("SELECT result_json FROM event_jobs")], ensure_ascii=False)
    out["log"], out["model"] = caplog.text, repr([fake_extractor.text_calls, fake_extractor.calls,
                                                   fake_extractor.followup_calls])
    out["reply"] = json.dumps(bot.line.replies, ensure_ascii=False)
    out["learning"] = settings.learning_log.read_text(encoding="utf-8") if settings.learning_log.exists() else ""
    return [k for k, v in out.items() if "9876543210" in v]


@pytest.mark.parametrize("word", ["收款帳號", "匯款帳號", "匯款資訊", "收款帳號？", " 匯款資訊 。"])
def test_command_card_flex_on(ready, settings, fake_extractor, word):  # noqa: F811
    ready.send(word, user="Unew")                                # 還沒登記的人也看得到
    (msg,) = last_messages(ready)
    assert flex.REMIT_PASTED not in texts(msg) and flex.REMIT_NOTE in texts(msg)
    (uri,) = repay_uris(msg)
    assert uri.endswith("&mine=1") and [n["label"] for n in _walk(msg) if n.get("type") == "uri"] == ["填我的收款帳號"]
    assert not fake_extractor.text_calls


@pytest.mark.parametrize("text", ["收款帳號 " + PASTED, "收款帳號" + PASTED, "匯款帳號：" + PASTED, "匯款資訊\n" + PASTED,
                                  "收款帳號 " + PASTED + " 全部分"])
def test_pasted_account_by_rule_only(ready, settings, fake_extractor, caplog, text):  # noqa: F811
    caplog.set_level(logging.DEBUG)
    assert ready.send(text).startswith("收款帳號請到網頁填，不要貼在群組\n🏦 填我的收款帳號：https://")
    assert leaked(ready, settings, caplog, fake_extractor) == [] and not fake_extractor.text_calls
    assert not ready.rows("SELECT 1 FROM expenses")


def test_pasted_while_a_question_is_open(ready, settings, fake_extractor, caplog):  # noqa: F811
    """機器人正在問他問題：引用那則（有沒有 @ 都一樣）貼帳號 → 小卡，題目還在、不進模型。"""
    caplog.set_level(logging.DEBUG)
    fake_extractor.text_results = [intent(clarify="金額是多少？")]
    ready.send("晚餐 全部分")
    asked = ready.line.sent_ids[-1][0]
    n = len(fake_extractor.text_calls)
    assert "不要貼在群組" in ready.send("收款帳號 " + PASTED, quoted=asked)
    ready.n += 1
    e = text_event(eid=f"Q{ready.n}", text="收款帳號 " + PASTED)
    e["message"]["quotedMessageId"] = asked
    before = len(ready.line.replies)
    post_events(ready.client, [e])
    ready.drain()
    assert len(ready.line.replies) == before + 1 and "不要貼在群組" in ready.line.texts()[-1]
    assert len(fake_extractor.text_calls) == n and ready.rows("SELECT 1 FROM clarify_messages")
    assert leaked(ready, settings, caplog, fake_extractor) == []


@pytest.mark.parametrize("at", [True, False])
def test_pasted_quoting_entry_card(ready, settings, fake_extractor, caplog, at):  # noqa: F811
    caplog.set_level(logging.DEBUG)
    ready.send("晚餐 120 全部分")
    card, n = ready.line.sent_ids[-1][0], len(fake_extractor.text_calls)
    ready.n += 1
    e = cmd_event(f"Q{ready.n}", "收款帳號 " + PASTED, quoted=card) if at else text_event(eid=f"Q{ready.n}", text="收款帳號 " + PASTED)
    e["message"]["quotedMessageId"] = card
    post_events(ready.client, [e])
    ready.drain()
    assert "不要貼在群組" in ready.line.texts()[-1] and len(fake_extractor.text_calls) == n
    assert leaked(ready, settings, caplog, fake_extractor) == []


def test_pasted_quoting_receipt_photo(ready, settings, fake_extractor, caplog):  # noqa: F811
    caplog.set_level(logging.DEBUG)
    post_events(ready.client, [image_at("I501", "501")])
    ready.drain()
    assert "不要貼在群組" in ready.send("收款帳號 " + PASTED, quoted="501")
    assert not fake_extractor.calls and leaked(ready, settings, caplog, fake_extractor) == []


def test_not_addressed_to_bot_stays_silent(ready):  # noqa: F811
    before = len(ready.line.replies)
    post_events(ready.client, [text_event(eid="S1", text="收款帳號 " + PASTED)])
    ready.drain()
    assert len(ready.line.replies) == before
    assert PASTED not in ready.rows("SELECT payload_json FROM event_jobs WHERE webhook_event_id='S1'")[0][0]


def test_command_before_open_choice(ready, fake_extractor, monkeypatch):  # noqa: F811
    from app.commands import router
    monkeypatch.setattr(router, "typed_choice", lambda *a: pytest.fail("先拿去當上一題的答案了"))
    monkeypatch.setattr(router, "defers", lambda *a: pytest.fail("先判斷要不要交給模型了"))
    assert "填我的收款帳號" in ready.send("收款帳號")


def test_command_liff_off(bot, fake_extractor):
    bot.setup_roster()
    for text in ("收款帳號", "收款帳號 " + PASTED):
        assert bot.send(text) == "目前沒有開網頁，不能填收款帳號"
    assert "收款帳號" not in bot.send("選單")
    assert not fake_extractor.text_calls


@pytest.mark.parametrize("user", ["Uuser1", "Unew"])
def test_model_maps_spoken_request_without_args(ready, fake_extractor, user):  # noqa: F811
    fake_extractor.text_results = [spoken("9876543210")]
    out = ready.send("我要填帳號", user=user)
    assert "🏦 填我的收款帳號" in out and "9876543210" not in out
    ti = parse_text_intent(spoken("9876543210"))
    assert ti.commands == [("收款帳號", None)]


def test_menu_button_flex_on(ready):  # noqa: F811
    ready.send("選單")
    (msg,) = last_messages(ready)
    acts = [n for n in _walk(msg) if n.get("type") == "postback"]
    assert {"type": "postback", "label": "🏦 收款帳號", "data": "cmd=remit", "displayText": "（收款帳號）"} in acts
    assert [len(r["contents"]) for r in msg["contents"]["body"]["contents"]] == [2] * 5
    for user in ("Uuser1", "Unew"):
        ready.press("cmd=remit", user=user)
        assert repay_uris(last_messages(ready)[0])[0].endswith("&mine=1")


# ---- 結算卡 ----

def hint_and_button(msg) -> tuple[bool, bool]:
    t = texts(msg)
    return flex.REMIT_HINT in t, flex.REPAY_LABEL in t


def test_settle_hint_follows_displayable_accounts(ready, settings):  # noqa: F811
    lunch(ready)
    assert flex.REPAY_LABEL == "匯款帳號・登記還款 ›" and flex.REMIT_HINT == "要收錢的人：按下面填收款帳號"
    card = settle_card(ready, settings)
    assert hint_and_button(card) == (True, True)
    foot = [t for t in texts(card) if t in (flex.REMIT_HINT, flex.REPAY_LABEL)]
    assert foot == [flex.REMIT_HINT, flex.REPAY_LABEL]            # 小字在按鈕上方
    fill(ready, "Remus")                                         # 付錢的人有沒有填不影響
    assert hint_and_button(settle_card(ready, settings))[0]
    fill(ready, "阿明")
    card = settle_card(ready, settings)
    assert hint_and_button(card) == (False, True) and ACCOUNT not in json.dumps(card, ensure_ascii=False)
    fill(ready, "阿明", None, None)
    together(ready, "阿明", "阿傑")
    fill(ready, "阿傑")                                          # 一起結算的其中一位有填就夠
    assert hint_and_button(settle_card(ready, settings)) == (False, True)


def test_settle_hint_uses_caretaker(ready, settings):  # noqa: F811
    ready.add_virtual("奶奶", caretaker="小王")
    add(ready, "TWD", 60000, "奶奶", ["Remus"])
    assert hint_and_button(settle_card(ready, settings))[0]
    fill(ready, "小王")
    assert not hint_and_button(settle_card(ready, settings))[0]


def test_settle_hint_when_only_one_payee_missing(ready, settings):  # noqa: F811
    add(ready, "TWD", 60000, "阿明", ["Remus"])
    add(ready, "TWD", 30000, "阿傑", ["小王"])
    fill(ready, "阿明")
    assert hint_and_button(settle_card(ready, settings))[0]
    fill(ready, "阿傑")
    assert not hint_and_button(settle_card(ready, settings))[0]


def test_settle_hint_never_without_button(ready, settings):  # noqa: F811
    lunch(ready)
    assert hint_and_button(settle_card(ready, settings, liff_id="")) == (False, False)
    assert hint_and_button(settle_card(ready, settings, "original"))[0] is False      # 沒有按鈕的一次性結算
    assert hint_and_button(settle_card(ready, settings, detail=True)) == (False, False)


def test_settle_hint_dropped_with_button_when_too_big(ready, settings, monkeypatch):  # noqa: F811
    lunch(ready)
    full = settle_card(ready, settings)
    monkeypatch.setattr(flex, "MAX_BUBBLE_BYTES", flex._size(full["contents"]) - 1)
    card = settle_card(ready, settings)
    assert card["type"] == "flex" and hint_and_button(card) == (False, False)


def test_remit_samples_fit():
    cases = card_samples.stress_cases()
    assert cases["remit"] is not None and cases["settle_fx"] is not None
    for name in ("settle_fx", "settle_joint", "settle_joint_full"):       # 最壞情況也放得下小字和按鈕
        assert hint_and_button(cases[name]) == (True, True), name


# ---- 刪除 ----

def test_end_trip_keeps_present_clears_gone(ready, settings):  # noqa: F811
    for n in ("Remus", "阿明", "小王"):
        fill(ready, n)
    sql(ready, "UPDATE members SET active=0 WHERE nickname IN ('阿明', '小王')")        # 停用、已離開
    with ready.db() as c:
        c.execute("BEGIN IMMEDIATE")
        deletion.end_trip(c, settings, GROUP, utc_iso(), "2027-06-01")
        c.execute("COMMIT")
    assert stored(ready, "Remus") == (BANK, ACCOUNT)
    assert stored(ready, "阿明") == stored(ready, "小王") == (None, None)
    assert mine_page(ready, settings).status_code == 403         # 還沒加入新旅程：開不了
    ready.send("我是 Remus")                                     # 下一趟再加入：不用重填
    assert mine_page(ready, settings).json()["mine"]["account"] == ACCOUNT


def test_leaving_keeps_until_wiped(ready, settings):  # noqa: F811
    fill(ready, "小王")
    post_events(ready.client, [{"type": "memberLeft", "webhookEventId": "L1", "timestamp": 1_700_000_000_000, "mode": "active",
                                "source": {"type": "group", "groupId": GROUP},
                                "left": {"members": [{"type": "user", "userId": "Uwang"}]}}])
    ready.drain()
    assert ready.rows("SELECT active FROM members WHERE nickname='小王'")[0][0] == 0
    assert stored(ready, "小王") == (BANK, ACCOUNT)
    db = ready.client.app_state.db
    assert deletion.delete_group(settings, db, GROUP, "manual") is not None
    assert ready.rows("SELECT COUNT(*) FROM members")[0][0] == 0


# ---- 網頁 ----

def run(data, steps=(), **opt) -> dict:
    p = subprocess.run(["node", str(STATIC.parents[2] / "tests" / "remit_page.js"), str(STATIC),
                        json.dumps({"data": data, "steps": list(steps), "remit": [], **opt})], capture_output=True, text=True)
    assert p.returncode == 0, p.stderr
    return json.loads(p.stdout)


def listing(*accounts, note="", mine=None) -> dict:
    data = items(2)
    data["items"][0]["pay"] = {"accounts": [{"who": w, "bank": b, "account": a} for w, b, a in accounts], "note": note}
    return {**data, "mine": mine or {"bank": "", "account": "", "edit": True}}


def ok(bank=BANK, account=ACCOUNT, edit=True) -> dict:
    return {"status": 200, "body": {"ok": True, "mine": {"bank": bank, "account": account, "edit": edit}}}


@NODE
def test_page_copy_does_not_pick():
    r = run(listing(("阿明", BANK, ACCOUNT), ("小美", "", "mei-0912"), note="轉給其中一位就好"),
            [["click", "複製帳號"], ["click", "複製帳號"], ["pick", 0, "info"], ["click", "複製帳號"], ["pick", 0, "say"], ["pick", 1, "say"]])
    first, one, two, picked, again, off, other = r["steps"]
    assert first["title"] == "匯款與還款" and first["copyInLabel"] is False
    assert "阿明・" + BANK in first["slips"] and "小美" in first["slips"] and "轉給其中一位就好" in first["slips"]
    assert r["clip"] == ["123456789012", "mei-0912", "123456789012"]      # 只有數字和連字號 → 只留數字；其他照原樣
    assert one["picked"] == two["picked"] == [False, False]
    assert one["slips"].count("已複製 ✓") == two["slips"].count("已複製 ✓") == 1       # 只有最後複製的那顆
    assert picked["picked"] == again["picked"] == [True, False]            # 上半、下半都能勾；複製不改
    assert off["picked"] == [False, False] and other["picked"] == [False, True]


@NODE
@pytest.mark.parametrize("account,copied", [("1234 5678-9", "123456789"), ("- -", "- -"), ("0912-345-678 王", "0912-345-678 王"),
                                            ("００12", "００12")])
def test_page_copy_text(account, copied):
    assert run(listing(("阿明", "", account)), [["click", "複製帳號"]])["clip"] == [copied]


@NODE
def test_page_copy_fallbacks():
    r = run(listing(("阿明", BANK, ACCOUNT)), [["click", "複製帳號"]], clipboard="none")
    assert r["clip"] == ["123456789012"] and "已複製 ✓" in r["steps"][1]["slips"]
    r = run(listing(("阿明", BANK, ACCOUNT)), [["click", "複製帳號"]], clipboard="dead")
    assert r["clip"] == [] and "請長按帳號複製" in r["steps"][1]["slips"]


@NODE
def test_page_missing_note_and_no_field():
    note = "阿明還沒填收款帳號，請他打開這一頁填寫"
    r = run(listing(note=note))
    assert note in r["steps"][0]["slips"] and "複製帳號" not in r["steps"][0]["slips"]


@NODE
def test_page_form_survives_picking_and_failures():
    steps = [["click", "填寫"], ["type", 0, BANK], ["type", 1, ACCOUNT], ["pick", 0, "say"], ["click", "儲存"], ["click", "儲存"],
             ["click", "儲存"], ["click", "儲存"]]
    r = run(listing(("阿明", "", "1")), steps, remit=["down", {"status": 401, "body": {"error": "x"}},
                                                     {"status": 400, "body": {"error": "帳號最多 60 個字"}}, ok()])
    s = r["steps"]
    assert s[0]["end"] == ["我的收款帳號", "填寫", HINT] and s[0]["top"] is None
    assert "填你的收款帳號" in s[1]["end"] and "清除帳號" not in s[1]["end"] and "取消" in s[1]["end"]
    assert s[4]["picked"] == [True, False] and s[4]["inputs"] == [BANK, ACCOUNT]          # 勾選不會重畫表單
    for i, why in ((5, "沒存成功，請再試一次"), (6, "請關掉網頁重新開啟"), (7, "帳號最多 60 個字")):
        assert why in s[i]["end"] and s[i]["inputs"] == [BANK, ACCOUNT] and s[i]["off"] == []
    assert s[8]["end"] == ["✓ 已儲存", "我的收款帳號", f"{BANK}・{ACCOUNT}", "修改", HINT] and s[8]["picked"] == [True, False]
    assert r["saves"][-1] == {"t": "tok", "idToken": "id", "bank": BANK, "account": ACCOUNT} and not r["sent"]
    assert r["opened"] == {"t": "tok", "idToken": "id"}


@NODE
def test_page_buttons_off_while_saving():
    r = run(listing(), [["click", "填寫"], ["type", 1, "1"], ["hold"], ["click", "儲存"], ["click", "儲存"], ["release"]], remit=[ok("", "1")])
    assert {"儲存", "取消", "input"} <= set(r["steps"][4]["off"]) and len(r["saves"]) == 1
    assert "✓ 已儲存" in r["steps"][-1]["end"]


@NODE
def test_page_receiving_and_empty_goes_on_top():
    top = "填你的收款帳號，小王才知道轉到哪"
    r = run({**items(1), "mine": {"bank": "", "account": "", "edit": True, "top": top}},
            [["type", 1, "1"], ["click", "儲存"]], remit=[ok("", "1")])
    s = r["steps"]
    assert s[0]["top"] == [top, HINT, "銀行或付款方式", "帳號", "儲存"] and s[0]["end"] is None and s[0]["bar"]
    assert s[2]["top"] == ["✓ 已儲存", "我的收款帳號", "1", "修改", HINT]


@NODE
def test_page_mine_only_first_fill_edit_and_clear():
    r = run({"status": "mine", "mine": {"bank": "", "account": "", "edit": True}},
            [["type", 0, BANK], ["type", 1, ACCOUNT], ["click", "儲存"], ["click", "修改"], ["type", 1, "x"], ["click", "取消"],
             ["click", "修改"], ["click", "清除帳號"], ["type", 0, "y"], ["click", "清除帳號"], ["click", "確定清除？再按一次"]],
            search="?t=tok&mine=1", remit=[ok(), ok("", "")])
    s = r["steps"]
    assert r["opened"] == {"t": "tok", "idToken": "id", "mine": True}
    assert s[0]["title"] == "我的收款帳號" and s[0]["close"] and not s[0]["bar"] and s[0]["slips"] is None and s[0]["msg"] is None
    assert s[0]["top"] == ["填你的收款帳號", HINT, "銀行或付款方式", "帳號", "儲存"]
    assert s[3]["top"] == ["✓ 已儲存", BANK, ACCOUNT, HINT, "修改"]
    assert "修改收款帳號" in s[4]["top"] and s[4]["inputs"] == [BANK, ACCOUNT] and {"取消", "清除帳號"} <= set(s[4]["top"])
    assert s[6]["top"] == [BANK, ACCOUNT, HINT, "修改"] and s[7]["inputs"] == [BANK, ACCOUNT]      # 取消＝不存
    assert "確定清除？再按一次" in s[8]["top"] and "清除帳號" in s[9]["top"]                       # 又去打字 → 重新確認
    assert len(r["saves"]) == 2 and (r["saves"][1]["bank"], r["saves"][1]["account"]) == ("", "")
    assert s[11]["top"][0] == "✓ 已清除" and s[11]["inputs"] == ["", ""]


@NODE
def test_page_inactive_only_clear():
    r = run({"status": "mine", "mine": {"bank": BANK, "account": ACCOUNT, "edit": False}},
            [["click", "清除帳號"], ["click", "確定清除？再按一次"]], remit=[ok("", "", False)])
    s = r["steps"]
    assert s[0]["title"] == "我的收款帳號" and "清除帳號" in s[0]["top"] and s[0]["inputs"] == []
    assert not {"修改", "填寫", "儲存"} & set(s[0]["top"])
    assert s[2]["top"] == ["✓ 已清除", "你目前已停用，不能填收款帳號。"] and s[2]["inputs"] == []


@NODE
@pytest.mark.parametrize("status", ["wait", "none"])
def test_page_mine_block_in_wait_and_none(status):
    r = run({"status": status, "hint": "", "title": "t", "text": "x", "mine": {"bank": "", "account": "1", "edit": True}})
    assert r["steps"][0]["msg"] == ["t", "x"] and r["steps"][0]["end"] == ["我的收款帳號", "1", "修改", HINT]
    r = run({"status": status, "hint": "", "title": "t", "text": "x"})                # 還沒登記的管理員：沒有這塊
    assert r["steps"][0]["end"] is None


@NODE
def test_page_login_submit_unchanged():
    r = run(listing(("阿明", "", "1")), [["pick", 0, "say"], ["click", "登記這筆還款"]])
    assert r["sent"] == ["T0"]


def test_page_script_rules():
    js = (STATIC / "repay.js").read_text(encoding="utf-8")
    assert not any(w in js for w in ("innerHTML", "insertAdjacent", "confirm(", "console."))
    for f in ("repay.js", "ledger.js"):
        assert "轉完錢了" not in (STATIC / f).read_text(encoding="utf-8")
