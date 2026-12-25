"""逐項分過的帳開〔✏️ 修改〕表單：保留模式、改總額的即時預覽跟寫進帳裡的份額逐分相同、轉成別的分法。"""

from __future__ import annotations

import json

import pytest

from app import item_split, liff
from tests.items_util import book, exp, shares, split_of
from tests.test_items_edit import split_by_items
from tests.test_items_page import needs_node, random_cases, show
from tests.test_liff import edit_api, form, make_app, settings, verifier  # noqa: F401
from tests.test_split_preview import js, js_many


@pytest.fixture
def dinner(bot, fake_extractor):
    """110.00，四人；啤酒＝阿明、榴槤冰＝小王和阿傑。"""
    bot.setup_roster()
    book(bot, fake_extractor)
    split_by_items(bot, {4: ["阿明"], 5: ["小王", "阿傑"]})
    return bot


def form_page(client, settings) -> dict:
    r = edit_api(client, settings, 1)
    assert r.status_code == 200, r.text
    return r.json()


def fields(data: dict, **kw) -> dict:
    ed = data["edit"]
    init = js("initialForm", data)["ok"]
    return {"amount": ed["amount"], "currency": ed["currency"], "payer": str(ed["payer"]["id"]), "date": ed["date"],
            "description": ed["description"], **init, **kw}


def by_name(data: dict, rows: list) -> dict[str, int]:
    """網頁算的 [[編號, 金額]…] → {名字: 金額}，0 元的人不算分攤者。"""
    names = {m["id"]: m["name"] for m in data["members"] + data["edit"]["inactive"]}
    return {names[m]: v for m, v in rows if v}


# ---- 伺服器給的資料 ----

def test_split_form_is_complex_for_items(dinner, client, settings):
    ids = [dinner.member_id(n) for n in ("Remus", "阿明", "小王", "阿傑")]
    spec = split_of(dinner)
    assert liff.split_form(spec, ids) == {"mode": "complex", "people": None}
    plain = {k: v for k, v in spec.items() if k not in ("items", "pool")}
    assert liff.split_form(plain, ids)["mode"] == "amounts"                  # 只有逐項分的才保留
    ed = form_page(client, settings)["edit"]
    assert ed["splitForm"] == {"mode": "complex", "people": None}
    want = item_split.int_weights(spec["items"], ids)
    assert ed["itemWeights"] == {str(m): str(w) for m, w in want.items()} and len(want) == 4


def test_no_item_weights_for_other_splits(bot, client, settings, fake_extractor):
    bot.setup_roster()
    book(bot, fake_extractor)
    assert "itemWeights" not in form_page(client, settings)["edit"]
    bot.send("改 #1 分 阿明 30 Remus 小王")
    assert "itemWeights" not in form_page(client, settings)["edit"]


# ---- 預覽＝寫進帳裡的 ----

@needs_node
@pytest.mark.parametrize("change", [
    {"amount": "110.01"}, {"amount": "0.03"}, {"amount": "0.01"}, {"amount": "99999.97"}, {"payer": "阿傑"},
    {"amount": "33.35", "payer": "阿明"}, {"amount": "1001", "currency": "JPY"},
    {"amount": "7", "currency": "JPY", "payer": "小王"}, {"currency": "JPY"}, {}])
def test_preview_equals_ledger(dinner, client, settings, change):
    data = form_page(client, settings)
    if "payer" in change:
        change = {**change, "payer": str(dinner.member_id(change["payer"]))}
    f = fields(data, **change)
    p = js("preview", data, f)["ok"]
    assert p["ok"] and p["keep"]
    text = js("compose", data, f)["ok"]
    assert "｜分：不變｜" in text
    form(dinner, text, "F1")
    assert shares(dinner) == by_name(data, p["shares"])
    assert split_of(dinner)["items"][3]["m"] == [dinner.member_id("阿明")]
    if change:
        assert exp(dinner)["amount_minor"] == round(float(change.get("amount", "110")) * 100)


@needs_node
def test_payer_change_alone_moves_the_odd_cent(bot, client, settings, fake_extractor):
    bot.setup_roster()
    book(bot, fake_extractor, total="1.00")
    split_by_items(bot, {1: ["Remus"], 2: ["阿明"], 3: ["小王"]}, lines=(("a", "5"), ("b", "5"), ("c", "5")))
    assert shares(bot) == {"Remus": 34, "阿明": 33, "小王": 33}
    data = form_page(client, settings)
    f = fields(data, payer=str(bot.member_id("小王")))
    assert by_name(data, js("preview", data, f)["ok"]["shares"]) == {"Remus": 33, "阿明": 33, "小王": 34}
    form(bot, js("compose", data, f)["ok"], "F1")
    assert shares(bot) == {"Remus": 33, "阿明": 33, "小王": 34}


