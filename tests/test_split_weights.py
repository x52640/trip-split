"""按份數分攤＋「每人 X 元」（SPEC §8.4a 2026-12-10、待辦 14）：每組（portion、rest）可帶整數份數 weights，
portion 可標 per_member（amount 是每人金額）。份數比例分、最小單位取整、零頭最大餘數法、平手照 §8.4 排序。"""

from __future__ import annotations

import json
import random

import pytest

from app import intent as intent_mod
from app import ledger
from app.extractor import ExtractorError
from app.extractor.base import parse_text_intent
from app.ledger import LedgerError, compute_shares, split_equal, split_weighted

from .conftest import intent
from .test_custom_split import expenses, ready, settings, shares, spec, texts_of  # noqa: F401（fixture）


def w(pairs) -> list[dict]:
    return [{"member": k, "weight": n} for k, n in pairs]


def custom(amount=None, portions=(), rest=None, rest_weights=(), **kw) -> dict:
    """portions：[(金額, [key…], per_member, [(key, 份數)])]；rest：剩下的錢由誰分（[]＝沒有剩下）。"""
    r = intent(amount=amount, **kw)
    r["portions"] = [{"amount": p[0], "members": list(p[1]), "per_member": p[2] if len(p) > 2 else False,
                      "weights": w(p[3]) if len(p) > 3 else []} for p in portions]
    r["rest"] = {"members": list(rest), "weights": w(rest_weights)} if rest is not None else None
    return r


# ---- 計算 ----

def test_all_weight_one_same_as_split_equal():
    rng = random.Random(14)
    for _ in range(500):
        n = rng.randint(1, 8)
        ids = rng.sample(range(1, 12), n)
        payer = rng.choice([*ids, 99])
        amount = rng.randint(1, 10 ** 6)
        assert split_weighted(amount, ids, payer, {m: 1 for m in ids}) == split_equal(amount, ids, payer)
        assert split_weighted(amount, ids, payer, None) == split_equal(amount, ids, payer)
        rest_only = {"portions": [], "rest": ids, "rest_weights": {m: 1 for m in ids}}
        assert compute_shares(amount, ids, payer, rest_only) == split_equal(amount, ids, payer)


def test_weighted_sum_and_proportional():
    rng = random.Random(7)
    for _ in range(500):
        n = rng.randint(1, 8)
        ids = rng.sample(range(1, 12), n)
        weights = {m: rng.randint(1, 20) for m in ids}
        amount = rng.randint(1, 10 ** 6)
        out = split_weighted(amount, ids, ids[0], weights)
        assert sum(v for _, v in out) == amount and sorted(m for m, _ in out) == sorted(ids)
        total_w = sum(weights.values())
        for m, v in out:                              # 每人離精確值不到 1 個最小單位
            assert abs(v - amount * weights[m] / total_w) < 1


def test_charter_bus_jie_two_shares():
    """包車 2700 阿傑（8）出兩份、其他 7 人一份 → 阿傑 600、其他各 300。"""
    ids = list(range(1, 9))
    out = dict(compute_shares(270000, ids, 1, {"portions": [], "rest": ids, "rest_weights": {8: 2}}))
    assert out[8] == 60000 and all(out[m] == 30000 for m in range(1, 8))


def test_largest_remainder_and_tie_order():
    # 10.01 給 1、2、3，2 出兩份：2 的餘數最大 → 2 拿零頭
    assert split_weighted(1001, [1, 2, 3], 1, {2: 2}) == [(1, 250), (2, 501), (3, 250)]
    # 10.02 給 1（兩份）、2、3：2、3 餘數平手 → 付款人 3 先拿
    assert split_weighted(1002, [1, 2, 3], 3, {1: 2}) == [(3, 251), (1, 501), (2, 250)]
    # 平手、付款人不在裡面 → member_id 小的先拿
    assert split_weighted(1002, [1, 2, 3], 9, {1: 2}) == [(1, 501), (2, 251), (3, 250)]


def test_per_member_portion():
    """我出 400、其他 3 人一人 100（沒有剩下）→ 總額 700。"""
    split = {"portions": [{"amount": 40000, "members": [1]},
                          {"amount": 10000, "members": [2, 3, 4], "per_member": True}], "rest": []}
    assert compute_shares(70000, [1, 2, 3, 4], 1, split) == [(1, 40000), (2, 10000), (3, 10000), (4, 10000)]
    with pytest.raises(LedgerError, match="跟總額"):
        compute_shares(50000, [1, 2, 3, 4], 1, split)
    # 每人金額＋份數：阿明 2 份 → 200
    split2 = {"portions": [{"amount": 10000, "members": [2, 3], "per_member": True, "weights": {2: 2}}], "rest": [1]}
    assert compute_shares(50000, [1, 2, 3], 1, split2) == [(1, 20000), (2, 20000), (3, 10000)]


