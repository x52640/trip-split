"""說明、快捷選單、LIFF 表單入口卡、隱藏的測試卡片。"""

from __future__ import annotations

from .. import help_page, ledger, liff
from ..config import Settings
from ..context import Ctx, Reply
from ..text_parser import normalize

from .common import help_text

MENU_WORDS = {"選單", "菜單", "選項", "menu", "功能", "功能表", "快捷", "按鈕"}   # 整句只有這個字才算（不送 LLM）
_TRAIL_PUNCT = "。.!！?？~～…,，、"


def demo_reply() -> Reply:
    """記憶體內假資料的結算明細（與「結算 明細」同一套 derive＋flex），不讀寫帳本。"""
    from .. import demo, flex
    from .. import settle as st
    exps, names, desc = demo.dataset()
    derivs, pending = st.derive(exps, units={})
    blocks = [demo.NOTE] + st.format_derivation(derivs, pending, names)
    msg = flex.detail_message(derivs, pending, names, desc, note=demo.NOTE)
    return Reply(blocks, {"command": "demo", "flex": msg is not None}, messages=[msg] if msg else None)


def card_check_reply() -> Reply:
    """各種卡片的最壞情況樣本（長名字、6 位數、8／12 人…），每張有「🔎 卡片名稱」小標，拿手機逐張看有沒有被切字。"""
    from .. import card_samples
    msgs = card_samples.check_messages()
    n = sum(len(m["contents"].get("contents", [0])) for m in msgs)
    return Reply([card_samples.CHECK_ALT], {"command": "card_check", "bubbles": n, "flex": bool(msgs)},
                 messages=msgs or None)


def card_check12_reply() -> Reply:
    """12 人版的每張卡（結算、明細、記帳、成員、還款選人、歡迎／加入、人數與共同管理員設定）；裝不下的另附一句說明。"""
    from .. import card_samples
    msgs, left = card_samples.check12_messages()
    n = sum(len(m["contents"].get("contents", [0])) for m in msgs)
    if left:
        msgs = [*msgs, {"type": "text", "text": ("（5 則放不下，這次略過：" + "、".join(left) + "）")[:4900]}]
    return Reply([card_samples.CHECK12_ALT], {"command": "card_check12", "bubbles": n, "left_out": left,
                                              "flex": bool(msgs)}, messages=msgs or None)


def help_tail(settings: Settings) -> str:
    """文字版卡片最後一行：快捷選單＋完整說明（有說明網頁就給網址，否則 @我 說明）。"""
    url = help_page.help_url(settings)
    return "⚡ @我 選單 → 快捷按鈕｜" + (f"📖 完整說明：{url}" if url else "📖 @我 說明 → 完整用法")


def help_reply(settings: Settings, prefix: str = "", result: dict | None = None,
               group_id: str | None = None) -> Reply:
    """說明（@我 說明／教學字、模型的「說明」、〔完整說明〕postback、看不懂的指令）。
    有說明網頁（PUBLIC_BASE_URL）→ 一張「怎麼用」卡（開始使用卡同一個外框：三個例子＋填表記帳〔有 LIFF〕／
    快捷選單／完整說明〔開網頁〕）；沒有 → 舊的多張說明卡（純文字 HELP 備援）。
    group_id：有設定 LIFF 時加「📝 填表記帳」按鈕。"""
    from .. import flex
    url = liff.form_url(settings, group_id) if group_id else None
    note = prefix.strip() or None
    page = help_page.help_url(settings)
    quick = [*flex.nav_quick(), flex.menu_quick()]
    if page:
        msg = flex.help_card_message(settings.default_currency, page, url, note) if settings.settle_flex else None
        rows = [f"{icon} {title}：{ex.format(currency=settings.default_currency)}" for icon, title, ex in flex.START_ROWS]
        text = "\n".join([*([note] if note else []), f"{flex.HELP_CARD_TITLE}（每句先 @我）", *rows,
                          *([f"📝 填表記帳：{url}"] if url else []), help_tail(settings)])
        return Reply([text], result or {"command": "help"}, messages=[msg] if msg else None, quick=quick)
    book = liff.ledger_url(settings, group_id) if group_id else None
    join = liff.join_url(settings, group_id) if group_id else None
    msg = flex.help_message(settings.default_currency, int(settings.image_lookback_min),
                            note=note, form_url=url, ledger_url=book, join_url=join) if settings.settle_flex else None
    return Reply([prefix + help_text(settings)], result or {"command": "help"},
                 messages=[msg] if msg else None, quick=quick)


