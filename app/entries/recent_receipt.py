"""傳完圖直接打字、沒有引用（image-custom-split §5.2 Q5）：先問「剛才傳的收據要用這組分法嗎？」。

- 要不要問由 intent.commit 判斷（條件只看事實：一筆記帳、總額不是獨立寫出、發話者有未記帳的圖）；這裡只出卡、處理按鈕。
- 〔用剛才的收據〕＝那張圖＋原句走引用收據那條路（回傳 UseReceipt，worker 直接進 entries.plan 引用模式、不經指令路由；按鈕自己的 reply token，
  重新讀圖；圖還在下載照現有的等待）。
- 〔另記一筆 390〕（文字意圖完整）／〔不是，另外記〕（其他情況）＝題目存的文字意圖照走（learn.Resolved →
  plan(lookback=False)，不再問這張卡）；〔取消〕不記帳（choice_resolve 共用）。
- 題目過期、被同一人的新題取代、按過 → 照 pending_choices 現有的行為。
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass

from .. import choices
from ..config import Settings
from ..context import Ctx, Reply, tz
from ..db import parse_iso

KIND = "recent_receipt"
OPT_RECEIPT = "receipt"
OPT_TEXT = "text"
TITLE = "🧾 剛才有傳收據"
QUESTION = "剛才傳的收據（{time}）要用這組分法嗎？"
USE_RECEIPT = "用剛才的收據"
OTHER = "不是，另外記"
NOTE = "用剛才的收據：照收據總額套你寫的分法"


@dataclass
class UseReceipt:
    """〔用剛才的收據〕：worker 直接走引用收據的記帳流程（entries.plan 引用模式 → EntryPlan），
    不經固定指令路由（commands.run）——原句帶上 quoted_id 後，「我是付晚餐錢的」這類固定指令開頭的口語
    不會再經 defers 交給模型，會被當成「我是」指令（Codex IS-09 第 2 輪）。"""
    ctx: Ctx


def card(conn, settings: Settings, ctx: Ctx, user_text: str, obj: dict, image: tuple[str, str],
         text_label: str | None) -> Reply:
    """image＝(message_id, event_at)；obj＝這句的文字意圖（模型原始輸出）；text_label＝〔另記一筆 390〕
    （文字意圖完整、不用再問時），None →〔不是，另外記〕。"""
    from ..flex import choice_message, choice_quick
    mid, at = image
    opts = [(OPT_RECEIPT, USE_RECEIPT), (OPT_TEXT, text_label or OTHER), ("cancel", "取消")]
    payload = {"text": ctx.text, "mentions": list(ctx.mentions), "image": mid, "intent": obj,
               "said_at": ctx.said_at or ctx.event_at}
    token = choices.create(conn, ctx, KIND, payload, opts)
    question = QUESTION.format(time=parse_iso(at).astimezone(tz(settings)).strftime("%H:%M"))
    read = [f"你說：{user_text[:60]}"]
    reply = Reply(["\n".join([TITLE, *read, question, *[f"・{label}" for _, label in opts[:-1]], NOTE])],
                  {"intent": "expense", "choice": KIND, "choice_id": token},
                  quick=choice_quick(token, opts))
    if settings.settle_flex:
        msg = choice_message(TITLE, read, question, opts, token, note=NOTE)
        if msg is not None:
            reply.messages = [msg]
    return reply


def press(ctx: Ctx, row, payload: dict, opt: str):
    """choice_resolve 已確認題目開著、選項存在、按的人可以選，題目已換成「接著記這筆」（取消另外處理）。
    〔用剛才的收據〕→ UseReceipt（原句＋引用那張圖，用發問者身分、「今天」照原句時間）；其他 → learn.Resolved。"""
    from .. import learn
    said = payload["said_at"]
    if opt == OPT_RECEIPT:
        return UseReceipt(dataclasses.replace(ctx, text=payload["text"], user_id=row["user_id"],
                                              mentions=list(payload["mentions"]), quoted_id=payload["image"],
                                              images=None, event_at=said, said_at=said))
    return learn.Resolved(learn.resolved_ctx(ctx, payload["text"], row["user_id"], payload["mentions"]),
                          payload["intent"], said_at=said)
