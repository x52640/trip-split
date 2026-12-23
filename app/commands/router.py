"""指令分派：打字指令 run()、卡片按鈕 run_postback()、交給 LLM 的 free_text()。"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .. import currency, entries, group_conf, learn, ledger, liff
from ..config import Settings
from ..context import Ctx, Reply, respond
from ..db import Database
from ..entries import EntryPlan, QuotedEntry
from ..text_parser import normalize

from .common import (
    EDIT_RE, FX_CMD_RE, FX_IMAGE_RE, FX_SUB_RE, REMIT_RE, REPAY_RE, SETTLE_RE, _is_admin, _is_global_owner, _sender_ok,
    dataclasses_replace, write,
)
from .help_menu import (
    INTRO_WORDS, has_words, admin_entry_reply, card_check12_reply, card_check_reply, demo_reply, help_reply,
    intro_for, is_menu, ledger_reply, liff_open_reply, liff_split_reply, menu_reply, remit_reply,
)
from .members import (ADD_MEMBER_WORDS, add_guide, confirm_roster, fix_roster, list_members, register, set_active,
                      welcome_register)
from .onboarding import JOIN_WORDS, join_card, join_press, with_nudge
from .views import details, query_view
from .expenses import confirm_expense, confirm_seq, delete_ask, delete_expense, delete_seq, edit_expense
from .settle_fx import (confirm_receipt, fx_quotes_cmd, set_fx, set_fx_button, settle, settle_prefix, settle_words,
                        target_code)
from .repayment import repay
from .aliases import alias_cmd
from .natural import defers
from .choice_resolve import resolve_choice, typed_choice
from .learned import forget_learned, learned_list, reject_learned
from . import family, joint_settle, member_card, readd

HELP_WORDS = {"", "說明", "help", "幫助", "用法", "?"}
SETUP_WORDS = {"設定", "群組設定", "設置", "settings", "setting"}
LEARNED_WORDS = {"學到的", "學到什麼", "學到的說法"}
# 句子自己寫了編號：任何位置的 #N，或「改 5 金額 390」「刪 5」（# 可省略的固定格式）→ 引用的帳不算
HAS_SEQ = re.compile(r"#\s*\d|^(?:改|修改)\s*\d+\s+(?:金額|幣別|日期|付款人|收款人|分|說明)|^(?:刪|刪除)\s*\d+$")
BARE_SEQ = re.compile(r"^(?:改|修改)\s*(\d{1,9})$")
# 新增打字指令時，也要在 llm_coverage.py 登記 LLM 的對應（tests/test_llm_coverage.py 會檢查）


class FxQuotePlan:
    """「匯率」：顯示兆豐現鈔牌價＋目前結算匯率（唯讀；不自動設定）。"""


@dataclass
class SettlePlan:
    """要合併成某個幣別的結算（「結算 JPY」「結算 台幣」，或群組結算幣別是幣別碼時的「結算」）：
    匯率每個幣別各自選：管理員設定 → 換匯收據加權平均 → 兆豐現鈔賣出（可能要連網，交給 worker）。"""
    detail: bool = False
    target: str | None = None     # 幣別碼＝明講；None＝照群組設定（多幣別 §5.4，取代 twd: bool|None）


SettleTwdPlan = SettlePlan        # 舊名


@dataclass
class FxImagePlan:
    """引用換匯收據照片＋「匯率」：讀圖算實際匯率（需 LLM 名額）。"""
    message_id: str


def run(db: Database, settings: Settings, ctx: Ctx, llm: bool = True) -> Reply | EntryPlan | FxQuotePlan:
    """llm=False：規則備援（LLM 不可用）重跑；固定指令開頭的口語不再交給 LLM，照舊回格式錯誤。"""
    text = normalize(ctx.text)
    # 收款帳號：排在所有規則前面（回答上一題、學到的說法、引用、記帳都不能拿到貼上來的帳號）；唯讀，沒登記也能看
    if m := REMIT_RE.match(text):
        return respond(db, settings, ctx, remit_reply(settings, ctx.group_id, pasted=has_words(m[1])))
    if learn.REJECT_RE.match(text) and (out := reject_learned(db, settings, ctx)) is not None:
        return out                                        # 「不是這個」：停用剛剛依學到的說法回的理解
    # 「一起結算」「分開算」（整句才算；引用收據照片不算，引用別的訊息也收）
    if (act := joint_settle.typed(text)) and not _quotes_image(db, ctx):
        # 正在問他「合併還是分開記」：「分開算」是回答（同「分開」），不是拆組
        if act == joint_settle.LEAVE and (out := typed_choice(db, settings, ctx, "分開")) is not None:
            return out
        return write(db, settings, ctx, lambda conn: joint_settle.press(conn, settings, ctx, act, {}))
    if text in LEARNED_WORDS:
        return write(db, settings, ctx, lambda conn: learned_list(conn, settings, ctx))
    if m := re.fullmatch(r"忘記\s*#?\s*(\d{1,9})", text):
        return write(db, settings, ctx, lambda conn: forget_learned(conn, settings, ctx, int(m[1])))
    if text.lower() in HELP_WORDS and not ctx.quoted_id:   # 設定沒做完／名單沒確認：後面接「還差這一步」（空白只回這個）
        return write(db, settings, ctx, lambda conn: with_nudge(
            conn, settings, ctx, help_reply(settings, group_id=ctx.group_id), bare=not text))
    if is_menu(text):
        return respond(db, settings, ctx, menu_reply(settings, ctx.group_id))
    if text in INTRO_WORDS and not ctx.quoted_id:       # 自我介紹（唯讀，沒登記也能看）
        return write(db, settings, ctx, lambda conn: intro_for(conn, settings, ctx))
    if text in ADD_MEMBER_WORDS and not ctx.quoted_id:  # 加人步驟卡（唯讀，沒登記也能看）
        return write(db, settings, ctx, lambda conn: add_guide(conn, settings, ctx))
    if text in JOIN_WORDS and not ctx.quoted_id:        # 加入卡（〔🙋 我要加入記帳〕；唯讀，沒登記也能看）
        return write(db, settings, ctx, lambda conn: join_card(conn, settings, ctx))
    if text in liff.LEDGER_WORDS and not ctx.quoted_id:  # 網頁帳本（M5）：卡片＋開啟按鈕（唯讀；可能寫刪除公告日）
        return write(db, settings, ctx, lambda conn: ledger_reply(settings, ctx.group_id, conn))
    if (url := liff.form_url(settings, ctx.group_id)) and not ctx.quoted_id:
        if text.lower() in liff.OPEN_WORDS:               # 「記帳」沒寫金額 → 表單卡片
            return respond(db, settings, ctx, liff_open_reply(settings, url))
        if text == liff.SPLIT_WORD:                       # 「分帳」→ 填表記帳／看結算
            return respond(db, settings, ctx, liff_split_reply(settings, url))
    if ctx.user_id and text and len(text) <= 30 and not re.search(r"\d", text):
        out = typed_choice(db, settings, ctx, text)       # 回答上一題（「合併 全部分」「取消」「TWD」「阿明」）
        if out is not None:
            return out                                    # Ctx → worker 用新內容重跑
    if text.lower() in SETUP_WORDS:                        # 群組設定摘要（管理員／共同管理員有修改按鈕）
        from .. import setup
        return write(db, settings, ctx, lambda conn: with_nudge(conn, settings, ctx, setup.summary(conn, settings, ctx)))
    if text.startswith("結算幣別") and not ctx.quoted_id:    # 改「結算」預設幣別（〔💱 結算幣別〕→〔其他幣別…〕後打字）
        from .. import setup
        return write(db, settings, ctx, lambda conn: setup.settle_text(conn, settings, ctx, text[4:]))
    if text in ("後台", "管理後台") and not ctx.quoted_id:     # 擁有者後台入口（只有一顆按鈕，不在群組列任何名單）
        return respond(db, settings, ctx, admin_entry_reply(settings, ctx))
    if text == "給我測試數據" and _is_global_owner(settings, ctx):     # 擁有者隱藏指令；其他人照一般文字處理
        return respond(db, settings, ctx, demo_reply())
    if text == "卡片檢查" and _is_global_owner(settings, ctx):         # 擁有者隱藏指令：最壞情況卡片（不碰帳本）
        return respond(db, settings, ctx, card_check_reply())
    if text in ("卡片檢查 12人", "卡片檢查 12", "卡片檢查12人", "卡片檢查12") and _is_global_owner(settings, ctx):  # 12 人版
        return respond(db, settings, ctx, card_check12_reply())
    if llm and EDIT_RE.match(text) and not HAS_SEQ.search(text) and (seqs := _quoted_entries(db, ctx, text)):
        # @ 引用記帳卡或已記帳的收據打「改 …」沒寫 #N ＝改引用的那筆（QE-01）；收據照舊由記帳規劃先擋沒登記的人
        return QuotedEntry(seqs) if ctx.quoted_seqs else free_text(db, settings, ctx, quote_entry=True)
    if llm and ctx.user_id and not ctx.quoted_id and defers(db, ctx, text):
        return free_text(db, settings, ctx)       # 固定指令開頭但參數是口語（「我是 Remus, 別名 R」）→ 交給 LLM
    if text == "別名" or text.startswith("別名 "):
        return write(db, settings, ctx, lambda conn: alias_cmd(conn, settings, ctx, text[2:].strip()))
    if m := re.fullmatch(r"加成員\s*(.+)", text):   # 幫家人或朋友加入：新增卡（只有「加成員」＝上面的加人步驟卡）
        return write(db, settings, ctx, lambda conn: family.ask_card(conn, settings, ctx, m[1]))
    if text.startswith("我是"):
        return write(db, settings, ctx, lambda conn: register(conn, settings, ctx, text[2:].strip()))
    if text == "成員":
        return write(db, settings, ctx, lambda conn: list_members(conn, settings, ctx))
    if m := re.fullmatch(r"成員改名\s*(.*)", text):   # 代加入的人改名字（負責人或管理員；member_card.rename 自己驗）
        return write(db, settings, ctx, lambda conn: member_card.rename(conn, settings, ctx, m[1]))
    if text == "名單確認":
        return write(db, settings, ctx, lambda conn: confirm_roster(conn, settings, ctx))
    if m := re.fullmatch(r"成員(停用|啟用)\s*(.*)", text):
        return write(db, settings, ctx, lambda conn: set_active(conn, settings, ctx, m[1] == "啟用", m[2]))
    if m := re.fullmatch(r"成員\s+(\S.*)", text):      # 成員卡：@我 成員 奶奶（virtual-members §5.10）
        return write(db, settings, ctx, lambda conn: member_card.card_by_name(conn, settings, ctx, m[1]))
    if text.startswith("明細"):
        return write(db, settings, ctx, lambda conn: details(conn, settings, ctx, text[2:].strip()))
    if text.startswith("確認"):
        return write(db, settings, ctx, lambda conn: confirm_expense(conn, settings, ctx, text[2:].strip()))
    text = settle_prefix(text)                     # 「原幣結算」「台幣結算」「日圓結算」→「結算 原幣」…
    if (m := SETTLE_RE.match(text)) and (req := settle_words(m[1].split())) is not None:
        target, detail = req
        if target_code(settings, target) is not None:   # 要合併（明講或群組設定）：可能要查兆豐牌價 → 交給 worker
            return SettlePlan(detail=detail, target=target)
        if not currency.no_mega(target):              # 「結算 盧比」：settle 要看到原本的目標才會說明不能當結算幣別
            target = "original"
        return write(db, settings, ctx, lambda conn: settle(conn, settings, ctx, target=target, detail=detail))
    if REPAY_RE.match(text):
        return write(db, settings, ctx, lambda conn: repay(conn, settings, ctx, text[2:].strip()))
    if ctx.quoted_id and FX_IMAGE_RE.search(text) and not re.search(r"\d", text):
        return FxImagePlan(ctx.quoted_id)        # 引用收據照片問匯率：任何人都可送
    if FX_CMD_RE.match(text) and (m := FX_SUB_RE.fullmatch(text[2:].strip())):
        return write(db, settings, ctx, lambda conn: fx_quotes_cmd(conn, settings, ctx, m[1], m[2]))
    if FX_CMD_RE.match(text) and not text[2:].strip():
        return FxQuotePlan()                     # 查兆豐牌價要連網：交給 worker
    if FX_CMD_RE.match(text):
        return write(db, settings, ctx, lambda conn: set_fx(conn, settings, ctx, text[2:].strip()))
    if m := EDIT_RE.match(text):
        rest = text[len(m[1]):].strip()
        if m[1] in ("刪", "刪除"):
            return write(db, settings, ctx, lambda conn: delete_expense(conn, settings, ctx, rest))
        return write(db, settings, ctx, lambda conn: edit_expense(conn, settings, ctx, rest))
    return free_text(db, settings, ctx, quote_entry=llm)


def _quoted_entries(db: Database, ctx: Ctx, text: str) -> list[int]:
    """引用的記帳卡，或已記帳（沒刪除）的收據是哪幾筆；都不是、或「改 2」而裡面有 #2（照編號開那筆）→ []。"""
    seqs = list(ctx.quoted_seqs)
    if not seqs and ctx.quoted_id:
        with db.read() as conn:
            seqs = ledger.image_seqs(conn, ctx.group_id, ctx.quoted_id)
    bare = BARE_SEQ.match(text)
    return [] if bare and int(bare[1]) in seqs else seqs


