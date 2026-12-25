"""逐項分網頁（items.html＋items.js）：每人金額跟 item_split 逐分相同、先存選擇、送伺服器給的文字、點法、整頁行為。

JS 用 node 直接呼叫 items.js 匯出的函式；整頁用 tests/js_page.js 的最小假畫面。"""

from __future__ import annotations

import json
import random
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from app import item_split, ledger, liff
from tests.conftest import GROUP
from tests.items_util import book, page, store
from tests.test_liff import make_app, settings, verifier  # noqa: F401

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "app" / "static" / "liff"
CASES = json.loads((ROOT / "tests" / "fixtures" / "item_split_cases.json").read_text(encoding="utf-8"))
needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="沒有 node")


def js(fn: str, calls: list[list]) -> list:
    """items.js 的同一個函式呼叫很多次（一次起 node）。"""
    script = ("const m = require(process.argv[1]); const calls = JSON.parse(require('fs').readFileSync(0, 'utf8'));"
              "console.log(JSON.stringify(calls.map((a) => m[process.argv[2]](...a))));")
    out = subprocess.run(["node", "-e", script, str(STATIC / "items.js"), fn], text=True, capture_output=True, check=True,
                         input=json.dumps(calls, ensure_ascii=False)).stdout
    return json.loads(out)


# ---- 每人金額 ----

def js_args(c: dict) -> list:
    data = {"amount": c["amount"], "payer": c["payer"], "decimals": 0 if c["unit"] == 100 else 2, "pool": c["pool"],
            "items": [{"i": i, "n": it["n"], "a": it["a"]} for i, it in enumerate(c["items"], 1)]}
    return [data, {str(i): it["m"] for i, it in enumerate(c["items"], 1) if it["m"]}]


def python_shares(c: dict) -> dict[str, int]:
    """寫進帳裡的份額：item_split 的分法再過 compute_shares（跟 update_expense 同一條路）。"""
    ids, split = item_split.item_split(c["amount"], c["payer"], c["items"], c["pool"], c["unit"])
    cur = "JPY" if c["unit"] == 100 else "MYR"
    return {str(m): v for m, v in ledger.compute_shares(c["amount"], ids, c["payer"], split, cur) if v}


@needs_node
def test_shares_match_shared_cases():
    for c, got in zip(CASES, js("itemShares", [js_args(c) for c in CASES]), strict=True):
        assert got == c["shares"] == python_shares(c), c["name"]


def random_cases(n: int, seed: int) -> list[dict]:
    rnd = random.Random(seed)
    out = []
    for k in range(n):
        unit = 100 if k % 3 == 0 else 1
        people = rnd.sample(range(1, 40), 12 if k % 5 == 0 else rnd.randint(2, 12))
        pool = sorted(rnd.sample(people, rnd.randint(1, len(people))))
        items = []
        for i in range(rnd.randint(2, 60 if k % 7 == 0 else 12)):
            who = [] if rnd.random() < 0.4 else sorted(rnd.sample(people, rnd.randint(1, len(people))))
            price = rnd.choice((rnd.randint(1, 50), rnd.randint(1, 99999), rnd.randint(1, 99_999_999)))
            items.append({"n": f"品{i}", "a": price * unit, "m": who})
        amount = rnd.choice((rnd.randint(1, 300), rnd.randint(1, 999_999), rnd.randint(10**9, 10**12))) * unit
        out.append({"amount": amount, "payer": rnd.choice((*people, 99)), "unit": unit, "pool": pool, "items": items})
    return out


@needs_node
def test_shares_match_random_cases():
    cases = random_cases(200, 20261225)
    assert any(len(c["pool"]) == 12 for c in cases) or any(len(it["m"]) >= 11 for c in cases for it in c["items"])
    for c, got in zip(cases, js("itemShares", [js_args(c) for c in cases]), strict=True):
        assert got == python_shares(c), c
        assert sum(got.values()) == c["amount"]


# ---- 點一下 ----

