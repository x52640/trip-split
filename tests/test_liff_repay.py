"""JS-01 登記還款網頁（joint-settlement §5.5）：結算卡、網頁帳本〔匯款帳號・登記還款〕→ 勾選 → 送出「💸 登記還款：…」
→ 機器人四步檢查後登記。開頁列哪些、訊息簽章、擋重複、換匯沒固定、任意順序登記完剛好結清、三個入口、網頁行為。

名單（ready）：Remus(Uuser1) 阿明(Uming) 小王(Uwang) 阿傑(Ujie)；群組結算幣別 TWD。
"""

from __future__ import annotations

import dataclasses
import json
import random
import shutil
import subprocess
from pathlib import Path

import httpx
import pytest

from app import card_samples, commands, flex, ledger, liff
from app.commands import settle_fx
from app.context import Ctx
from app.fx_rates import FxClient
from app.line_client import LineClient
from app.main import create_app

from .conftest import ADMIN, GROUP, post_events, text_event
from .test_compact_cards import SIX, _fits
from .test_flex import texts
from .test_fx_usd_bridge import set_pair
from .test_liff import CHANNEL, LIFF_ID, FakeVerifier
from .test_multi_currency_b import _walk, add, set_group, store_quotes, tap

STATIC = Path(__file__).resolve().parent.parent / "app" / "static" / "liff"
NODE = pytest.mark.skipif(shutil.which("node") is None, reason="沒有 node")
LEDGER_ID = "2001234567-Ledger01"
TWELVE = SIX + tuple((f"Ub{i}", n) for i, n in enumerate(("阿七", "阿八", "阿九", "小十", "小美", "小安")))
USERS = {"Remus": "Uuser1", "阿明": "Uming", "小王": "Uwang", "阿傑": "Ujie"}


@pytest.fixture
def settings(settings, request):
    s = dataclasses.replace(settings, settle_flex="flex_on" in request.node.name, max_split=12,
                            expected_member_count=12 if "twelve" in request.node.name else settings.expected_member_count,
                            liff_ledger_id=LEDGER_ID, line_login_channel_id=CHANNEL)
    return s if "liff_off" in request.node.name else dataclasses.replace(s, liff_id=LIFF_ID)


@pytest.fixture
def verifier():
    v = FakeVerifier()
    v.users.update({f"tok-{u}": u for u in ("Unew", ADMIN, *(u for u, _ in TWELVE))})
    return v


@pytest.fixture
def make_app(settings, fake_line, fake_extractor, fake_fx, verifier):
    def _make():
        return create_app(settings, LineClient("test-token", transport=httpx.MockTransport(fake_line.handler)),
                          start_worker=False, extractor=fake_extractor,
                          fx=FxClient(transport=httpx.MockTransport(fake_fx.handler)), liff_verifier=verifier)
    return _make


@pytest.fixture
def ready(bot):
    bot.setup_roster()
    set_group(bot, settle_currency="TWD")
    bot.n = 100
    return bot


def token(settings, purpose="repay"):
    return liff.make_token(settings, GROUP, purpose=purpose)


def post(bot, settings, user="Uuser1", t=None):
    return bot.client.post("/liff/api/repay", json={"t": t or token(settings), "idToken": f"tok-{user}"})


def page(bot, settings, user="Uuser1") -> dict:
    r = post(bot, settings, user)
    assert r.status_code == 200, r.text
    return r.json()


def say(bot, text: str, user: str) -> str:
    """不 @ 的群組訊息（網頁以本人名義送出的那句）→ 這次回覆的文字（卡片取 altText 以外的全部字）。"""
    bot.n += 1
    before = len(bot.line.replies)
    post_events(bot.client, [text_event(eid=f"RP{bot.n}", text=text, user=user)])
    bot.drain()
    msgs = [m for r in bot.line.replies[before:] for m in r["messages"]]
    return "\n".join(m["text"] if m["type"] == "text" else "\n".join(texts(m)) for m in msgs)


def last_messages(bot) -> list[dict]:
    return bot.line.replies[-1]["messages"]


