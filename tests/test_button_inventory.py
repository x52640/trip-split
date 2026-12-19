"""每張卡、每顆按鈕都要按得動：stress 清單的所有卡片＋quick reply，抽出 postback data，逐一確認 dispatcher 認得
（setup.parse 或 postback_command），不會走到「不認得的 postback」。以後加卡片、加按鈕也守得住。"""

import pytest

from app import card_samples, flex, purge, setup
from app.worker.events import STALE_BUTTON, postback_command, stale_postback

GONE = ("天氣", "旅遊", "景點", "美食", "行程", "聊天", "閒聊", "🌤", "下雨")


def _walk(node):
    if isinstance(node, dict):
        yield node
        for v in node.values():
            yield from _walk(v)
    elif isinstance(node, list):
        for v in node:
            yield from _walk(v)


def _actions(msg):
    return [n["action"] for n in _walk(msg) if isinstance(n.get("action"), dict)] + \
           [n for n in _walk(msg) if n.get("type") in ("postback", "message", "uri", "datetimepicker") and "label" in n]


def _quick_actions():
    acts = [*flex.nav_quick(), flex.menu_quick(), *flex.choice_quick("Tok3n_preview", [("o1", "A")])]
    for merged in (False, True):
        for base in ("TWD", "JPY", "MYR"):
            acts += flex.settle_quick("https://liff.line.me/x", merged, base)
    return acts


def _all_actions():
    out = []
    for name, msg in card_samples.stress_cases().items():
        if msg is not None:
            out += [(name, a) for a in _actions(msg)]
    return out + [("quick", a) for a in _quick_actions()]


def _event(data, picker=False):
    pb = {"data": data, **({"params": {"date": "2027-01-02"}} if picker else {})}   # datetimepicker 會帶選的日期
    return {"type": "postback", "postback": pb}


def test_inventory_not_empty():
    acts = _all_actions()
    assert len(acts) > 150 and {a["type"] for _, a in acts} >= {"postback", "uri", "datetimepicker"}


@pytest.mark.parametrize("name,action", _all_actions(), ids=lambda v: v if isinstance(v, str) else "")
def test_every_button_is_handled(name, action):
    label = action.get("label", "")
    assert not any(w in label for w in GONE), (name, label)
    if action["type"] in ("postback", "datetimepicker"):
        ev = _event(action["data"], action["type"] == "datetimepicker")
        assert setup.parse(ev) is not None or purge.parse(ev) is not None or postback_command(ev) is not None, \
            (name, label, action["data"])
    elif action["type"] == "message":            # 群組裡 message action 不帶 @我，機器人收不到：不該出現
        pytest.fail(f"{name}: message 按鈕 {label}")
    else:
        assert action["type"] == "uri" and action["uri"].startswith("https://"), (name, label)


def test_stale_postback_is_friendly_not_unknown():
    # 已拿掉功能的舊按鈕（格式正確、名字不是現有指令）→ 友善提示；亂碼／參數壞掉的照舊忽略
    assert stale_postback(_event("cmd=weather"))
    assert stale_postback(_event("cmd=travel&q=x"))
    assert not stale_postback(_event("cmd=settle"))
    assert not stale_postback(_event("cmd=setup&step=nope"))
    assert not stale_postback(_event("cmd=purge&step=nope"))
    assert not stale_postback(_event("foo")) and not stale_postback(_event("cmd=" + "x" * 400))
    assert "選單" in STALE_BUTTON


@pytest.fixture
def ready(bot):
    bot.setup_roster()
    bot.n = 100
    return bot


def test_stale_postback_replies(ready, fake_line):
    from tests.test_flex import post_events, postback_event
    n = len(fake_line.replies)
    post_events(ready.client, [postback_event("S1", "cmd=weather")])
    ready.drain()
    assert len(fake_line.replies) == n + 1 and fake_line.texts()[-1] == STALE_BUTTON