@needs_node
def test_toggle():
    pool = [1, 2, 3]
    calls = [
        ([{}, 5, 2, pool], [2]),                                  # 大家 → 只有他
        ([{"5": [2]}, 5, 1, pool], [1, 2]),                       # 照編號排
        ([{"5": [2, 10]}, 5, 9, pool], [2, 9, 10]),               # 數字排序，不是字串
        ([{"5": [1, 2]}, 5, 3, pool], []),                        # 剛好等於大家 → 收成大家
        ([{"5": [1, 2]}, 5, 9, pool], [1, 2, 9]),                 # 人數一樣但人不同 → 照選的人
        ([{"5": [1, 2, 9]}, 5, 3, pool], [1, 2, 3, 9]),           # 大家＋別人 → 不收
        ([{"5": [1, 2, 3, 9]}, 5, 9, pool], []),                  # 點掉多的那個 → 剛好是大家
        ([{"5": [2]}, 5, 2, pool], []),                           # 點掉最後一個 → 回到大家
        ([{"5": [2, 9]}, 5, None, pool], []),                     # 〔大家〕
        ([{"4": [1]}, 5, 2, pool], [2]),                          # 別項不影響
    ]
    assert js("toggle", [a for a, _ in calls]) == [want for _, want in calls]


# ---- 收據上的費用、差額 ----

def fees(**kw) -> dict:
    return {"service": None, "tax": None, "taxIncluded": None, "discount": None, "rounding": None, **kw}


@needs_node
def test_fees_and_difference_text():
    def d(total, f, amount=None, dec=2, a=10000):
        return {"items": [{"i": 1, "n": "a", "a": a}], "receiptTotal": total, "amount": amount or total, "decimals": dec,
                "fees": f}
    tail = " 會照每個人點的金額自動分。"
    cases = [
        (d(11760, fees(service=1100, tax=660)), "服務費 11.00、稅 6.60" + tail),
        (d(10000, fees()), ""),
        (d(10000, fees(tax=600, taxIncluded=True)), ""),                     # 已經含在品項裡
        (d(10000, fees(tax=600)), ""),                                       # 沒寫清楚：不加就對得上＝含在裡面
        (d(10600, fees(tax=600, taxIncluded=False)), "稅 6.00" + tail),
        (d(9498, fees(discount=500, rounding=-2)), "折扣 5.00、尾數調整 -0.02" + tail),
        (d(11000, fees(service=1000), dec=0), "服務費 10" + tail),
    ]
    assert js("feesText", [[c] for c, _ in cases]) == [t for _, t in cases]
    assert js("diffText", [[d(12760, fees(), 13000)], [d(12760, fees())], [d(100000, fees(), 98000, 0)]]) == [
        "收據 127.60，這筆記 130.00，差額照比例分。", "", "收據 1000，這筆記 980，差額照比例分。"]


@needs_node
def test_no_printed_total_shows_no_null():
    """收據沒印總額：不寫差額；稅含不含跟這筆帳的總額比。"""
    def d(amount, f):
        return {"items": [{"i": 1, "n": "a", "a": 10000}], "receiptTotal": None, "amount": amount, "decimals": 2, "fees": f}
    cases = [d(9100, fees(discount=900)), d(10000, fees(tax=600)), d(10600, fees(tax=600))]
    assert js("feesText", [[c] for c in cases]) == ["折扣 9.00 會照每個人點的金額自動分。", "",
                                                    "稅 6.00 會照每個人點的金額自動分。"]
    assert js("diffText", [[c] for c in cases]) == ["", "", ""]
    looks = json.dumps(show([], data(receiptTotal=None)), ensure_ascii=False)
    assert "服務費 11.00、稅 6.60" in looks and "收據 " not in looks and "NaN" not in looks


def test_pool_named_when_not_everyone():
    people = [{"id": 1, "name": "小安"}, {"id": 2, "name": "阿明"}, {"id": 3, "name": "小美"}]
    assert js("poolText", [[{"members": people, "pool": [1, 2]}], [{"members": people, "pool": [1, 2, 3]}]]) == [
        "「大家」是小安、阿明。", ""]
    looks = show([], data(pool=[1, 2]))
    assert "「大家」是" in json.dumps(looks, ensure_ascii=False)