@needs_node
def test_zero_person_comes_back_with_more_money(bot, client, settings, fake_extractor):
    """小王的品項太便宜，現在 0 元、不是分攤者；總額改大後就有錢，表單要列得出他。"""
    bot.setup_roster()
    book(bot, fake_extractor, total="1.00")
    lines = (("大餐", "9999"), ("糖", "2"))
    split_by_items(bot, {1: ["Remus"], 2: ["小王"]}, lines=lines)
    assert shares(bot) == {"Remus": 100}
    data = form_page(client, settings)
    wang = bot.member_id("小王")
    assert wang not in data["edit"]["splitters"] and str(wang) in data["edit"]["itemWeights"]
    same = js("preview", data, fields(data))["ok"]
    assert same["rows"][str(wang)]["minor"] == 0 and wang in same["ids"]
    f = fields(data, amount="1000")
    p = js("preview", data, f)["ok"]
    assert by_name(data, p["shares"]) == {"Remus": 99980, "小王": 20}
    look = show([["set", "#amount", "1000"]], data, js_page="add", search="?t=x&e=1")
    form(bot, js("compose", data, f)["ok"], "F1")
    assert shares(bot) == {"Remus": 99980, "小王": 20}
    assert [x["shares"] for x in look] == [["1.00", "0.00"], ["999.80", "0.20"]]          # 整頁：每人一列都在
    for target in ("equal", "weights", "amounts"):
        got = js("convertComplex", data, f, target)["ok"]
        assert got["picked"] == [str(bot.member_id("Remus")), str(wang)], target
    assert got["amounts"] == {str(bot.member_id("Remus")): "999.80", str(wang): "0.20"} and got["zero"] == []
    zero = js("convertComplex", data, fields(data), "amounts")["ok"]
    assert zero["zero"] == [str(wang)] and zero["amounts"][str(wang)] == "0.00"
    unread = js("convertComplex", data, fields(data, amount=""), "amounts")["ok"]          # 總額空著：用現在的份額
    assert unread["amounts"] == zero["amounts"] and unread["zero"] == zero["zero"]


@needs_node
def test_stopped_member_filtered_like_ledger(dinner, client, settings):
    """有人停用後：0 元的人從「大家」濾掉，現在有份額的人留著；兩邊同一組人。只改說明不重算，畫面也照現在的份額。"""
    split_by_items(dinner, {1: ["Remus"], 2: ["Remus"], 3: ["Remus"], 4: ["阿明"], 5: ["Remus", "阿傑"]})
    assert "小王" not in shares(dinner)
    before = shares(dinner)
    with dinner.db() as conn:
        conn.execute("UPDATE members SET active=0 WHERE nickname IN ('小王', '阿傑')")
        spec = split_of(dinner)
        spec["items"][0]["m"], spec["items"][4]["m"] = [dinner.member_id("小王")], [dinner.member_id("Remus"),
                                                                                 dinner.member_id("小王")]
        conn.execute("UPDATE expenses SET split_spec=?", (json.dumps(spec, ensure_ascii=False),))
        conn.commit()
    data = form_page(client, settings)
    assert str(dinner.member_id("小王")) not in data["edit"]["itemWeights"]
    assert str(dinner.member_id("阿傑")) in data["edit"]["itemWeights"]
    keep = fields(data, description="宵夜")
    assert by_name(data, js("preview", data, keep)["ok"]["shares"]) == before
    f = fields(data, amount="77.77")
    p = js("preview", data, f)["ok"]
    form(dinner, js("compose", data, f)["ok"], "F1")
    assert "已修改" in dinner.line.texts()[-1] and shares(dinner) == by_name(data, p["shares"]) != before


@needs_node
def test_split_big_matches_random_cases():
    many = list(range(1, 21))                   # 20 人、每項人數都不同：公倍數很大，權重超過 JS 的安全整數
    cases = [*random_cases(200, 20261226), {"amount": 12345678, "payer": 3, "unit": 1, "pool": many, "items": [
        {"n": str(k), "a": 99_999_999 - k, "m": many[:k]} for k in many]}]
    calls = [[c["amount"], {str(m): str(w) for m, w in item_split.int_weights(c["items"], c["pool"]).items()},
              c["payer"], c["unit"]] for c in cases]
    assert any(int(w) > 2**53 for _, ws, _, _ in calls for w in ws.values())       # 真的有超過 JS 安全整數的
    for c, got in zip(cases, js_many("splitBig", calls), strict=True):
        ids, split = item_split.item_split(c["amount"], c["payer"], c["items"], c["pool"], c["unit"])
        if split is not None:
            assert {m: v for m, v in got["ok"] if v} == {p["members"][0]: p["amount"] for p in split["portions"]}


@needs_node
def test_split_big_reads_weights_exactly():
    """差 1 的大權重不能變成平手：平手會改給付款人。"""
    assert js("splitBig", 1, {"1": "9007199254740992", "2": "9007199254740993"}, 1, 1)["ok"] == [[1, 0], [2, 1]]


# ---- 說明、送出 ----

@needs_node
def test_text_has_no_original_total_note(dinner, client, settings):
    data = form_page(client, settings)
    text = js("complexText", data, fields(data, amount="220"))["ok"]
    assert text == "阿明：啤酒；小王：榴槤冰（2 人分）；阿傑：榴槤冰（2 人分）；其他大家平分"


@needs_node
def test_description_only_keeps_items(dinner, client, settings):
    data, before, spec = form_page(client, settings), shares(dinner), split_of(dinner)
    form(dinner, js("compose", data, fields(data, description="宵夜"))["ok"], "F1")
    assert exp(dinner)["description"] == "宵夜" and shares(dinner) == before and split_of(dinner) == spec


@needs_node
@pytest.mark.parametrize("target", ["amounts", "weights", "equal"])
def test_converting_drops_items(dinner, client, settings, target):
    data, before = form_page(client, settings), shares(dinner)
    f = fields(data)
    f.update(js("convertComplex", data, f, target)["ok"])
    if target == "amounts":                                       # 只轉換、每人金額一樣：也不再是逐項分
        f["payer"] = str(dinner.member_id("小王"))
    text = js("compose", data, f)["ok"]
    assert "不變" not in text
    p = js("preview", data, f)["ok"]
    form(dinner, text, "F1")
    assert "已修改" in dinner.line.texts()[-1] and "items" not in (split_of(dinner) or {})
    assert shares(dinner) == by_name(data, p["shares"]) == (before if target == "amounts" else dict.fromkeys(before, 2750))
