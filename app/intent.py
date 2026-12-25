"""自由文字：LLM 先理解意圖，程式做確定性護欄（不讓 LLM 編數字、編成員或推翻明確指令）。

- chat（跟帳無關：閒聊、旅遊、天氣…）→ 固定一句 CHAT_REPLY（模型不寫回覆內容；絕不解析成帳目）；
  unclear → 請改寫（兩種以上理解 → 選項卡；還款或記帳說不準 → 二選一卡）；query → 明細（問誰欠誰 → 結算）；
  settle → 結算（detail → 推演）；edit → 回改帳格式；
  repay → 還款確認卡（按「✅ 登記」才記，跟打字「還款 X 給 Y N」同一個寫入函式）；缺人 → 成員按鈕；
  expense → 驗證後入帳。
- 句子結構（誰付、誰分、哪個數字是金額、品名）以 LLM 為準；規則解析不再否決（SPEC §7.5）。
- 程式只驗事實：金額必須是文字裡出現的數字（或模型抄的原文寫法——中文數字、k、算式——換算後相符）；幣別只看文字或群組預設；人必須是已登記啟用的成員；
  文字裡 @ 的人必須出現在答案裡（付款人、分攤者或被排除的人）。
- 驗不過或 LLM 自己不確定 → 問發話者（LLM 寫的問題；可列舉的答案給按鈕，否則長按回覆那則問題回答），
  最多追問 MAX_FOLLOWUPS 次，之後請他整句重打。
- LLM 失敗、逾時、名額滿 → fallback()：完全走規則路徑（行為不變）。
"""

from __future__ import annotations

import dataclasses
import json
import re
from collections import Counter
from dataclasses import dataclass
from functools import partial
from datetime import date, timedelta
from decimal import Decimal

from . import choices, commands, entries, inline_add, joint, ledger, liff, settle
from .commands.settle_fx import compute
from .config import Settings
from .currency import format_amount, is_supported
from .currency import ALIAS_RX as cur_alias_rx
from .currency import label as cur_label
from .context import Ctx, Reply, local_date, respond
from .db import Database
from .entries import EntryError, IntentPlan, Pick, Roster, pick_currency
from .entries.roster import resolve_split, who
from .extractor import TextIntent
from .extractor.base import TextItem
from .ledger import AmountError, NewExpense
from .text_parser import (AMOUNT_RE, PLACEHOLDER, Parsed, find_written, norm_name, normalize, parse_entry,
                          quantity_numbers, read_payments, written_value)

UNCLEAR = "看不太懂。要記帳請寫：晚餐 120 全部分；查帳請寫：明細"
BUSY_POLITE = "我剛剛有點忙，晚點再問我一次 🙏"
CHAT_REPLY = "我只負責記帳，打「說明」看怎麼用"     # 跟帳無關的訊息一律回這句（2026-12-17）
REGISTER_HINT = "（想一起記帳的話，按下面〔🙋 我要加入記帳〕）"   # 送出前補按鈕（commands.join_gate）
REPLY_MAX = 1000
DATE_PAST_DAYS = 60

# ---- 問發話者（§7.5）：LLM 沒寫問題時，程式用這幾句 ----
ASK_AMOUNT = "這筆的金額是多少？"
ASK_AMOUNT_QTY = "金額是 {amount} 嗎？"      # 模型說的金額，原文寫在數量單位前（「4800 包廂費」）→ 按鈕確認
QTY_YES = "✅ 是，記 {amount}"
QTY_NO = "✏️ 不是"
# 程式組選項時用的內部標記：ask_card 存題目前把它從選項物件拿掉、改記在題目 payload 的 confirmed 清單
# （伺服器端）。模型輸出裡同名的欄位一律不算（_qty_options 先刪掉；_amount 只看 ti.amount_confirmed）。
CONFIRM_MARK = "_amount_confirmed"
ASK_PAYER = "這筆是誰付的錢？"
ASK_SPLIT = "這筆要哪些人一起分？"
ASK_MENTION = "你有提到 {names}，他是付錢的人還是要一起分？"
ASK_DEFAULT = "可以再說清楚一點嗎？"
ASK_SHARES = "每個人各要出多少？"
ASK_SHARES_SUM = "指定的金額加起來 {fixed}，總額是 {total}，要怎麼分？"
SPLIT_HINT = "也可以長按這則訊息「回覆」打字回答，例：R 出 100"
ASK_CARD_HINT = "也可以長按這則訊息「回覆」打字回答"
ASK_HINT = "（長按這則訊息「回覆」就能回答，不用 @我）"
RETYPE = "還是不太確定你的意思，麻煩把整句重打一次，例：@我 晚餐 120 阿明付 全部分"
BUSY_FOLLOWUP = "我剛剛有點忙，晚點再長按那則問題回覆我一次 🙏"
WEB_LABEL = "📝 用網頁填"          # 提問卡的連結鈕：開記帳網頁、先帶入看得懂的部分（MP-03）
QUESTION_MAX = 200
MAX_FOLLOWUPS = 2          # 同一句最多追問 2 次；第 3 次還不清楚 → 請整句重打
MAX_ASK_OPTIONS = 4
# 問「誰給誰、分帳、結清」：即使 LLM 判成 query 也改給結算；LLM 不可用時規則備援也看這個
DETAIL_WORDS = re.compile(r"怎麼算|推演|過程|算法|怎麼來的|算出來")
def settle_request(ctx: Ctx, ti) -> tuple[str | None, bool] | None:
    """模型的結算意圖 → (target, detail)；target：幣別碼＝合併成它、"original"＝原幣、None＝照群組設定（§5.4）。
    不是結算 → None。"""
    if ti.intent == "query" and ti.view in ("spending", "personal", "pending"):
        return None                               # 問句式查帳優先（同 commit 的順序）
    if not (ti.intent == "settle" or (ti.intent == "query" and SETTLE_WORDS.search(ctx.text))):
        return None
    target = ti.settle_currency if ti.settle_currency == "original" or is_supported(ti.settle_currency) else None
    return target, ti.detail or bool(DETAIL_WORDS.search(ctx.text))


SETTLE_WORDS = re.compile(r"誰(要)?(給|欠|付)誰|給誰|要給.{0,6}錢|欠.{0,6}錢|分帳|分賬|結清|結算|算帳|算賬|還錢|誰欠")


def clean_reply(text: str | None) -> str:
    """LLM 寫的回覆只當純文字：去掉 mention／替換標記與控制字元，@ 改全形，限長度。"""
    text = text or ""
    text = re.sub(r"⟦\d+⟧|\{[^{}\n]{0,40}\}", "", text)
    text = text.replace("@", "＠")
    text = "".join(c for c in text if c == "\n" or c >= " ")
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text if len(text) <= REPLY_MAX else text[: REPLY_MAX - 1] + "…"


def ledger_amount_like(text: str) -> bool:
    """有金額數字的句子（例「還錢 120 阿明付」）仍交給記帳規則，不當結算問題。"""
    return bool(re.search(r"\d", re.sub(r"⟦\d+⟧|#\d+", "", text)))


def fallback(db: Database, settings: Settings, ctx: Ctx) -> Reply:
    """規則備援（LLM 失敗、逾時、名額滿）：記帳行為與 LLM 前相同（含「需要記帳訊號」）；
    看起來不是記帳的訊息回一句客氣的「晚點再問我」，不再丟整段說明。"""
    if commands.defers(db, ctx, ctx.text):          # 固定指令開頭的口語（「我是 Remus, 別名 R」）：照舊回格式錯誤
        return commands.run(db, settings, ctx, llm=False)
    if (canon := commands.canonical(normalize(ctx.text))) is not None:   # 口語指令（「我的別名 R」等）
        command, confirm = canon
        if confirm:                                       # 可能誤判的說法：先給確認卡
            return commands.write(db, settings, ctx, lambda conn: commands.command_card(conn, settings, ctx, command))
        out = commands.run(db, settings, commands.dataclasses_replace(ctx, text=command))
        if isinstance(out, Reply):
            return out
    if SETTLE_WORDS.search(ctx.text) and not ledger_amount_like(ctx.text):
        return commands.write(db, settings, ctx, lambda conn: commands.settle(conn, settings, ctx))
    outcome = entries.plan(db, settings, ctx, intent=False)
    if not isinstance(outcome, Reply):  # 依路由規則不會發生（回找圖片不走意圖路徑）
        outcome = Reply([BUSY_POLITE], {"error": "fallback_unexpected"})
    elif outcome.result.get("error") == "unknown_command":
        outcome = Reply([BUSY_POLITE], {"error": "llm_unavailable"})
    return respond(db, settings, ctx, outcome)


class NeedsAnswer(EntryError):
    """事實檢查沒過（§7.5 第 1 點）→ 不回錯誤，改問發話者。field：amount／payer／split／mention。"""

    def __init__(self, question: str, field: str):
        super().__init__(question)
        self.question = question
        self.field = field


@dataclass
class FollowUp:
    """發話者回答了機器人的問題：給 LLM 的原句＋每一輪問答（含這次）。"""
    llm_text: str
    history: list[dict]      # [{"q": 問題, "a": 回答}]
    confirmed_amount: str | None = None   # 之前按〔✅ 是〕確認過的金額（伺服器端的提問紀錄裡存的，不是模型給的）