# ---- 路由 ----

def test_routes(client):
    r = client.get("/liff/add/items")
    assert r.status_code == 200 and "{{LIFF_ID}}" not in r.text and "/liff/items.js" in r.text
    assert r.headers["cache-control"] == "no-store"
    r = client.get("/liff/items.js")
    assert r.status_code == 200 and "javascript" in r.headers["content-type"]


def test_routes_404_when_liff_off(client):
    assert client.get("/liff/add/items").status_code == client.get("/liff/items.js").status_code == 404


def test_page_never_uses_inner_html():
    assert not re.search(r"innerHTML|outerHTML|insertAdjacentHTML|document\.write", (STATIC / "items.js").read_text("utf-8"))


# ---- 整頁 ----

def data(**kw) -> dict:
    """設計稿的收據：4 個人、127.60、服務費 11.00、稅 6.60。"""
    rows = [("海南雞飯", 1200), ("叻沙", 1500), ("炒粿條", 1300), ("肉骨茶", 1800), ("冰咖啡", 500), ("啤酒", 1500),
            ("薏米水", 400), ("椰子水", 800), ("沙爹拼盤", 2000)]
    return {"state": "ready", "seq": 12, "ver": "0123456789", "tr": "ab12", "currency": "MYR", "decimals": 2,
            "amount": 12760, "receiptTotal": 12760, "payer": 1, "pool": [1, 2, 3, 4],
            "members": [{"id": i, "name": n} for i, n in enumerate(("小安", "阿明", "小美", "小王"), 1)],
            "items": [{"i": i, "n": n, "a": a} for i, (n, a) in enumerate(rows, 1)], "picks": {},
            "fees": fees(service=1100, tax=660, taxIncluded=False), "custom": False, **kw}