def _quotes_image(db: Database, ctx: Ctx) -> bool:
    """引用的是收據照片：「分開算」說的是那張收據，不是一起結算。（引用機器人的提問在 worker 就先當回答處理了。）"""
    if not ctx.quoted_id:
        return False
    with db.read() as conn:
        return conn.execute(                                   # 還在下載的只有事件，沒有 images 列
            "SELECT 1 FROM images WHERE message_id=? AND group_id=? UNION ALL SELECT 1 FROM event_jobs WHERE group_id=? "
            "AND event_type='message.image' AND json_extract(payload_json, '$.message.id')=?",
            (ctx.quoted_id, ctx.group_id, ctx.group_id, ctx.quoted_id)).fetchone() is not None


def free_text(db: Database, settings: Settings, ctx: Ctx, quote_entry: bool = False):
    """不是固定指令：記帳規劃／交給 LLM 理解（IntentPlan）。
    quote_entry：@ 引用記帳卡（剛好一筆）、已記帳的收據 → entries.QuotedEntry（worker 走引用記帳卡改帳；
    image-custom-split §5.2、QE-01）。"""
    text = normalize(ctx.text)
    if quote_entry and len(ctx.quoted_seqs) == 1 and not HAS_SEQ.search(text) and not entries.RECENT_N.fullmatch(text):
        return QuotedEntry(list(ctx.quoted_seqs))
    outcome = entries.plan(db, settings, ctx, quote_entry=quote_entry)
    if isinstance(outcome, Reply):
        return respond(db, settings, ctx, outcome)
    return outcome