def commit(db: Database, settings: Settings, ctx: Ctx, plan: IntentPlan, ti: TextIntent,
           followup: FollowUp | None = None) -> Reply:
    """fx_quote、合併結算由 worker 處理（需要網路）；其餘意圖在這裡結束事件。followup：這是回答提問後的再理解。"""
    registered = plan.sender_id is not None
    if followup and followup.confirmed_amount and ti.amount is not None \
            and Decimal(ti.amount) == Decimal(followup.confirmed_amount):
        ti = dataclasses.replace(ti, amount_confirmed=True)   # 金額沒變 → 沿用之前按〔✅ 是〕的確認
    confirmed = ti.amount if ti.amount_confirmed else None
    if followup is None and (card := _recent_receipt(db, settings, ctx, plan, ti)) is not None:
        return card                             # 傳完圖直接打字（Q5）：任何提問或入帳之前先問要不要用剛才的收據
    if ti.intent in ("expense", "repay", "unclear") and (ti.new_people or inline_add.has_codes(ti.raw or {})):
        # 名單上沒有的人（virtual-members §5.4-A 順序）：先看整份輸出（含選項）有沒有暫時代號 → 新增卡，
        # 排在還款分支、多筆、選項卡、金額確認之前；檢查不過 → 照現有流程（代號當成不認識的成員）
        routed = inline_add.route(db, settings, ctx, plan, ti)
        if isinstance(routed, Reply):
            return routed
        if routed is not None:           # 還款提到停用的人：換成那位往下走
            ti = dataclasses.replace(routed, amount_confirmed=ti.amount_confirmed)
    if ti.intent == "unclear" and registered and (rep := _repay_option(ti)) is not None:
        return _repay(db, settings, ctx, plan, *rep)   # 還款還是記帳（代墊）：程式自己組字的二選一卡
    if ti.intent == "unclear" and len(ti.options) >= 2:   # 兩種以上理解都說得通：給選項，不猜
        sender = f"m{plan.sender_id}" if registered else None
        usable = [(label, obj) for label, obj in ti.options if registered or obj["intent"] == "fx_quote"]
        if len(usable) >= 2:
            return commands.write(db, settings, ctx, lambda conn: commands.options_card(
                conn, settings, ctx, plan.user_text, sender, usable))
    if ti.intent == "command" and ti.commands:
        names = {name for name, _ in ti.commands}
        allowed = {"我是", "說明", "選單", "介紹", "加人", "加入", "加成員", "收款帳號"} | ({"別名"} if "我是" in names else set())   # 「我是 X, 別名 R」：先登記再加
        if commands._is_admin(settings, ctx):
            allowed |= {"別名", "學到的", "忘記", "匯率"}   # 管理員沒登記也能用（跟直接打指令一樣）
        if not registered and not names <= allowed:
            return respond(db, settings, ctx, Reply([entries.NOT_REGISTERED], {"error": "not_registered"}))
        return commands.llm_commands(db, settings, ctx, ti.commands)
    if ti.intent == "chat":
        text = CHAT_REPLY
        result = {"intent": "chat"}
        if not registered:
            text += "\n" + REGISTER_HINT
            result["register_hint"] = True
        # 設定沒做完／名單沒確認：管理員或還沒登記的人閒聊 → 後面接「還差這一步」（記帳、查詢不在這條路）
        return commands.write(db, settings, ctx, lambda conn: commands.chat_nudge(
            conn, settings, ctx, Reply([text], result), registered))
    if not registered:  # 記帳、查帳都要先登記
        return respond(db, settings, ctx, Reply([entries.NOT_REGISTERED], {"error": "not_registered"}))
    if ti.intent == "query" and ti.view in ("spending", "personal", "pending"):
        mid = _member_id(plan, ti.person_key)
        if ti.person_key and mid is None:
            return respond(db, settings, ctx, Reply([UNCLEAR], {"intent": "query", "error": "unclear"}))
        return commands.write(db, settings, ctx, lambda conn: commands.query_view(
            conn, settings, ctx, ti.view, ti.date_scope or ti.query, ti.category, mid))
    if (req := settle_request(ctx, ti)) is not None:
        target, detail = req
        return commands.write(db, settings, ctx, lambda conn: commands.settle(
            conn, settings, ctx, target=target, detail=detail))
    if ti.intent == "edit":
        return respond(db, settings, ctx, Reply([commands.EDIT_FORMAT], {"intent": "edit"}))
    if ti.intent == "repay":
        return _repay(db, settings, ctx, plan, ti, bool(REPAY_AMBIGUOUS.search(normalize(ctx.text))))
    if ti.intent == "query":
        arg = {"all": "", "today": "今天", "yesterday": "昨天"}.get(ti.query or "", ti.query)
        if arg is None:
            return respond(db, settings, ctx, Reply([UNCLEAR], {"intent": "query", "error": "unclear"}))
        return commands.write(db, settings, ctx, lambda conn: commands.details(conn, settings, ctx, arg))
    if ti.intent != "expense":
        return respond(db, settings, ctx, Reply([UNCLEAR], {"intent": ti.intent}))
    with db.read() as conn:
        roster = Roster(conn, ctx.group_id)
    if len(ti.items) >= 2 and (not ti.needs_clarification or ti.portions or ti.rest_weights):
        return _multi(db, settings, ctx, plan, ti)   # 多筆＋指定金額／份數 → 固定請拆開（不出答不了的提問）
    if err := _currency_error(plan):           # 混幣（§5.5）：回答也改不掉原句的矛盾 → 不問、直接擋
        return respond(db, settings, ctx, Reply([err], {"intent": "expense", "error": "guardrail"}))
    pick = _pick(settings, plan, ti)
    if ti.needs_clarification and (both := _paid_together(ctx, plan, ti, roster)) is not None:
        return _co_pay(db, settings, ctx, plan, ti, roster, both, pick, followup, confirmed)   # 多人一起付（MP-03）
    if ti.needs_clarification:                  # LLM 自己不確定：用它寫的問題問（它給了每種解讀的完整意圖 → 按鈕）
        return _clarify(db, settings, ctx, plan, ti.clarification_reason or ASK_DEFAULT,
                        _keep_top(ti.options, ti), followup, pick.code, confirmed)
    try:
        item = _expense(settings, ctx, plan, ti, roster, pick)
    except NeedsAnswer as exc:                  # 事實檢查沒過：LLM 有寫問題就用它的，否則程式的短句
        if exc.field == "amount_qty":           # 金額是被當成數量的數字：問「金額是 N 嗎？」〔是〕〔不是〕
            return _clarify(db, settings, ctx, plan, exc.question, _qty_options(ti), followup, pick.code)
        return _clarify(db, settings, ctx, plan, ti.clarification_reason or exc.question,
                        _keep_top(_fact_options(settings, plan, ti, roster, exc.field), ti), followup, pick.code,
                        confirmed)
    except EntryError as exc:
        return respond(db, settings, ctx, Reply([str(exc)], {"intent": "expense", "error": "guardrail"}))
    if pick.foreign:                            # 不支援的幣別：不記帳，按鈕選記成預設幣別／TWD／取消（不換算）
        return respond(db, settings, ctx, entries.foreign_choice(db, settings, ctx, item, pick.foreign))
    if pick.ask:                                # 單獨 $／¥、模型的幣別核對不到原文：按鈕問是哪個幣別
        return respond(db, settings, ctx, entries.currency_choice(db, settings, ctx, item, pick.ask))
    return respond(db, settings, ctx, entries.commit_text(db, settings, ctx, roster, item))


def _recent_receipt(db: Database, settings: Settings, ctx: Ctx, plan: IntentPlan, ti: TextIntent) -> Reply | None:
    """傳完圖直接打字、沒有引用（image-custom-split §5.2 Q5；decisions F14 用程式條件、不改 prompt）。
    條件只看事實：理解成一筆記帳（不是多筆 items）、總額不是獨立寫出（金額 null，或有 portion 且總額＝portion
    加總）、發話者 IMAGE_LOOKBACK_MIN 內有未記帳的圖（含下載中）→ 出卡；否則 None 照原本的文字流程。
    plan.recent_image＝False（plan(lookback=False)：按了〔另記一筆〕、題目的答案、學到的說法第二段）→ 不再問。"""
    if not plan.recent_image or plan.sender_id is None or ti.intent != "expense" or len(ti.items) >= 2 \
            or ti.raw is None or _currency_error(plan):   # 混幣：照原本直接回混幣錯誤（回答也改不掉）
        return None
    if ti.amount is not None and (not ti.portions or _portions_total(ti) != Decimal(ti.amount)):
        return None                             # 只寫總額（「晚餐 380 全部分」）、或總額跟每人金額不同 → 照文字記帳
    with db.snapshot() as conn:                 # 同一版本查 images 與下載中的 job：圖剛好下載完不會兩邊都漏
        image = entries.latest_unrecorded(conn, settings, ctx)
    if image is None:
        return None
    label = _text_label(db, settings, ctx, plan, ti)
    return commands.write(db, settings, ctx, lambda conn: entries.recent_receipt.card(
        conn, settings, ctx, plan.user_text, ti.raw, image, label))


def _portions_total(ti: TextIntent) -> Decimal:
    """portion 金額加總（「每人」的 portion 算 金額 × 份數加總）；不管 rest、不管是不是原文寫的。"""
    total = Decimal(0)
    for i, (a, keys) in enumerate(ti.portions):
        w = _portion_weights(ti, i)
        total += Decimal(a) * (sum(w.get(k, 1) for k in keys) if _per_member(ti, i) else 1)
    return total


def _text_label(db: Database, settings: Settings, ctx: Ctx, plan: IntentPlan, ti: TextIntent) -> str | None:
    """Q5 卡的第二顆按鈕：文字意圖完整、照文字記帳不用再問 →「另記一筆 390」；否則 None（〔不是，另外記〕）。
    跟 commit 同一套驗證（_expense 的事實檢查、幣別、名單），只是不寫入。"""
    from .entries.recent_receipt import OTHER
    if ti.amount is None or ti.needs_clarification or ti.new_people or inline_add.has_codes(ti.raw or {}) \
            or _currency_error(plan):
        return None
    with db.read() as conn:
        roster = Roster(conn, ctx.group_id)
    pick = _pick(settings, plan, ti)
    if pick.foreign or pick.ask:
        return None
    try:
        item = _expense(settings, ctx, plan, ti, roster, pick)
    except EntryError:                          # 含 NeedsAnswer：還要再問
        return None
    return _fit(f"另記一筆 {_short(item.amount_minor, item.currency)}", OTHER)


def _pick(settings: Settings, plan: IntentPlan, ti: TextIntent) -> Pick:
    """幣別（§5.5）：規則認得的寫法（R）優先；模型回報的（M）只在原文沒有任何幣別記號時參考。"""
    return pick_currency(plan.parsed, settings.default_currency, ti.currency)


def _keep_top(options: list[tuple[str, dict]], ti: TextIntent) -> list[tuple[str, dict]]:
    """提問選項帶著整句的事實（選項的 resolved 沒有這些欄位，按了重建時會從空白開始）：
    - 幣別（M）：按了照樣走 §5.5 的決定（核對不到原文 → 再問），不會默默記成預設幣別；
    - 日期：「昨晚」這種規則認不得的寫法，按了不會變成今天；
    - 金額原文寫法：選項金額跟頂層相同、選項沒抄 amount_text → 用頂層的（中文數字、k 才驗得過）。
    選項自己寫了 → 照它。"""
    return [(label, _with_top(obj, ti.raw or {})) for label, obj in options]


def _with_top(obj: dict, top: dict) -> dict:
    """選項／二選一的 resolved 補上頂層的 date、currency、amount；amount_text 只在金額跟頂層相同時補
    （自己有寫的不動）。"""
    out = dict(obj)
    for k in ("date", "currency", "amount"):
        if out.get(k) is None and top.get(k) is not None:
            out[k] = top[k]
    if out.get("amount_text") is None and top.get("amount_text") and top.get("amount") is not None \
            and out["amount"] == top["amount"]:
        out["amount_text"] = top["amount_text"]
    return out


def _currency_error(plan: IntentPlan) -> str | None:
    """一句話裡有兩種以上幣別（text_parser 已判斷）→ 錯誤訊息。"""
    return plan.parsed.mixed


# ---- 還款：LLM 判成「誰已經還誰錢」→ 確認卡（不確定的部分給按鈕，絕不叫使用者重打指令）----

REPAY_AMBIGUOUS = re.compile(r"幫|替|代墊|先墊|墊付|墊了|代付")   # 「M幫R付了601」也可能是 M 代墊一筆花費
REPAY_NO_AMOUNT = "金額沒寫到，例：{payer}給{payee} 601"
MAX_MEMBER_BUTTONS = ledger.MAX_SPLIT_HARD


def _repay_option(ti: TextIntent) -> tuple[TextIntent, bool, str | None] | None:
    """unclear 的選項裡有還款 →（還款意圖, 是否也可能是記帳, 記帳的描述）；沒有 → None。
    還款選項補上頂層的日期、幣別、金額（缺了才補）與金額原文寫法：卡片 payload 只存一份日期、幣別、金額，
    兩顆按鈕（還款／記帳）都照它寫入。"""
    from .extractor.base import parse_text_intent
    rep = next((obj for _, obj in ti.options if obj["intent"] == "repay"), None)
    if rep is None:
        return None
    exp = next((obj for _, obj in ti.options if obj["intent"] == "expense"), None)
    if exp is not None and rep.get("amount_text") is None and exp.get("amount_text") \
            and exp.get("amount") == rep.get("amount"):
        rep = {**rep, "amount_text": exp["amount_text"]}
    return parse_text_intent(_with_top(rep, ti.raw or {})), exp is not None, (exp or {}).get("description")


