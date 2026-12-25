"""FX-03 換匯收據要管理員確認才生效：成員傳的不進 fx_quotes（結算看不到），管理員按〔確認這張〕才存。
結算金額手算：MYR 100 兩人分；兆豐賣出 8.515 → 每人 425.75；收據 10,000 ÷ 1,180 → 每人 423.73；
轉帳湊整數元 → 426、424。"""

from __future__ import annotations

import json

import pytest

from app import currency, group_conf
from app import fx_receipt as fr
from app.commands.settle_fx import fx_quotes_cmd
from app.context import Ctx
from app.worker.events import postback_command

from .conftest import ADMIN, GROUP
from .test_flex import buttons, valid
from .test_fx_rates import board
from .test_fx_receipt import fxr, send_receipt
from .test_multi_currency_b import add, flex_on, gs, last_result, put_quote, snap, tap

WAIT = "⏳ 還沒生效，要管理員按〔確認這張〕才會用來結算"
MEGA, RECEIPT = "👉 阿明 → Remus 426.00", "👉 阿明 → Remus 424.00"
ALREADY, NOT_FOUND = "這張已經確認過了", "找不到這張換匯收據，請重新引用照片 @我 匯率"
USD_ONLY = {"rates": [{"currKey": "USD|1", "cash": {"bid": "31.2", "ask": "31.87"}, "update": "20261221093000"}]}


@pytest.fixture
def ready(bot, fake_fx):
    """真的旅程記號（按鈕帶 tr）、兆豐查得到、一筆 MYR 100 兩人分。"""
    bot.setup_roster()
    bot.n = 100
    fake_fx.body = board()
    bot.send("晚餐 100 我跟阿明分")
    return bot


def quotes(bot) -> list[tuple]:
    return [tuple(r) for r in bot.rows("SELECT source_message_id, cur1, cur1_minor, cur2, cur2_minor, paid_code, "
                                       "excluded, merchant, created_by, source_event_id FROM fx_quotes ORDER BY quote_id")]


def audits(bot) -> list:
    return bot.rows("SELECT by_user, after_json, expense_id FROM audit_log WHERE action='fx_receipt'")


def button(bot) -> str:
    """最後一則回覆的卡片只有〔確認這張〕一顆 → 它的 data。"""
    (msg,) = bot.line.replies[-1]["messages"]
    valid(msg)
    (b,) = buttons(msg)
    assert b["action"]["label"] == "確認這張" and len(b["action"]["data"]) <= 300
    return b["action"]["data"]


def pending(bot, fake_extractor, mid="700", user="Uuser1", **kw) -> str:
    """成員傳一張 → 回按鈕 data。"""
    out = send_receipt(bot, fake_extractor, mid, fxr(**kw), user=user)
    assert WAIT in out
    return button(bot)


def version(bot) -> int:
    return bot.rows("SELECT ledger_version FROM groups WHERE group_id=?", (GROUP,))[0][0]


def test_member_receipt_waits(ready, fake_extractor, settings):
    before, v = ready.send("結算"), version(ready)
    assert MEGA in before
    out = send_receipt(ready, fake_extractor, "700", fxr(rate="8.20", direction="TWD_per_MYR"))
    assert out.startswith("💱 換匯收據：付 TWD 10,000.00 → 收 MYR 1,180.00｜Max Money")
    assert "實際匯率 1 MYR = 8.47458 TWD" in out and "差超過 2%" in out and out.endswith(WAIT)
    for word in ("平均", "當結算匯率", "經美金", "用不到"):
        assert word not in out
    eid = f"C{ready.n}"
    assert button(ready) == f"cmd=fx_ok&e={eid}&tr={ready.tr}"
    r = last_result(ready)
    assert r["stored"] is False and "fx_button" not in r
    assert "差超過 2%" in r["fx_pending"].pop("warning") and r["fx_pending"].pop("fee") is None
    assert r["fx_pending"] == {"message_id": "700", "cur1": "MYR", "cur1_minor": 118000, "cur2": "TWD",
                               "cur2_minor": 1000000, "paid": "TWD", "merchant": "Max Money", "by": "Uuser1"}
    assert quotes(ready) == [] and audits(ready) == [] and version(ready) == v
    assert ready.send("結算") == before                                     # 金額、來源都不變
    assert snap(ready, settings)["merged"]["rates"][0]["source"] != "receipts"
    for cmd in ("匯率 平均", "匯率 清單"):
        assert ready.send(cmd) == fr.NONE_YET
    assert "成員傳的要管理員按〔確認這張〕才算" in fr.NONE_YET


