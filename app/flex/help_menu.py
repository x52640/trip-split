"""說明卡（有說明網頁：一張「怎麼用」；沒有：使用說明 carousel 備援）、快捷選單、自我介紹／開始使用卡、LIFF 記帳表單卡片。"""

from __future__ import annotations

from .info_cards import text_card
from .parts import (DARK, GREY, RED, POSTBACKS, _button_rows, _chip, _header, _menu_pb, _t, button_row, message,
                    pb_button, postback_action, uri_button)

HELP_ALT = "記帳機器人使用說明"


def _help_bubble(title: str, intro: str | None, chips: list[str], tail: str | None = None,
                 buttons: list | None = None) -> dict:
    body: list[dict] = []
    if intro:
        body.append(_t(intro, "xs", color=GREY, wrap=True))
    body += [_chip(c) for c in chips]
    if tail:
        body.append(_t(tail, "xxs", color=GREY, wrap=True, margin="md"))
    bubble = {
        "type": "bubble", "size": "kilo",
        "header": _header(title, []),
        "body": {"type": "box", "layout": "vertical", "spacing": "none", "contents": body},
    }
    if buttons:
        bubble["footer"] = {"type": "box", "layout": "vertical", "spacing": "sm",
                            "contents": [button_row(buttons[i:i + 2]) for i in range(0, len(buttons), 2)]}
    return bubble


def help_message(currency: str, lookback: int, note: str | None = None, form_url: str | None = None,
                 ledger_url: str | None = None, join_url: str | None = None) -> dict | None:
    """使用說明 carousel（7 張）：只在沒設定說明網頁（PUBLIC_BASE_URL）時當備援；有網頁時說明指令回一張
    help_card_message，完整手冊在 /help（app/static/help/index.html）。改用法時兩邊都要改。
    指令都要先 @我（圖上的例子省略 @我）；例外：回覆記帳訊息改帳。
    form_url：LIFF 記帳表單連結（有設定 LIFF 才有）→ ② 以表單開頭並加「📝 填表記帳」按鈕、④ 提「分帳」。
    ledger_url：網頁帳本連結（有設定才有）→ ④ 提「帳本」並加「📒 網頁帳本」按鈕。
    join_url：加入網頁（有 LIFF 才有）→ ① 的〔🙋 我要加入記帳〕開網頁，例子改成「網頁上填名字和別名」。"""
    form = ["@我 記帳 → 開表單（最簡單）"] if form_url else []
    bubbles = [
        _help_bubble("① 開始", note or "每句都要先 @我。第一次用：按下面〔🙋 我要加入記帳〕，人到齊會自動確認名單。",
                     ["@我 加入 → 叫出加入按鈕",
                      *(["按了在網頁填名字和別名（例：R、林林）"] if join_url
                        else ["@我 我是 阿明（想用別的暱稱）", "@我 別名 R Re（短名字也認得）"]),
                      "管理員：別名 馬克 M → 幫別人設", "@我 加人 → 新朋友加入的步驟", "@我 選單 → 快捷按鈕"],
                     "我只負責記帳：記帳、查帳、結算 🙂",
                     buttons=[_join_button(join_url)]),
        _help_bubble("② 記帳", f"沒寫幣別就當 {currency}；口語也可以。有疑問我會給按鈕讓你選。",
                     form + ["晚餐 1200 全部分", "計程車 300 阿明付 我跟阿明分", "門票 900 除了 小王",
                             "早餐 120 咖啡 90 咖啡是阿明的 其他我跟小王分"],
                     "一句寫多筆 → 先給預覽，按「全部記下」才記。",
                     buttons=[uri_button("📝 填表記帳", form_url)] if form_url else None),
        _help_bubble("③ 記帳（收據）", "傳收據照片，再用下列方式叫我讀：",
                     ["長按照片回覆：@我 全部分", f"傳完 {lookback} 分鐘內：@我 我跟阿明分",
                      "記最近 3 張 全部分", "讀錯就引用照片：金額 TWD 350"],
                     "一張圖有多筆消費（例如發票清單）→ 我會列出來，按「合併成一筆」或「分開記」。"
                     "好幾張都要選 → 一題一題問；記最近幾張寫了每人金額 → 先問是哪一張。"
                     "記好後的卡片怎麼改，見 ⑥"),
        _help_bubble("④ 查詢與結算", "結算只是報表，不代表已付款。",
                     ["明細／明細 今天", "結算（預設合併成台幣）／原幣結算／結算 明細"]
                     + (["分帳（選填表記帳或看結算）"] if form_url else [])
                     + (["帳本 → 網頁帳本（完整表格、收據）"] if ledger_url else []),
                     "明細帳多會有「下一頁」按鈕；「今天明細」按鈕永遠是按下那天。",
                     buttons=["settle", "settle_detail", "today", "help"]
                     + ([uri_button("📒 網頁帳本", ledger_url)] if ledger_url else [])),
        _help_bubble("⑤ 直接問", "用問的也可以，我只查不改帳。聽不懂時我會給選項，選了就記住，下次同樣問法直接回答。",
                     ["今天花了多少／吃的花了多少", "我要收或付多少錢／阿明花了多少", "還有哪些帳沒確認",
                      "不是這個（我剛剛理解錯時）", "學到的／忘記 3（管理員）"]),
        _help_bubble("⑥ 改帳、刪帳、還款", "記帳卡片按 ✅ 確認／🗑 刪除（刪除會再問一次）。只有記帳的人或管理員能改、刪。"
                     "要改：回覆那則記帳訊息，不用 # 也不用 @：",
                     ["金額 350／分 阿明 小王", "付款人 阿明／日期 2026-12-08", "說明 宵夜／確認／刪",
                      "改 #2 金額 300／刪 #2", "還款 我 給 阿明 700"],
                     "回覆時聊別的我不會理。"),
        _help_bubble("⑦ 匯率", "換完錢回覆換匯單據照片 @我 匯率 → 算實際匯率。",
                     ["匯率（查兆豐現鈔牌價）", "回覆換匯單據照片：@我 匯率", "匯率 平均／匯率 清單",
                      "匯率 JPY 0.21（管理員設結算匯率）"],
                     "成員傳的單據要管理員按〔確認這張〕才用來結算。合併結算的匯率順序：管理員設定 → 換匯單據平均 → 兆豐現鈔賣出。"),
    ]
    return message(bubbles, HELP_ALT)


