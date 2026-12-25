"""RD-03（ISS-0033）：模型連不上時，「晚餐 400 我跟奶奶 分」（分前面有空格）跟黏在一起的「我跟奶奶分」一樣，
奶奶不在名單上就出新增卡，不默默當說明、記成全部分。"""

from __future__ import annotations

from datetime import date

import pytest

from app.text_parser import parse_entry

from .test_vm_add import shares
from .test_vm_inline_add_rule import entries, press, ready, settings, token  # noqa: F401

NAMES = ["remus", "阿明", "小王", "阿傑"]


def split(text: str):
    p = parse_entry(text, NAMES, date(2026, 12, 23))
    return p.split.kind, [w.value or "我" for w in p.split.people], p.description


@pytest.mark.parametrize("text, people", [
    ("晚餐 400 我跟奶奶 分", ["我", "奶奶"]), ("晚餐 400 阿明跟奶奶 分", ["阿明", "奶奶"]),
    ("晚餐 400 奶奶和我 平分", ["奶奶", "我"]), ("晚餐 400 我跟奶奶 小美 分", ["我", "奶奶", "小美"]),
    ("晚餐 400 我跟奶奶 一起分", ["我", "奶奶"]), ("晚餐 400 我跟阿明 分", ["我", "阿明"]),
])
def test_connected_names_are_people(text, people):
    assert split(text) == ("list", people, "晚餐")


@pytest.mark.parametrize("text, desc", [
    ("晚餐 400 我跟大家 分", "晚餐 我跟大家"), ("晚餐 400 我跟其他人 分", "晚餐 我跟其他人"),      # 整群
    ("晚餐 400 拉麵和餃子 分", "晚餐 拉麵和餃子"),                                             # 沒有已知的人
    ("晚餐 400 我跟公司同事們 分", "晚餐 我跟公司同事們"),                                     # 太長，不像名字
    ("晚餐 400 我、奶奶 分", "晚餐 我、奶奶"),                                                 # 沒有跟／和
])
def test_others_unchanged(text, desc):
    assert split(text) == ("default", [], desc)


@pytest.mark.parametrize("text", ["晚餐 400 我跟奶奶 分", "晚餐 400 我跟奶奶分"])
def test_card_then_only_the_two(ready, text):
    out = ready.send(text)
    assert out.startswith("名單上沒有「奶奶」") and entries(ready) == []
    press(ready, "named")
    assert shares(ready) == {"Remus": 20000, "奶奶": 20000} and entries(ready)[0]["description"] == "晚餐"


@pytest.mark.parametrize("who", [
    "我跟大家", "我跟你們", "我跟他們", "我跟每個人", "我跟各位", "我跟全家", "我跟全家人", "我跟一家人", "我跟咱們",
    "我跟全團", "我跟剩下的人", "我跟別人",
])
def test_everyone_still_splits_all(ready, who):
    """代稱、整群不是人名：不出新增卡（不然會建出叫「你們」的成員），照舊全部分。"""
    ready.send(f"晚餐 400 {who} 分")
    assert token(ready) is None and len(shares(ready)) == 4


@pytest.mark.parametrize("who", ["我們跟阿明", "我跟三個人", "我跟兩位", "我跟另外兩位", "我跟他"])
def test_some_people_not_recorded(ready, who):
    """只講了幾個人、規則不知道是誰：不出新增卡，也不記成全部分（RD-09）。"""
    assert "還沒記" in ready.send(f"晚餐 400 {who} 分")
    assert token(ready) is None and entries(ready) == []