def test_weights_in_portion_and_rest():
    # 酒 900 阿明 2 份、小王 1 份；剩 600 由 Remus、阿傑分，阿傑 2 份
    split = {"portions": [{"amount": 90000, "members": [2, 3], "weights": {2: 2}}], "rest": [1, 4],
             "rest_weights": {4: 2}}
    assert compute_shares(150000, [1, 2, 3, 4], 1, split) == [(1, 20000), (2, 60000), (3, 30000), (4, 40000)]


@pytest.mark.parametrize("split, msg", [
    ({"portions": [], "rest": [1, 2], "rest_weights": {1: 0}}, "1–20"),
    ({"portions": [], "rest": [1, 2], "rest_weights": {1: 21}}, "1–20"),
    ({"portions": [], "rest": [1, 2], "rest_weights": {3: 2}}, "這一組"),
    ({"portions": [{"amount": 100, "members": [1], "weights": {2: 2}}], "rest": [2]}, "這一組"),
])
def test_weights_invalid(split, msg):
    with pytest.raises(LedgerError, match=msg):
        compute_shares(28000, [1, 2], 2, split)


def test_make_split_storage_format():
    # 份數 1、per_member false 不存：舊格式不變；只有份數 1 的 rest → 平分（None）
    assert ledger.make_split([(100, [1])], [2]) == {"portions": [{"amount": 100, "members": [1]}], "rest": [2]}
    assert ledger.make_split([], [1, 2], {1: 1}) is None
    s = ledger.make_split([(100, [1, 2], True, {2: 2})], [3], {3: 3})
    assert s == {"portions": [{"amount": 100, "members": [1, 2], "per_member": True, "weights": {2: 2}}],
                 "rest": [3], "rest_weights": {3: 3}}
    assert ledger.load_split(ledger.dump_split(s)) == s            # JSON 字串 key 轉回整數


def test_split_note():
    names = {1: "Remus", 2: "阿明", 3: "小明", 8: "阿傑"}.get
    assert ledger.split_note({"portions": [], "rest": list(range(1, 9)), "rest_weights": {8: 2}}, 270000,
                             lambda m: names(m) or f"m{m}") == "2,700.00 由 8 人分（阿傑 2 份）"
    assert ledger.split_note({"portions": [{"amount": 50000, "members": [2, 3], "per_member": True}], "rest": []},
                             100000, names) == "阿明、小明 各 500.00"
    assert ledger.split_note({"portions": [{"amount": 40000, "members": [1]},
                                           {"amount": 10000, "members": [2, 3], "per_member": True}],
                              "rest": [8], "rest_weights": {}}, 70000, names) == \
        "Remus 400.00；阿明、小明 各 100.00；其餘 100.00 由 阿傑 平分"
    assert ledger.split_note({"portions": [{"amount": 90000, "members": [2, 3], "weights": {2: 2}}], "rest": [1, 8],
                              "rest_weights": {8: 2}}, 150000, names) == \
        "阿明、小明 分 900.00（阿明 2 份）；其餘 600.00 由 Remus、阿傑 分（阿傑 2 份）"


# ---- 模型輸出解析 ----

def test_parse_weights_and_per_member():
    ti = parse_text_intent(custom("1000", [("500", ["m2", "m3"], True, [("m2", 2), ("m3", 1)])], [],
                                  rest_weights=[]))
    assert ti.portions == [("500", ["m2", "m3"])] and ti.portion_per_member == [True]
    assert ti.portion_weights == [{"m2": 2}] and ti.rest_weights == {}
    ti = parse_text_intent(custom("2700", [], ["m1", "m2", "m4"], rest_weights=[("m4", 2)]))
    assert ti.rest_weights == {"m4": 2} and ti.portions == []
    # 舊輸出：portion／rest 沒有 per_member、weights 也可以
    old = intent(amount="280")
    old["portions"], old["rest"] = [{"amount": "100", "members": ["m1"]}], {"members": ["m2"]}
    ti = parse_text_intent(old)
    assert ti.portion_per_member == [False] and ti.portion_weights == [{}] and ti.rest_weights == {}


def test_parse_weights_bad_types():
    with pytest.raises(ExtractorError):
        parse_text_intent(custom("280", [], ["m1", "m2"], rest_weights=[("m1", "2")]))
    with pytest.raises(ExtractorError):
        parse_text_intent(custom("280", [], ["m1", "m2"], rest_weights=[("m1", 2), ("m1", 3)]))
    bad = custom("280", [("100", ["m1"])], ["m2"])
    bad["portions"][0]["per_member"] = "yes"
    with pytest.raises(ExtractorError):
        parse_text_intent(bad)
    # 份數超出範圍、人不在這組：解析放行，護欄改問
    ti = parse_text_intent(custom("280", [], ["m1", "m2"], rest_weights=[("m3", 30)]))
    assert ti.rest_weights == {"m3": 30}