# ---- LIFF 記帳表單（M4c）----

LIFF_OPEN_ALT = "📝 記帳表單：點按鈕開啟"
LIFF_OPEN_NOTE = "填好送出後，會用你的名義在群組發一則「📝 記帳：…」訊息，我看到就記。"


def liff_open_message(url: str) -> dict | None:
    bubble = {
        "type": "bubble", "size": "kilo",
        "header": _header("📝 記帳表單", []),
        "body": {"type": "box", "layout": "vertical", "contents": [
            _t("金額、付款人、分攤者、日期用選的，不用記指令。", "xs", wrap=True),
            _t(LIFF_OPEN_NOTE, "xxs", color=GREY, wrap=True, margin="sm"),
            _t("也可以直接打：@我 晚餐 1200 全部分", "xxs", color=GREY, wrap=True, margin="sm")]},
        "footer": {"type": "box", "layout": "vertical", "contents": [uri_button("📝 開啟記帳表單", url)]},
    }
    return message([bubble], LIFF_OPEN_ALT)


def liff_split_message(url: str) -> dict | None:
    """「分帳」：要記一筆，還是看誰欠誰？"""
    bubble = {
        "type": "bubble", "size": "kilo",
        "header": _header("要記帳還是看結算？", []),
        "body": {"type": "box", "layout": "vertical", "contents": [
            _t("記一筆 → 開表單填；看誰要給誰 → 結算。", "xs", color=GREY, wrap=True)]},
        "footer": {"type": "box", "layout": "vertical", "spacing": "sm", "contents": [
            uri_button("📝 填表記帳", url),
            pb_button("💰 看結算", "cmd=settle", POSTBACKS["settle"][1])]},
    }
    return message([bubble], "要記帳還是看結算？")


def liff_error_message(text: str, url: str | None) -> dict | None:
    return text_card(text, [uri_button("📝 重新填表", url)] if url else None, RED)


LIFF_REOPEN_LABEL = "重新開啟修改"
LIFF_ITEMS_LABEL = "重新開啟逐項分"


def liff_reopen_message(text: str, url: str | None, label: str = LIFF_REOPEN_LABEL) -> dict | None:
    """修改表單開著時這筆被改過（版本記號不符，image-custom-split §5.1）：〔重新開啟修改〕開回同一筆的修改表單；
    逐項分網頁送出的訊息不能寫 → label＝〔重新開啟逐項分〕。"""
    return text_card(text, [uri_button(label, url)] if url else None, RED)


