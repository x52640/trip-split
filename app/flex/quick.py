"""quick reply（訊息下方的快捷按鈕）。"""

from __future__ import annotations

from .parts import POSTBACKS, _menu_pb, postback_action


def nav_quick() -> list[dict]:
    """說明、結算明細、花了多少回覆下方的 quick reply：結算／結算明細／今天明細（跟卡片按鈕同一組 postback）。"""
    return [postback_action(POSTBACKS[c][0], f"cmd={c}", POSTBACKS[c][1]) for c in ("settle", "settle_detail", "today")]


def settle_quick(form_url: str | None, merged: bool = False, base: str = "TWD") -> list[dict]:
    """結算回覆下方的 quick reply：📝 填表記帳（LIFF 有開才有）／另一種結算／📋 今天明細／👫 一起結算（joint-settlement §5.4）。
    目前是合併 → 給「原幣結算」；目前是原幣分開 → 給「結算 B」（B＝群組的結算幣別，原幣分開時是台幣）。"""
    form = [{"type": "uri", "label": "📝 填表記帳", "uri": form_url}] if form_url else []
    if merged:
        other = _menu_pb("settle_orig")
    elif base == "TWD":
        other = _menu_pb("settle_twd")              # 舊 postback（同「結算 台幣」）
    else:
        other = (f"💱 結算 {base}", f"cmd=settle&cur={base}", f"（查看結算 {base}）")
    return [*form, postback_action(*other), postback_action(*_menu_pb("today", "📋 今天明細")),
            postback_action("👫 一起結算", "cmd=joint_open", "（一起結算）")]


def choice_quick(token: str, options: list[tuple[str, str]]) -> list[dict]:
    return [postback_action(label, f"cmd=choice&id={token}&opt={opt}", f"（{label}）") for opt, label in options]


def with_quick_reply(messages: list, actions: list[dict] | None) -> list:
    """quick reply 只看最後一則訊息（LINE 規定）：字串先轉成文字訊息物件，最多 13 個。"""
    out = [m if isinstance(m, dict) else {"type": "text", "text": m} for m in messages]
    if out and actions:
        out[-1] = {**out[-1], "quickReply": {"items": [{"type": "action", "action": a} for a in actions[:13]]}}
    return out


def menu_quick() -> dict:
    return postback_action(*_menu_pb("menu"))
