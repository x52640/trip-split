"""記帳結果卡片、刪除確認、明細、待選擇的問題。"""

from __future__ import annotations

from collections import Counter

from ..currency import format_amount, format_money, unit
from .parts import (BLUE, DARK, GREEN, GREY, MAX_ALT, ORANGE, RED, _button_rows, _fit, _header, _row, _sep, _t,
                    _text_lines, compact, message, pb_button, seq_button, settle_latest_button, uri_button)

# ---- 記帳結果卡片（按鈕：確認／刪除；刪除要兩步）----

ENTRY_EDIT_HINT = "要改：長按這則訊息回覆，打 金額 350／分 阿明 小王／付款人 阿明（不用 # 和 @）"
ENTRY_EDIT_HINT_FORM = "也可以長按這則訊息回覆，打 金額 350／分 阿明 小王（不用 # 和 @）"
EDIT_LABEL = "✏️ 修改"
ITEMS_LABEL = "🧾 逐項分"


COMPACT_NAMES_MAX = 60      # 精簡卡：部分人平分時，名字串在這個字數內才列出（再長只寫人數）


def _compact_shares(card: dict) -> list[dict]:
    """人多的群組的分攤區（2026-12-17）：
    平分（含除不盡的零頭）→「12 人平分，每人 MYR 400.00」（差零頭的人括號補充）；
    不是「目前啟用的全部成員」（card["everyone"]，比的是人）→ 再一行名字（太長只寫人數）；
    不平分／自訂 → 只列跟最多人一樣的金額不同的人，最後一行「其他 N 人 各 X」。"""
    cur, shares = card["currency"], card["shares"]
    n = len(shares)
    values = [v for _, v in shares]
    counts = Counter(values)
    mode, k = max(counts.items(), key=lambda kv: (kv[1], kv[0]))
    out: list[dict] = []
    if n > 1 and not card.get("custom") and max(values) - min(values) <= unit(cur):   # 平分的零頭（零小數幣別 100）
        odd = [(name, v) for name, v in shares if v != mode]
        line = f"{n} 人平分，每人 {format_money(cur, mode)}"
        if odd:
            who = "、".join(name for name, _ in odd) if len(odd) <= 2 else f"{len(odd)} 人"
            line += f"（{who} {format_amount(cur, odd[0][1])}）"
        out.append(_t(line, "xs", wrap=True, margin="sm"))
        who = "、".join(name for name, _ in shares)
        if not card.get("everyone") and len(who) <= COMPACT_NAMES_MAX:
            out.append(_t(f"分：{who}", "xxs", color=GREY, wrap=True, margin="xs"))
    else:
        out.append(_t("分攤（自訂）" if card.get("custom") else f"分攤（{n} 人）", "xxs", color=GREY, margin="sm"))
        for name, v in shares:
            if k < 2 or v != mode:
                out.append(_row([_t(name, flex=1, wrap=True), _fit(format_amount(cur, v), margin="md")]))
        if k >= 2:
            out.append(_row([_t(f"其他 {k} 人", flex=1, wrap=True, color=GREY),
                             _fit(f"各 {format_amount(cur, mode)}", margin="md")]))
    if card.get("split_note"):
        out.append(_t(card["split_note"], "xxs", color=GREY, wrap=True, margin="sm"))
    return out