# ---- 網頁帳本（M5）----

LEDGER_ALT = "📒 網頁帳本：點按鈕開啟"
LEDGER_BUTTON = "📒 開啟網頁帳本"
LEDGER_NOTE = "只有這個群組已登記的旅伴能看；打開時讀最新的帳，要更新按頁面上的「重新整理」。"


def ledger_open_message(url: str) -> dict | None:
    bubble = {
        "type": "bubble", "size": "kilo",
        "header": _header("📒 網頁帳本", []),
        "body": {"type": "box", "layout": "vertical", "contents": [
            _t("總覽、明細（可搜尋）、每日花費、結算推演表、收據與修改紀錄，都在這裡看。", "xs", wrap=True),
            _t(LEDGER_NOTE, "xxs", color=GREY, wrap=True, margin="sm"),
            _t("網頁只能看；記帳、改帳還是在群組裡跟我說。", "xxs", color=GREY, wrap=True, margin="sm")]},
        "footer": {"type": "box", "layout": "vertical", "contents": [uri_button(LEDGER_BUTTON, url)]},
    }
    return message([bubble], LEDGER_ALT)


# ---- 收款帳號（remittance-info §5.2）：指令與快捷選單的同一張小卡，不印任何人的帳號 ----

REMIT_TITLE = "🏦 收款帳號"
REMIT_BUTTON = "填我的收款帳號"
REMIT_NOTE = "填好之後，群組裡要轉錢給你的人看得到，按一下就能複製。每個人填自己的。"
REMIT_PASTED = "收款帳號請到網頁填，不要貼在群組"


def remit_message(url: str, note: str | None = None) -> dict | None:
    bubble = {
        "type": "bubble", "size": "kilo",
        "header": _header(REMIT_TITLE, []),
        "body": {"type": "box", "layout": "vertical", "contents": [
            *([_t(note, "sm", color=DARK, weight="bold", wrap=True)] if note else []),
            _t(REMIT_NOTE, "xs", wrap=True, **({"margin": "sm"} if note else {}))]},
        "footer": {"type": "box", "layout": "vertical", "contents": [uri_button(REMIT_BUTTON, url)]},
    }
    return message([bubble], f"{REMIT_TITLE}：{note or '點按鈕填寫'}")


ADMIN_BUTTON = "🛠 開啟後台"


def admin_open_message(url: str) -> dict | None:
    """擁有者「@我 後台」：只有一顆按鈕（群組裡大家看得到這張卡，所以不放任何名單或人名）。"""
    bubble = {
        "type": "bubble", "size": "kilo",
        "header": _header("🛠 擁有者後台", []),
        "body": {"type": "box", "layout": "vertical", "contents": [
            _t("核准群組管理者、產生邀請連結，在後台網頁做。", "xs", wrap=True),
            _t("只有擁有者打得開；別人按了會被擋。", "xxs", color=GREY, wrap=True, margin="sm")]},
        "footer": {"type": "box", "layout": "vertical", "contents": [uri_button(ADMIN_BUTTON, url)]},
    }
    return message([bubble], "🛠 擁有者後台")


# ---- 快捷選單（@我 選單）：常用的唯讀查詢都放成按鈕，按了就執行 ----

MENU_TITLE = "⚡ 快捷選單"
MENU_SUB = "按了就執行，不用打字"
TEXT_ENTRY_HINT = "直接打：@我 晚餐 1200 全部分"
# 選單上的按鈕：(指令, 標籤)；標籤跟 POSTBACKS 不同的（加了圖示）在這裡指定，data／displayText 共用
MENU_BUTTONS = [("today", "📋 今天明細"), ("settle", "💰 結算"), ("spending", None), ("pending", None),
                ("settle_orig", None), ("fx", None), ("members", None)]


HELP_LABEL = "📖 完整說明"


def help_action(help_url: str | None, label: str = HELP_LABEL) -> dict:
    """〔完整說明〕：有說明網頁（PUBLIC_BASE_URL）→ 開網頁；沒有 → postback「說明」（回多張說明卡）。"""
    if help_url:
        return {"type": "uri", "label": label, "uri": help_url}
    return postback_action(*_menu_pb("help", label))


