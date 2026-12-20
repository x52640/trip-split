"""通用文字卡片（查詢／指令結果）、成員名單、學到的說法。"""

from __future__ import annotations

from .parts import DARK, GREY, MAX_ALT, RED, _button_rows, _sep, _t, _text_lines, message, pb_button


def text_card(text: str, buttons: list[dict] | None = None, accent: str = DARK,
              alt: str | None = None) -> dict | None:
    """指令結果的通用卡片：第一行當標題，「標籤：值」排成兩欄，其餘照行顯示。純文字永遠另外保留當備援。"""
    lines = [x for x in text.split("\n") if x.strip()]
    if not lines:
        return None
    body = _text_lines(lines[1:]) or [_t("—", "sm", color=GREY)]
    bubble = {
        "type": "bubble", "size": "mega",
        "header": {"type": "box", "layout": "vertical", "contents": [
            _t(lines[0], "md", weight="bold", color=accent, wrap=True)]},
        "body": {"type": "box", "layout": "vertical", "spacing": "none", "contents": body},
    }
    if buttons:
        bubble["footer"] = {"type": "box", "layout": "vertical", "spacing": "sm",
                            "contents": _button_rows(buttons)}
    return message([bubble], alt or text)


def members_message(title: str, members: list[dict], footer: list[str], alt: str,
                    actions: list[dict] | None = None, named: list[dict] | None = None,
                    named_title: str | None = None) -> dict | None:
    """成員名單：每人一列（粗體名字＋停用標籤），別名在下面一行小灰字；未登記等說明放最後。
    member：name, aliases（list）, active，可選 data（postback：整列可以點，例：開成員卡 cmd=vm_card）。
    named：不在「全部分」裡的人，另一段（小標題 named_title），列的樣子一樣、不編號。
    actions：底下的按鈕（postback／uri action；例〔👪 幫家人或朋友加入〕）。"""
    def row(m: dict, head_text: str, first: bool) -> dict:
        head = [_t(head_text, "sm", weight="bold", wrap=True, flex=1, color=DARK if m["active"] else GREY)]
        if not m["active"]:
            head.append(_t("停用", "xxs", color=RED, flex=0, gravity="center"))
        if m.get("data"):
            head.append(_t("›", "sm", color=GREY, flex=0, gravity="center"))
        rows = [{"type": "box", "layout": "horizontal", "spacing": "sm", "contents": head}]
        if m["aliases"]:
            rows.append(_t("別名：" + "、".join(m["aliases"]), "xxs", color=GREY, wrap=True))
        box = {"type": "box", "layout": "vertical", "contents": rows}
        if m.get("data"):
            box["action"] = {"type": "postback", "label": m["name"][:20], "data": m["data"],
                             "displayText": f"（{m['name'][:20]}的設定）"}
        return box if first else {**box, "margin": "md"}

    body: list[dict] = [row(m, f"{i}. {m['name']}", i == 1) for i, m in enumerate(members, 1)]
    if named:
        if body:
            body.append(_sep())
        body.append(_t(named_title or "", "xxs", color=GREY, margin="sm" if body else "none"))
        body += [row(m, m["name"], False) for m in named]
    if footer:
        if body:
            body.append(_sep())
        body += [_t(x, "xxs", color=GREY, wrap=True, margin="sm") for x in footer]
    bubble = {"type": "bubble", "size": "mega",
              "header": {"type": "box", "layout": "vertical", "contents": [
                  _t(title, "md", weight="bold", color=DARK, wrap=True)]},
              "body": {"type": "box", "layout": "vertical", "contents": body or [_t("—", "sm", color=GREY)]}}
    if actions:
        btns = [{"type": "button", "style": "secondary", "height": "sm", "flex": 1, "action": a} for a in actions]
        bubble["footer"] = {"type": "box", "layout": "vertical", "spacing": "sm", "contents": _button_rows(btns, 1)}
    return message([bubble], alt)


def learned_message(items: list[dict], alt: str, limit: int = 20) -> dict | None:
    """「學到的」清單：每列「id. 說法」＋「→ 理解｜n 次｜狀態」＋「忘記」按鈕。
    item：id, text, resolved（已轉成中文）, hits, disabled, executable；最多 limit 列。"""
    body = []
    for it in items[:limit]:
        state = "｜停用" if it["disabled"] else "" if it["executable"] else "｜只當參考"
        body.append({"type": "box", "layout": "horizontal", "margin": "md", "spacing": "sm", "contents": [
            {"type": "box", "layout": "vertical", "flex": 7, "contents": [
                _t(f"{it['id']}. {it['text']}", "sm", wrap=True),
                _t(f"→ {it['resolved']}｜{it['hits']} 次" + state, "xxs", color=GREY, wrap=True)]},
            {**pb_button("忘記", f"cmd=forget&id={it['id']}", f"（忘記 {it['id']}）"), "flex": 3,
             "gravity": "center"}]})
    if not body:
        return None
    bubble = {"type": "bubble", "size": "mega",
              "header": {"type": "box", "layout": "vertical", "contents": [
                  _t("🧠 學到的說法", "md", weight="bold", color=DARK)]},
              "body": {"type": "box", "layout": "vertical", "contents": body}}
    return message([bubble], alt)


def action_card(title: str, lines: list[str], actions: list[dict], note: str | None = None,
                accent: str = DARK, primary: int = 0, per_row: int = 1) -> dict | None:
    """標題＋逐行文字（不排兩欄）＋灰色小字＋按鈕（前 primary 顆主色）。歡迎卡、加人步驟卡、名單按鈕用。
    actions：postback_action（或 uri action）。超過限制 → None。"""
    body = [_t(x, "xs", color=GREY, wrap=True, margin="sm") if x.startswith("・")
            else _t(x, "sm", wrap=True, margin="sm") for x in lines]
    if note:
        body.append(_t(note, "xxs", color=GREY, wrap=True, margin="md"))
    bubble = {"type": "bubble", "size": "mega",
              "header": {"type": "box", "layout": "vertical", "contents": [
                  _t(title, "md", weight="bold", color=accent, wrap=True)]},
              "body": {"type": "box", "layout": "vertical", "spacing": "none",
                       "contents": body or [_t("—", "sm", color=GREY)]}}
    if actions:
        btns = [{"type": "button", "style": "primary" if i < primary else "secondary", "height": "sm", "flex": 1,
                 "action": a} for i, a in enumerate(actions)]
        bubble["footer"] = {"type": "box", "layout": "vertical", "spacing": "sm",
                            "contents": _button_rows(btns, per_row)}
    alt = "\n".join([title, *lines])
    return message([bubble], alt if len(alt) <= MAX_ALT else alt[:MAX_ALT - 1] + "…")