def show(steps: list, body: dict | None = None, search="?t=x&e=12&tr=ab12", js_page="items", **opts) -> list[dict]:
    out = subprocess.run(["node", str(ROOT / "tests" / "js_page.js"), str(STATIC), json.dumps(body or data()),
                          json.dumps(steps), search, json.dumps({"page": js_page, **opts})], capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


EVEN = [["小安", "31.90"], ["阿明", "31.90"], ["小美", "31.90"], ["小王", "31.90"]]
DONE = [["小安", "25.52"], ["阿明", "40.60"], ["小美", "25.52"], ["小王", "35.96"]]      # 設計稿第二組


def who(look: dict) -> dict:
    return {i["name"]: i["who"] for i in look["items"] if i["who"] != "大家平分"}


@needs_node
def test_person_first():
    first, *_, last = looks = show([["click", "#people button@1"], ["click", "#list .row@2"], ["click", "#people button@3"],
                                    ["click", "#list .row@4"], ["click", "#list .row@6"]])
    assert first["status"] is None and first["page"] and first["bar"]
    assert first["modes"] == [["先選人", "true"], ["先選品項", "false"]] and first["on"] == "小安"
    assert first["people"] == EVEN and {i["who"] for i in first["items"]} == {"大家平分"}
    assert first["lead"] == "先選人，再點吃了哪些。沒點的就大家平分。"
    assert first["fees"].startswith("服務費 11.00、稅 6.60 會照") and first["diff"] == "" and not first["custom"]
    assert looks[2]["on"] == "阿明" and [i["name"] for i in looks[2]["items"] if i["mine"]] == ["炒粿條"]
    assert last["on"] == "小王" and [i["name"] for i in last["items"] if i["mine"]] == ["冰咖啡", "薏米水"]
    assert who(last) == {"炒粿條": "阿明", "冰咖啡": "小王", "薏米水": "小王"} and last["people"] == DONE
    assert last["asked"] == [{"url": "/liff/api/items", "body": {"t": "x", "idToken": "x", "e": "12", "tr": "ab12"}}]


@needs_node
def test_dish_first_and_switching_keeps_picks():
    steps = [["click", "#seg button@1"], ["click", "#list .row@2"], ["click", "#list .chips button@2"],
             ["click", "#list .chips button@3"], ["click", "#seg button@0"], ["click", "#seg button@1"],
             ["click", "#list .row@2"], ["click", "#list .chips button@0"], ["click", "#list .row@2"]]
    _, dish, opened, one, two, back, again, reopened, everyone, closed = show(steps)
    assert dish["modes"][1] == ["先選品項", "true"] and dish["lead"].startswith("先選品項，再選是誰的") and dish["chips"] == []
    assert opened["chips"] == [["大家", "true"], ["小安", "false"], ["阿明", "false"], ["小美", "false"], ["小王", "false"]]
    assert [i["name"] for i in opened["items"] if i["open"]] == ["炒粿條"]
    assert who(one) == {"炒粿條": "阿明"} and who(two) == who(back) == who(again) == {"炒粿條": "阿明、小美 平分"}
    assert [c for c in two["chips"] if c[1] == "true"] == [["阿明", "true"], ["小美", "true"]]
    assert back["people"] == two["people"] != EVEN and again["chips"] == []
    assert reopened["chips"] == two["chips"] and who(everyone) == {} and everyone["people"] == EVEN
    assert closed["chips"] == []


@needs_node
def test_person_outside_pool_and_saved_picks():
    """「大家」是小安、阿明；小美在名單後面，可以點。上次點的帶出來。"""
    body = data(pool=[1, 2], picks={"6": [2]}, custom=True, amount=13000)
    first, _, one, three, same = show([["click", "#people button@2"], ["click", "#list .row@5"],
                                       ["click", "#people button@0"], ["click", "#list .row@5"]], body)
    assert who(first) == {"啤酒": "阿明"} and first["custom"] and "差額照比例分" in first["diff"]
    assert first["people"][2:] == [["小美", "0.00"], ["小王", "0.00"]]
    assert who(one) == {"啤酒": "阿明、小美 平分"}                    # 2 個人＝人數跟大家一樣，但不是大家
    assert who(three) == who(one) and who(same) == {"啤酒": "小安、阿明、小美 平分"}


@needs_node
def test_many_people_not_pinned():
    people = [{"id": i, "name": f"人{i}"} for i in range(1, 10)]
    assert not show([], data(members=people[:8], pool=list(range(1, 9))))[0]["many"]
    assert show([], data(members=people, pool=list(range(1, 10))))[0]["many"]


@needs_node
def test_receipt_text_is_only_text():
    bad = "<b>雞飯</b><img src=x onerror=alert(1)>"
    body = data(items=[{"i": 1, "n": bad, "a": 1000}, {"i": 2, "n": "茶", "a": 1000}],
                members=[{"id": 1, "name": "<i>小安</i>"}, {"id": 2, "name": "阿明"}], pool=[1, 2], picks={"1": [1]})
    look = show([], body)[0]
    assert look["items"][0]["name"] == bad and look["items"][0]["who"] == look["people"][0][0] == "<i>小安</i>"
    assert not {"img", "i"} & set(look["tags"])


DRAFT = "/liff/api/items/draft"


@needs_node
def test_send_to_group():
    """先存選擇，再把伺服器給的文字原封不動送出（網頁自己不組字）。"""
    body = data()
    *_, last = show([["click", "#people button@1"], ["click", "#list .row@2"], ["click", "#send"], ["click", "#send"],
                     ["click", "#list .row@3"]], body, draft="伺服器給的\n文字")
    assert last["asked"][1:] == [{"url": DRAFT, "body": {"t": "x", "idToken": "x", "e": "12", "tr": "ab12",
                                                         "ver": body["ver"], "picks": {"3": [2]}}}]
    assert last["sent"] == ["伺服器給的\n文字"] and last["closed"] == 1
    assert last["off"] and who(last) == {"炒粿條": "阿明"}             # 送出後不能再送、也不能再改


@needs_node
def test_legacy_link_has_no_trip():
    last = show([["click", "#send"]], search="?t=x&e=12")[-1]
    assert "tr" not in last["asked"][1]["body"] and len(last["sent"]) == 1


READY = {"status": 200, "body": data()}


@needs_node
@pytest.mark.parametrize("reply,text", [
    ({"status": 409, "body": {"error": "#12 在你打開網頁之後被改過"}}, "#12 在你打開網頁之後被改過"),
    ("down", "連不上記帳機器人，請再按一次〔完成〕。"),
    ({"status": 200, "body": {}}, "沒有存成功，請再按一次〔完成〕。")])
def test_save_failure_sends_nothing_and_can_retry(reply, text):
    _, failed, again = show([["click", "#send"], ["click", "#send"]], replies=[READY, reply])
    assert failed["error"] == text and failed["sent"] == [] and failed["closed"] == 0 and failed["copy"] is None
    assert failed["page"] and failed["bar"] and not failed["off"] and failed["send"] == "完成"
    assert again["error"] == "" and again["sent"] == ["草稿文字"] and again["closed"] == 1


@needs_node
def test_save_too_slow_gives_up_and_late_answer_is_ignored():
    late = {"status": 200, "body": {"text": "晚到"}}
    _, waiting, slow, after = show([["click", "#send"], ["wait", 15000], ["answer", 0, late]], replies=[READY, "hang"])
    assert waiting["off"] and waiting["send"] == "送出中…" and waiting["sent"] == []
    assert "連不上" in slow["error"] and not slow["off"]
    assert after["sent"] == [] and after["closed"] == 0


@needs_node
def test_send_failure_recovers():
    _, failed, changed, sent = show([["click", "#send"], ["click", "#list .row@0"], ["click", "#send"]],
                                    sends=["no permission"])
    assert "直接送出失敗（no permission）" in failed["error"] and not failed["off"] and failed["send"] == "完成"
    assert failed["copy"] == "草稿文字" and failed["page"] and failed["sent"] == []
    assert changed["error"] == "" and changed["copy"] is None          # 改了點選，舊的文字就不能留著
    assert [a["body"]["picks"] for a in sent["asked"][1:]] == [{}, {"1": [1]}]        # 再按＝照新的點選重存
    assert sent["sent"] == ["草稿文字"] and sent["closed"] == 1


@needs_node
def test_outside_group_shows_text_to_copy():
    """不在群組裡開：一樣先存，本人 30 分鐘內貼到群組就有效。"""
    look = show([["click", "#send"]], group=False)[-1]
    assert look["asked"][1]["url"] == DRAFT and look["copy"] == "草稿文字"
    assert look["sent"] == [] and not look["page"] and not look["bar"]


READING = {"status": 200, "body": {"state": "reading"}}


@needs_node
def test_reading_asks_again_until_ready():
    look = show([], replies=[READING, READING])[0]
    assert len(look["asked"]) == 3 and look["page"] and look["people"] == EVEN
    waiting = show([["wait", 44999]], replies=["hang"])
    assert waiting[0]["status"] == {"text": "正在讀收據上的品項…", "spin": True, "retry": False, "edit": False}
    assert waiting[1]["status"] == waiting[0]["status"] and len(waiting[1]["asked"]) == 1      # 一次一個請求


@needs_node
def test_gives_up_after_45_seconds_then_retry():
    _, slow, again = show([["wait", 45000], ["click", "#retry"]], replies=[READING, "hang"])
    assert "讀太久了" in slow["status"]["text"] and slow["status"]["retry"] and not slow["status"]["spin"]
    assert again["page"] and again["status"] is None and len(again["asked"]) == 3
    ready = show([["wait", 45000]])[-1]                                # 讀好之後計時要取消
    assert ready["page"] and ready["status"] is None


@needs_node
def test_late_answer_after_giving_up_is_ignored():
    """放棄之後前一次才回：不能蓋掉現在的畫面，也不能把點到一半的內容洗掉。"""
    late = {"status": 200, "body": data(picks={"1": [2]})}
    _, slow, still = show([["wait", 45000], ["answer", 0, late]], replies=["hang"])
    assert slow["status"] == still["status"] and "讀太久了" in still["status"]["text"] and not still["page"]
    *_, tapped, after = show([["wait", 45000], ["click", "#retry"], ["click", "#list .row@2"], ["answer", 0, late]],
                             replies=["hang"])
    assert who(after) == who(tapped) == {"炒粿條": "小安"}


@needs_node
@pytest.mark.parametrize("reply,text", [
    ({"status": 200, "body": {"state": "busy"}}, "忙"), ({"status": 200, "body": {"state": "failed"}}, "沒讀到"),
    ("down", "連不上")])
def test_busy_failed_can_retry(reply, text):
    first, again = show([["click", "#retry"]], replies=[reply])
    assert text in first["status"]["text"] and first["status"]["retry"] and not first["status"]["spin"] and not first["bar"]
    assert again["page"]


@needs_node
def test_mismatch_and_refusal():
    url = "https://liff.line.me/1-a?t=x&e=12&tr=ab12"
    first, gone = show([["click", "#toEdit"]], {"state": "mismatch", "editUrl": url})
    assert first["status"] == {"text": liff.ITEMS_MISMATCH, "spin": False, "retry": False, "edit": True}
    assert not first["page"] and not first["bar"] and gone["href"] == url
    no = show([], replies=[{"status": 409, "body": {"error": "#12 已刪除，不能修改"}}])[0]
    assert no["status"] == {"text": "#12 已刪除，不能修改", "spin": False, "retry": False, "edit": False}
    assert "連結不完整" in show([], search="?t=x")[0]["status"]["text"]


@needs_node
def test_add_page_forwards_items_path():
    """LINE 帶 liff.state=/items?… 先開記帳表單那頁：要轉到逐項分，不能停在表單。"""
    script = """
      const el = {classList: {}, addEventListener() {}, set textContent(v) {}, set hidden(v) {}};
      global.document = {getElementById: () => el, querySelectorAll: () => [], body: {dataset: {liffId: 'x'}}};
      global.location = {search: '?liff.state=' + encodeURIComponent(process.argv[2]), replace: (u) => console.log(u)};
      global.liff = {init: async () => {}, isLoggedIn: () => false, login() { console.log('form'); }};
      require(process.argv[1]);"""
    for state, want in (("/items?t=aB_-1&e=12&tr=ab12", "/liff/add/items?t=aB_-1&e=12&tr=ab12"), ("/itemsx?t=1", "form")):
        out = subprocess.run(["node", "-e", script, str(STATIC / "add.js"), state], capture_output=True, text=True, check=True)
        assert out.stdout.strip() == want


@needs_node
def test_page_to_ledger_end_to_end(bot, client, settings, fake_extractor):
    """真的 API 資料 → 網頁點 → 送出的訊息 → 記進帳裡的份額＝網頁預覽的每人金額。"""
    from tests.items_util import shares
    from tests.test_liff import form
    bot.setup_roster()
    book(bot, fake_extractor)
    store(bot)
    body = page(client, settings)
    steps = [["click", "#people button@1"], ["click", "#list .row@3"], ["click", "#people button@2"],
             ["click", "#list .row@4"], ["click", "#send"]]
    asked = show(steps, body)[-1]["asked"][1]                # 網頁真的送出的內容 → 真的 API → 網頁送進群組的字
    r = client.post(asked["url"], json={**asked["body"], "t": liff.make_token(settings, GROUP), "idToken": "tok-remus",
                                        "e": "1", "tr": bot.tr})
    last = show(steps, body, draft=r.json()["text"])[-1]
    assert last["sent"] == ["🧾 逐項分 #1\n阿明：啤酒\n小王：榴槤冰\n其他大家平分"]
    form(bot, last["sent"][0], "S1")
    assert {n: f"{v / 100:.2f}" for n, v in shares(bot).items()} == dict(last["people"])
    assert page(client, settings)["picks"] == {"4": [bot.member_id("阿明")], "5": [body["members"][2]["id"]]}