def menu_actions(form_url: str | None, help_url: str | None = None) -> list[dict]:
    """選單的按鈕順序（常用的在前）：第一顆是填表（LIFF 沒開 → 打字記帳提示），最後是完整說明（有網頁就開網頁）。
    〔🏦 收款帳號〕要開網頁填，LIFF 沒開就沒有這顆。"""
    first = {"type": "uri", "label": "📝 填表記帳", "uri": form_url} if form_url \
        else postback_action(*_menu_pb("text_hint"))
    return [first, *[postback_action(*_menu_pb(c, label)) for c, label in MENU_BUTTONS],
            *([postback_action(*_menu_pb("remit"))] if form_url else []),
            help_action(help_url, "❓ 完整說明")]


def menu_message(form_url: str | None, help_url: str | None = None) -> dict | None:
    actions = menu_actions(form_url, help_url)
    btns = [{"type": "button", "style": "primary" if i == 0 and a["type"] == "uri" else "secondary", "height": "sm",
             "flex": 1, "action": a} for i, a in enumerate(actions)]          # 只有填表是主色（說明網頁不是）
    bubble = {
        "type": "bubble", "size": "mega",
        "header": {"type": "box", "layout": "vertical", "contents": [
            _t(MENU_TITLE, "md", weight="bold", color=DARK), _t(MENU_SUB, "xxs", color=GREY)]},
        "body": {"type": "box", "layout": "vertical", "spacing": "none",
                 "contents": _button_rows(btns)},
    }
    return message([bubble], f"{MENU_TITLE}：記帳、明細、結算、花了多少、待確認、匯率、成員、說明")


# ---- 自我介紹（@我 你可以幹嘛／自我介紹／你是誰）：能做什麼＋入口按鈕 ----

BOT_NAME = "記帳小幫手"          # 備援：worker 還沒向 LINE 查到機器人顯示名稱（settings.bot_name）時用
INTRO_SUB = "你們的旅行記帳助手，每句先 @我 就好"
INTRO_REGISTER = "第一次用？按下面〔🙋 我要加入記帳〕就加入了"
INTRO_ROWS = [  # (圖示, 標題, 例子)；{currency} 換成預設幣別
    ("📝", "記帳", "「@我 晚餐 1200 全部分」（沒寫幣別當 {currency}），或傳收據照片後長按回覆「@我 全部分」"),
    ("🔍", "查帳", "「@我 今天花了多少」「@我 明細」"),
    ("💰", "結算", "「@我 結算」：誰該給誰多少，一目了然"),
    ("💱", "匯率", "「@我 匯率」查兆豐現鈔牌價"),
]


def intro_alt(bot_name: str = BOT_NAME) -> str:
    return f"👋 我是 {bot_name}：記帳、查帳、結算、匯率都可以找我。打「@我 說明」看完整用法"


def _intro_row(icon: str, title: str, example: str) -> dict:
    return {"type": "box", "layout": "horizontal", "spacing": "md", "margin": "lg", "contents": [
        _t(icon, "lg", flex=0),
        {"type": "box", "layout": "vertical", "flex": 1, "contents": [
            _t(title, "sm", weight="bold", color=DARK),
            _t(example, "xxs", color=GREY, wrap=True, margin="xs")]}]}


def _intro_bubble(title: str, sub: str, rows: list[tuple[str, str, str]], currency: str, form_url: str | None,
                  extra: list[dict] | None = None, first: list[dict] | None = None,
                  help_url: str | None = None, lead: str | None = None) -> dict:
    """自我介紹卡、「開始使用」卡、「怎麼用」（說明）卡共用的外框：標題＋副標、圖示列、按鈕（first〔例：加入記帳〕
    → 填表記帳〔有 LIFF〕→ 快捷選單／完整說明〔有說明網頁就開網頁〕）。extra：body 最後再加的元件；
    lead：body 最上面的一句（例：「看不懂這則指令。」）。"""
    body = ([_t(lead, "sm", color=DARK, wrap=True, weight="bold", margin="md")] if lead else []) \
        + [_intro_row(icon, t, ex.format(currency=currency)) for icon, t, ex in rows] + (extra or [])
    btns = [{"type": "button", "style": "secondary", "height": "sm", "flex": 1, "action": a}
            for a in (postback_action(*_menu_pb("menu", "⚡ 快捷選單")), help_action(help_url))]
    footer = (first or []) + ([uri_button("📝 填表記帳", form_url)] if form_url else []) + [button_row(btns)]
    return {
        "type": "bubble", "size": "mega",
        "header": {"type": "box", "layout": "vertical", "paddingBottom": "8px", "contents": [
            _t(title, "lg", weight="bold", color=DARK, wrap=True),
            _t(sub, "xs", color=GREY, wrap=True, margin="xs")]},
        "body": {"type": "box", "layout": "vertical", "spacing": "none", "paddingTop": "0px", "contents": body},
        "footer": {"type": "box", "layout": "vertical", "spacing": "sm", "contents": footer},
    }