def _repay(db: Database, settings: Settings, ctx: Ctx, plan: IntentPlan, ti: TextIntent,
           ambiguous: bool = False, description: str | None = None) -> Reply:
    """護欄：金額必須是文字裡寫的數字（沒有就只回一句例子，不出卡、不猜）；人只能是已登記成員，
    對不上或沒說 → 該欄留空讓卡片給成員按鈕；幣別照記帳規則（原文 → 群組預設）。"""
    with db.read() as conn:
        roster = Roster(conn, ctx.group_id)
    registered = {r["member_id"] for r in roster.registered}

    def member(key: str | None) -> int | None:
        return _member_id(plan, key, registered)
    payer = member(ti.payer_key)
    payee = member(ti.participant_keys[0]) if ti.participant_keys and len(ti.participant_keys) == 1 else None
    if payee == payer:
        payee = None
    if ti.amount is None or not _written(plan, ti.amount, ti.amount_text):
        p = payer or plan.sender_id
        q = payee or next((m for m in sorted(registered) if m != p), None)
        text = REPAY_NO_AMOUNT.format(payer=roster.label(p), payee=roster.label(q) if q else "阿明")
        return respond(db, settings, ctx, Reply([text], {"intent": "repay", "error": "amount"}))
    if err := _currency_error(plan):
        return respond(db, settings, ctx, Reply([err], {"intent": "repay", "error": "currency"}))
    pick = _pick(settings, plan, ti)            # 還款走同一套幣別規則（§5.5）；沒決定 → 卡片上按鈕問
    try:      # 幣別先決定，金額用該幣別的規則（上限、零小數），跟固定指令 commands/repayment 一致；未定 → 寫入時再驗
        amount = ledger.parse_amount_minor(ti.amount, pick.code, max_minor=settings.max_amount_minor)
    except AmountError as exc:
        return respond(db, settings, ctx, Reply([exc.message], {"intent": "repay", "error": "amount"}))
    choices_ = list(pick.ask) if pick.ask else \
        entries.foreign_targets(settings.default_currency) if pick.foreign else []
    payload = {"payer": payer, "payee": payee, "amount_minor": amount, "currency": pick.code,
               "cur_choices": choices_, "foreign": pick.foreign,
               "date": _date(plan, ti), "ambiguous": ambiguous,
               "description": (description or "")[:40] or None,
               "said": re.sub(r"⟦\d+⟧", "@某人", ctx.text)[:60]}
    return commands.write(db, settings, ctx, lambda conn: repay_card(conn, settings, ctx, payload))


def repay_card(conn, settings: Settings, ctx: Ctx, payload: dict) -> Reply:
    """還款卡（呼叫端持有交易）。兩個人都知道時先檢查權限（跟打字指令同一條規則）。"""
    roster = Roster(conn, ctx.group_id)
    payer, payee = payload["payer"], payload["payee"]
    if payer is not None and payee is not None and (err := commands.repay_forbidden(conn, settings, ctx, payer, payee)):
        return err
    units = joint.units(conn, ctx.group_id)
    derivs, *_ = compute(conn, settings, ctx.group_id, ledger.settle_expenses(conn, ctx.group_id))
    # 還有錢要收付的人先列：看一起結算的單位（joint-settlement §5.2），單位要收付 → 裡面每個人都可能去還
    unsettled = {mid for d in derivs for m, v in d.pay.items() if v for mid in settle.unit_ids(units, m)}
    candidates = [r["member_id"] for r in roster.registered if r["active"] or r["member_id"] in unsettled]
    candidates.sort(key=lambda mid: mid not in unsettled)
    inactive = {r["member_id"] for r in roster.registered if not r["active"]}
    title, read, question, options = repay_layout(payload, roster.label, candidates, inactive)
    token = choices.create(conn, ctx, "repay", payload, options)
    from .flex import choice_message, choice_quick
    reply = Reply(["\n".join([title, *read, question])], {"intent": "repay", "choice": "repay", "choice_id": token},
                  quick=choice_quick(token, options))
    if settings.settle_flex:
        msg = choice_message(title, read, question, options, token)
        if msg is not None:
            reply.messages = [msg]
    return reply


def repay_layout(payload: dict, label, candidates: list[int], inactive: set[int] | None = None) -> tuple[str, list[str], str, list[tuple[str, str]]]:
    """卡片內容（scripts/flex_preview.py 也用這個）。四種狀態：缺還錢的人／缺收錢的人 → 成員按鈕；
    還款或記帳不確定 → 二選一；都確定 → 「💸 登記還款？」✅ 登記／❌ 取消。"""
    payer, payee = payload["payer"], payload["payee"]
    money = choices.money(payload.get("currency") or payload.get("foreign"), payload["amount_minor"])
    p = label(payer) if payer is not None else "？"
    q = label(payee) if payee is not None else "？"
    read = [f"你說：{payload['said']}", f"💸 {p} → {q}｜{money}"]
    title = "💸 登記還款？"
    cancel = "❌ 都不是" if payload["ambiguous"] and payer and payee else "❌ 取消"
    if payer is None:
        question = "誰還的錢？"
        options = [(f"p{m}", label(m)) for m in candidates if m != payee]
    elif payee is None:
        question = f"{p} 還給誰？"
        options = [(f"q{m}", label(m)) for m in candidates if m != payer]
    elif not payload.get("currency"):          # 幣別有歧義或不支援（§5.5）：按鈕選（不換算）
        code = payload.get("foreign")
        question = (f"{entries.foreign_label(code)} {entries.SUPPORTED}，要記成哪個幣別？（金額不換算）" if code
                    else "這筆還款是哪個幣別？")
        options = [(f"cur_{c}", f"記成 {c}" if code else cur_label(c)) for c in payload.get("cur_choices") or []]
    elif payload["ambiguous"]:
        amount = _short(payload["amount_minor"], payload.get("currency"))
        read = [f"你說：{payload['said']}", f"💸 還款：{p} 還給 {q} {money}"]
        options = [("repay", _fit(f"💸 還款 {p}→{q} {amount}", "💸 是還款"))]
        stopped = [label(mid) for mid in (payer, payee) if mid in (inactive or set())]
        if stopped:
            read.append(f"{'、'.join(stopped)}已停用，只能登記還款；要記成代墊請管理員先啟用")
            question = "按「還款」才會記"
            cancel = "❌ 取消"
        else:
            title = "🤔 這是還款還是記帳？"
            read.append(f"🧾 記帳：{p} 幫 {q} 付 {money}（{q} 欠 {p}）")
            question = "是哪一種？"
            options.append(("expense", _fit(f"🧾 記帳：{p} 付 {amount} 分給 {q}", "🧾 是記帳（代墊）")))
    else:
        question = "按「✅ 登記」才會記"
        options = [("ok", "✅ 登記")]
    if (payer is None or payee is None) and len(options) > MAX_MEMBER_BUTTONS:
        options = options[:MAX_MEMBER_BUTTONS]
        read.append("其他人請打字：還款 A 給 B 金額")
    options.append(("cancel", cancel))
    return title, read, question, options


def _fit(label: str, short: str) -> str:
    """按鈕字最多 20 個：放得下就用完整說明，否則用短的（完整內容已寫在卡片上）。"""
    return label if len(label) <= 20 else short


def _amount(settings: Settings, plan: IntentPlan, ti: TextIntent, currency: str | None = None) -> int:
    if ti.amount is None:
        raise NeedsAnswer(ASK_AMOUNT, "amount")
    value = Decimal(ti.amount)
    written = _written(plan, ti.amount, ti.amount_text)
    if not written and _written_portions_total(plan, ti) == value:
        written = True               # 「我 180、R 100」：沒寫總額，每筆都寫了、沒有剩下 → 總額＝加總（§8.4a）
    if not written and value in _quantities(plan):
        # 原文有這個數字，只是後面接了數量單位（「4800 包廂費」的包）：不直接問「金額是多少」，
        # 先按鈕確認；按了〔✅ 是〕的意圖帶 AMOUNT_CONFIRMED → 這裡放行（仍限原文寫的數字）
        if not ti.amount_confirmed:
            raise NeedsAnswer(ASK_AMOUNT_QTY.format(amount=_plain(value)), "amount_qty")
        written = True
    if not written:  # LLM 回了文字裡沒有的數字（或時間）
        raise NeedsAnswer(ASK_AMOUNT, "amount")
    try:
        return ledger.parse_amount_minor(ti.amount, currency, max_minor=settings.max_amount_minor)
    except AmountError as exc:
        raise EntryError(exc.message) from None


def _quantities(plan: IntentPlan) -> set[Decimal]:
    """原文裡因為後接數量／時間單位而不算金額候選的數字（日期、時間、#帳號已先移除，不在這裡）。"""
    return {Decimal(c) for c in quantity_numbers(plan.parsed.amount_pool)}


def _plain(value: Decimal) -> str:
    return format(value.normalize(), "f") if value == value.to_integral() else str(value)


def _qty_options(ti: TextIntent) -> list[tuple[str, dict]]:
    """「金額是 N 嗎？」的兩個答案（完整意圖，按了照樣過護欄）：
    〔✅ 是〕＝模型的理解原封不動＋CONFIRM_MARK（ask_card 改記到伺服器端）；〔✏️ 不是〕＝金額清空 → 走原本的「這筆的金額是多少？」。"""
    if not ti.raw:
        return []
    base = {k: v for k, v in ti.raw.items() if k not in (CONFIRM_MARK, "amount_confirmed")}   # 模型寫的不算
    base.update(needs_clarification=False, clarification_reason=None, options=[])   # 原本就驗過的輸出
    amount = _plain(Decimal(ti.amount))
    return [(QTY_YES.format(amount=amount)[:20], {**base, CONFIRM_MARK: True}),
            (QTY_NO, {**base, "amount": None, "amount_text": None})]


def _numbers(plan: IntentPlan) -> list[Decimal]:
    """原文數字候選（寬鬆版＋規則解析的嚴格版；日期、時間、#帳號、數量已排除）。"""
    return [Decimal(c) for c in (*plan.parsed.numbers, *plan.parsed.candidates)]


def _written(plan: IntentPlan, amount: str, text: str | None = None) -> bool:
    """金額是原文寫的：原文數字候選之一；或模型抄的原文寫法（中文數字、k、算式）換算後正好等於它（§7.5）。"""
    value = Decimal(amount)
    return value in _numbers(plan) or written_value(plan.parsed.amount_pool, text) == value


def _portion_text(ti: TextIntent, i: int) -> str | None:
    return ti.portion_texts[i] if i < len(ti.portion_texts) else None


def _per_member(ti: TextIntent, i: int) -> bool:
    return ti.portion_per_member[i] if i < len(ti.portion_per_member) else False


def _portion_weights(ti: TextIntent, i: int) -> dict[str, int]:
    return ti.portion_weights[i] if i < len(ti.portion_weights) else {}


def _written_portions_total(plan: IntentPlan, ti: TextIntent) -> Decimal | None:
    """沒寫總額的「我 180、R 100」「我出400其他人一人100」：有 portion、沒有剩下的人、每個金額都寫在原文
    → 加總（每人金額的 portion 算 金額 × 份數加總）；否則 None。"""
    if not ti.portions or ti.rest_keys or not all(_written(plan, a, _portion_text(ti, i))
                                                  for i, (a, _) in enumerate(ti.portions)):
        return None
    total = Decimal(0)
    for i, (a, keys) in enumerate(ti.portions):
        w = _portion_weights(ti, i)
        total += Decimal(a) * (sum(w.get(k, 1) for k in keys) if _per_member(ti, i) else 1)
    return total