POSTBACK_COMMANDS = {"settle": "結算", "settle_detail": "結算 明細", "today": "明細 今天", "help": "說明",
                     "confirm": "確認", "delete": "刪除？", "delete_yes": "刪除",
                     "choice": "（選擇）", "details": "明細", "fx_set": "匯率", "fx_ok": "（確認這張）", "forget": "忘記",
                     "spending": "花了多少", "pending": "待確認", "settle_twd": "結算 台幣", "fx": "匯率",
                     "settle_orig": "結算 原幣",
                     "members": "成員", "menu": "選單", "text_hint": "（記帳提示）",
                     "roster_fix": "名單確認", "welcome": "我是", "join": "加入",
                     "remit": "收款帳號",
                     "family_add": "加成員", "vm_alias": "別名",
                     "vm_card": "成員", "vm_take": "（我來負責）", "vm_drop": "（不再負責）",
                     "vm_default": "（全部分切換）", "vm_back": "（算回去）", "vm_void": "（這個人建錯了）",
                     "vm_rename": "成員改名", "vm_entries": "明細",
                     "vm_readd": "（加回上次的家人朋友）", "vm_readd_go": "（加回）", "vm_readd_no": "（這次都不同行）",
                     "joint_open": "一起結算", "joint_ask": "（邀請一起結算）", "joint_yes": "（同意一起結算）",
                     "joint_no": "（不要一起結算）", "joint_leave": "分開算", "joint_on": "（家人一起結算）",
                     "joint_off": "（家人分開算）"}