def test_admin_confirms_then_settle_uses_it(ready, fake_extractor, settings, monkeypatch):
    data = pending(ready, fake_extractor)
    eid = data.split("&e=")[1].split("&")[0]
    v = version(ready)
    flex_on(ready, monkeypatch)
    out = tap(ready, data, user=ADMIN)
    assert out.startswith("✅ 已確認｜💱 換匯收據：付 TWD 10,000.00 → 收 MYR 1,180.00｜Max Money") and WAIT not in out
    assert "要用這個當結算匯率，管理員請按下面的按鈕" in out
    assert [b["action"]["data"] for b in buttons(ready.line.replies[-1]["messages"][0])] == \
        [f"cmd=fx_set&c=MYR&b=TWD&n=500&d=59&tr={ready.tr}"]
    assert quotes(ready) == [("700", "MYR", 118000, "TWD", 1000000, "TWD", 0, "Max Money", "Uuser1", eid)]
    (a,) = audits(ready)
    after = json.loads(a["after_json"])
    assert a["by_user"] == ADMIN and a["expense_id"] is None
    assert (after["event_id"], after["by"], after["cur2_minor"]) == (eid, "Uuser1", 1000000)
    assert version(ready) == v + 1
    monkeypatch.undo()
    out = ready.send("結算")
    assert "換匯收據加權平均（1 張）1 MYR = 8.47458 TWD" in out and RECEIPT in out
    body = snap(ready, settings)                                            # 網頁帳本照常、操作紀錄沒有多出怪字
    assert body["merged"]["rates"][0]["source"] == "receipts"
    assert "fx_receipt" not in json.dumps(body, ensure_ascii=False)


def test_member_press_refused(ready, fake_extractor):
    data = pending(ready, fake_extractor)
    for user in ("Uuser1", "Uming"):                                        # 傳的人自己、別的成員
        assert tap(ready, data, user=user) == "只有管理員可以確認換匯收據"
    assert "登記" in tap(ready, data, user="Ustranger")
    assert quotes(ready) == [] and audits(ready) == []


def test_co_admin_can_confirm_and_submits_directly(ready, fake_extractor):
    data = pending(ready, fake_extractor)
    with ready.db() as conn:
        conn.execute("UPDATE group_settings SET co_admin_user_ids=? WHERE group_id=?", (json.dumps(["Uming"]), GROUP))
    assert tap(ready, data, user="Uming").startswith("✅ 已確認")
    assert len(quotes(ready)) == 1 and audits(ready)[0]["by_user"] == "Uming"
    assert WAIT not in send_receipt(ready, fake_extractor, "701", fxr(), user="Uming")
    assert len(quotes(ready)) == 2


@pytest.mark.parametrize("before,after,waits", [(["Uming"], [], True), ([], ["Uming"], False)])
def test_admin_list_changed_while_reading(ready, fake_extractor, monkeypatch, before, after, waits):
    """讀圖的幾秒內共同管理員被拿掉／加上 → 照存檔當下的名單。"""
    def co_admins(users):
        with ready.db() as conn:
            conn.execute("UPDATE group_settings SET co_admin_user_ids=? WHERE group_id=?", (json.dumps(users), GROUP))
            conn.commit()
    co_admins(before)
    real = fake_extractor.extract_fx

    async def slow(*a, **kw):
        co_admins(after)
        return await real(*a, **kw)
    monkeypatch.setattr(fake_extractor, "extract_fx", slow)
    out = send_receipt(ready, fake_extractor, "700", fxr(), user="Uming")
    assert (WAIT in out) is waits and len(quotes(ready)) == (0 if waits else 1)


def test_admin_receipt_takes_effect_directly(ready, fake_extractor):
    out = send_receipt(ready, fake_extractor, "700", fxr(), user=ADMIN)
    assert WAIT not in out and "已確認" not in out and "管理員請按下面的按鈕" in out
    r = last_result(ready)
    assert r["stored"] is True and "fx_pending" not in r and r["fx_button"]["c"] == "MYR"
    assert quotes(ready)[0][8] == ADMIN and RECEIPT in ready.send("結算")


def test_press_twice_counts_once(ready, fake_extractor):
    data = pending(ready, fake_extractor)
    tap(ready, data, user=ADMIN)
    v = version(ready)
    assert tap(ready, data, user=ADMIN) == ALREADY
    assert len(quotes(ready)) == 1 and len(audits(ready)) == 1 and version(ready) == v