INTRO_WORDS = {"介紹", "自我介紹", "你是誰"}     # 整句只有這個字才算（不送 LLM）；口語問法由 LLM 對應到「介紹」


def intro_text(settings: Settings, url: str | None, register_hint: bool) -> str:
    from .. import flex
    name = settings.bot_name or flex.BOT_NAME
    rows = [f"{icon} {title}：{ex.format(currency=settings.default_currency)}" for icon, title, ex in flex.INTRO_ROWS]
    tail = [f"📝 填表記帳：{url}"] if url else []
    tail += [flex.INTRO_REGISTER] if register_hint else []
    return "\n".join([f"👋 我是 {name}，{flex.INTRO_SUB}", *rows, *tail, help_tail(settings)])


def intro_reply(settings: Settings, group_id: str | None, registered: bool = True) -> Reply:
    """自我介紹（「你可以幹嘛」「自我介紹」「你是誰」）：Flex 卡（SETTLE_FLEX 開著時），純文字同時保留當備援。
    名字用 settings.bot_name（worker 向 LINE 查到的顯示名稱），還沒查到就用 flex.BOT_NAME。
    唯讀，沒登記也能看（卡片多一行怎麼登記）。"""
    from .. import flex
    url = liff.form_url(settings, group_id) if group_id else None
    join_url = liff.join_url(settings, group_id) if group_id and not registered else None
    msg = flex.intro_message(settings.default_currency, url, bot_name=settings.bot_name or flex.BOT_NAME,
                             register_hint=not registered, help_url=help_page.help_url(settings),
                             join_url=join_url) if settings.settle_flex else None
    join = [] if registered else [{"type": "uri", "label": flex.POSTBACKS["join"][0], "uri": join_url} if join_url
                                  else flex.postback_action(*flex._menu_pb("join"))]
    return Reply([intro_text(settings, url, not registered)], {"command": "intro", "liff": bool(url)},
                 messages=[msg] if msg else None, quick=[*join, *flex.nav_quick(), flex.menu_quick()])


def start_reply(settings: Settings, group_id: str | None) -> Reply:
    """開始使用卡（名單確認完成的那一刻附在回覆最後）：最常用的三個例子＋填表記帳（有 LIFF）／快捷選單／完整說明。
    跟自我介紹卡同一個外框（flex.start_message），不是另一套說明。"""
    from .. import flex
    url = liff.form_url(settings, group_id) if group_id else None
    msg = flex.start_message(settings.default_currency, url, help_page.help_url(settings)) \
        if settings.settle_flex else None
    rows = [f"{icon} {title}：{ex.format(currency=settings.default_currency)}" for icon, title, ex in flex.START_ROWS]
    tail = [f"📝 填表記帳：{url}"] if url else []
    text = "\n".join([flex.START_TITLE, *rows, *tail, help_tail(settings)])
    return Reply([text], {"command": "start", "liff": bool(url)},
                 messages=[msg] if msg else None, quick=[*flex.nav_quick(), flex.menu_quick()])


def intro_for(conn, settings: Settings, ctx: Ctx) -> Reply:
    """交易內：看發話者登記了沒（沒登記 → 卡片多一行怎麼登記）。"""
    row = ledger.member_by_user(conn, ctx.group_id, ctx.user_id or "")
    return intro_reply(settings, ctx.group_id, registered=bool(row and row["registered"]))


def is_menu(text: str) -> bool:
    """「選單」「Menu!」「功能表？」：整句（去掉結尾標點、不分大小寫）就是選單字才算；「這家店的菜單好貴」不算。"""
    return normalize(text).rstrip(_TRAIL_PUNCT).strip().lower() in MENU_WORDS


MENU_TEXT = ("⚡ 快捷選單（打這些也可以）\n{entry}\n📋 @我 明細 今天\n💰 @我 結算\n📊 @我 花了多少\n"
             "⏳ @我 還有哪些帳沒確認\n💰 @我 結算 原幣\n💵 @我 匯率\n👥 @我 成員\n{remit}❓ @我 說明")


def menu_reply(settings: Settings, group_id: str | None) -> Reply:
    """快捷選單：一張按鈕卡（都是唯讀查詢；填表是 LIFF 連結）。卡片關閉時送純文字＋quick reply 按鈕。"""
    from .. import flex
    url = liff.form_url(settings, group_id) if group_id else None
    page = help_page.help_url(settings)
    msg = flex.menu_message(url, page) if settings.settle_flex else None
    entry = f"📝 填表記帳：{url}" if url else f"📝 {flex.TEXT_ENTRY_HINT}"
    text = MENU_TEXT.format(entry=entry, remit="🏦 @我 收款帳號\n" if url else "") + (f"\n📖 完整說明：{page}" if page else "")
    return Reply([text], {"command": "menu", "liff": bool(url)},
                 messages=[msg] if msg else None, quick=None if msg else flex.menu_actions(url, page))