# 可能要連網查牌價：用打字指令同一條路（回傳 Ctx 讓 worker 重跑）。結算幣別預設台幣，所以「結算」也算。
RERUN_POSTBACKS = {"settle", "settle_detail", "settle_twd", "settle_orig", "fx"}
SEQ_POSTBACKS = {"confirm", "delete", "delete_yes"}     # 這幾個要帶 seq=N
# 會改資料、而且作用在「這一趟」的按鈕：帶 tr、比對旅程記號（§5.7a；legacy 群組沒帶 tr 才有效）。
# tr 由 delivery.stamp_trip 在送出前統一補上（seq 系列在產卡時就帶了）。
# 不帶的：choice（答案 token 存在 pending_choices，結束這趟會清掉 → 舊按鈕自然失效）、welcome／join（加入群組
# 跟哪一趟無關）、forget（學到的說法跨旅程保留）、其他都是唯讀查詢（結算、明細、成員、選單…）。
TRIP_POSTBACKS = SEQ_POSTBACKS | {"roster_fix", "fx_set", "fx_ok", "vm_alias", *member_card.TRIP_CMDS, readd.GO, readd.NO,
                                   *joint_settle.TRIP_CMDS}
DETAIL_ARGS = {"all": "", "today": "今天", "yesterday": "昨天"}