def test_each_receipt_confirmed_separately(ready, fake_extractor):
    first = pending(ready, fake_extractor)
    second = pending(ready, fake_extractor, "701", user="Uming", fa="5000", ta="600")
    assert "加權平均" in (out := tap(ready, second, user=ADMIN)) and "張收據加權平均" not in out
    assert "加權平均（1 張）" in (avg := ready.send("匯率 平均")) and "1 MYR = 8.33333 TWD" in avg
    assert "目前 2 張收據加權平均：1 MYR = 8.42697 TWD" in tap(ready, first, user=ADMIN)   # 15,000 ÷ 1,780
    assert [q[0] for q in quotes(ready)] == ["701", "700"]


def test_same_photo_sent_twice_by_members_counts_once(ready, fake_extractor):
    first = pending(ready, fake_extractor)
    fake_extractor.fx_results = [fxr()]
    assert WAIT in ready.send("匯率", user="Uming", quoted="700")
    second = button(ready)
    assert first != second and tap(ready, second, user=ADMIN).startswith("✅ 已確認")
    assert tap(ready, first, user=ADMIN) == ALREADY and len(quotes(ready)) == 1
    fake_extractor.fx_results = [fxr()]                                     # 已確認後成員又引用：照存的那筆回
    out = ready.send("匯率", quoted="700")
    assert "這張之前已經算過" in out and WAIT not in out


def test_admin_requotes_same_photo_then_old_button(ready, fake_extractor):
    data = pending(ready, fake_extractor)
    fake_extractor.fx_results = [fxr()]
    out = ready.send("匯率", user=ADMIN, quoted="700")
    assert WAIT not in out and "已經算過" not in out and len(quotes(ready)) == 1
    assert tap(ready, data, user=ADMIN) == ALREADY
    assert len(quotes(ready)) == 1 and audits(ready) == []


def test_later_excluded_copy_is_not_called_confirmed(ready, fake_extractor):
    data = pending(ready, fake_extractor)
    fake_extractor.fx_results = [fxr(ta="118.00")]                          # 同一張重傳、讀成差 10 倍 → 存成不列入
    ready.send("匯率", quoted="700")
    assert [q[6] for q in quotes(ready)] == [1]
    out = tap(ready, data, user=ADMIN)
    assert "不會用來結算" in out and "已經確認" not in out and audits(ready) == []


def test_excluded_and_printed_only_unchanged(ready, fake_extractor):
    out = send_receipt(ready, fake_extractor, "700", fxr(ta="118.00"))       # 差 10 倍
    assert "跟兆豐牌價差很多" in out and WAIT not in out and [q[6] for q in quotes(ready)] == [1]
    assert last_result(ready)["stored"] is True and "fx_pending" not in last_result(ready)
    out = send_receipt(ready, fake_extractor, "701", fxr(fa=None, ta=None, rate="8.47", direction="from_per_to"))
    assert "不列入加權平均" in out and WAIT not in out and len(quotes(ready)) == 1
    assert last_result(ready)["fx_button"]["c"] == "MYR" and "fx_pending" not in last_result(ready)


def test_other_groups_event_not_written(ready, fake_extractor):
    data = pending(ready, fake_extractor)
    with ready.db() as conn:                                                # 那個事件其實是別群的
        group_conf.ensure_group(conn, "Cother")
        conn.execute("UPDATE event_jobs SET group_id='Cother' WHERE result_json LIKE '%fx_pending%'")
        conn.commit()
    assert tap(ready, data, user=ADMIN) == NOT_FOUND
    assert quotes(ready) == [] and audits(ready) == []


def test_old_trip_button_not_written(ready, fake_extractor):
    data = pending(ready, fake_extractor)
    bare = data.split("&tr=")[0]
    for old in (bare, bare + "&tr=zzzzzz"):
        assert tap(ready, old, user=ADMIN) == group_conf.STALE_BUTTON
    assert quotes(ready) == [] and audits(ready) == []


@pytest.mark.parametrize("stored", [None, "[]", "{}", '{"fx_pending": null}', '{"fx_pending": {"cur1": "MYR"}}',
                                    '{"fx_pending": {"message_id": "700", "cur1": "TWD", "cur1_minor": 1, "cur2": "MYR", '
                                    '"cur2_minor": 1, "paid": null, "merchant": null, "by": "U"}}'])