def _split(settings: Settings, plan: IntentPlan, ti: TextIntent, amount: int, key,
           currency: str | None = None) -> tuple[list[int], dict | None]:
    """分攤（§8.4a）的事實檢查 →（分攤者, 分攤規格）。LLM 只給原文寫出的金額，剩下的程式算：
    - 人：已登記啟用、同一個 portion／rest 裡不重複；金額：> 0、是原文寫的數字（每人金額 per_member 也一樣）。
    - 份數（weights）：1–20 的整數、人在該組裡；份數本身不必是原文的數字（「兩份」也可以）。
    - 例外：恰好一個 portion 的金額不在原文，但沒有 rest、而且它正好是「總額 − 其他」（LLM 自己把剩下的算出來）
      → 當成 rest（結果一樣；每人金額的 portion 不算）。
    - 加總：rest 有人 → portion 加總 < 總額；rest 空 → 加總＝總額。驗不過 → NeedsAnswer（改問發話者）。"""
    def weights(w: dict[str, int], keys: list[str]) -> dict[int, int]:
        if any(k not in keys or not 1 <= n <= ledger.MAX_WEIGHT for k, n in w.items()):
            raise NeedsAnswer(ASK_SHARES, "shares")
        return {key(k): n for k, n in w.items()}

    portions: list[tuple[int, list[int], bool, dict[int, int]]] = []
    unwritten = []
    for i, (a, keys) in enumerate(ti.portions):
        members = [key(k) for k in keys]
        if not members or len(set(members)) != len(members):
            raise NeedsAnswer(ASK_SHARES, "shares")
        try:
            value = ledger.parse_amount_minor(a, max_minor=settings.max_amount_minor)
        except AmountError:
            raise NeedsAnswer(ASK_SHARES, "shares") from None
        if not _written(plan, a, _portion_text(ti, i)):
            unwritten.append(len(portions))
        portions.append((value, members, _per_member(ti, i), weights(_portion_weights(ti, i), keys)))
    rest = [key(k) for k in ti.rest_keys]
    rest_weights = weights(ti.rest_weights, ti.rest_keys)
    if len(set(rest)) != len(rest):
        raise NeedsAnswer(ASK_SPLIT, "split")
    if unwritten:
        one = portions[unwritten[0]] if len(unwritten) == 1 else None
        if one and not one[2] and not rest and sum(ledger.portion_total(
                {"amount": v, "members": ms, "per_member": pm, "weights": w}) for v, ms, pm, w in portions) == amount:
            _, rest, _, rest_weights = portions.pop(unwritten[0])   # 程式自己也算得出來的那一份
        else:
            raise NeedsAnswer(ASK_SHARES, "shares")
    split = ledger.make_split(portions, rest, rest_weights)
    ids = sorted(ledger.split_members(split)) if split else sorted(rest)
    if not ids:
        raise NeedsAnswer(ASK_SPLIT, "split")
    try:
        ledger.check_split(amount, ids, split, currency)       # 共用分法驗證（image-custom-split §5.0）
    except ledger.LedgerError:
        taken = sum(ledger.portion_total(p) for p in (split or {}).get("portions") or [])
        # field "sum"：加總（或幣別單位）對不上；讀圖路徑用它寫「收據總額 170，你寫的 …」（文字路徑跟 "shares" 一樣處理）
        raise NeedsAnswer(ASK_SHARES_SUM.format(fixed=_short(taken, currency), total=_short(amount, currency)), "sum") from None
    return ids, split


def _short(minor: int, currency: str | None = None) -> str:
    """問句與按鈕用的短金額：有千分位、整數去掉 .00（§5.2）。"""
    return format_amount(currency or None, minor).removesuffix(".00")


def _date(plan: IntentPlan, ti: TextIntent) -> str:
    if plan.parsed.occurred_on:
        return plan.parsed.occurred_on.isoformat()
    if ti.date:
        try:
            d = date.fromisoformat(ti.date)
            if plan.today - timedelta(days=DATE_PAST_DAYS) <= d <= plan.today + timedelta(days=1):
                return d.isoformat()
        except ValueError:
            pass
    return plan.today.isoformat()


# 規則解析的錯誤裡，屬於金額／幣別「事實」的照舊擋（回答也改不掉原句裡的矛盾）；結構性的（分法、付款人）不看
MIXED_PREFIX = "一句話裡有"                    # text_parser.mixed_currency 的訊息開頭
FACT_ERRORS = ("金額格式", MIXED_PREFIX)


def _expense(settings: Settings, ctx: Ctx, plan: IntentPlan, ti: TextIntent, roster: Roster,
             pick: Pick | None = None) -> NewExpense:
    """LLM 的結構為準（誰付、誰分、哪個數字）；程式只驗事實，驗不過 → NeedsAnswer（改問發話者）。
    規則解析（plan.parsed）在這裡只用來：金額候選（文字裡寫了哪些數字）、文字裡的幣別、明寫的日期
    （確定的寫法優先於 LLM 算的日期）、LLM 沒給描述時的描述。誰付、誰分、分法的矛盾都不再看規則。"""
    parsed = plan.parsed
    if parsed.mixed:                              # 混幣（§5.5）：不管還有沒有別的錯誤，一定擋
        raise EntryError(parsed.mixed)
    if parsed.error and parsed.error.startswith(FACT_ERRORS):
        raise EntryError(parsed.error)
    pick = pick or _pick(settings, plan, ti)
    currency = pick.code                          # 先決定幣別，金額照該幣別規則驗（超限立刻回錯，不先問別的）；
    amount = _amount(settings, plan, ti, currency)   # 還沒決定（按鈕問）→ 最寬上限，寫入時再依選的幣別驗

    # 原文有付款人片語（「X付」，X 對不對得到都算）但模型沒給付款人 → 不默默記成傳訊者，改問（「我付」本來就是傳訊者）
    if ti.payer_key is None and parsed.payer is not None and parsed.payer.kind != "me":
        raise NeedsAnswer(ASK_PAYER, "payer")

    def name_miss() -> None:
        # 分攤子句裡有對不到的名字、模型也沒給分攤者 → 不默默用全員，改問
        if ti.participant_keys is None and not ti.exclude_keys and parsed.split is not None \
                and any(_name_miss(roster, w) for w in parsed.split.people):
            raise NeedsAnswer(ASK_SPLIT, "split")
    payer, ids, split = resolve_people(settings, ctx, plan, ti, roster, amount, currency, name_miss)
    return NewExpense(
        payer_member_id=payer, participant_ids=ids, amount_minor=amount, currency=currency or "",
        occurred_on=_date(plan, ti), source="text", source_item_index=0,
        description=(ti.description or parsed.description or "")[:40] or None, split=split)


# 名單沒確認時用：講的是整群來分，還沒加入的人也算。要連著「分、出、付」才算：
# 「每人 1000」「全部 3000」「大家晚安」「其餘我跟馬克分」「全部分給我跟馬克」「給大家的伴手禮」都不算
_SHARE = r"\s*(?:都|一起|再|來|去)*\s*(?:(?:平均|平|均)?[分攤](?!攤?給|享|我[跟和與])|AA)"
_GROUP = r"(?:大家|全員|所有人|每個人|其他的?人?|其餘的?人?)"
EVERYONE = re.compile(
    rf"{_GROUP}{_SHARE}|{_GROUP}\s*(?:都|一起|再|來)*\s*[出付](?![去門國])"
    rf"|(?:全部的?人?|剩下的?[人錢]?\s*[\d,.]*){_SHARE}|每人\s*(?:平均|平|均)[分攤]"
    r"|給\s*(?:大家|全員|所有人|每個人|其他人)(?!的)|全部加(?![起總一])")


def resolve_people(settings: Settings, ctx: Ctx, plan, ti, roster: Roster, amount: int, currency: str | None,
                   before_default=None) -> tuple[int, list[int], dict | None]:
    """付款人、分攤者、分攤規格的事實檢查（文字記帳與引用收據共用；image-custom-split §5.0、§5.2）。
    plan：有 parsed（原文數字候選）與 sender_id；ti：TextIntent 或 ExtractionResult（同名的分法欄位）。
    amount：總額（文字＝原文寫的；收據＝使用者寫的實付總額或收據讀到的）。驗不過 → NeedsAnswer／EntryError。
    before_default：沒有特殊分法、要用 participants／exclude 之前的額外檢查（文字路徑的「名字對不到」）。"""
    active = [r["member_id"] for r in roster.active]      # key 合法性：啟用成員（只付錢的人也能付、能被明寫）
    default = [r["member_id"] for r in roster.default]    # 「全部／沒寫誰分／除了某某」：預設名單
    valid = {f"m{i}": i for i in active}

    def key(k: str, field: str = "split") -> int:
        if k not in valid:                     # LLM 給了不在名單（或已停用）的成員
            raise NeedsAnswer(ASK_PAYER if field == "payer" else ASK_SPLIT, field)
        return valid[k]

    payer = key(ti.payer_key, "payer") if ti.payer_key else plan.sender_id
    split = None
    if ti.portions or ti.rest_weights:         # 哪筆錢由哪些人分＋剩下由誰分、各幾份（§8.4a）
        ids, split = _split(settings, plan, ti, amount, key, currency)
    else:
        if before_default is not None:
            before_default()
        ids = _llm_ids(ti, key, default, roster)
        if ids is None:  # 沒說誰分 → 已確認的預設名單
            if not roster.ready:
                raise EntryError(entries.ROSTER_NOT_READY)
            ids = default
    if not ids or len(set(ids)) != len(ids):
        raise NeedsAnswer(ASK_SPLIT, "split")
    if len(ids) > (max_split := roster.max_split(settings)):
        raise EntryError(f"每筆最多 {max_split} 人平分")
    alone = {key(ks[0]) for _, ks in ti.portions if len(ks) == 1}      # 自己一份指定金額＝句子裡有單獨寫到他
    if not roster.ready and (not all(i in alone or _traced(ctx, plan, roster, i) for i in ids)
                             or set(default) <= set(ids) and EVERYONE.search(_said(ctx, plan))):
        raise EntryError(entries.ROSTER_NOT_READY)     # 模型把「其他大家」展開成目前的人：還沒加入的會漏掉（ISS-0004）
    _check_mentions(roster, ctx, payer, ids, {key(k) for k in ti.exclude_keys})
    return payer, ids, split


def _name_miss(roster: Roster, ref) -> bool:
    """規則抓到的名字對不到已登記、啟用中的成員（mention／我 不算）。"""
    if ref.kind != "name":
        return False
    row = roster.by_name.get(norm_name(ref.value))
    return row is None or not row["active"]


def _check_mentions(roster: Roster, ctx: Ctx, payer: int, ids: list[int], excluded: set[int]) -> None:
    """文字裡 @ 的人必須是已登記啟用的成員，而且出現在答案裡（付款人、分攤者或被排除的人），不能憑空消失。"""
    missing = []
    for uid in dict.fromkeys(u for u in ctx.mentions if u):
        row = roster.by_user.get(uid)
        if row is None or not row["registered"]:
            raise EntryError("被 @ 的人還沒登記（請對方 @我 我是 暱稱）")
        if not row["active"]:
            raise EntryError(f"「{ledger.label(row)}」已停用")
        if row["member_id"] != payer and row["member_id"] not in ids and row["member_id"] not in excluded:
            missing.append(ledger.label(row))
    if missing:
        raise NeedsAnswer(ASK_MENTION.format(names="、".join(missing)), "mention")


def _llm_ids(ti: TextIntent, key, default: list[int], roster: Roster) -> list[int] | None:
    """分攤者：participants 有給 → 名單扣掉 exclude（模型把「原本的名單＋後來排除的人」都寫出來時，
    結果仍是排除後的人；已經扣好的名單扣了也不變）；只有 exclude → 預設名單扣掉；都沒有 → None。
    include（「這筆也算她」，跟 exclude 成對；virtual-members §5.4-B）：展開後不在裡面就加進去；
    只有 include 也一樣是「全部分」→ 名單沒確認照樣先擋。"""
    excluded = {key(k) for k in ti.exclude_keys}
    included = [i for i in dict.fromkeys(key(k) for k in ti.include_keys) if i not in excluded]
    if ti.participant_keys:
        ids = [i for i in (key(k) for k in ti.participant_keys) if i not in excluded]
    elif excluded or included:
        if not roster.ready:
            raise EntryError(entries.ROSTER_NOT_READY)
        ids = [i for i in default if i not in excluded]
    else:
        return None
    return ids + [i for i in included if i not in ids]