def test_schema_has_fields():
    from app.extractor.schemas import PORTIONS_SCHEMA, REST_SCHEMA
    props = PORTIONS_SCHEMA["items"]["properties"]
    assert {"per_member", "weights"} <= set(PORTIONS_SCHEMA["items"]["required"]) and props["per_member"]
    assert REST_SCHEMA["anyOf"][0]["required"] == ["members", "weights"]


# ---- LLM 路徑（4 人：m1 Remus、m2 阿明、m3 小王、m4 阿傑）----

def test_llm_jie_two_shares(ready, fake_extractor, fake_line):
    fake_extractor.text_results = [custom("2700", [], ["m1", "m2", "m3", "m4"], rest_weights=[("m4", 2)],
                                          payer="m1", description="包車")]
    assert "#1" in ready.send("包車 2700 阿傑出兩份 其他人一人一份")
    assert shares(ready) == {"Remus": 54000, "阿明": 54000, "小王": 54000, "阿傑": 108000}
    assert spec(ready) == {"portions": [], "rest": [1, 2, 3, 4], "rest_weights": {"4": 2}}
    assert "2,700.00 由 4 人分（阿傑 2 份）" in texts_of(fake_line)
    audit = json.loads(ready.rows("SELECT after_json FROM audit_log WHERE action='create'")[0][0])
    assert audit["split"]["rest_weights"] == {"4": 2}


def test_llm_per_member_without_total(ready, fake_extractor, fake_line):
    """「午餐我出400其他人一人100」（阿明說）：總額＝400＋3×100＝700（原文沒有 700）。"""
    fake_extractor.text_results = [custom("700", [("400", ["m2"]), ("100", ["m1", "m3", "m4"], True)], [],
                                          description="午餐")]
    assert "#1" in ready.send("午餐我出400其他人一人100", user="Uming")
    e = expenses(ready)[0]
    assert (e["amount_minor"], e["payer_member_id"]) == (70000, 2)
    assert shares(ready) == {"Remus": 10000, "阿明": 40000, "小王": 10000, "阿傑": 10000}
    assert "阿明 400.00；Remus、小王、阿傑 各 100.00" in texts_of(fake_line)


def test_llm_each_500(ready, fake_extractor, fake_line):
    fake_extractor.text_results = [custom("1000", [("500", ["m2", "m3"], True)], [], payer="m1",
                                          description="門票")]
    assert "#1" in ready.send("門票 阿明 小王 各 500 我先付")
    assert shares(ready) == {"阿明": 50000, "小王": 50000}
    assert "阿明、小王 各 500.00" in texts_of(fake_line)


def test_per_member_amount_text_converted(ready, fake_extractor):
    p = custom("1000", [("500", ["m2", "m3"], True)], [], payer="m1")
    p["portions"][0]["amount_text"] = "五百"
    fake_extractor.text_results = [p]
    assert "#1" in ready.send("門票 阿明 小王 各五百 我先付")
    assert shares(ready) == {"阿明": 50000, "小王": 50000}


def test_per_member_amount_not_written_asks(ready, fake_extractor):
    fake_extractor.text_results = [custom("1200", [("600", ["m2", "m3"], True)], [], payer="m1")]
    assert intent_mod.ASK_SHARES in ready.send("門票 1200 阿明 小王 各 500 我先付")
    assert expenses(ready) == []


def test_per_member_wrong_total_asks(ready, fake_extractor):
    """沒寫總額、模型算錯（400＋3×100≠800）→ 總額不是原文也不是加總 → 問金額。"""
    fake_extractor.text_results = [custom("800", [("400", ["m2"]), ("100", ["m1", "m3", "m4"], True)], [])]
    assert intent_mod.ASK_AMOUNT in ready.send("午餐我出400其他人一人100", user="Uming")
    assert expenses(ready) == []


def test_per_member_not_used_as_remainder(ready, fake_extractor):
    """「模型自己算了剩下的」容錯不套在每人金額上。"""
    fake_extractor.text_results = [custom("300", [("100", ["m1"]), ("100", ["m2", "m3"], True, [])], [])]
    assert "#1" in ready.send("晚餐 300 我 100")
    fake_extractor.text_results = [custom("300", [("100", ["m1"]), ("50", ["m2", "m3"], True)], [])]
    assert intent_mod.ASK_SHARES in ready.send("晚餐 300 我 100")


@pytest.mark.parametrize("rest_weights", [[("m4", 21)], [("m4", 0)]])
def test_weight_out_of_range_asks(ready, fake_extractor, rest_weights):
    fake_extractor.text_results = [custom("2700", [], ["m1", "m2", "m3", "m4"], rest_weights=rest_weights)]
    assert intent_mod.ASK_SHARES in ready.send("包車 2700 阿傑出很多份")
    assert expenses(ready) == []