def entry_bubble(card: dict) -> dict:
    """card：seq_no, description, merchant, currency, amount_minor, payer, shares[(名, 分)], needs_review, notes；
    share_items、share_tail（選填；逐項分，ledger.item_notes）＝每人那一列下面的品項、最後幾行，取代 split_note；
    edit_url（選填）＝〔✏️ 修改〕開的 LIFF 表單（沒設定 LIFF／還款 → 不出這顆）；
    items_url（選填）＝〔🧾 逐項分〕開的網頁（能不能逐項分由呼叫端判斷；commands.common.items_url）；
    left（選填；登記還款網頁登記的還款）＝「還有 1 筆沒還」「🎉 全部結清了」：藍底一行，並多一顆〔看最新結算〕；
    between（選填；還款）＝（付方, 收方）名稱：一起結算的寫「阿明＋小美」，右邊的「阿明 付」仍是帳上實際付款的人；
    group_size（選填）＝群組人數，≥ COMPACT_FROM → 分攤區改精簡版（_compact_shares）。"""
    seq, review = card["seq_no"], card["needs_review"]
    parts = [p for p in (card.get("description"), card.get("merchant")) if p]
    if len(parts) == 2 and parts[0] == parts[1]:
        parts = parts[:1]
    title = f"#{seq} " + ("｜".join(parts) if parts else "（無描述）")
    status, color = card.get("status") or (("⚠ 待確認，未納入結算", ORANGE) if review else ("✅ 已記帳", GREEN))
    if card.get("repayment"):
        payer, payee = card.get("between") or (card["payer"], card["shares"][0][0] if card["shares"] else "?")
        title = f"#{seq} 💸 {payer} → {payee}"
    head = [_t(status, "xxs", color=color, weight="bold", wrap=True),
            _t(title, "md", weight="bold", color=DARK, wrap=True)]
    body = [_row([_t(format_money(card['currency'], card['amount_minor']), "lg", weight="bold", flex=0),
                  _t(f"{card['payer']} 付", "sm", flex=1, align="end", color=GREY, gravity="center", wrap=True,
                     margin="md")], None)]
    body.append(_sep())
    amounts = {v for _, v in card["shares"]}
    if card.get("repayment"):
        body.append(_t(f"{payer} 還給 {payee}", "xs", margin="sm", wrap=True))
    elif compact(card.get("group_size")):     # 人多（≥ 6 人）：平分一句話、不平分只列跟大多數不一樣的人
        body += _compact_shares(card)
    elif card.get("custom"):              # 特殊分法（指定金額、份數、每人金額，§8.4a）：一律標「自訂」，每人一列
        body.append(_t("分攤（自訂）", "xxs", color=GREY, margin="sm"))
        items = card.get("share_items")
        for i, (name, v) in enumerate(card["shares"]):
            body.append(_row([_t(name, flex=1, wrap=True), _fit(format_amount(card['currency'], v), margin="md")]))
            if items and items[i]:
                body.append(_t(items[i], "xxs", color=GREY, wrap=True))
        if items:
            body += [_t(line, "xxs", color=GREY, wrap=True, margin="sm") for line in card["share_tail"]]
        elif card.get("split_note"):
            body.append(_t(card["split_note"], "xxs", color=GREY, wrap=True, margin="sm"))
    elif len(amounts) == 1 and len(card["shares"]) > 1:
        body.append(_t(f"分攤：{'、'.join(n for n, _ in card['shares'])}（每人 {format_amount(card['currency'], card['shares'][0][1])}）",
                       "xs", wrap=True, margin="sm"))
    else:
        for name, v in card["shares"]:
            body.append(_row([_t(name, flex=1, wrap=True), _fit(format_amount(card['currency'], v), margin="md")]))
    for note in card.get("notes") or []:
        body.append(_t(note, "xxs", color=ORANGE if review else GREY, wrap=True, margin="sm"))
    if card.get("left"):
        body.append({"type": "box", "layout": "vertical", "backgroundColor": "#EAF0FF", "cornerRadius": "md",
                     "paddingAll": "8px", "margin": "md", "contents": [_t(card["left"], "xs", wrap=True)]})
    if card.get("dup"):                  # 可能重複記帳的提醒（只提醒；要刪用下面的刪除按鈕）
        body.append(_t(card["dup"], "xxs", color=ORANGE, wrap=True, margin="sm"))
    tr = card.get("tr")                  # 旅程記號（§5.7a）
    buttons = [seq_button("delete", seq, tr=tr)]
    if card.get("edit_url"):
        buttons.insert(0, uri_button(EDIT_LABEL, card["edit_url"], "secondary"))
    rows = [[settle_latest_button()], buttons] if card.get("left") else [buttons]
    if review:                     # kilo 一列放三顆會切字：有〔修改〕時〔確認〕自己一列放上面
        rows = [[seq_button("confirm", seq, "primary", tr)], buttons] if len(buttons) > 1 \
            else [[seq_button("confirm", seq, "primary", tr), *buttons]]
    if card.get("items_url"):      # 自己一列：kilo 一列放三顆會切字
        rows = [*rows, [uri_button(ITEMS_LABEL, card["items_url"], "secondary")]]
    return {
        "type": "bubble", "size": "kilo",
        "header": {"type": "box", "layout": "vertical", "contents": head},
        "body": {"type": "box", "layout": "vertical", "spacing": "none", "contents": body},
        "footer": {"type": "box", "layout": "vertical", "spacing": "sm", "contents": [
            *({"type": "box", "layout": "horizontal", "spacing": "sm", "contents": r} for r in rows),
            _t(ENTRY_EDIT_HINT_FORM if card.get("edit_url") else ENTRY_EDIT_HINT, "xxs", color=GREY, wrap=True)]},
    }


def entry_message(cards: list[dict], alt: str) -> dict | None:
    return message([entry_bubble(c) for c in cards], alt) if cards else None


def delete_confirm_message(seq: int, summary: str, tr: str | None = None) -> dict | None:
    bubble = {
        "type": "bubble", "size": "kilo",
        "body": {"type": "box", "layout": "vertical", "contents": [
            _t(f"確定刪除 #{seq}？", "md", weight="bold", color=RED),
            _t(summary, "xs", color=GREY, wrap=True, margin="sm"),
            _t("刪除後不能復原（編號也不會再用）", "xxs", color=GREY, wrap=True, margin="sm")]},
        "footer": {"type": "box", "layout": "horizontal", "contents": [seq_button("delete_yes", seq, "primary", tr)]},
    }
    return message([bubble], f"確定刪除 #{seq}？請按「確定刪除」或打 @我 刪 #{seq}")