def run_postback(db: Database, settings: Settings, ctx: Ctx, cmd: str, seq: int | None = None,
                 params: dict | None = None) -> Reply | Ctx:
    """卡片按鈕（postback）：唯讀查詢、帶 seq 的確認／刪除、回答待選問題、明細翻頁、管理員設匯率。
    權限同打字指令。回傳 Ctx＝要用這個內容重跑一次一般指令（例：選了正確的成員名字）。"""
    params = params or {}
    if cmd == "choice":
        return resolve_choice(db, settings, ctx, params["id"], params["opt"])
    if cmd == "roster_fix":                      # 人數改成 N 並確認名單：管理員才有效，其他人回「請管理員按」
        def fix(conn) -> Reply:
            if not group_conf.trip_matches(conn, ctx.group_id, params.get("tr")):
                return Reply([group_conf.STALE_BUTTON], {"postback": cmd, "error": "stale_trip"})
            return fix_roster(conn, settings, ctx, params["n"])
        return write(db, settings, ctx, fix)
    if cmd == "welcome":                         # 歡迎卡登記按鈕：新朋友本人按（還沒登記，不走 _sender_ok）
        return write(db, settings, ctx, lambda conn: welcome_register(conn, settings, ctx, params["u"]))
    if cmd == "join":                            # 加入卡〔🙋 我要加入記帳〕：任何人按（還沒登記，不走 _sender_ok）
        return write(db, settings, ctx, lambda conn: join_press(conn, settings, ctx))
    if cmd == "family_add":                      # 〔👪 幫家人或朋友加入〕：打字說明（唯讀，誰按都可以）
        return respond(db, settings, ctx, family.hint_reply(settings, ctx.group_id))
    if cmd == "remit":                           # 快捷選單〔🏦 收款帳號〕：同「@我 收款帳號」（唯讀，誰按都可以）
        return respond(db, settings, ctx, remit_reply(settings, ctx.group_id))
    if cmd == "vm_alias":                        # 〔就是上次那位，帶回別名〕：負責人按才有效（family.reclaim 自己驗）
        def take(conn) -> Reply:
            if not group_conf.trip_matches(conn, ctx.group_id, params.get("tr")):   # 上一趟／整群刪除前的按鈕
                return Reply([group_conf.STALE_BUTTON], {"postback": cmd, "error": "stale_trip"})
            return family.reclaim(conn, settings, ctx, params["m"], params["o"])
        return write(db, settings, ctx, take)
    if cmd == readd.SHOW:                        # 〔加回上次的 N 位家人朋友〕：列名字的卡（唯讀）
        return write(db, settings, ctx, lambda conn: readd.show(conn, settings, ctx, (params or {}).get("b")))
    if cmd in (readd.GO, readd.NO):              # 〔加回…〕〔這次都不同行〕：不是題目，照現況重驗；比對旅程記號
        def back_trip(conn) -> Reply:
            if not group_conf.trip_matches(conn, ctx.group_id, params.get("tr")):
                return Reply([group_conf.STALE_BUTTON], {"postback": cmd, "error": "stale_trip"})
            if cmd == readd.GO:
                return readd.readd(conn, settings, ctx, params["ms"])
            return readd.decline(conn, settings, ctx, params["ms"])
        return write(db, settings, ctx, back_trip)
    if cmd in member_card.TRIP_CMDS or cmd in (member_card.CARD, member_card.RENAME, member_card.ENTRIES):
        # 成員卡與負責人的按鈕：不是題目，按下時照現況與權限重驗（member_card 自己驗）；會改資料的比對旅程記號
        def vm(conn) -> Reply:
            if cmd in member_card.TRIP_CMDS and not group_conf.trip_matches(conn, ctx.group_id, params.get("tr")):
                return Reply([group_conf.STALE_BUTTON], {"postback": cmd, "error": "stale_trip"})
            return _vm_postback(conn, settings, ctx, cmd, params)
        return write(db, settings, ctx, vm)
    if cmd in joint_settle.CMDS:                 # 一起結算（joint-settlement §5.4）：照現況與權限重驗，會改資料的比對旅程記號
        def together(conn) -> Reply:
            if cmd in joint_settle.TRIP_CMDS and not group_conf.trip_matches(conn, ctx.group_id, params.get("tr")):
                return Reply([group_conf.STALE_BUTTON], {"postback": cmd, "error": "stale_trip"})
            return joint_settle.press(conn, settings, ctx, cmd, params)
        return write(db, settings, ctx, together)
    if cmd in RERUN_POSTBACKS:
        with db.read() as conn:
            ok = _sender_ok(conn, settings, ctx)
        if ok:                                   # 沒登記 → 下面 go() 回「請先登記」
            text = POSTBACK_COMMANDS[cmd]
            if cur := params.get("cur"):         # 結算卡〔明細〕、quick reply 帶的目標（舊按鈕沒帶 → 照群組設定）
                text += " " + ("原幣" if cur == "original" else cur)
            return dataclasses_replace(ctx, text=text)

    def go(conn) -> Reply:
        if not _sender_ok(conn, settings, ctx):
            return Reply(["想用按鈕，請先 @我 我是 你的暱稱 登記"], {"postback": cmd, "error": "not_registered"})
        if cmd in SEQ_POSTBACKS:
            if seq is None:
                return Reply([], {"postback": cmd, "error": "format"})
            if not group_conf.trip_matches(conn, ctx.group_id, params.get("tr")):
                # 上一趟（或整群刪除重邀前）的卡：編號已重來，不能動到新旅程的同號帳（§5.7a）
                return Reply([group_conf.STALE_BUTTON], {"postback": cmd, "error": "stale_trip"})
            if cmd == "confirm":
                return confirm_seq(conn, settings, ctx, seq)
            if cmd == "delete":
                return delete_ask(conn, settings, ctx, seq)
            return delete_seq(conn, settings, ctx, seq)
        if cmd == "forget":
            return forget_learned(conn, settings, ctx, int(params.get("id") or 0))
        if cmd == "today":
            return details(conn, settings, ctx, "今天")
        if cmd == "details":
            page = params.get("page", 1)
            return details(conn, settings, ctx, DETAIL_ARGS.get(params["arg"], params["arg"]), page=page)
        if cmd in ("fx_set", "fx_ok"):
            if not group_conf.trip_matches(conn, ctx.group_id, params.get("tr")):
                return Reply([group_conf.STALE_BUTTON], {"postback": cmd, "error": "stale_trip"})
            if cmd == "fx_ok":                    # 〔確認這張〕：成員傳的換匯收據（FX-03）
                return confirm_receipt(conn, settings, ctx, params["e"])
            return set_fx_button(conn, settings, ctx, params)
        if cmd in ("spending", "pending"):
            return query_view(conn, settings, ctx, cmd)
        if cmd == "members":
            return list_members(conn, settings, ctx)
        if cmd == "menu":
            return menu_reply(settings, ctx.group_id)
        if cmd == "text_hint":
            from ..flex import TEXT_ENTRY_HINT
            return Reply([TEXT_ENTRY_HINT], {"command": "text_hint"})
        return help_reply(settings, group_id=ctx.group_id)     # 〔完整說明〕沒有網頁時的 postback
    reply = write(db, settings, ctx, go)
    reply.result.setdefault("postback", cmd)
    return reply


def _vm_postback(conn, settings: Settings, ctx: Ctx, cmd: str, params: dict) -> Reply:
    m = params["m"] if cmd != member_card.BACK else None
    if cmd == member_card.CARD:
        return member_card.card_press(conn, settings, ctx, m)
    if cmd == member_card.TAKE:
        return member_card.take(conn, settings, ctx, m)
    if cmd == member_card.DROP:
        return member_card.drop(conn, settings, ctx, m, params.get("ok", False), params.get("c"))
    if cmd == member_card.DEFAULT:
        return member_card.toggle(conn, settings, ctx, m, params["v"])
    if cmd == member_card.BACK:
        return member_card.back(conn, settings, ctx, params["ms"])
    if cmd == member_card.VOID:
        return member_card.void_press(conn, settings, ctx, m, params.get("ok", False))
    if cmd == member_card.RENAME:
        return member_card.rename_hint(conn, settings, ctx, m)
    return member_card.entries_view(conn, settings, ctx, m)