def repays(bot) -> list[tuple]:
    return [tuple(r) for r in bot.rows(
        "SELECT p.nickname, q.nickname, e.currency, e.amount_minor FROM expenses e "
        "JOIN expense_shares s USING(expense_id) JOIN members p ON p.member_id=e.payer_member_id "
        "JOIN members q ON q.member_id=s.member_id WHERE e.kind='repayment' AND e.status='active' ORDER BY e.seq_no")]


def lunch(bot):
    """阿明付 900 三人分 → 小王、Remus 各欠阿明 300。"""
    add(bot, "TWD", 90000, "阿明", ["阿明", "Remus", "小王"])


def settle_card(bot, settings, target=None, detail=False, **kw):
    ctx = Ctx(group_id=GROUP, event_id="x", user_id="Uuser1", text="結算", event_at="2027-01-09T00:00:00Z")
    with bot.db() as conn:
        from app import group_conf
        s = group_conf.apply(dataclasses.replace(settings, settle_flex=True, **kw),
                             group_conf.load(conn, GROUP, settings))
        return settle_fx.settle(conn, s, ctx, target, detail).messages[0]


def repay_uris(node) -> list[str]:
    return [n["uri"] for n in _walk(node) if n.get("type") == "uri" and "/repay?t=" in n.get("uri", "")]


# ---- 開頁 ----

def test_page_lists_only_my_transfers(ready, settings):
    lunch(ready)
    mine = page(ready, settings)
    assert (mine["status"], mine["hint"]) == ("list", "真的轉完錢，再回來勾選")
    (it,) = mine["items"]
    assert (it["from"], it["to"], it["currency"], it["amount"], it["say"]) == \
        ("你", "阿明", "TWD", "300.00", "我已經把錢轉給阿明了")
    got = page(ready, settings, "Uming")
    assert got["hint"] == "真的收到錢，再回來勾選"
    assert {(i["from"], i["to"], i["say"]) for i in got["items"]} == \
        {("Remus", "你", "我收到這筆錢了"), ("小王", "你", "我收到這筆錢了")}
    none = page(ready, settings, "Ujie")
    assert (none["status"], none["title"]) == ("none", "你沒有要登記的還款") and "items" not in none
    admin = page(ready, settings, ADMIN)                     # 管理員不是成員也能開，代兩邊登記
    assert {i["say"] for i in admin["items"]} == {"Remus已經把錢轉給阿明了", "小王已經把錢轉給阿明了"}
    for data in (mine, got, none, admin):
        assert not any(u in json.dumps(data) for u in USERS.values())


def test_page_caretaker_registers_for_virtual(ready, settings):
    ready.add_virtual("奶奶", caretaker="小王")
    add(ready, "TWD", 60000, "阿明", ["阿明", "奶奶"])
    assert page(ready, settings)["status"] == "none"
    (it,) = page(ready, settings, "Uwang")["items"]
    assert it["from"].startswith("奶奶") and it["say"] == "奶奶已經把錢轉給阿明了"
    assert "✅ 已登記：奶奶 還給 阿明 TWD 300.00" in say(ready, it["text"], "Uwang")
    assert repays(ready) == [("奶奶", "阿明", "TWD", 30000)]


def test_page_rejects_bad_token_stranger_and_disabled(ready, settings):
    lunch(ready)
    assert post(ready, settings, t=token(settings, "form")).status_code == 403
    assert post(ready, settings, "Unew").status_code == 403
    assert post(ready, settings, "nobody").status_code == 401
    set_group(ready, enabled=0)
    assert post(ready, settings).status_code == 403


def test_page_and_script_served(ready):
    r = ready.client.get("/liff/add/repay")
    assert r.status_code == 200 and f'data-liff-id="{LIFF_ID}"' in r.text and "{{" not in r.text
    assert ready.client.get("/liff/repay.js").status_code == 200
    js = (STATIC / "repay.js").read_text(encoding="utf-8")
    assert "innerHTML" not in js and "insertAdjacent" not in js