# ---- 明細（逐日分段；一頁最多 PAGE_ROWS 筆，分成數個 bubble；更多 → 「下一頁」按鈕）----

DETAIL_ROWS_PER_BUBBLE = 10
DETAIL_PAGE_ROWS = 40


def _detail_row(r: dict) -> list[dict]:
    if r.get("kind") == "repayment":
        payee = r["shares"][0][0] if r["shares"] else "?"
        return [_row([_t(f"💸 #{r['seq_no']} 還款", flex=3, wrap=True),
                      _t(f"{r['payer']}→{payee}", flex=3, color=GREY, wrap=True),
                      _fit(format_money(r['currency'], r['amount_minor']), margin="sm")])]
    name = " ".join(x for x in (r.get("description"), r.get("merchant")) if x) or "（無描述）"
    mark = "⚠ " if r["needs_review"] else ""
    return [_row([_t(f"{mark}#{r['seq_no']} {name}", flex=4, wrap=True,
                     color=ORANGE if r["needs_review"] else DARK),
                  _t(r["payer"], flex=2, color=GREY, wrap=True, margin="sm"),
                  _fit(format_money(r['currency'], r['amount_minor']), margin="sm")])]


def details_message(rows: list[dict], heading: str, page: int, totals: str, summary: str | None,
                    next_data: str | None, pages: int) -> dict | None:
    """rows：這一頁的帳（已依日期排序）。totals／summary 是全部帳的合計與餘額，放最後一個 bubble。"""
    if not rows:
        return None
    chunks = [rows[i:i + DETAIL_ROWS_PER_BUBBLE] for i in range(0, len(rows), DETAIL_ROWS_PER_BUBBLE)]
    bubbles = []
    for ci, chunk in enumerate(chunks):
        body: list[dict] = []
        day = None
        for r in chunk:
            if r["occurred_on"] != day:
                day = r["occurred_on"]
                kw = {"margin": "md"} if body else {}
                body.append(_t(f"📅 {day[5:].replace('-', '/')}", "xs", weight="bold", color=BLUE, **kw))
            body += _detail_row(r)
        last = ci == len(chunks) - 1
        footer: list[dict] = []
        if last:
            footer.append(_t(totals, "xs", weight="bold", wrap=True))
            if summary:
                footer.append(_t(summary, "xxs", color=GREY, wrap=True, margin="sm"))
            if next_data:
                footer += _button_rows([pb_button(f"下一頁（{page + 1}/{pages}）", next_data,
                                                  f"（明細第 {page + 1} 頁）")])
        sub = f"第 {page}/{pages} 頁" if pages > 1 else ""
        bubble = {"type": "bubble", "size": "mega",
                  "header": _header(f"📋 {heading}", [x for x in (sub, "⚠ 待確認｜💸 還款") if x]),
                  "body": {"type": "box", "layout": "vertical", "spacing": "none", "contents": body}}
        if footer:
            bubble["footer"] = {"type": "box", "layout": "vertical", "contents": footer}
        bubbles.append(bubble)
    return message(bubbles, f"📋 {heading}：{totals}")


# ---- 待選擇的問題（按鈕回答；只放 cmd=choice&id=…&opt=…）----

def choice_message(title: str, read: list[str], question: str, options: list[tuple[str, str]],
                   token: str, note: str | None = None, web: tuple[str, str] | None = None,
                   stack: bool = False) -> dict | None:
    """options：[(opt, 按鈕文字)]；opt＝cancel（或排隊時的 skip）的按鈕放最後、灰色。
    web：（按鈕文字, 網址）→ 多一顆開網頁的連結鈕，排在取消前面。
    stack：一列一顆（預設超過三顆就一列兩顆；字長、前半又一樣的按鈕會被切到分不出來）。"""
    body = _text_lines(read)
    body.append(_sep())
    body.append(_t(question, "sm", weight="bold", wrap=True, margin="md"))
    if note:
        body.append(_t(note, "xxs", color=GREY, wrap=True, margin="sm"))
    btns = [pb_button(label, f"cmd=choice&id={token}&opt={opt}", f"（{label}）",
                      "secondary" if opt in ("cancel", "skip") else "primary") for opt, label in options]
    if web:
        btns.insert(len(btns) - sum(opt in ("cancel", "skip") for opt, _ in options), uri_button(*web))
    bubble = {"type": "bubble", "size": "mega",
              "header": {"type": "box", "layout": "vertical", "contents": [
                  _t(title, "md", weight="bold", color=ORANGE, wrap=True)]},
              "body": {"type": "box", "layout": "vertical", "spacing": "none", "contents": body},
              "footer": {"type": "box", "layout": "vertical", "spacing": "sm",
                         "contents": _button_rows(btns, 1 if stack or len(btns) <= 3 else 2)}}
    alt = "\n".join([title, *read, question])
    return message([bubble], alt if len(alt) <= MAX_ALT else alt[: MAX_ALT - 1] + "…")