# ---- 問發話者（§7.5）：可列舉的答案 → 按鈕；否則問題文字，長按回覆那則問題回答 ----

def _clarify(db: Database, settings: Settings, ctx: Ctx, plan: IntentPlan, question: str,
             options: list[tuple[str, dict]], followup: FollowUp | None, currency: str | None = None,
             confirmed: str | None = None, web: str | None = None) -> Reply:
    """options：每種解讀的完整記帳意圖（LLM 給的，或程式從原文列舉的金額／付款人）→ 按鈕；卡片內文列出
    每個答案算出來的每人金額。沒有按鈕 → 問題文字＋長按回覆。有按鈕的提問卡也能長按回覆打字回答
    （按鈕和長按只會有一個生效）。分法的答案（有 portions）一個也出卡（＋取消）。
    web：〔📝 用網頁填〕的連結（MP-03）；沒有選項時整張卡只有這一顆。"""
    history = followup.history if followup else []
    if len(history) >= MAX_FOLLOWUPS:            # 已經追問 2 次還不清楚：不再問，請整句重打
        return respond(db, settings, ctx, Reply([RETYPE], {"intent": "expense", "clarify": "retype"}))
    q = clean_reply(question).replace("\n", " ")
    if len(q) > QUESTION_MAX:
        q = q[: QUESTION_MAX - 1] + "…"
    q = q or ASK_DEFAULT
    pending = {"user_id": ctx.user_id or "", "text": ctx.text, "mentions": list(ctx.mentions),
               "llm_text": followup.llm_text if followup else plan.user_text, "history": history,
               "question": q, "rounds": len(history) + 1}
    if confirmed:                                # 已按〔✅ 是〕確認的金額：長按回覆作答時沿用（金額沒變才算）
        pending["confirmed_amount"] = confirmed
    usable = [(label, obj) for label, obj in options if obj.get("intent") == "expense"][:MAX_ASK_OPTIONS]
    split = any(_obj_special(obj) for _, obj in usable)
    if len(usable) >= (1 if split else 2) and plan.sender_id is not None:
        return commands.write(db, settings, ctx, lambda conn: ask_card(
            conn, settings, ctx, plan, q, usable, pending, SPLIT_HINT if split else ASK_CARD_HINT, currency, web))
    if web:
        reply = web_card(settings, plan, q, web, len(history) + 1)
    else:
        reply = Reply([f"❓ {q}\n{ASK_HINT}"], {"intent": "expense", "clarify": "question", "round": len(history) + 1})
    reply.clarify = pending
    return respond(db, settings, ctx, reply)


def web_card(settings: Settings, plan: IntentPlan, question: str, url: str, rounds: int) -> Reply:
    """問題＋一顆〔📝 用網頁填〕（MP-03）；不支援 Flex → 文字附網址＋quick reply。"""
    from .flex import choice_message
    title, read = "❓ 想確認一下", [f"你說：{plan.user_text[:60]}"]
    reply = Reply(["\n".join([title, *read, question, f"{WEB_LABEL}：{url}"])],
                  {"intent": "expense", "clarify": "web", "round": rounds}, quick=[_web_action(url)])
    if settings.settle_flex and (msg := choice_message(title, read, question, [], "", web=(WEB_LABEL, url))) is not None:
        reply.messages = [msg]
    return reply


def _web_action(url: str) -> dict:
    return {"type": "uri", "label": WEB_LABEL, "uri": url}


def ask_card(conn, settings: Settings, ctx: Ctx, plan: IntentPlan, question: str,
             options: list[tuple[str, dict]], pending: dict | None = None, hint: str | None = None,
             currency: str | None = None, web: str | None = None) -> Reply:
    """問題＋答案按鈕（＋取消）：按了用原句重跑一般記帳路徑，這個答案當 LLM 的理解，護欄照樣驗證後入帳。
    pending：這張卡也記進 clarify_messages，長按回覆打字也能回答（hint 是卡上的提示）。"""
    from .flex import choice_message, choice_quick
    opts = [(f"o{i + 1}", label) for i, (label, _) in enumerate(options)] + [("cancel", "取消")]
    confirmed = [f"o{i + 1}" for i, (_, obj) in enumerate(options) if obj.get(CONFIRM_MARK) is True]
    options = [(label, {k: v for k, v in obj.items() if k != CONFIRM_MARK}) for label, obj in options]
    payload = {"resolved": {f"o{i + 1}": obj for i, (_, obj) in enumerate(options)},
               "text": ctx.text, "mentions": list(ctx.mentions), "confirmed": confirmed}
    token = choices.create(conn, ctx, "ask", payload, opts)
    title = "❓ 想確認一下"
    read = [f"你說：{plan.user_text[:60]}"] + [
        d for label, obj in options if (d := _option_detail(conn, ctx, plan.sender_id, label, obj, currency))]
    note = hint if pending else None
    reply = Reply(["\n".join([title, *read, question, *[f"・{label}" for _, label in opts[:-1]],
                             *([f"{WEB_LABEL}：{web}"] if web else []), *([note] if note else [])])],
                  {"intent": "expense", "clarify": "options", "choice": "ask", "choice_id": token},
                  quick=[*choice_quick(token, opts), *([_web_action(web)] if web else [])])
    if pending:
        reply.clarify = pending
    if settings.settle_flex:
        msg = choice_message(title, read, question, opts, token, note=note, web=(WEB_LABEL, web) if web else None)
        if msg is not None:
            reply.messages = [msg]
    return reply


def _option_detail(conn, ctx: Ctx, sender: int | None, label: str, obj: dict,
                   currency: str | None = None) -> str | None:
    """分法的答案（有 portions）：卡片內文列出這個答案算出來的每人金額（按鈕字放不下也看得到），
    例「酒 2000 阿明小王分：阿明 2500、小王 2500、Remus 1500、帥哥馬克 1500」。算不出來 → None（按了照樣過護欄）。
    currency：這句已決定的幣別（零小數幣別以 1 日圓分配零頭，跟入帳一致）；未定 → None。"""
    if not _obj_special(obj) or not obj.get("amount"):
        return None
    try:
        roster = Roster(conn, ctx.group_id)
        big = 10 ** 12

        def weights(v) -> dict[int, int]:
            return {_mid(w["member"]): w["weight"] for w in v or []}
        portions = [(ledger.parse_amount_minor(p["amount"], max_minor=big), [_mid(k) for k in p["members"]],
                     bool(p.get("per_member")), weights(p.get("weights"))) for p in obj.get("portions") or []]
        rest_obj = obj.get("rest") or {}
        rest = [_mid(k) for k in (rest_obj.get("members") or [])]
        split = ledger.make_split(portions, rest, weights(rest_obj.get("weights")))
        ids = sorted(ledger.split_members(split))
        payer = _mid(obj["payer"]) if obj.get("payer") else sender
        shares = ledger.compute_shares(ledger.parse_amount_minor(obj["amount"], max_minor=big), ids, payer, split,
                                       currency)
    except (ValueError, KeyError, TypeError, AttributeError, AmountError, ledger.LedgerError):
        return None
    return f"{label}：" + "、".join(f"{roster.label(m)} {_short(v, currency)}" for m, v in shares)


def _mid(key) -> int:
    """成員 key（m12）→ 12；暫時代號（n1）或其他寫法 → ValueError（不能把 n1 當成成員 1；virtual-members §5.4-A）。"""
    if not isinstance(key, str) or not re.fullmatch(r"m\d{1,9}", key):
        raise ValueError(key)
    return int(key[1:])


def _obj_special(obj: dict) -> bool:
    """選項（完整意圖物件）有特殊分法：指定金額或份數。"""
    return bool(obj.get("portions") or (obj.get("rest") or {}).get("weights"))


def _weights_list(w: dict[str, int]) -> list[dict]:
    return [{"member": k, "weight": n} for k, n in w.items()]


def _fact_options(settings: Settings, plan: IntentPlan, ti: TextIntent, roster: Roster,
                  field: str) -> list[tuple[str, dict]]:
    """事實檢查沒過、LLM 沒給選項時，程式能列舉的答案：金額（文字裡寫了 2–4 個數字）、付款人（啟用成員）。
    每個選項是完整的記帳意圖（其他欄位照 LLM 的理解），按了一樣過護欄。分法對不上不列舉（問題＋長按回覆）。"""
    from .extractor.parse import blank_intent, resolved_intent
    if ti.options:
        return ti.options
    active = [r["member_id"] for r in roster.active]      # 付款人選項：啟用成員
    parts = ti.participant_keys
    excl = set(ti.exclude_keys)
    incl = [k for k in dict.fromkeys(ti.include_keys) if k not in excl]   # 「這筆也算她」（跟排除成對，同 _llm_ids）
    if incl and not parts and not roster.ready:   # 選項答案不帶 include：名單沒確認就列不出完整名單 → 不列舉
        return []
    if parts and excl:                            # 名單＋排除 → 扣掉（同 _llm_ids）
        parts = [k for k in parts if k not in excl] or None
    elif not parts and (excl or incl) and roster.ready:  # 只有排除／這筆也算她 → 預設名單扣掉、加上
        parts = [f"m{r['member_id']}" for r in roster.default if f"m{r['member_id']}" not in excl]
    if parts is not None and incl:
        parts = [*parts, *(k for k in incl if k not in parts)]
    if parts is not None and not parts:           # 扣完沒有人了（預設名單的人全被排除）：不列舉。選項答案不帶排除
        return []                                 # （RESOLVED_KEYS），空名單按下去會被當成「沒寫誰分」＝全部分
    base = {"amount": ti.amount, "amount_text": ti.amount_text, "payer": ti.payer_key, "participants": parts,
            "description": ti.description or plan.parsed.description,
            "portions": [{"amount": a, "amount_text": _portion_text(ti, i), "members": ks,
                          "per_member": _per_member(ti, i), "weights": _weights_list(_portion_weights(ti, i))}
                         for i, (a, ks) in enumerate(ti.portions)],
            "rest": {"members": ti.rest_keys, "weights": _weights_list(ti.rest_weights)}
            if ti.portions or ti.rest_weights else None}
    if field == "amount":
        seen, values = set(), []
        for c in plan.parsed.candidates:
            if Decimal(c) not in seen:
                seen.add(Decimal(c))
                values.append(c)
        if not 2 <= len(values) <= MAX_ASK_OPTIONS:
            return []
        variants = [(f"金額 {c}", {"amount": c, "amount_text": None}) for c in values]
    elif field == "payer" and ti.amount is not None:
        variants = [(f"{roster.label(m)} 付", {"payer": f"m{m}"}) for m in active][:MAX_ASK_OPTIONS]
    else:
        return []
    out = []
    for label, change in variants:
        full = resolved_intent({**blank_intent("expense"), **base, **change})
        if full is not None:
            if ti.amount_confirmed and full.get("amount") == ti.amount:
                full[CONFIRM_MARK] = True        # 已按〔✅ 是〕確認過的金額：問別的（誰付）時不再問一次金額
            out.append((label[:20], full))
    return out if len(out) >= 2 else []


# ---- 一句話多筆（各自平分）：先給預覽卡，按「全部記下」才寫帳 ----

MULTI_MISMATCH = "這句有好幾筆，但我讀到的金額跟你寫的數字對不上；請拆開一筆一筆記，例：午餐 480 全部分"
MULTI_SHARES = "一句有好幾筆時每筆只能平分；要指定某人出多少，請拆開一筆一筆記，例：臭豆腐 280 R 出 100"

MULTI_PAYER = "第 {n} 筆「{name}」看不出是誰付的；請寫完整的暱稱或別名再記一次，例：晚餐 3000 我付 2000 阿明付 1000"