# ---- 收款帳號（remittance-info §5.2；RI-01）----

REMIT_OFF = "目前沒有開網頁，不能填收款帳號"


def has_words(rest: str) -> bool:
    """「收款帳號」後面除了標點還有沒有字（「收款帳號？」＝只有指令）。"""
    return bool(rest.strip(_TRAIL_PUNCT + " :"))


def remit_reply(settings: Settings, group_id: str | None, pasted: bool = False) -> Reply:
    """「@我 收款帳號」：一張小卡＋〔填我的收款帳號〕，開只有自己那塊的網頁（唯讀）。pasted：後面還有字（可能是帳號）
    → 多一句不要貼在群組；他打的字不看、不存、不寫進結果。"""
    from .. import flex
    url = liff.repay_url(settings, group_id, mine=True) if group_id else None
    if not url:
        return Reply([REMIT_OFF], {"command": "remit", "liff": False})
    note = flex.REMIT_PASTED if pasted else None
    msg = flex.remit_message(url, note) if settings.settle_flex else None
    text = "\n".join([*([note] if note else []), f"🏦 {flex.REMIT_BUTTON}：{url}", flex.REMIT_NOTE])
    return Reply([text], {"command": "remit"}, messages=[msg] if msg else None)


# ---- LIFF 記帳表單（M4c）----

def liff_open_reply(settings: Settings, url: str) -> Reply:
    from .. import flex
    msg = flex.liff_open_message(url) if settings.settle_flex else None
    return Reply([f"📝 記帳表單：{url}\n{flex.LIFF_OPEN_NOTE}"], {"command": "liff_open"},
                 messages=[msg] if msg else None)


def liff_split_reply(settings: Settings, url: str) -> Reply:
    from .. import flex
    msg = flex.liff_split_message(url) if settings.settle_flex else None
    return Reply([f"要記一筆：開表單 {url}\n要看誰給誰：@我 結算"], {"command": "liff_split"},
                 messages=[msg] if msg else None, quick=[flex.postback_action("💰 看結算", "cmd=settle", "（查看結算）")])


# ---- 網頁帳本（M5）----

LEDGER_OFF = "網頁帳本還沒開放（管理員還沒設定）；先用 @我 結算 明細、@我 明細 看帳"


def ledger_reply(settings: Settings, group_id: str | None, conn=None) -> Reply:
    """「@我 帳本」「@我 網頁帳本」（唯讀）：一張卡＋開啟按鈕；沒設定網頁帳本 → 一句話。
    conn：呼叫端的寫入交易 → GROUP_DELETION=on 時附刪除提醒並寫公告日（settlement-report §5.2）。"""
    from .. import flex
    url = liff.ledger_url(settings, group_id) if group_id else None
    if not url:
        return Reply([LEDGER_OFF], {"command": "ledger_open", "ledger": False})
    msg = flex.ledger_open_message(url) if settings.settle_flex else None
    reply = Reply([f"📒 網頁帳本：{url}\n{flex.LEDGER_NOTE}"], {"command": "ledger_open"},
                  messages=[msg] if msg else None)
    if conn is not None and group_id:
        from .. import purge
        reply = purge.with_reminder(conn, settings, group_id, reply)
    return reply


ADMIN_ALT = "🛠 擁有者後台"
ADMIN_OFF = "後台在網頁帳本的 LIFF 裡；網頁帳本還沒開放（.env 設 LIFF_LEDGER_ID）。暫時可以在機器人主機用 scripts/hosts.py"


def admin_entry_reply(settings: Settings, ctx: Ctx) -> Reply:
    """「@我 後台」：只有擁有者（ADMIN_USER_IDS）→ 一張只有〔🛠 開啟後台〕按鈕的卡（群組裡不列任何名單）；
    其他人（含群組管理者、共同管理員）→ 一句話。"""
    from .. import hosts
    if not settings.is_global_owner(ctx.user_id):
        return Reply([hosts.OWNER_ONLY], {"command": "admin", "error": "forbidden"})
    url = hosts.admin_url(settings)
    if not url:
        return Reply([ADMIN_OFF], {"command": "admin", "admin": False})
    from .. import flex
    msg = flex.admin_open_message(url) if settings.settle_flex else None
    return Reply([f"🛠 後台：{url}"], {"command": "admin"}, messages=[msg] if msg else None)