def test_routes_404_liff_off(client):
    assert client.get("/liff/add/repay").status_code == client.get("/liff/repay.js").status_code == 404
    assert client.post("/liff/api/repay", json={"t": "x", "idToken": "y"}).status_code == 404


# ---- 訊息：簽章、內容全部重驗 ----

def test_message_text_readable_then_code(ready, settings):
    lunch(ready)
    text = page(ready, settings)["items"][0]["text"]
    a, b = ready.member_id("Remus"), ready.member_id("阿明")
    assert text.startswith(f"💸 登記還款：Remus → 阿明 TWD 300.00｜登記碼 {a}-{b}-m-1-")


def test_any_edit_or_other_group_rejected(ready, settings):
    lunch(ready)
    good = page(ready, settings)["items"][0]["text"]
    a, b, c = (ready.member_id(n) for n in ("Remus", "阿明", "小王"))
    edits = [good.replace("300.00", "3.00"), good.replace("300.00", "200.00"), good.replace("TWD", "JPY"),
             good.replace(f"碼 {a}-{b}", f"碼 {c}-{b}"), good.replace(f"碼 {a}-{b}", f"碼 {b}-{a}"),
             good.replace("-m-", "-o-"), good.replace("-m-1-", "-m-0-"), good.replace("Remus →", "小王 →"),
             good[:-1] + ("A" if good[-1] != "A" else "B"), good.split("｜")[0], good + "x"]
    for text in edits:
        assert "這次沒有登記" in say(ready, text, "Uuser1"), text
    assert repays(ready) == []
    with pytest.raises(liff.FormatError):
        liff.parse_repay(settings, "Cother", good)
    assert liff.parse_repay(settings, GROUP, f" {good}\n").amount_minor == 30000


def signed(bot, settings, payer, payee, minor, cur="TWD", merged=True, seq=None, tr=None):
    """簽章正確、內容自訂的訊息：驗「簽章對也照現況重驗」。"""
    with bot.db() as conn:
        from app.commands.liff_family import page_trip
        tr = tr or page_trip(conn, GROUP)
        last = conn.execute("SELECT MAX(seq_no) FROM expenses").fetchone()[0] or 0
    a, b = bot.member_id(payer), bot.member_id(payee)
    e = liff.RepayEntry(a, b, cur, minor, merged, last if seq is None else seq, tr, liff.unit_code((a,), (b,)))
    return liff.format_repay(settings, GROUP, e, payer, payee)


def test_signed_message_still_rechecked(ready, settings):
    lunch(ready)
    s = lambda *a, **k: signed(ready, settings, *a, **k)                      # noqa: E731
    changed = "帳有變動，金額不一樣了"
    assert changed in say(ready, s("Remus", "阿明", 30100), "Uuser1")           # 超過欠的（台幣容許差不到 1 元）
    assert changed in say(ready, s("Remus", "小王", 30000), "Uuser1")           # 收方不用收
    assert changed in say(ready, s("阿傑", "阿明", 100), "Ujie")                # 付方不欠
    assert "已經過期" in say(ready, s("Remus", "Remus", 30000), "Uuser1")
    assert "已經過期" in say(ready, s("Remus", "阿明", 30000, tr="0" * 16), "Uuser1")
    assert "只有還錢的人" in say(ready, s("Remus", "阿明", 30000), "Uwang")      # 別人的訊息
    assert "這次沒有登記" in say(ready, s("Remus", "阿明", 30000), "Unew")        # 沒加入的人
    assert repays(ready) == []


def test_void_member_and_changed_settle_currency_rejected(ready, settings):
    lunch(ready)
    text = page(ready, settings)["items"][0]["text"]
    set_group(ready, settle_currency="JPY")
    assert "結算幣別改過了" in say(ready, text, "Uuser1")
    set_group(ready, settle_currency="TWD")
    with ready.db() as conn:
        conn.execute("UPDATE members SET registered=0 WHERE member_id=?", (ready.member_id("Remus"),))
    assert "已經過期" in say(ready, text, ADMIN)
    assert repays(ready) == []


