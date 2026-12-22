"""Flex 的低階零件：文字／列／數字格、bubble 外框、按鈕、組訊息（大小限制檢查）。

限制（保守值；超過就回 None，由呼叫端改送純文字）：carousel 最多 12 個 bubble、
單一 bubble JSON ≤ 25 KB、整則訊息 ≤ 45 KB、altText ≤ 400 字。Flex 的 text 不可為空字串。
"""

from __future__ import annotations

import copy
import json
import re

from ..settle import amount, signed

MAX_BUBBLES = 12
MAX_BUBBLE_BYTES = 25_000
MAX_MESSAGE_BYTES = 45_000
MAX_ALT = 400
GREEN, RED, GREY, DARK = "#1DB446", "#E5383B", "#8C8C8C", "#111111"
ORANGE = "#E8890C"
BLUE = "#2F6FED"
CHIP_BG = "#F2F3F5"
FOOTER = "結算只是報表，不代表已付款"

# 人多的群組（2026-12-17）：群組人數 ≥ COMPACT_FROM 時，聊天室的卡只放要處理的事／重點，
# 每人一列的表交給網頁帳本。群組人數＝已登記且啟用的成員數（ledger.active_count；不是設定的預期人數）。
COMPACT_FROM = 6
LEDGER_OPEN_LABEL = "📒 開帳本網頁"
LEDGER_HINT = "每人應負擔／實付／淨額、逐筆明細：按〔📒 開帳本網頁〕"


def compact(group_size: int | None) -> bool:
    """人多（≥ COMPACT_FROM）→ 精簡卡。group_size 沒給（None）＝舊呼叫端 → 完整卡。"""
    return bool(group_size) and group_size >= COMPACT_FROM


def _t(text: str, size: str = "xs", **kw) -> dict:
    return {"type": "text", "text": text or "—", "size": size, **kw}


def _row(cells: list[dict], margin: str | None = "xs") -> dict:
    box = {"type": "box", "layout": "horizontal", "contents": cells}
    if margin:
        box["margin"] = margin
    return box


def _num(text: str, flex: int = 3, **kw) -> dict:
    """數字欄：放不下時縮小字級（shrink-to-fit），不會被截成「10…」。
    不用粗體：LINE 量寬度時不算粗體，粗體數字剛好卡邊會被直接切掉最後一個字（「−999.00」→「−999.0」）；
    要強調用顏色。欄寬要讓一般情況（−12,345.00）原尺寸放得下，縮字只是保險。
    wrap 不寫＝預設 false（shrink-to-fit 只在不換行時生效）；省 bytes，大表才不會提早退回純文字。"""
    kw.pop("weight", None)
    kw.pop("wrap", None)
    return _t(text, flex=flex, align="end", adjustMode="shrink-to-fit", **kw)


def _fit(text: str, size: str = "xs", **kw) -> dict:
    """靠內容寬度（flex 0）的數字：永遠完整顯示，旁邊的文字欄去讓位（截斷或換行）。"""
    return _t(text, size, flex=0, align="end", **kw)


def _net(v: int, flex: int = 3, size: str = "xs", code: str = "") -> dict:
    color = GREEN if v > 0 else RED if v < 0 else GREY
    return _num(signed(v, code) or amount(code, 0), flex, color=color, size=size)


def _short(name: str, n: int = 4) -> str:
    return name if len(name) <= n else name[:n]


def _sep() -> dict:
    return {"type": "separator", "margin": "md"}


def _header(title: str, notes: list[str]) -> dict:
    contents = [_t(title, "md", weight="bold", color=DARK)]
    if notes:
        contents.append(_t("｜".join(notes), "xxs", color=GREY, wrap=True))
    return {"type": "box", "layout": "vertical", "contents": contents}


def _bubble(header: dict, body: list[dict], size: str = "mega", buttons: list[str] | None = None) -> dict:
    footer = [_t(FOOTER, "xxs", color=GREY)]
    if buttons:
        footer.append(button_row(buttons))
    return {
        "type": "bubble", "size": size,
        "header": header,
        "body": {"type": "box", "layout": "vertical", "spacing": "none", "contents": body},
        "footer": {"type": "box", "layout": "vertical", "contents": footer},
    }