def test_cleared_or_broken_event_not_written(ready, fake_extractor, stored):
    data = pending(ready, fake_extractor)
    with ready.db() as conn:                                                # None＝結束這趟清掉後的樣子
        conn.execute("UPDATE event_jobs SET result_json=? WHERE result_json LIKE '%fx_pending%'", (stored,))
        conn.commit()
    assert tap(ready, data, user=ADMIN) == NOT_FOUND
    assert tap(ready, f"cmd=fx_ok&e=NOPE&tr={ready.tr}", user=ADMIN) == NOT_FOUND
    assert quotes(ready) == [] and audits(ready) == []


def test_usd_bridge_only_after_confirm(ready, fake_extractor, fake_fx):
    """印度盧比（沒有兆豐牌價）：未確認 → 結算缺匯率；確認後 → 100 USD = 8,300 INR、美金 31.87 → 每人 1,593.50（轉帳 1,594）。"""
    with ready.db() as conn:
        conn.execute("UPDATE expenses SET status='deleted'")
        conn.commit()
    fake_fx.body = USD_ONLY
    ready.client.app_state.worker.fx._cache = None
    add(ready, "INR", 830000, "Remus", ["Remus", "阿明"])
    assert currency.no_mega("INR")
    data = pending(ready, fake_extractor, frm="USD", fa="100", to="INR", ta="8300")
    assert "經美金" not in ready.line.texts()[-1]
    out = ready.send("結算")
    assert "INR 還沒有匯率" in out and "1,593.50" not in out
    out = tap(ready, data, user=ADMIN)
    assert "結算會用這張經美金換算成 TWD" in out
    assert "👉 阿明 → Remus 1,594.00" in ready.send("結算")


def test_postback_format():
    def parse(data):
        return postback_command({"postback": {"data": data}})
    eid = "01HF7YAT31T2B4SJ9Z5E3Q8KXN"
    assert parse(f"cmd=fx_ok&e={eid}&tr=abc123") == ("fx_ok", None, {"e": eid, "tr": "abc123"})
    for bad in ("cmd=fx_ok", "cmd=fx_ok&e=", "cmd=fx_ok&e=a%20b", "cmd=fx_ok&e=x'--", "cmd=fx_ok&e=x%0A",
                "cmd=fx_ok&e=" + "A" * 65):
        assert parse(bad) is None, bad


def test_sender_can_delete_after_confirm(ready, fake_extractor):
    tap(ready, pending(ready, fake_extractor, user="Uming"), user=ADMIN)
    assert "只有送出這張收據的人或管理員" in ready.send("匯率 刪 1")
    assert "已刪除換匯收據 1" in ready.send("匯率 刪 1", user="Uming")
    assert quotes(ready) == [] and MEGA in ready.send("結算")


def test_deleted_receipt_not_revived_by_old_buttons(ready, fake_extractor):
    first = pending(ready, fake_extractor)
    fake_extractor.fx_results = [fxr()]
    ready.send("匯率", user="Uming", quoted="700")                           # 同一張照片的第二顆按鈕
    second, other = button(ready), pending(ready, fake_extractor, "701")
    tap(ready, first, user=ADMIN)
    assert "已刪除換匯收據" in ready.send("匯率 刪 1", user=ADMIN)
    for data in (first, second):
        assert tap(ready, data, user=ADMIN) == NOT_FOUND
    assert quotes(ready) == [] and MEGA in ready.send("結算")
    assert tap(ready, other, user=ADMIN).startswith("✅ 已確認")               # 別張照片的不受影響
    again = pending(ready, fake_extractor)                                  # 刪掉後重新引用：可以再確認
    assert tap(ready, again, user=ADMIN).startswith("✅ 已確認") and len(quotes(ready)) == 2


def test_confirmed_card_keeps_warning_and_fee(ready, fake_extractor):
    out = send_receipt(ready, fake_extractor, "700", fxr(rate="8.20", direction="TWD_per_MYR", fee="30"))
    assert "差超過 2%" in out and "含手續費 30" in out
    out = tap(ready, button(ready), user=ADMIN)
    assert "差超過 2%" in out and "含手續費 30" in out


def test_existing_receipts_keep_working(ready, settings):
    put_quote(ready, "MYR", 118000, "TWD", 1000000)                         # 上線前成員傳的：已在 fx_quotes
    out = ready.send("結算")
    assert "換匯收據加權平均（1 張）" in out and RECEIPT in out
    with ready.db() as conn:
        r = fx_quotes_cmd(conn, gs(ready, settings), Ctx(GROUP, "x", "Uuser1", ""), "平均", "")
    assert r.result["fx_button"]["c"] == "MYR"