def _join_button(join_url: str | None) -> dict:
    """〔🙋 我要加入記帳〕：有加入網頁 → 開網頁；沒有 → postback cmd=join（一鍵用 LINE 名稱加入）。"""
    if join_url:
        return uri_button(POSTBACKS["join"][0], join_url)
    return pb_button(POSTBACKS["join"][0], "cmd=join", POSTBACKS["join"][1], "primary")


def intro_message(currency: str, form_url: str | None = None, bot_name: str = BOT_NAME,
                  register_hint: bool = False, help_url: str | None = None,
                  join_url: str | None = None) -> dict | None:
    """自我介紹卡：能做的事（圖示＋粗體標題＋灰色例子）＋按鈕（填表記帳〔有 LIFF 才有〕、快捷選單、完整說明）。
    register_hint：發話者還沒登記 → 最後加一行怎麼加入＋〔🙋 我要加入記帳〕按鈕（最上面、主色）。"""
    extra = [_t(INTRO_REGISTER, "xs", color=DARK, wrap=True, margin="lg", weight="bold")] if register_hint else None
    first = [_join_button(join_url)] if register_hint else None
    bubble = _intro_bubble(f"👋 我是 {bot_name}", INTRO_SUB, INTRO_ROWS, currency, form_url, extra, first, help_url)
    return message([bubble], intro_alt(bot_name))


# ---- 開始使用（名單確認完成的那一刻，不論自動或按鈕）：最常用的三件事；跟自我介紹卡同一個外框 ----

START_TITLE = "🎉 可以開始記帳了！"
START_SUB = "每句先 @我；最常用的是這三個"
START_ROWS = [  # (圖示, 標題, 例子)；{currency} 換成預設幣別
    ("📝", "打字記帳", "「@我 晚餐 1200 全部分」（沒寫幣別當 {currency}）"),
    ("🧾", "收據照片", "傳照片後，長按那張照片回覆「@我 全部分」，也能寫每人金額「@我 我 230 阿明 150」"),
    ("💰", "看結算", "「@我 結算」：誰該給誰多少"),
]
START_ALT = "🎉 可以開始記帳了！例：@我 晚餐 1200 全部分；傳收據照片後長按回覆 @我 全部分（也能寫每人金額）；@我 結算"


def start_message(currency: str, form_url: str | None = None, help_url: str | None = None) -> dict | None:
    return message([_intro_bubble(START_TITLE, START_SUB, START_ROWS, currency, form_url, help_url=help_url)],
                   START_ALT)


# ---- 「怎麼用」卡（@我 說明，有說明網頁時；2026-12-16）：開始使用卡同一個外框、同三個例子，完整手冊在網頁 ----

HELP_CARD_TITLE = "📖 怎麼用"
HELP_CARD_SUB = "每句先 @我；最常用的是這三個，其他都在〔📖 完整說明〕"
HELP_CARD_ALT = "📖 怎麼用：@我 晚餐 1200 全部分；傳收據照片後長按回覆 @我 全部分（也能寫每人金額）；@我 結算。完整說明請開網頁"


def help_card_message(currency: str, help_url: str, form_url: str | None = None,
                      note: str | None = None) -> dict | None:
    """說明指令的一張卡：三個最常用的例子＋〔📝 填表記帳〕（有 LIFF）〔⚡ 快捷選單〕〔📖 完整說明〕（開網頁）。
    note：卡片最上面的一句（例：「看不懂這則指令。」）。"""
    bubble = _intro_bubble(HELP_CARD_TITLE, HELP_CARD_SUB, START_ROWS, currency, form_url, help_url=help_url,
                           lead=note)
    return message([bubble], f"{note} {HELP_CARD_ALT}" if note else HELP_CARD_ALT)