def test_new_expense_after_open(ready, settings):
    lunch(ready)
    text = page(ready, settings)["items"][0]["text"]
    add(ready, "TWD", 20000, "Remus", ["阿明"])               # Remus 只剩欠 100
    out = say(ready, text, "Uuser1")
    assert "帳有變動，金額不一樣了" in out and repays(ready) == []
    assert last_messages(ready)[-1]["quickReply"]["items"][0]["action"]["data"] == "cmd=settle"


# ---- 登記、已登記過 ----

def test_register_and_left_count(ready, settings):
    lunch(ready)
    first = page(ready, settings)["items"][0]["text"]
    second = page(ready, settings, "Uwang")["items"][0]["text"]
    out = say(ready, first, "Uuser1")
    assert "✅ 已登記：Remus 還給 阿明 TWD 300.00。還有 1 筆沒還" in out
    out = say(ready, second, "Uwang")
    assert "✅ 已登記：小王 還給 阿明 TWD 300.00\n🎉 全部結清了" in out
    assert repays(ready) == [("Remus", "阿明", "TWD", 30000), ("小王", "阿明", "TWD", 30000)]


def test_reply_card_flex_on(ready, settings):
    lunch(ready)
    out = say(ready, page(ready, settings)["items"][0]["text"], "Uuser1")
    assert "還有 1 筆沒還" in out and "💸 已登記還款" in out
    data = [n["data"] for n in _walk(last_messages(ready)) if n.get("type") == "postback"]
    assert "cmd=settle" in data and any(d.startswith("cmd=delete") or "del" in d for d in data)
    blocked = say(ready, "💸 登記還款：亂打", "Uuser1")
    assert "這次沒有登記" in blocked and "看最新結算" in blocked


def test_both_sides_register_once(ready, settings):
    lunch(ready)
    payer = page(ready, settings)["items"][0]["text"]
    payee = next(i["text"] for i in page(ready, settings, "Uming")["items"] if i["from"] == "Remus")
    add(ready, "TWD", 90000, "阿明", ["Remus"])                # 又欠更多：不能靠「欠款不夠」擋，要靠第 2 步
    assert "已登記" in say(ready, payer, "Uuser1")
    assert "已經登記過 #3" in say(ready, payee, "Uming")
    assert "已經登記過 #3" in say(ready, payer, "Uuser1")
    assert "只有還錢的人" in say(ready, payer, "Uwang")           # 先看權限：不相干的人看不到登記結果
    assert len(repays(ready)) == 1


def test_recorded_ignores_amount_and_old_repayments(ready, settings):
    lunch(ready)
    add(ready, "TWD", 1000, "Remus", ["阿明"], kind="repayment")          # 開頁前的還款不算
    text = page(ready, settings)["items"][0]["text"]
    add(ready, "TWD", 90000, "阿明", ["Remus"])
    add(ready, "JPY", 500, "Remus", ["阿明"], kind="repayment")             # 開頁後手動登記：合併不管幣別、金額
    set_pair(ready, "JPY", "TWD", "1", "5")
    assert "已經登記過 #4" in say(ready, text, "Uuser1")


def test_deleted_repayment_can_be_registered_again(ready, settings):
    lunch(ready)
    text = page(ready, settings)["items"][0]["text"]
    say(ready, text, "Uuser1")
    ready.send("刪 #2")
    assert repays(ready) == []
    assert "✅ 已登記" in say(ready, text, "Uuser1")            # 舊頁也行
    ready.send("刪 #3")
    again = page(ready, settings)["items"][0]["text"]
    assert "-m-3-" in again                                      # 最大編號含已刪除的
    assert "✅ 已登記" in say(ready, again, "Uuser1")


def test_original_two_currencies_same_pair(ready, settings):
    set_group(ready, settle_currency="original")
    add(ready, "TWD", 60000, "阿明", ["阿明", "Remus"])
    add(ready, "JPY", 2000, "阿明", ["阿明", "Remus"])
    items = page(ready, settings)["items"]
    assert [i["currency"] for i in items] == ["TWD", "JPY"] or [i["currency"] for i in items] == ["JPY", "TWD"]
    for i in items:
        assert "-o-" in i["text"] and "✅ 已登記" in say(ready, i["text"], "Uuser1")
    assert "已經登記過" in say(ready, items[0]["text"], "Uming")
    assert sorted(repays(ready)) == [("Remus", "阿明", "JPY", 1000), ("Remus", "阿明", "TWD", 30000)]