def test_weight_member_not_in_group_asks(ready, fake_extractor):
    fake_extractor.text_results = [custom("2700", [], ["m1", "m2", "m3"], rest_weights=[("m4", 2)])]
    assert intent_mod.ASK_SHARES in ready.send("包車 2700 阿傑出兩份")
    assert expenses(ready) == []


def test_multi_items_with_weights_not_split_silently(ready, fake_extractor):
    r = custom(None, [], ["m1", "m4"], rest_weights=[("m4", 2)])
    r["items"] = [{"description": "午餐", "amount": "480", "payer": None, "participants": None, "exclude": []},
                  {"description": "酒", "amount": "1200", "payer": None, "participants": None, "exclude": []}]
    fake_extractor.text_results = [r]
    assert intent_mod.MULTI_SHARES in ready.send("午餐480 酒1200 阿傑兩份")
    assert expenses(ready) == []


# ---- 打字改帳 ----

def test_edit_weights(ready, fake_extractor, fake_line):
    fake_extractor.text_results = [intent(amount="400", payer="m1")]
    ready.send("晚餐 400 我付")
    ready.send("改 #1 分 阿傑x2 我 小王")
    assert shares(ready) == {"Remus": 10000, "小王": 10000, "阿傑": 20000}
    assert spec(ready) == {"portions": [], "rest": [4, 1, 3], "rest_weights": {"4": 2}}
    assert "400.00 由 阿傑、Remus、小王 分（阿傑 2 份）" in texts_of(fake_line)
    ready.send("改 #1 分 我 阿傑 ×3")                          # 空一格、全形 ×
    assert shares(ready) == {"Remus": 10000, "阿傑": 30000}
    ready.send("改 #1 分 阿明 100 阿傑x2 我")                   # 指定金額＋份數
    assert shares(ready) == {"阿明": 10000, "阿傑": 20000, "Remus": 10000}
    ready.send("改 #1 金額 700")                               # 改金額：保留份數，剩下 600 重新分
    assert shares(ready) == {"阿明": 10000, "阿傑": 40000, "Remus": 20000}
    ready.send("改 #1 分 平分")
    assert spec(ready) is None and shares(ready) == {"阿明": 23333, "阿傑": 23333, "Remus": 23334}


@pytest.mark.parametrize("arg, msg", [
    ("分 x2 我", "前面要寫是誰的"),
    ("分 阿傑x21 我", "份數要是 1–20"),
    ("分 阿傑x0 我", "份數要是 1–20"),
    ("分 全部x2", "不能寫份數"),
    ("分 阿傑 100 x2 我", "不用再寫份數"),
])
def test_edit_weights_invalid(ready, fake_extractor, arg, msg):
    fake_extractor.text_results = [intent(amount="400", payer="m1")]
    ready.send("晚餐 400 我付")
    before = shares(ready)
    assert msg in ready.send(f"改 #1 {arg}")
    assert shares(ready) == before


def test_llm_options_with_weights_show_amounts(ready, fake_extractor, fake_line):
    """提問選項帶份數／每人金額：卡片列出算出來的每人金額，按了照樣過護欄入帳。"""
    from .test_choices_flex import choice_buttons, tap
    r = intent(amount="2700", payer="m1", description="包車", clarify="阿傑是出兩份，還是多出 2 元？")
    r["options"] = [{"label": "阿傑兩份", "resolved": {"intent": "expense", "amount": "2700", "payer": "m1",
                                                       "portions": [], "rest": {"members": ["m1", "m2", "m3", "m4"],
                                                                                "weights": w([("m4", 2)])}}},
                    {"label": "大家平分", "resolved": {"intent": "expense", "amount": "2700", "payer": "m1"}}]
    fake_extractor.text_results = [r]
    ready.send("包車 2700 阿傑2")
    btns = choice_buttons(fake_line)
    assert "阿傑兩份：Remus 540、阿明 540、小王 540、阿傑 1,080" in texts_of(fake_line)
    assert "#1" in tap(ready, btns["阿傑兩份"])
    assert shares(ready) == {"Remus": 54000, "阿明": 54000, "小王": 54000, "阿傑": 108000}


def test_card_title_custom_for_weights_only(ready, fake_extractor, fake_line):
    """只有份數（沒有指定金額）的帳，卡片也標「分攤（自訂）」。"""
    fake_extractor.text_results = [custom("2700", [], ["m1", "m2", "m3", "m4"], rest_weights=[("m4", 2)])]
    ready.send("包車 2700 阿傑出兩份 其他人一人一份")
    card = texts_of(fake_line)
    assert "分攤（自訂）" in card and "指定金額" not in card