PAYER_NOTE = re.compile(r"(.*\S)\s*[（(]([^（）()]+)付[）)]", re.S)      # 名稱結尾的一個括號「晚餐(我付)」


def _drop_payer_note(name: str, payer: str | None, sender: str | None, roster: Roster) -> str:
    """名稱結尾的括號正好是「這一筆自己的付款人＋付」（MP-02）→ 去掉；寫的是別人或別的內容、去掉後沒有名稱 → 不動。
    payer／sender：成員代號（m1）。"""
    m = PAYER_NOTE.fullmatch(name)
    if m is None:
        return name
    who = norm_name(m[2])
    row = roster.by_name.get(who)                 # 暱稱或別名
    own = who == payer or (who == "我" and payer == sender) or (row is not None and f"m{row['member_id']}" == payer)
    return m[1] if own else name


def _multi_written(plan: IntentPlan, ti: TextIntent, roster: Roster) -> list[str | None] | None:
    """回各筆要記的名稱；金額對不上原文 → None。名稱照模型給的，只有多人一起付（下面的例外）會去掉付款人加註。
    多筆的金額對得上原文（不多不少）：
    - 每筆是原文數字候選之一（同一個數字不重複用），或原文寫法（中文數字、k、算式）換算後相符；
    - 原文裡清楚寫的金額（規則解析的嚴格候選，扣掉被換算寫法用掉的那段文字）每個都要有一筆用到；
      唯一例外＝多人一起付（MP-01）：各筆是同一筆消費（描述去掉付款人加註後都一樣）、付款人都不同
      （沒寫＝整句的付款人，再沒有＝傳訊的人，換成同一種代號再比），而且剩下沒用到的只有一個、正好等於各筆加總＝寫出來的總額（「住宿 12000 阿明付
      8000 小王付 4000」）。獨立的幾筆不放行：「午餐 480 酒 1200 住宿 1680」漏記住宿時 480＋1200 剛好＝1680，
      不能當成總額（Codex r1、r2）。"""
    pool = plan.parsed.amount_pool
    loose = Counter(Decimal(c) for c in plan.parsed.numbers) | Counter(Decimal(c) for c in plan.parsed.candidates)
    used: Counter = Counter()
    for it in ti.items:
        value = Decimal(it.amount)
        if written_value(pool, it.amount_text) == value:
            m = find_written(pool, it.amount_text)
            pool = pool[: m.start()] + " " + pool[m.end():]
        elif loose[value] > used[value]:
            used[value] += 1
        else:
            return None
    strict = Counter(Decimal(m["num"].replace(",", "")) for m in AMOUNT_RE.finditer(pool))
    left = strict - used
    if not left:
        return [it.description for it in ti.items]
    sender = f"m{plan.sender_id}" if plan.sender_id is not None else None
    payers = [it.payer_key or ti.payer_key or sender for it in ti.items]
    names = [_drop_payer_note((it.description or "").strip(), payer, sender, roster)
             for it, payer in zip(ti.items, payers)]
    # 同一筆消費：分攤的人也要一樣（Codex r3：一筆讀成付款人自己負擔 → 每人應負擔就變了）
    splits = {(tuple(sorted(it.participant_keys)) if it.participant_keys is not None else None,
               tuple(sorted(it.exclude_keys)), tuple(sorted(it.include_keys))) for it in ti.items}
    together = (None not in payers and len(set(payers)) == len(payers) and len(set(names)) == 1 and "" not in names
                and len(splits) == 1 and left == Counter({sum(Decimal(it.amount) for it in ti.items): 1}))
    return names if together else None


def _in_text(ctx: Ctx, plan: IntentPlan, roster: Roster, mid: int) -> bool:
    """這個人是傳訊者、被 @ 的人，或句子裡寫到他的暱稱／別名。"""
    if mid == plan.sender_id or mid in getattr(plan, "named", ()) \
            or any(u in roster.by_user and roster.by_user[u]["member_id"] == mid for u in ctx.mentions):
        return True                              # named：記帳當下剛加入的人（§5.4-D 2）
    row = roster.by_id[mid]
    text = norm_name(plan.user_text)
    return any(n and norm_name(n) in text for n in [row["nickname_norm"], *json.loads(row["aliases"] or "[]")])


def _said(ctx: Ctx, plan) -> str:
    """使用者說過的話：原句＋打字的回答（引用收據的回答只在 ctx.text）＋按下的按鈕字。"""
    return f"{plan.user_text} {ctx.text} {plan.answer}"


def _traced(ctx: Ctx, plan, roster: Roster, mid: int) -> bool:
    """同 _in_text，但寬一點：只寫了暱稱的一部分也算（「馬克」＝帥哥馬克；中文連續兩個字，英文不拆）。"""
    if _in_text(ctx, plan, roster, mid):
        return True
    row = roster.by_id[mid]
    text = norm_name(_said(ctx, plan))
    names = [norm_name(n) for n in [row["nickname_norm"], *json.loads(row["aliases"] or "[]")] if n]
    return any(n in text for n in names) or any(
        not n[i:i + 2].isascii() and n[i:i + 2] in text for n in names for i in range(len(n) - 1))


def _multi(db: Database, settings: Settings, ctx: Ctx, plan: IntentPlan, ti: TextIntent) -> Reply:
    """LLM 拆好的每一筆都要過護欄：金額＝文字裡的數字（不多不少）、人只能是本群組成員且有被提到。
    誰分沒辦法確定的筆 → 卡片上逐筆按「全部分／只有我」。"""
    parsed = plan.parsed
    if ti.portions or ti.rest_weights:           # 指定金額／份數只支援單筆（§8.4a）：不默默平分
        return respond(db, settings, ctx, Reply([MULTI_SHARES], {"intent": "expense", "error": "multi_shares"}))
    with db.read() as conn:
        roster = Roster(conn, ctx.group_id)
    names = _multi_written(plan, ti, roster)
    if names is None:
        return respond(db, settings, ctx, Reply([MULTI_MISMATCH], {"intent": "expense", "error": "multi_amounts"}))
    if err := _currency_error(plan):              # 整句只用一個幣別：混幣擋下（§5.5）
        return respond(db, settings, ctx, Reply([err], {"intent": "expense", "error": "guardrail"}))
    pick = _pick(settings, plan, ti)
    currency = pick.code
    try:
        amounts = [ledger.parse_amount_minor(it.amount, currency, max_minor=settings.max_amount_minor)
                   for it in ti.items]
    except AmountError as exc:
        return respond(db, settings, ctx, Reply([exc.message], {"intent": "expense", "error": "amount"}))
    active = {r["member_id"] for r in roster.active}
    everyone = [r["member_id"] for r in roster.default]   # 沒寫誰分、「全部扣掉某人」：預設名單（已照編號排序）
    max_split = roster.max_split(settings)

    def member(key: str | None) -> int | None:
        """LLM 給的 key → 成員；必須是啟用成員，而且是傳訊者、被 @ 的人或句子裡寫到的名字。"""
        if key is None or not key.startswith("m") or not key[1:].isdigit():
            return None
        mid = int(key[1:])
        return mid if mid in active and _in_text(ctx, plan, roster, mid) else None

    def split(parts, excl, incl=()) -> list[int] | None | str:
        """None＝沒指定；"?"＝指定了但對不上（要問）。名單＋排除 → 名單扣掉排除的人（同單筆 _llm_ids）。
        incl：「這筆也算她」（跟排除成對；§5.4-B）→ 展開後不在裡面就加進去（只有它也算全部分，名單沒確認先擋）。"""
        out = [member(k) for k in excl or []]
        inc = [member(k) for k in incl or []]
        if None in out or None in inc:
            return "?"
        inc = [i for i in dict.fromkeys(inc) if i not in out]
        if parts:
            ids = [member(k) for k in parts]
            if None in ids or len(set(ids)) != len(ids):
                return "?"
            ids = [i for i in ids if i not in out]
        elif out or inc:
            if not roster.ready:
                return "?"
            ids = [i for i in everyone if i not in out]
        else:
            return None
        return [*ids, *(i for i in inc if i not in ids)] or "?"

    default = split(ti.participant_keys, ti.exclude_keys, ti.include_keys)
    if default is None:
        default = everyone if roster.ready else "?"
    top_payer = member(ti.payer_key) if ti.payer_key else plan.sender_id
    occurred = _date(plan, ti)
    items, unresolved = [], []
    for idx, (it, amount, name) in enumerate(zip(ti.items, amounts, names)):
        payer = member(it.payer_key) if it.payer_key else top_payer
        if payer is None:                        # 付款人對不上原文的人（「明付1000」）：不能默默記成傳訊的人付
            text = MULTI_PAYER.format(n=idx + 1, name=(name or "這筆")[:40])
            return respond(db, settings, ctx, Reply([text], {"intent": "expense", "error": "multi_payer"}))
        ids = split(it.participant_keys, it.exclude_keys, it.include_keys)
        if ids is None:
            ids = default
        if ids == "?" or not 1 <= len(ids) <= max_split:
            unresolved.append(idx)
            ids = []
        items.append(NewExpense(
            payer_member_id=payer, participant_ids=ids, amount_minor=amount, currency=currency or "",
            occurred_on=occurred, source="text", source_item_index=idx,
            description=(name or "")[:40] or None))
    payload = {"items": [choices.item_dict(i, []) for i in items], "unresolved": unresolved,
               "sender": plan.sender_id}
    if pick.foreign:                             # 不支援的幣別：先按「全部記成 預設幣別／TWD」才往下（不換算）
        payload["foreign"] = pick.foreign
    elif pick.ask:                               # 幣別有歧義（單獨 $／¥…）：先按是哪個幣別才往下
        payload["ask"] = list(pick.ask)
    return commands.write(db, settings, ctx, lambda conn: multi_preview(conn, settings, ctx, payload))


def multi_preview(conn, settings: Settings, ctx: Ctx, payload: dict) -> Reply:
    """預覽卡：每筆 描述／金額／誰付／誰分（每人多少）；先處理沒確定的筆，最後「全部記下」。"""
    roster = Roster(conn, ctx.group_id)
    items = [choices.item_from(d)[0] for d in payload["items"]]
    read = []
    for n, it in enumerate(items, 1):
        cur = payload.get("foreign") or it.currency or "／".join(payload.get("ask") or []) or "?"
        amt = partial(format_amount, it.currency or None)     # 顯示（§5.2）：零小數不顯示小數、千分位
        read.append(f"{n}. {it.description or '（無描述）'}：{cur} {amt(it.amount_minor)}")
        if n - 1 in payload["unresolved"]:
            read.append("・誰分？（請按下面按鈕）")
        elif it.participant_ids == [it.payer_member_id]:
            read.append(f"・{roster.label(it.payer_member_id)} 自己負擔")
        else:
            shares = ledger.compute_shares(it.amount_minor, it.participant_ids, it.payer_member_id, it.split,
                                           it.currency or None)   # 幣別未定 → 以 0.01 分配（選了幣別後重出預覽）
            each = {v for _, v in shares}
            who = "、".join(roster.label(m) for m in sorted(it.participant_ids))
            per = f"每人 {amt(shares[0][1])}" if len(each) == 1 else "／".join(amt(v) for _, v in shares)
            read.append(f"・{roster.label(it.payer_member_id)} 付｜{who} 分，{per}")
    totals: dict[str, int] = {}
    for it in items:
        totals[it.currency] = totals.get(it.currency, 0) + it.amount_minor
    total = "、".join(f"{c} {format_amount(c, v)}" for c, v in sorted(totals.items()))
    title = f"🧾 一次記 {len(items)} 筆（共 {total}）"
    if payload.get("foreign"):
        code = payload["foreign"]
        title = f"🧾 一次記 {len(items)} 筆"
        question = f"這 {len(items)} 筆是 {entries.foreign_label(code)}，{entries.SUPPORTED}，要怎麼記？"
        options = [(f"cur_{c}", f"全部記成 {c}") for c in entries.foreign_targets(settings.default_currency)] \
            + [("cancel", "取消")]
        hint = "金額照寫的數字記、不會換算。也可以打：@我 取消"
    elif payload.get("ask"):
        title = f"🧾 一次記 {len(items)} 筆"
        question = f"這 {len(items)} 筆是哪個幣別？"
        options = [(f"cur_{c}", f"全部是 {cur_label(c)}"[:20]) for c in payload["ask"]] + [("cancel", "取消")]
        hint = "也可以打幣別回答，例：@我 " + payload["ask"][0] + "／@我 取消"
    elif payload["unresolved"]:
        k = payload["unresolved"][0]
        question = f"第 {k + 1} 筆「{items[k].description or '這筆'}」要誰分？"
        options = ([(f"all_{k}", "全部分")] if roster.ready else []) + [(f"me_{k}", "只有我"), ("cancel", "取消")]
        hint = "也可以打：@我 取消，然後拆開重記"
    else:
        question = "確認無誤就全部記下"
        options = [("confirm", f"全部記下（{len(items)} 筆）"), ("cancel", "取消")]
        hint = "也可以打：@我 全部記下／@我 取消"
    token = choices.create(conn, ctx, "multi", payload, options)
    reply = Reply(["\n".join([title, *read, question, hint])], {"choice": "multi", "choice_id": token})
    from .flex import choice_quick
    reply.quick = choice_quick(token, options)
    if settings.settle_flex:
        from . import flex
        msg = flex.choice_message(title, read, question, options, token, note=hint)
        if msg is not None:
            reply.messages = [msg]
    return reply