def test_original_page_still_works_after_group_switched_to_merged(ready, settings):
    """照原幣分開轉完錢才改成合併：照送出的那種方式重算，不能因為設定改了就不認。"""
    set_group(ready, settle_currency="original")
    add(ready, "JPY", 200000, "阿明", ["阿明", "Remus"])
    text = page(ready, settings)["items"][0]["text"]
    set_group(ready, settle_currency="TWD")
    set_pair(ready, "JPY", "TWD", "2077", "10000")
    assert "✅ 已登記" in say(ready, text, "Uuser1")
    assert repays(ready) == [("Remus", "阿明", "JPY", 100000)]


def test_group_settings_reread_in_transaction(ready, settings):
    """事件開始後管理員才改結算幣別：用交易裡現在的設定，不用呼叫端帶進來的舊設定。"""
    lunch(ready)
    text = page(ready, settings)["items"][0]["text"]
    ctx = Ctx(group_id=GROUP, event_id="C1", user_id="Uuser1", text=text)
    with ready.db() as conn:
        stale = _gs(conn, settings)
        conn.execute("UPDATE group_settings SET settle_currency='JPY' WHERE group_id=?", (GROUP,))
        assert commands.liff_repay(conn, stale, ctx, text).result["error"] == "changed"


# ---- D8 用詞：個人淨額 0 ＝「不用收付」 ----

def test_personal_zero_net_wording(ready, settings):
    lunch(ready)
    add(ready, "TWD", 10000, "阿傑", ["阿傑"])
    ctx = Ctx(group_id=GROUP, event_id="x", user_id="Ujie", text="", event_at="2027-01-12T00:00:00Z")
    with ready.db() as conn:
        mine = "\n".join(commands.query_view(conn, _gs(conn, settings), ctx, "personal").texts)
    assert "TWD 不用收付" in mine and "已結清" not in mine
    assert "1 筆帳，不用收付" in ready.send("成員 阿傑", user="Ujie")


# ---- 換匯 ----

def test_merged_needs_admin_rates(ready, settings, fake_fx):
    add(ready, "JPY", 100000, "阿明", ["阿明", "Remus", "小王"])
    store_quotes(ready, {"JPY": ("0.19", "0.2077")})
    d = page(ready, settings)
    assert d["status"] == "wait" and d["title"] == "先等管理員固定匯率" and "items" not in d
    assert "〔固定 JPY 匯率〕" in d["text"]
    assert page(ready, settings, "Ujie")["status"] == "none"
    calls = len(getattr(fake_fx, "requests", []))
    out = say(ready, signed(ready, settings, "Remus", "阿明", 100), "Uuser1")
    assert "先固定匯率" in out and repays(ready) == []
    assert len(getattr(fake_fx, "requests", [])) == calls
    set_pair(ready, "JPY", "TWD", "2077", "10000")
    items = [page(ready, settings, u)["items"][0] for u in ("Uuser1", "Uwang")]
    assert items[0]["currency"] == "TWD"
    outs = [say(ready, i["text"], u) for i, u in zip(items, ("Uuser1", "Uwang"), strict=True)]
    assert "🎉 全部結清了" in outs[1]
    assert {r[2] for r in repays(ready)} == {"TWD"}


def test_rate_removed_after_open_asks_to_fix_again(ready, settings):
    """開頁後匯率被拿掉（選不到任何匯率）：說「先固定匯率」，不說「帳有變動」。"""
    add(ready, "JPY", 100000, "阿明", ["阿明", "Remus"])
    set_pair(ready, "JPY", "TWD", "2077", "10000")
    text = page(ready, settings)["items"][0]["text"]
    with ready.db() as conn:
        conn.execute("DELETE FROM fx_rates_set")
    out = say(ready, text, "Uuser1")
    assert "先固定匯率" in out and "〔固定 JPY 匯率〕" in out and repays(ready) == []