def _wide(bubble: dict) -> dict:
    """giga＋內距 10px：手機上比 mega 多出約 40px 給表格。"""
    for part_name in ("header", "body", "footer"):
        bubble[part_name]["paddingAll"] = "10px"
    return bubble


def _limits():
    """大小限制從套件讀（呼叫當下）：測試會 monkeypatch app.flex.MAX_MESSAGE_BYTES／MAX_BUBBLE_BYTES。"""
    from .. import flex as pkg
    return pkg.MAX_BUBBLES, pkg.MAX_BUBBLE_BYTES, pkg.MAX_MESSAGE_BYTES


def _size(obj) -> int:
    return len(json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def message(bubbles: list[dict], alt: str) -> dict | None:
    """組成 flex 訊息；任何限制超過就回 None（呼叫端改送純文字）。"""
    max_bubbles, max_bubble_bytes, max_message_bytes = _limits()
    if not bubbles or len(bubbles) > max_bubbles or any(_size(b) > max_bubble_bytes for b in bubbles):
        return None
    contents = bubbles[0] if len(bubbles) == 1 else {"type": "carousel", "contents": bubbles}
    msg = {"type": "flex", "altText": alt[:MAX_ALT] or "結算", "contents": contents}
    return msg if _size(msg) <= max_message_bytes else None


def add_note(msg: dict, note: str) -> dict:
    """在訊息最後加一行灰色小字（文字訊息直接接在後面；卡片加在最後一個 bubble 的 footer）。超過限制就不加。"""
    if msg.get("type") in ("text", "textV2"):
        return {**msg, "text": msg["text"] + "\n" + note.replace("{", "{{").replace("}", "}}")
                if msg["type"] == "textV2" else msg["text"] + "\n" + note}
    if msg.get("type") != "flex":
        return msg
    out = copy.deepcopy(msg)
    alt = out["altText"] + "\n" + note
    out["altText"] = alt if len(alt) <= MAX_ALT else out["altText"][: MAX_ALT - len(note) - 2] + "…\n" + note
    c = out["contents"]
    bubble = c["contents"][-1] if c.get("type") == "carousel" else c
    footer = bubble.setdefault("footer", {"type": "box", "layout": "vertical", "contents": []})
    footer["contents"].append(_t(note, "xxs", color=GREY, wrap=True, margin="sm"))
    _, max_bubble_bytes, max_message_bytes = _limits()
    return out if _size(out) <= max_message_bytes and _size(bubble) <= max_bubble_bytes else msg


# ---- 按鈕（postback；群組裡 message action 不會帶 @我，機器人收不到）----

POSTBACKS = {
    "settle": ("結算", "（查看結算）"),
    "settle_detail": ("結算明細", "（查看結算明細）"),
    "today": ("今天明細", "（查看今天明細）"),
    "help": ("說明", "（查看使用說明）"),
    "confirm": ("✅ 確認", "（確認 #{seq}）"),
    "delete": ("🗑 刪除", "（刪除 #{seq}？）"),
    "delete_yes": ("確定刪除", "（確定刪除 #{seq}）"),
    "spending": ("📊 花了多少", "（查看花了多少）"),
    "pending": ("⏳ 待確認", "（查看待確認）"),
    "settle_twd": ("💱 結算 台幣", "（查看結算 台幣）"),
    "settle_orig": ("💰 原幣結算", "（查看原幣結算）"),
    "fx": ("💵 匯率", "（查匯率）"),
    "members": ("👥 成員", "（查看成員）"),
    "menu": ("⚡ 選單", "（打開快捷選單）"),
    "text_hint": ("📝 怎麼記帳", "（怎麼打字記帳）"),
    "remit": ("🏦 收款帳號", "（收款帳號）"),
    "join": ("🙋 我要加入記帳", "（我要加入記帳）"),
}


def button(cmd: str) -> dict:
    label, display = POSTBACKS[cmd]
    return {"type": "button", "style": "secondary", "height": "sm", "flex": 1,
            "action": {"type": "postback", "label": label, "data": f"cmd={cmd}", "displayText": display}}


def postback_action(label: str, data: str, display: str) -> dict:
    return {"type": "postback", "label": label[:20], "data": data, "displayText": display}


def seq_data(cmd: str, seq: int, tr: str | None = None) -> str:
    """記帳卡 seq postback 的 data；tr＝群組的旅程記號（settlement-report §5.7a，伺服器比對；None＝不帶）。"""
    return f"cmd={cmd}&seq={seq}" + (f"&tr={tr}" if tr else "")


def seq_button(cmd: str, seq: int, style: str = "secondary", tr: str | None = None) -> dict:
    label, display = POSTBACKS[cmd]
    return {"type": "button", "style": style, "height": "sm", "flex": 1,
            "action": {"type": "postback", "label": label, "data": seq_data(cmd, seq, tr),
                       "displayText": display.format(seq=seq)}}


def uri_button(label: str, uri: str, style: str = "primary") -> dict:
    return {"type": "button", "style": style, "height": "sm", "flex": 1,
            "action": {"type": "uri", "label": label[:20], "uri": uri}}


def pb_button(label: str, data: str, display: str | None = None, style: str = "secondary") -> dict:
    return {"type": "button", "style": style, "height": "sm", "flex": 1,
            "action": {"type": "postback", "label": label[:20], "data": data,
                       "displayText": display or f"（{label}）"}}


def fx_set_button(fx: dict) -> dict:
    """〔設為結算匯率〕按鈕（多幣別 §5.3.3：一律帶幣別對 c／b／n／d；fx＝fx_receipt.rate_button 的資料）。"""
    return pb_button(f"設為結算匯率 {fx['text']}", f"cmd=fx_set&c={fx['c']}&b={fx['b']}&n={fx['n']}&d={fx['d']}",
                     f"（設為結算匯率 1 {fx['c']} = {fx['text']} {fx['b']}）", "primary")


def settle_latest_button(style: str = "secondary") -> dict:
    """〔看最新結算〕：登記還款的回覆、固定匯率成功後附（joint-settlement §5.5）。"""
    return pb_button("看最新結算", "cmd=settle", "（查看結算）", style)


FX_FIX_MAX = 3            # 結算卡最多幾顆〔固定匯率〕（FX-02）


def fx_fix_button(code: str, base: str, text: str, data: str) -> dict:
    """結算卡的〔固定 PHP 匯率 0.555872〕（FX-02）：按鈕字有 20 字上限（pb_button 會切）→ 放不下數字就只寫幣別；
    完整的「1 PHP = 0.555872 TWD」寫在 displayText。data＝settle_fx._data（c／b／n／d，精確分數）。"""
    label = f"固定 {code} 匯率 {text}"
    if len(label) > 20:
        label = f"固定 {code} 匯率"
    return pb_button(label, data, f"（固定匯率 1 {code} = {text} {base}）", "primary")


def _button_rows(buttons: list[dict], per_row: int = 2) -> list[dict]:
    return [{"type": "box", "layout": "horizontal", "spacing": "sm", "margin": "sm",
             "contents": buttons[i:i + per_row]} for i in range(0, len(buttons), per_row)]


def button_row(cmds: list) -> dict:
    """cmds：POSTBACKS 的指令名，或已組好的按鈕 dict（例 uri_button）。"""
    return {"type": "box", "layout": "horizontal", "spacing": "sm", "margin": "sm",
            "contents": [button(c) if isinstance(c, str) else c for c in cmds]}


def _chip(text: str) -> dict:
    return {"type": "box", "layout": "vertical", "backgroundColor": CHIP_BG, "cornerRadius": "md",
            "paddingAll": "6px", "margin": "sm", "contents": [_t(text, "xs", color=DARK, wrap=True)]}


def _menu_pb(cmd: str, label: str | None = None) -> tuple[str, str, str]:
    default, display = POSTBACKS[cmd]
    return label or default, f"cmd={cmd}", display


# 標籤裡有括號（例「1. Remus（別名：R）」）就不是「標籤：值」，整行照原樣顯示
_KV = re.compile(r"^([^：:\s（(][^：（(]{0,13})：(.+)$")


def _text_lines(lines: list[str]) -> list[dict]:
    out: list[dict] = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        if line.startswith(("・", "（", "(")):
            out.append(_t(line, "xxs", color=GREY, wrap=True, margin="sm"))
        elif (m := _KV.match(line)) and len(m[2]) <= 40:
            out.append(_row([_t(m[1], flex=3, color=GREY, wrap=True), _t(m[2], flex=7, wrap=True)], "sm"))
        else:
            out.append(_t(line, "sm", wrap=True, margin="sm"))
    return out