# ---- 多人一起付，模型卻反問「記成誰付的」（MP-03）：原文寫清楚了就直接出預覽卡，不然不給會記錯的按鈕 ----

ASK_PAID_SUM = "付的加起來 {paid}，跟總額 {total} 對不上，要改哪個？"
ASK_PAID_EACH = "總額多少、每個人各付了多少？"
ASK_PAID_SPLIT = "這筆 {total} 要怎麼分？"
SPLIT_BY_HAND = "請一位付款人記一筆，例：{example}"            # 沒有網頁可填時
# 去掉品名、金額、付款、分攤子句後還剩這些字 → 可能在講誰分、誰先墊，不能默默當成全部分
SPLIT_HINT_RE = re.compile(r"[分出攤均半除只不沒請給幫替代墊還欠各每剩其人誰算付我你他她]")
NOT_SHARING = re.compile(r"[沒没不除]")                        # 有這些字就可能在講誰不分，寫在品名裡也要問
PLAIN_WORDS = re.compile(r"(?:總共|一共|合計|總額|總計|共|是|的|了|跟|和|與|及|昨晚|今晚|今天|早上|中午|下午|晚上|剛剛|剛才"
                         r"|喔|哦|噢|囉|啦|耶|謝謝|謝啦|感謝|麻煩大家|麻煩)+")
WORD_SEPS = re.compile(r"[\s,;:。.!?、()（）]+")


@dataclass
class PaidTogether:
    paid: dict[int, Decimal]             # 成員 → 原文寫他付的（同一個人寫了幾次＝加起來）
    payments: list[tuple[int, Decimal, str | None]]
    clean: bool                          # 每一段都看得懂、沒有人寫兩次
    total: Decimal | None                # 總額；看不準＝None
    total_written: bool                  # 總額是原文寫的（不是程式加出來的）
    rest: Parsed                         # 去掉「誰付多少」之後的句子
    name: str | None                     # 品名

    @property
    def adds_up(self) -> bool:
        return self.clean and self.total_written and self.total == sum(self.paid.values())


def _paid_together(ctx: Ctx, plan: IntentPlan, ti: TextIntent, roster: Roster) -> PaidTogether | None:
    """原文寫明至少兩個人各付多少 → 讀出來；不是（含有人「整筆先付」）→ None，照原本的反問。"""
    name = _paid_name(ti)
    text = normalize(ctx.text)
    read = read_payments(text, roster.names(), name or "")
    if read.whole:
        return None
    clean, payments = read.clear, []
    for p in read.found:
        try:
            row = who(roster, ctx, roster.by_id.get(plan.sender_id), p.who)
        except EntryError:                       # 沒登記、已停用
            clean = False
            continue
        payments.append((row["member_id"], p.amount, p.text))
    paid: dict[int, Decimal] = {}
    for mid, amount, _ in payments:
        paid[mid] = paid.get(mid, Decimal(0)) + amount
    if len(paid) < 2 or _advanced_by_other(ctx, plan, ti, roster, paid):
        return None
    rest = parse_entry(re.sub(r"(?<=分)[喔哦噢囉啦耶吧]+", "", read.rest), roster.names(), plan.today)   # 「大家平分喔」
    total, written = _paid_total(ti, rest)
    if total is None and not written:            # 完全沒寫總額 → 各人付的加總
        total = sum(paid.values())
    return PaidTogether(paid, payments, clean and len(paid) == len(payments) and not rest.fact_error,
                        total, written, rest, name or _only_word(rest.description))


def _advanced_by_other(ctx: Ctx, plan: IntentPlan, ti: TextIntent, roster: Roster, paid: dict) -> bool:
    """每個選項都說是同一個人付的，句子裡有寫到他、卻沒寫他付多少（「阿明刷卡12000 我付4000 小王付4000」）
    → 整筆是他先墊，後面是各自負擔：模型讀對了，不接手。"""
    payers = {_key_id(o["payer"]) if o.get("payer") else plan.sender_id for _, o in ti.options}
    if len(payers) != 1 or (mid := payers.pop()) in paid or mid not in roster.by_id:
        return False
    return "我" in plan.user_text if mid == plan.sender_id else _in_text(ctx, plan, roster, mid)


def _paid_name(ti: TextIntent) -> str | None:
    """模型給的品名（頂層，沒有就用選項、多筆的），去掉結尾的付款人加註「(我付2000)」；整句抄進來的不算。"""
    names = [ti.description, *(o.get("description") for _, o in ti.options), *(it.description for it in ti.items)]
    return next((n for d in names if d and (n := re.sub(r"\s*[（(][^（）()]*付[^（）()]*[）)]\s*$", "", d).strip())
                 and not re.search(r"付\D{0,3}\d", n)), None)


def _only_word(text: str | None) -> str | None:
    return text if text and not WORD_SEPS.search(text) and not SPLIT_HINT_RE.search(text) else None


def _paid_total(ti: TextIntent, rest: Parsed) -> tuple[Decimal | None, bool]:
    """（總額, 原文有沒有寫數字）：剩下的句子裡唯一的數字；中文數字、k → 模型抄的原文寫法換算後相符。看不準 → None。"""
    pool = rest.amount_pool
    for amount, text in [(ti.amount, ti.amount_text), *((o.get("amount"), o.get("amount_text")) for _, o in ti.options)]:
        if amount is not None and written_value(pool, text) == Decimal(amount):
            m = find_written(pool, text)
            return None if re.search(r"\d", pool[:m.start()] + pool[m.end():]) else Decimal(amount), True
    numbers = {Decimal(n) for n in (*rest.candidates, *rest.numbers)}
    if len(numbers) == 1 and len(rest.candidates) == 1:
        return numbers.pop(), True
    return None, bool(numbers or rest.amount_hint or re.search(r"\d", pool))


def _wrong_payer(obj: dict, both: PaidTogether, sender: int | None) -> bool:
    """這個選項按了會把別人付的錢記到一個人頭上：一筆帳只有一位付款人，金額卻比原文寫他付的多。
    指定每人金額的讀法（「我 2000、阿明 1000 分擔」）也一樣：付款人仍是一個人付整筆，跟原文的「付」矛盾。"""
    if obj.get("amount") is None:
        return False
    amount = Decimal(obj["amount"])
    try:
        payer = _mid(obj["payer"]) if obj.get("payer") else sender
    except ValueError:
        return False
    if payer in both.paid:
        return amount > both.paid[payer]
    return amount in (both.total, sum(both.paid.values()))     # 沒寫他付錢，整筆卻算他付的


def _paid_as_share(obj: dict, both: PaidTogether) -> bool:
    """模型把「付」讀成「負擔」的選項：每人負擔的剛好就是原文寫他付的 → 不是另一種分法，判斷誰分時不看它。"""
    parts = obj.get("portions") or []
    if any(len(p["members"]) != 1 or p.get("weights") for p in parts) or (obj.get("rest") or {}).get("weights"):
        return False
    return len(parts) == len(both.paid) and {_key_id(p["members"][0]): Decimal(p["amount"]) for p in parts} == both.paid


def _paid_split(ctx: Ctx, plan: IntentPlan, ti: TextIntent, roster: Roster, both: PaidTogether) -> dict | str | None:
    """誰分：None＝沒寫（全部分）；{"participant_keys"／"exclude_keys"／…}＝模型讀到、跟原文對得上；"?"＝不確定（要問）。"""
    default = {r["member_id"] for r in roster.default}
    sender = roster.by_id[plan.sender_id]
    try:                                         # 原文的分攤子句（規則讀的）
        written = set(resolve_split(roster, ctx, sender, both.rest, len(roster.active))[1]) \
            if not both.rest.error and (both.rest.split is None or not both.rest.split.loose) else None
    except EntryError:
        written = None
    if written == default and not _plain_rest(both, ti, roster):
        written = None                           # 還有看不懂的字（「小王沒吃」）：不能當成全部分
    said = []                                    # 模型的讀法：頂層有寫就算一種，每個選項各算一種
    if ti.participant_keys or ti.exclude_keys or ti.include_keys:
        base = {_key_id(k) for k in ti.participant_keys} if ti.participant_keys else default
        said.append((base - {_key_id(k) for k in ti.exclude_keys}) | {_key_id(k) for k in ti.include_keys})
    said += [{_key_id(k) for k in o["participants"]} if o.get("participants") else default
             for _, o in ti.options if not _paid_as_share(o, both)]
    model = said[0] if said else default
    if any(ids != model for ids in said) or None in model or not model:
        return "?"
    if written is None and model == default or written is not None and written != model:
        return "?"                               # 原文有寫、模型沒讀到，或兩邊讀的不一樣
    if model == default:
        return None
    seen = {roster.by_user[u]["member_id"] for u in ctx.mentions if u in roster.by_user}
    if seen - model - set(both.paid) - {_key_id(k) for k in ti.exclude_keys}:
        return "?"                               # @ 到的人沒出現在答案裡
    named = {r["member_id"] for r in roster.active if _in_text(ctx, plan, roster, r["member_id"])}
    if model <= named:
        return {"participant_keys": [f"m{i}" for i in sorted(model)]}
    if default - model <= named and model - default <= named:
        return {"exclude_keys": [f"m{i}" for i in sorted(default - model)],
                "include_keys": [f"m{i}" for i in sorted(model - default)]}
    return "?"


def _key_id(key: str) -> int | None:
    try:
        return _mid(key)
    except ValueError:
        return None