def test_fix_rate_reply_offers_latest_settlement(ready, settings):
    add(ready, "JPY", 100000, "阿明", ["阿明", "Remus"])
    store_quotes(ready, {"JPY": ("0.19", "0.2077")})
    btns = [f'{n["data"]}&tr={ready.tr}' for n in _walk(settle_card(ready, settings))
            if n.get("type") == "postback" and n["data"].startswith("cmd=fx_set")]
    tap(ready, btns[0], user=ADMIN)
    assert last_messages(ready)[-1]["quickReply"]["items"][0]["action"]["data"] == "cmd=settle"
    tap(ready, btns[0], user="Uming")                            # 沒權限 → 沒設定，不附
    assert "quickReply" not in last_messages(ready)[-1]


def test_transfer_over_single_entry_limit_can_register(ready, settings):
    """單筆上限防打錯字；好幾筆累積出來的轉帳可以超過，照樣登記得了。"""
    for _ in range(2):
        add(ready, "TWD", settings.max_amount_minor, "阿明", ["Remus"])
    out = say(ready, page(ready, settings)["items"][0]["text"], "Uuser1")
    assert "🎉 全部結清了" in out
    assert repays(ready) == [("Remus", "阿明", "TWD", 2 * settings.max_amount_minor)]


# ---- 任意順序都登記得完 ----

@pytest.mark.parametrize("way,seed", [("TWD", 1), ("TWD", 2), ("original", 3), ("original", 4)])
def test_any_order_settles_twelve(bot, settings, way, seed):
    rnd = random.Random(seed)
    bot.setup_roster(TWELVE, confirm=False)
    with bot.db() as conn:
        conn.execute("UPDATE groups SET roster_ready=1")
    set_group(bot, settle_currency=way)
    bot.n = 200
    names = [n for _, n in TWELVE]
    for _ in range(18):
        cur = rnd.choice(["TWD", "JPY"])
        add(bot, cur, rnd.randrange(10, 3000) * 100 + (cur == "TWD") * rnd.randrange(100), rnd.choice(names), rnd.sample(names, rnd.randrange(1, 9)))
    set_pair(bot, "JPY", "TWD", "2077", "10000")
    todo = []
    for u, _ in TWELVE:
        d = page(bot, settings, u)
        todo += [(i["text"], u) for i in d.get("items", []) if i["from"] == "你"]
    assert len(todo) >= 8
    rnd.shuffle(todo)
    outs = [say(bot, t, u) for t, u in todo]
    assert all("✅ 已登記" in o for o in outs)
    assert "🎉 全部結清了" in outs[-1] and all("沒還" in o for o in outs[:-1])
    with bot.db() as conn:
        exps = ledger.settle_expenses(conn, GROUP)
        derivs = settle_fx.compute(conn, _gs(conn, settings), GROUP, exps)[0]
    assert len(repays(bot)) == len(todo) and not any(d.transfers for d in derivs)
    assert all(abs(v) < (100 if d.currency == "TWD" else 1) for d in derivs for v in d.balances.values())


def _gs(conn, settings):
    from app import group_conf
    return group_conf.apply(settings, group_conf.load(conn, GROUP, settings))


# ---- 入口 ----

def test_settle_button_only_opens_page(ready, settings):
    lunch(ready)
    msg = settle_card(ready, settings)
    (uri,) = repay_uris(msg)
    assert uri.startswith(f"https://liff.line.me/{LIFF_ID}/repay?t=")
    assert liff.check_token(settings, uri.split("t=")[1], purpose="repay") == GROUP
    page(ready, settings)                                        # 開頁也不留紀錄
    assert repays(ready) == [] and len(ready.rows("SELECT 1 FROM expenses")) == 1


