"""IS-02：網頁表單的即時核對（add.js）跟入帳一分不差、不能送出的每一條、修改表單送出的分法。

JS 用 node 直接呼叫 add.js 匯出的不碰畫面的函式（同 tests/test_liff.py 的做法；沒有 node 就跳過）；
Python 端跑 ledger.person_split＋compute_shares。案例在 tests/fixtures/split_preview_cases.json，兩邊逐案比對。
畫面本身（按鈕、版面）沒有自動測試。"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from app import currency, ledger

ROOT = Path(__file__).resolve().parent.parent
JS = ROOT / "app" / "static" / "liff" / "add.js"
CASES = json.loads((ROOT / "tests" / "fixtures" / "split_preview_cases.json").read_text(encoding="utf-8"))
needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="沒有 node")

RULES = {c: {"decimals": currency.TABLE[c].decimals, "maxMinor": currency.max_minor(c)} for c in currency.CODES}
MEMBERS = [{"id": i, "name": n} for i, n in enumerate(["阿明", "小王", "阿傑", "小美", "小宇"], start=1)]


def base(**kw) -> dict:
    d = {"members": MEMBERS, "defaultIds": [1, 2, 3, 4], "me": 1, "maxSplit": 20, "currencyRules": RULES,
         "currencyNames": {c: currency.name(c) for c in currency.CODES}, "defaultCurrency": "MYR",
         "currencies": list(currency.CODES), "today": "2026-12-20", "rosterReady": True, "maxDescription": 40}
    d.update(kw)
    return d


def js(fn: str, *args):
    """呼叫 add.js 匯出的函式；丟 Error → {"error": 訊息}。"""
    script = ("const m = require(process.argv[1]); const a = JSON.parse(process.argv[3]);"
              "let out; try { out = {ok: m[process.argv[2]](...a)}; } catch (e) { out = {error: e.message}; }"
              "console.log(JSON.stringify(out));")
    out = subprocess.run(["node", "-e", script, str(JS), fn, json.dumps(args, ensure_ascii=False)],
                         capture_output=True, text=True, check=True).stdout
    return json.loads(out)


def js_many(fn: str, calls: list[list]) -> list:
    """同一個函式呼叫很多次（一次起 node）。"""
    script = ("const m = require(process.argv[1]); const calls = JSON.parse(process.argv[3]);"
              "console.log(JSON.stringify(calls.map((a) => { try { return {ok: m[process.argv[2]](...a)}; }"
              " catch (e) { return {error: e.message}; } })));")
    out = subprocess.run(["node", "-e", script, str(JS), fn, json.dumps(calls, ensure_ascii=False)],
                         capture_output=True, text=True, check=True).stdout
    return json.loads(out)


def form_fields(c: dict) -> dict:
    ids = [p[0] for p in c["people"]]
    f = {"amount": c["total"], "currency": c["currency"], "payer": str(c["payer"]), "mode": c["mode"],
         "picked": [str(i) for i in ids], "weights": {}, "amounts": {}, "description": "", "date": "2026-12-20"}
    for i, v in c["people"]:
        if c["mode"] == "weights" and v is not None:
            f["weights"][str(i)] = v
        if c["mode"] == "amounts":
            f["amounts"][str(i)] = v or ""
    return f


def python_form(c: dict):
    """入帳那邊：表單送出的每人一段 → person_split → compute_shares。驗不過 → None。"""
    cur = c["currency"]
    try:
        total = ledger.parse_amount_minor(c["total"], cur)
        ids = [p[0] for p in c["people"]]
        fixed, weights = {}, {}
        for i, v in c["people"]:
            if c["mode"] == "amounts" and v is not None:
                fixed[i] = ledger.parse_amount_minor(v, cur)
            if c["mode"] == "weights" and v is not None:
                weights[i] = v
        split = ledger.person_split(ids, fixed, weights)
        return [list(s) for s in ledger.compute_shares(total, ids, c["payer"], split, cur)]
    except (ledger.AmountError, ledger.LedgerError):
        return None


@needs_node
def test_form_cases_js_matches_python():
    """同一組案例：網頁算出的每人負擔（與能不能送）跟入帳一分不差。"""
    cases = CASES["form"]
    outs = js_many("preview", [[base(), form_fields(c)] for c in cases])
    for c, out in zip(cases, outs):
        p = out["ok"]
        py = python_form(c)
        assert p["ok"] is c["ok"] and (py is not None) is c["ok"], c["name"]
        if c["ok"]:
            assert p["shares"] == py, c["name"]
            assert sum(v for _, v in py) == ledger.parse_amount_minor(c["total"], c["currency"])
        else:
            assert c["reason"] in p["reason"], (c["name"], p["reason"])


@needs_node
def test_spec_cases_js_matches_python():
    """複雜分法保留時的重算（照表單上的總額、付款人、幣別）：JS computeShares ＝ ledger.compute_shares。"""
    cases = CASES["spec"]
    calls = [[c["amount"], c["ids"], c["payer"], c["split"], currency.unit(c["currency"])] for c in cases]
    outs = js_many("computeShares", calls)
    for c, out in zip(cases, outs):
        split = ledger.load_split(json.dumps(c["split"])) if c["split"] else None
        try:
            py = [list(s) for s in ledger.compute_shares(c["amount"], c["ids"], c["payer"], split, c["currency"])]
        except ledger.LedgerError:
            py = None
        assert (out.get("ok") is not None) == (py is not None), c["name"]
        if py is not None:
            assert out["ok"] == py, c["name"]


def test_cases_cover_the_card_list():
    """卡片要求的案例都在：差、多、剛好、有人分到 0、零小數幣別、改幣別、改付款人後零頭、份數、指定金額＋空著、複雜重算。"""
    names = " ".join(c["name"] for c in CASES["form"] + CASES["spec"])
    for word in ("差", "多", "剛好", "分到 0", "零小數幣別", "改幣別", "改付款人", "份數", "空著平分剩下", "複雜"):
        assert word in names, word


# ---- 修改表單：預填、複雜分法、停用成員、送出 ----

def edit(**kw) -> dict:
    e = {"seq": 12, "description": "晚餐", "merchant": "", "amount": "380.00", "currency": "MYR",
         "payer": {"id": 1, "name": "阿明"}, "splitters": [1, 2, 3, 4], "splitLocked": True, "splitNote": "x",
         "date": "2026-12-20", "needsReview": False, "tr": "ab12", "ver": "0123456789",
         "nameIds": {m["name"]: m["id"] for m in MEMBERS}, "splitSpec": None,
         "splitForm": {"mode": "equal", "people": [{"id": i} for i in (1, 2, 3, 4)]}, "splitText": None,
         "shares": [{"id": i, "minor": 9500} for i in (1, 2, 3, 4)], "inactive": []}
    e.update(kw)
    return e


COMPLEX = {"portions": [{"amount": 12000, "members": [1]}], "rest": [1, 2, 3, 4]}


def complex_edit(**kw):
    return edit(splitSpec=COMPLEX, splitForm={"mode": "complex", "people": None},
                splitText="阿明 120.00；其餘 260.00 由 4 人平分",
                shares=[{"id": 1, "minor": 18500}] + [{"id": i, "minor": 6500} for i in (2, 3, 4)], **kw)


def filled(data, **kw) -> dict:
    f = {"amount": data["edit"]["amount"], "description": "晚餐", "currency": data["edit"]["currency"],
         "payer": str(data["edit"]["payer"]["id"]), "picked": [str(i) for i in data["edit"]["splitters"]],
         "date": "2026-12-20"}
    f.update(kw)
    return f


@needs_node
def test_complex_split_default_keeps_and_recomputes():
    """複雜分法：預設送「分：不變」（帶版本記號）；預覽照表單上的總額重算；驗不過不能送、提示用按鈕。"""
    data = base(edit=complex_edit())
    text = js("compose", data, filled(data, amount="400"))["ok"]
    assert text == "✏️ 修改 #12：晚餐 400 MYR｜付：阿明｜分：不變｜日期：2026-12-20｜版本 0123456789｜旅程碼 ab12"
    p = js("preview", data, filled(data, amount="400"))["ok"]
    assert p["ok"] and p["shares"] == [[1, 19000], [2, 7000], [3, 7000], [4, 7000]]
    assert p["rows"]["1"]["parts"] == "120.00＋平分 70.00"
    bad = js("preview", data, filled(data, amount="100"))["ok"]
    assert not bad["ok"] and "按鈕" in bad["reason"]
    assert "按鈕" in js("compose", data, filled(data, amount="100"))["error"]


@needs_node
def test_complex_convert_buttons():
    """〔改用指定金額〕填每人目前負擔（照表單上的總額）、〔改用份數〕每人 1 份、〔改成平分〕。"""
    data = base(edit=complex_edit())
    f = filled(data, amount="400")
    a = js("convertComplex", data, f, "amounts")["ok"]
    assert a["mode"] == "amounts" and a["amounts"] == {"1": "190.00", "2": "70.00", "3": "70.00", "4": "70.00"}
    assert a["zero"] == []
    text = js("compose", data, {**f, **a})["ok"]
    assert "｜分：阿明 190.00、小王 70.00、阿傑 70.00、小美 70.00｜" in text
    w = js("convertComplex", data, f, "weights")["ok"]
    assert w["mode"] == "weights" and set(w["weights"].values()) == {1}
    assert "｜分：阿明、小王、阿傑、小美｜" in js("compose", data, {**f, **w})["ok"]     # 每人 1 份＝平分（新分法）
    e = js("convertComplex", data, f, "equal")["ok"]
    assert "｜分：阿明、小王、阿傑、小美｜" in js("compose", data, {**f, **e})["ok"]


@needs_node
def test_convert_marks_zero_share_and_blocks_zero():
    """JPY 2 元、目前負擔 2／0／0 →〔改用指定金額〕標出負擔 0 的人，不能帶著 0 送；取消勾選就能送。"""
    spec = {"portions": [{"amount": 100, "members": [1, 2]}], "rest": [1, 2, 3]}
    data = base(edit=edit(amount="2", currency="JPY", splitters=[1, 2, 3], splitSpec=spec,
                          splitForm={"mode": "complex", "people": None},
                          shares=[{"id": 1, "minor": 200}, {"id": 2, "minor": 0}, {"id": 3, "minor": 0}]))
    f = filled(data)
    a = js("convertComplex", data, f, "amounts")["ok"]
    assert a["amounts"] == {"1": "2", "2": "0", "3": "0"} and a["zero"] == ["2", "3"]
    assert "填了 0" in js("compose", data, {**f, **a})["error"]
    ok = js("compose", data, {**f, **a, "picked": ["1"]})["ok"]
    assert "｜分：阿明 2｜" in ok


@needs_node
def test_edit_prefill_from_split_form():
    """照 splitForm 還原：份數、指定金額（空著＝平分剩下）。沒動就送「分：不變」；動了送新分法。"""
    w = base(edit=edit(splitForm={"mode": "weights", "people": [{"id": 1, "weight": 2}, {"id": 2, "weight": 1}]},
                       splitters=[1, 2], splitSpec={"portions": [], "rest": [1, 2], "rest_weights": {"1": 2}}))
    init = js("initialForm", w)["ok"]
    assert init["mode"] == "weights" and init["weights"] == {"1": 2, "2": 1}
    assert "｜分：不變｜" in js("compose", w, filled(w))["ok"]
    assert "｜分：阿明 x3、小王｜" in js("compose", w, filled(w, weights={"1": 3, "2": 1}))["ok"]

    a = base(edit=edit(splitForm={"mode": "amounts", "people": [{"id": 1, "minor": 20000}, {"id": 2, "minor": None}]},
                       splitters=[1, 2], splitSpec={"portions": [{"amount": 20000, "members": [1]}], "rest": [2]}))
    init = js("initialForm", a)["ok"]
    assert init["mode"] == "amounts" and init["amounts"] == {"1": "200.00", "2": ""}
    assert "｜分：不變｜" in js("compose", a, filled(a))["ok"]
    assert "｜分：不變｜" in js("compose", a, filled(a, currency="TWD"))["ok"]          # 改幣別：數字不換算、分法沒變
    assert "｜分：阿明 210、小王｜" in js("compose", a, filled(a, amounts={"1": "210", "2": ""}))["ok"]
    assert "｜分：阿明 200.00｜" in js("compose", a, filled(a, picked=["1"], amount="200"))["ok"]


@needs_node
def test_inactive_sharer_kept_or_removed_not_added():
    """停用的原分攤者：可以保留（份額照樣能改）或取消勾選；不是這筆原本的停用成員不能新加。"""
    members = [m for m in MEMBERS if m["id"] != 5]
    ed = edit(splitters=[1, 5], inactive=[{"id": 5, "name": "小宇"}, {"id": 6, "name": "老王"}],
              nameIds={**{m["name"]: m["id"] for m in MEMBERS}, "老王": 6})
    data = base(members=members, defaultIds=[1, 2], edit=ed)
    assert "｜分：不變｜" in js("compose", data, filled(data))["ok"]
    assert "｜分：阿明 300、小宇｜" in js("compose", data, filled(data, mode="amounts",
                                                                 amounts={"1": "300", "5": ""}))["ok"]
    assert "｜分：阿明｜" in js("compose", data, filled(data, picked=["1"]))["ok"]
    assert "不能新加" in js("compose", data, filled(data, picked=["1", "5", "6"]))["error"]


@needs_node
def test_name_collision_blocked():
    """ISS-0011：組出的一段剛好是另一位成員的完整名字（「John x2」）→ 不讓送。"""
    members = [{"id": 1, "name": "John"}, {"id": 2, "name": "John x2"}, {"id": 3, "name": "Remus"}]
    data = base(members=members, defaultIds=[1, 3])
    f = {"amount": "300", "description": "", "currency": "MYR", "payer": "3", "picked": ["1", "3"],
         "date": "2026-12-20", "mode": "weights", "weights": {"1": 2}}
    assert js("compose", data, f)["error"] == "John x2 跟另一位成員的名字一樣，請先幫那位設暱稱"
    assert "John x3" in js("compose", data, {**f, "weights": {"1": 3}})["ok"]
    g = {**f, "mode": "amounts", "amounts": {"1": "2"}, "weights": {}}
    assert "x2" not in js("compose", data, g).get("error", "")                         # 「John 2」不撞


@needs_node
def test_new_entry_sends_parts_and_blocks():
    data = base()
    f = {"amount": "380", "description": "晚餐", "currency": "MYR", "payer": "1", "picked": ["1", "2", "3", "4"],
         "date": "2026-12-20", "mode": "amounts", "amounts": {"1": "200", "2": "160"}}
    assert js("compose", data, f)["ok"] == "📝 記帳：晚餐 380 MYR｜付：阿明｜分：阿明 200、小王 160、阿傑、小美｜日期：2026-12-20"
    assert js("compose", data, {**f, "picked": []})["error"] == "至少勾一位分攤者"
    assert "每筆最多 3 人" in js("compose", {**data, "maxSplit": 3}, f)["error"]
    p = js("preview", data, {**f, "mode": "equal"})["ok"]
    assert p["summary"] == "4 人平分，每人 95.00"
    p = js("preview", data, {**f, "mode": "weights", "weights": {"1": 2}})["ok"]
    assert p["summary"] == "共 5 份，每份 76.00"
    p = js("preview", data, f)["ok"]
    assert p["summary"] == "已指定 360.00／總額 380.00，剩下 20.00 由 2 人平分" and p["rows"]["3"]["rest"]
    p = js("preview", data, {**f, "amount": ""})["ok"]
    assert not p["ok"] and p["reason"] == "先填金額" and not p["summaryErr"] and p["quiet"]   # 空著不出紅字
    assert not js("preview", data, {**f, "amount": "0"})["ok"].get("quiet")                     # 填錯才出


@needs_node
def test_split_part_matches_python():
    from app import liff
    calls = [["阿明", "100", None], ["阿傑", None, 2], ["小王", None, None], ["Mary 100", "25.5", None]]
    out = js_many("splitPart", calls)
    assert [o["ok"] for o in out] == [liff.split_part(n, a, w) for n, a, w in calls]


@needs_node
def test_build_edit_with_version_matches_python():
    from app import liff
    e = liff.EditEntry(12, liff.FormEntry("380", "MYR", "Remus", ("阿明 230", "小王"), "2026-12-08"), tr="ab12",
                       ver="0123456789")
    k = liff.EditEntry(12, liff.FormEntry("380", "MYR", "Remus", None, "2026-12-08", "晚餐"), keep_split=True,
                       ver="0123456789")
    calls = [[{"seq": 12, "amount": "380", "currency": "MYR", "payer": "Remus", "splitters": ["阿明 230", "小王"],
               "date": "2026-12-08", "tr": "ab12", "ver": "0123456789"}],
             [{"seq": 12, "amount": "380", "currency": "MYR", "payer": "Remus", "keepSplit": True,
               "description": "晚餐", "date": "2026-12-08", "ver": "0123456789"}]]
    assert [o["ok"] for o in js_many("buildEdit", calls)] == [liff.format_edit(e), liff.format_edit(k)]
    assert "版本" in js("buildEdit", {**calls[0][0], "ver": "XYZ"})["error"]


@needs_node
def test_edit_subset_of_old_big_bill_not_capped():
    """舊帳 4 人、目前上限 3：只留或減少原本的人照樣能送；新加人才套目前上限（同 IS-01 伺服器，§5.0）。"""
    ed = edit(splitters=[1, 2, 3, 4])
    data = base(maxSplit=3, edit=ed)
    assert "｜分：阿明、小王、阿傑、小美 x2｜" in js("compose", data, filled(data, mode="weights", weights={"4": 2}))["ok"]
    assert "每筆最多 3 人" in js("compose", data, filled(data, picked=["1", "2", "3", "4", "5"]))["error"]


# ---- Codex IS-02 第 1 輪 ----

@needs_node
def test_per_member_unchanged_sends_keep():
    """舊帳「每人各 50」（per_member）：預填展開成指定金額；只改名目 → 仍送「分：不變」，不覆寫原分法。"""
    spec = {"portions": [{"amount": 5000, "members": [1, 2], "per_member": True}], "rest": []}
    data = base(edit=edit(amount="100.00", splitters=[1, 2], splitSpec=spec,
                          splitForm={"mode": "amounts", "people": [{"id": 1, "minor": 5000}, {"id": 2, "minor": 5000}]},
                          shares=[{"id": 1, "minor": 5000}, {"id": 2, "minor": 5000}]))
    f = filled(data, description="午餐", mode="amounts", amounts={"1": "50.00", "2": "50.00"})
    assert "｜分：不變｜" in js("compose", data, f)["ok"]
    assert "｜分：阿明 60、小王 40｜" in js("compose", data, {**f, "amounts": {"1": "60", "2": "40"}})["ok"]


@needs_node
def test_convert_keeps_decimals_when_currency_has_none():
    """複雜分法換成 JPY 而重算失敗、舊份額有小數：轉成指定金額時照樣顯示 1.50，不截成 1；檢查擋下。"""
    spec = {"portions": [{"amount": 150, "members": [1]}], "rest": [1, 2]}
    data = base(edit=edit(amount="4.50", currency="MYR", splitters=[1, 2], splitSpec=spec,
                          splitForm={"mode": "complex", "people": None},
                          shares=[{"id": 1, "minor": 300}, {"id": 2, "minor": 150}]))
    f = filled(data, currency="JPY")
    a = js("convertComplex", data, f, "amounts")["ok"]
    assert a["amounts"] == {"1": "3", "2": "1.50"}
    assert "沒有小數" in js("compose", data, {**f, **a})["error"]


@needs_node
def test_collision_ignored_when_split_unchanged():
    """John 分兩份的舊帳、群組另有「John x2」：只改名目（送「分：不變」）不被撞名擋；真的要送新分法才擋。"""
    members = [{"id": 1, "name": "John"}, {"id": 2, "name": "John x2"}, {"id": 3, "name": "Remus"}]
    spec = {"portions": [], "rest": [1, 3], "rest_weights": {"1": 2}}
    ed = edit(amount="300.00", payer={"id": 3, "name": "Remus"}, splitters=[1, 3], splitSpec=spec,
              nameIds={"John": 1, "John x2": 2, "Remus": 3},
              splitForm={"mode": "weights", "people": [{"id": 1, "weight": 2}, {"id": 3, "weight": 1}]})
    data = base(members=members, defaultIds=[1, 3], me=3, edit=ed)
    f = filled(data, description="午餐", mode="weights", weights={"1": 2, "3": 1})
    assert "｜分：不變｜" in js("compose", data, f)["ok"]
    assert "跟另一位成員的名字一樣" in js("compose", data, {**f, "picked": ["1", "2", "3"]})["error"]


# ---- Codex IS-02 第 2 輪 ----

@needs_node
def test_collision_after_trim():
    """名字開頭有空白（「 John」）的舊資料：伺服器會去掉空白再比，撞名檢查也一樣。"""
    members = [{"id": 1, "name": " John"}, {"id": 2, "name": "John x2"}, {"id": 3, "name": "Remus"}]
    data = base(members=members, defaultIds=[1, 3], me=3)
    f = {"amount": "300", "description": "", "currency": "MYR", "payer": "3", "picked": ["1", "3"],
         "date": "2026-12-20", "mode": "weights", "weights": {"1": 2}}
    assert "跟另一位成員的名字一樣" in js("compose", data, f)["error"]


@needs_node
def test_keep_validates_original_split_in_new_currency():
    """原分法每人 0.50 × 2 份（MYR）：換成 JPY 而分法沒動 → 送「分：不變」前照 JPY 驗原分法，擋下。"""
    spec = {"portions": [{"amount": 50, "members": [1, 2], "per_member": True, "weights": {"1": 2, "2": 2}}], "rest": []}
    data = base(edit=edit(amount="2.00", splitters=[1, 2], splitSpec=spec,
                          splitForm={"mode": "amounts", "people": [{"id": 1, "minor": 100}, {"id": 2, "minor": 100}]},
                          shares=[{"id": 1, "minor": 100}, {"id": 2, "minor": 100}]))
    f = filled(data, amount="2", currency="JPY", mode="amounts", amounts={"1": "1", "2": "1"})
    assert "｜分：阿明 1、小王 1｜" in js("compose", data, f)["ok"]       # 原分法在日圓不合法 → 改送表單上的新分法
    assert "｜分：不變｜" in js("compose", data, {**f, "currency": "MYR", "amount": "2.00",
                                                   "amounts": {"1": "1.00", "2": "1.00"}})["ok"]


@needs_node
def test_complex_text_notes_old_total():
    data = base(edit=complex_edit())
    ed = data["edit"]
    assert js("complexText", data, filled(data))["ok"] == ed["splitText"]
    assert "原本總額 380.00 MYR" in js("complexText", data, filled(data, amount="400"))["ok"]


@needs_node
def test_single_member_weighted_portion_unchanged_keeps():
    """一人一組又帶份數的舊分法（份數沒作用）：只改名目仍送「分：不變」。"""
    spec = {"portions": [{"amount": 12000, "members": [1], "weights": {"1": 3}}], "rest": [2, 3]}
    data = base(edit=edit(splitters=[1, 2, 3], splitSpec=spec,
                          splitForm={"mode": "amounts", "people": [{"id": 1, "minor": 12000}, {"id": 2, "minor": None},
                                                                   {"id": 3, "minor": None}]}))
    f = filled(data, description="午餐", mode="amounts", amounts={"1": "120.00", "2": "", "3": ""})
    assert "｜分：不變｜" in js("compose", data, f)["ok"]


@needs_node
def test_collision_trailing_space_member_not_flagged():
    """Codex IS-02 r3：成員叫「John x2 」（尾端空白）時，John 分兩份送「John x2」，伺服器精確比對不會撞。"""
    members = [{"id": 1, "name": "John"}, {"id": 2, "name": "John x2 "}, {"id": 3, "name": "Remus"}]
    data = base(members=members, defaultIds=[1, 3], me=3)
    f = {"amount": "300", "description": "", "currency": "MYR", "payer": "3", "picked": ["1", "3"],
         "date": "2026-12-20", "mode": "weights", "weights": {"1": 2}}
    assert "John x2" in js("compose", data, f)["ok"]