def _plain_rest(both: PaidTogether, ti: TextIntent, roster: Roster) -> bool:
    """剩下的字只有品名（可以多幾個形容的字）→ 沒有別的意思。"""
    text = both.rest.description or ""
    if len(text) >= 40 or both.rest.payer is not None:   # parse_entry 只留 40 字；「小王不用付」會被它當成付款人拿掉
        return False
    for t in (ti.amount_text, *(o.get("amount_text") for _, o in ti.options)):
        if m := find_written(text, t):
            text = text[:m.start()] + " " + text[m.end():]
    words = [w for w in WORD_SEPS.split(text) if w and not PLAIN_WORDS.fullmatch(w)]
    # 模型可能把「小王沒吃」寫進品名：在不在品名裡都要看（MP-05）；成員名字本身的字不算（「不二」）
    said = bare = " ".join(map(norm_name, words))
    for n in sorted(roster.names(), key=len, reverse=True):
        bare = bare.replace(n, " ")
    if NOT_SHARING.search(bare) or (bare != said and SPLIT_HINT_RE.search(bare)):
        return False
    name = norm_name(both.name or "")
    for w in map(norm_name, words):
        if name and w in name:
            continue
        extra = w.replace(name, "") if name else w
        if (len(words) > 1 and extra == w) or SPLIT_HINT_RE.search(extra) or any(n in extra for n in roster.names()):
            return False
    return True


def _co_pay(db: Database, settings: Settings, ctx: Ctx, plan: IntentPlan, ti: TextIntent, roster: Roster,
            both: PaidTogether, pick: Pick, followup: FollowUp | None, confirmed: str | None) -> Reply:
    """各人付的加起來＝總額、誰分也清楚 → 一位付款人一筆，走一句多筆（所有護欄照過、先出預覽卡）。
    不然照問，但拿掉會記錯付款人的選項，加〔📝 用網頁填〕；剩不到兩個選項 → 只留網頁。"""
    split = _paid_split(ctx, plan, ti, roster, both)
    special = bool(ti.portions or ti.rest_weights or any(_obj_special(o) and not _paid_as_share(o, both) for _, o in ti.options)
                   or len({norm_name(_drop_note(it.description)) for it in ti.items}) > 1)
    if both.adds_up and both.name and split != "?" and not special:
        items = [TextItem(both.name, _plain(a), f"m{mid}", amount_text=t) for mid, a, t in both.payments]
        return _multi(db, settings, ctx, plan, dataclasses.replace(
            ti, items=items, payer_key=None, needs_clarification=False,
            **{"participant_keys": None, "exclude_keys": [], "include_keys": [], **(split or {})}))
    known = pick.code is not None                # 幣別還沒決定：網頁會預設群組幣別，金額先不帶，讓他自己填
    url = liff.prefill_url(
        settings, ctx.group_id, amount=_plain(both.total) if known and both.total else None, currency=pick.code,
        payers=[(mid, _plain(a) if known and both.clean else None) for mid, a in both.paid.items()],
        splitters=None if split is None else [] if split == "?" else _split_ids(split, roster),
        occurred_on=_date(plan, ti), description=both.name)
    options = [(label, o) for label, o in _keep_top(ti.options, ti) if not _wrong_payer(o, both, plan.sender_id)]
    if len(options) >= 2:
        return _clarify(db, settings, ctx, plan, ti.clarification_reason or ASK_DEFAULT, options, followup, pick.code,
                        confirmed, web=url)
    paid = sum(both.paid.values())
    if not both.clean or both.total is None:
        question = ASK_PAID_EACH
    elif both.total != paid:
        question = ASK_PAID_SUM.format(paid=_show(paid), total=_show(both.total))
    else:
        question = ASK_PAID_SPLIT.format(total=_show(both.total))
    if url is None:
        mid, amount, _ = both.payments[0]
        payer = "我" if mid == plan.sender_id else roster.label(mid)
        question += SPLIT_BY_HAND.format(example=f"{both.name or '晚餐'} {_plain(amount)} {payer}付")
    return _clarify(db, settings, ctx, plan, question, [], followup, pick.code, confirmed, web=url)


def _drop_note(name: str | None) -> str:
    m = PAYER_NOTE.fullmatch(name or "")
    return m[1] if m else name or ""


def _show(value: Decimal) -> str:
    return f"{value.normalize():,f}"


def _split_ids(split: dict, roster: Roster) -> list[int]:
    if split.get("participant_keys"):
        return [_mid(k) for k in split["participant_keys"]]
    out = {_mid(k) for k in split["exclude_keys"]}
    return sorted({r["member_id"] for r in roster.default} - out | {_mid(k) for k in split["include_keys"]})


def _member_id(plan: IntentPlan, key: str | None, registered: set[int] | None = None) -> int | None:
    """LLM 給的成員 key（m12）→ member_id；還款可另用已登記名單驗 key。"""
    if not key:
        return None
    keys = {m.key for m in plan.members} if registered is None else {f"m{mid}" for mid in registered}
    return int(key[1:]) if key in keys else None


# ---- 引用回覆機器人的記帳卡（沒 @、不是固定格式）：LLM 判斷是不是要改這筆 ----

# 便宜的預先過濾：連一點「改帳」跡象都沒有的（哈、好貴喔、謝謝）不花 LLM 名額
EDIT_HINT = re.compile(r"改|錯|错|應該|应该|其實|其实|才對|才对|不是|不對|不对|刪|删|不要|確認|确认|付|分|幣|币|"
                       r"金額|金额|多少|算|日期|說明|说明|描述|\d|" + cur_alias_rx, re.I)
QUOTE_EDIT_NAMES = ("改", "刪", "確認")
QUOTE_EDIT_FIELD = re.compile(r"(金額|幣別|日期|付款人|收款人|分|說明)(?:\s|$)")
QUOTE_EDIT_HINT = ("要改 #{seq} 的話，長按那則記帳訊息「回覆」直接打：金額 350／幣別 MYR／付款人 阿明／"
                   "分 阿明 小王／說明 晚餐／刪")


@dataclass
class QuoteEditPlan:
    seq: int
    entry: dict          # 給 LLM 的帳目內容（成員用 key）
    plan: IntentPlan


def quote_plan(db: Database, settings: Settings, ctx: Ctx, seq: int) -> QuoteEditPlan | None:
    """要不要為這則引用回覆問 LLM；None＝照舊不理（未登記、帳不存在或已刪、明顯是閒聊）。"""
    text = normalize(ctx.text)
    if not text or len(text) > 200:
        return None
    with db.read() as conn:
        roster = Roster(conn, ctx.group_id)
        sender = roster.by_user.get(ctx.user_id or "")
        if sender is None or not sender["registered"] or not sender["active"]:
            return None
        exp = ledger.expense_by_seq(conn, ctx.group_id, seq)
        if exp is None or exp["status"] != "active":
            return None
        named = any(n and n in norm_name(text) for n in roster.names())
        if not (EDIT_HINT.search(text) or named or PLACEHOLDER.search(text)):
            return None
        rows = conn.execute("SELECT member_id, share_minor FROM expense_shares WHERE expense_id=? "
                            "ORDER BY member_id", (exp["expense_id"],)).fetchall()
    ids = [r["member_id"] for r in rows]
    entry = {"seq": seq, "kind": exp["kind"], "description": exp["description"] or exp["merchant"],
             "amount": ledger.format_minor(exp["amount_minor"]), "currency": exp["currency"],
             "payer": f"m{exp['payer_member_id']}", "participants": [f"m{i}" for i in ids],
             "date": exp["occurred_on"]}
    if exp["split_spec"]:                                     # 指定金額分攤：每人份額（§8.4a）
        entry["shares"] = {f"m{r['member_id']}": ledger.format_minor(r["share_minor"]) for r in rows}
    today = local_date(settings, ctx.event_at)
    members = entries.member_refs(roster)
    plan = IntentPlan(parse_entry(text, roster.names(), today), sender["member_id"],
                      entries._llm_text(ctx, roster), members, today)
    return QuoteEditPlan(seq, entry, plan)


def quote_lines(seq: int, ti: TextIntent) -> list[str] | None:
    """LLM 判成改這筆 → 固定指令（一律針對 #seq）；不是改帳 → None。"""
    if ti.intent != "command" or not ti.commands:
        return None
    if any(name not in QUOTE_EDIT_NAMES for name, _ in ti.commands):
        return None
    lines = []
    for name, args in ti.commands:
        rest = " ".join((args or "").replace("@", " ").split())[:60]
        if (m := re.match(r"#?\s*(\d+)\s*", rest)) and m[0].strip():
            if int(m[1]) != seq:                      # 只能改被引用的這筆
                return []
            rest = rest[m.end():]
        if name == "改":
            if not QUOTE_EDIT_FIELD.match(rest):
                continue
            lines.append(f"改 #{seq} {rest}".strip())
        else:
            lines.append(f"{name} #{seq}")
    return list(dict.fromkeys(lines))


def quote_commit(db: Database, settings: Settings, ctx: Ctx, qp: QuoteEditPlan, ti: TextIntent) -> Reply | None:
    """改帳 → 確認卡（絕不直接改）；說要改但組不出指令 → 教格式；閒聊 → None（不回）。"""
    lines = quote_lines(qp.seq, ti)
    if lines is None and ti.intent != "edit":
        return None
    with db.read() as conn:
        exp = ledger.expense_by_seq(conn, ctx.group_id, qp.seq)
    allowed = exp is not None and (exp["created_by"] == ctx.user_id or settings.is_admin(ctx.user_id))
    if not allowed:
        return respond(db, settings, ctx, Reply([f"只有建立者或管理員可以修改 #{qp.seq}"],
                                                {"error": "forbidden", "quote": "llm"}))
    if not lines:
        return respond(db, settings, ctx, Reply([QUOTE_EDIT_HINT.format(seq=qp.seq)],
                                                {"intent": "edit", "quote": "llm"}))
    # 同一筆改兩個以上欄位而其中有分法：run_lines 逐條執行可能只改一半 → 不出確認卡，請他用表單（image-custom-split §5.2）
    edits = [line.split(" ", 2)[2] for line in lines if line.startswith("改 ")]
    fields = list(dict.fromkeys(QUOTE_EDIT_FIELD.match(e)[1] for e in edits))
    if len(edits) >= 2 and "分" in fields:
        return commands.write(db, settings, ctx, lambda conn: commands.form_only_card(
            conn, settings, ctx, qp.seq, fields))
    return commands.write(db, settings, ctx, lambda conn: commands.command_card(
        conn, settings, ctx, lines, title=f"✏️ 要這樣改 #{qp.seq} 嗎？"))


# ---- 回答提問（§7.5 第 4 點）：原發話者長按回覆機器人的問題 → 原句＋問答一起再給 LLM ----

def followup_plan(db: Database, settings: Settings, ctx: Ctx,
                  asked: dict) -> tuple[Ctx, IntentPlan, FollowUp] | Reply:
    """asked：clarify.quoted() 的內容。回傳（合併後的 Ctx、規劃、給 LLM 的問答）；不能回答 → 回覆（已結束事件）。
    合併後的 Ctx＝原句＋回答（mention 編號接在原句之後），護欄（金額在文字裡、@ 的人…）看的是兩句合起來。
    不經 entries.plan（合起來沒金額時不能變成回找圖片）。"""
    with db.read() as conn:
        roster = Roster(conn, ctx.group_id)
    sender = roster.by_user.get(ctx.user_id or "")
    if sender is None or not sender["registered"] or not sender["active"]:
        return respond(db, settings, ctx, Reply([entries.NOT_REGISTERED], {"error": "not_registered"}))
    n = len(asked["mentions"])
    answer = re.sub(r"⟦(\d+)⟧", lambda m: f"⟦{int(m[1]) + n}⟧", ctx.text)
    merged = dataclasses.replace(ctx, text=f"{asked['text']} {answer}".strip(),
                                 mentions=[*asked["mentions"], *ctx.mentions], quoted_id=None)
    today = local_date(settings, ctx.event_at)
    members = entries.member_refs(roster)
    plan = IntentPlan(parse_entry(normalize(merged.text), roster.names(), today), sender["member_id"],
                      entries._llm_text(merged, roster), members, today)
    said = entries._llm_text(ctx, roster)[:200]
    history = [*asked["history"], {"q": asked["question"], "a": said}]
    return merged, plan, FollowUp(asked["llm_text"], history, asked.get("confirmed_amount"))