def test_no_button_without_transfers_or_for_other_target(ready, settings):
    add(ready, "TWD", 10000, "阿明", ["阿明"])
    from app.settle import derive
    derivs, pending = derive([card_samples.exp(1, 400000, 1, [1])])
    assert repay_uris(flex.settle_message(derivs, pending, card_samples.NAMES, repay_url="https://x/repay?t=")) == []
    lunch(ready)
    assert len(repay_uris(settle_card(ready, settings))) == 1
    assert repay_uris(settle_card(ready, settings, target="original")) == []
    assert repay_uris(settle_card(ready, settings, detail=True)) == []


def test_no_button_when_group_currency_changed_meanwhile(ready, settings):
    """背景查牌價期間管理員改了結算幣別：網頁會照新的算，這張卡照舊的 → 不放按鈕。"""
    lunch(ready)
    from app import group_conf
    ctx = Ctx(group_id=GROUP, event_id="x", user_id="Uuser1", text="結算", event_at="2027-01-09T00:00:00Z")
    with ready.db() as conn:
        stale = group_conf.apply(dataclasses.replace(settings, settle_flex=True), group_conf.load(conn, GROUP, settings))
        conn.execute("UPDATE group_settings SET settle_currency='original' WHERE group_id=?", (GROUP,))
        assert repay_uris(settle_fx.settle(conn, stale, ctx).messages[0]) == []


def test_one_button_when_several_currency_cards(ready, settings):
    set_group(ready, settle_currency="original")
    lunch(ready)
    add(ready, "JPY", 200000, "阿明", ["阿明", "Remus"])
    msg = settle_card(ready, settings)
    assert len(msg["contents"]["contents"]) == 2 and len(repay_uris(msg)) == 1


def test_no_button_liff_off(ready, settings):
    lunch(ready)
    assert repay_uris(settle_card(ready, settings)) == []


def test_button_once_on_first_card_with_transfers_and_compact():
    cases = {**card_samples.crowd_cases(card_samples.TWELVE, "12"), "stress": card_samples.stress_cases()["settle_fx"]}
    for key in ("settle_12", "settle_12_fx", "stress"):
        assert repay_uris(cases[key]) == [card_samples.REPAY_URL], key
        _fits(cases[key])


def test_button_dropped_when_card_would_be_too_big(monkeypatch):
    from app.flex import settle_cards
    real = settle_cards.message
    monkeypatch.setattr(settle_cards, "message", lambda b, alt: None if repay_uris(b) else real(b, alt))
    from app.settle import derive
    derivs, pending = derive([card_samples.exp(1, 400000, 1, [1, 2, 3, 4])])
    msg = flex.settle_message(derivs, pending, card_samples.NAMES, repay_url=card_samples.REPAY_URL)
    assert msg is not None and repay_uris(msg) == []


def test_ledger_api_has_repay_url(ready, settings):
    lunch(ready)
    r = ready.client.post("/liff/api/ledger", json={"t": token(settings, "ledger"), "idToken": "tok-Uuser1"})
    assert "/repay?t=" in r.json()["repay_url"]


def test_ledger_api_liff_off_no_repay_url(ready, settings):
    lunch(ready)
    r = ready.client.post("/liff/api/ledger", json={"t": token(settings, "ledger"), "idToken": "tok-Uuser1"})
    assert r.json()["repay_url"] is None


# ---- 網頁（node）----

@NODE
def test_ledger_repay_card_choice():
    d = lambda i, n: {"id": i, "transfers": [1] * n}                          # noqa: E731
    snaps = [
        {"repay_url": "u", "settle_currency": "TWD", "merged": {"settlements": [d("m", 1)]}, "settlements": [d("o", 1)]},
        {"repay_url": "u", "settle_currency": "original", "merged": {"settlements": [d("m", 1)]},
         "settlements": [d("o", 0), d("o2", 1)]},
        {"repay_url": "u", "settle_currency": "TWD", "merged": None, "settlements": [d("o", 1)]},
        {"repay_url": "u", "settle_currency": "TWD", "merged": {"settlements": [d("m", 0)]}, "settlements": [d("o", 1)]},
        {"repay_url": None, "settle_currency": "TWD", "merged": None, "settlements": [d("o", 1)]}]
    code = ("const l=require(process.argv[1]);console.log(JSON.stringify(JSON.parse(process.argv[2])"
            ".map(s=>(l.repayCard(s)||{}).id||null)))")
    out = subprocess.run(["node", "-e", code, str(STATIC / "ledger.js"), json.dumps(snaps)],
                         capture_output=True, text=True, check=True).stdout
    assert json.loads(out) == ["m", "o2", "o", None, None]


PAGE_DOM = """
const [file, data, opt] = [process.argv[1], JSON.parse(process.argv[2]), JSON.parse(process.argv[3])];
class N {
  constructor(t) { this.tag = t; this.kids = []; this.on = {}; this.cls = new Set(); this.dataset = { liffId: "x" };
    this.classList = { toggle: (c, v) => (v ? this.cls.add(c) : this.cls.delete(c)) }; }
  append(...k) { this.kids.push(...k); } replaceChildren(...k) { this.kids = k; }
  get children() { return this.kids; }
  querySelector(t) { return this.kids.find((k) => k.tag === t); }
  addEventListener(n, f) { this.on[n] = f; }
}
const ids = {}; const get = (id) => (ids[id] = ids[id] || new N(id));
global.document = { body: new N("body"), createElement: (t) => new N(t), getElementById: get };
global.location = { search: "?t=x", href: "h" };
let sent = [], closed = 0;
global.liff = { init: async () => {}, isLoggedIn: () => true, getIDToken: () => "i", isInClient: () => true,
  getContext: () => ({ type: opt.type || "group" }), closeWindow: () => { closed++; },
  sendMessages: async (m) => { sent.push(m[0].text); if (opt.fail) throw new Error("no"); } };
global.fetch = async () => ({ ok: true, json: async () => data });
require(file);
const st = () => [get("submit").disabled, get("submit").textContent];
setTimeout(async () => {
  const out = { shown: Object.keys(ids).filter((i) => ids[i].hidden === false).sort(), start: st() };
  const boxes = get("slips").kids.map((s) => s.kids[0]);
  if (boxes.length) {
    const click = (i, v) => { boxes[i].checked = v; boxes[i].on.change(); };
    click(0, true); click(1, true);
    out.checked = boxes.map((b) => b.checked); out.picked = st();
    const p = get("submit").on.click(); out.during = st(); get("submit").on.click(); await p;
    out.sent = sent; out.closed = closed; out.copy = get("fallback").hidden === false && get("fallbackText").value;
  }
  console.log(JSON.stringify(out));
}, 20);
"""


def run_page(data, **opt):
    out = subprocess.run(["node", "-e", PAGE_DOM, str(STATIC / "repay.js"), json.dumps(data), json.dumps(opt)],
                         capture_output=True, text=True, check=True).stdout
    return json.loads(out)


def items(n=2):
    return {"status": "list", "hint": "h", "items": [
        {"from": "你", "to": f"乙{i}", "currency": "TWD", "amount": "1", "say": "s", "text": f"T{i}"} for i in range(n)]}


@NODE
def test_page_one_checkbox_and_single_send():
    r = run_page(items())
    assert r["shown"] == ["bar", "hint", "slips"] and r["start"] == [True, "先勾選上面那一筆"]
    assert r["checked"] == [False, True] and r["picked"] == [False, "登記這筆還款"]
    assert r["during"] == [True, "送出中…"] and r["sent"] == ["T1"] and r["closed"] == 1 and not r["copy"]


@NODE
def test_page_copy_fallback():
    assert run_page(items(), type="external")["copy"] == "T1"
    r = run_page(items(), fail=True)
    assert r["copy"] == "T1" and r["closed"] == 0


@NODE
def test_page_wait_and_none():
    for status in ("wait", "none"):
        r = run_page({"status": status, "hint": "", "title": "t", "text": "x"})
        assert r["shown"] == ["closeBar", "msg"]


def test_add_js_routes_repay_and_commands_exported():
    assert "|repay|" in (STATIC / "add.js").read_text(encoding="utf-8")
    assert commands.liff_repay is not None
