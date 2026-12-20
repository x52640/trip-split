"""規劃：決定模式（SPEC §7.4），規則能處理的直接寫入，要 LLM 的回 EntryPlan／IntentPlan。"""

from __future__ import annotations

import re

from .. import ledger
from ..config import Settings
from ..context import Ctx, Reply, local_date
from ..db import Database
from ..ledger import AmountError, NewExpense
from ..text_parser import PLACEHOLDER, norm_name, normalize, parse_entry
from .asks import currency_choice, foreign_choice, member_choice
from .foreign import pick_currency
from .commit import commit_text
from .images import pinned_images, select_images
from .model import NO_SIGNAL, NOT_REGISTERED, PENDING, EntryError, EntryPlan, IntentPlan, UnknownMember, UnknownWait
from .roster import Roster, member_refs, resolve_split

RECENT_N = re.compile(r"記最近\s*(\d+|[一二兩三四五])\s*張\s*(.*)")
_CN = {"一": 1, "二": 2, "兩": 2, "三": 3, "四": 4, "五": 5}


def plan(db: Database, settings: Settings, ctx: Ctx, intent: bool = True,
         lookback: bool = True) -> Reply | EntryPlan | IntentPlan:
    """intent=False：規則備援路徑（LLM 失敗、逾時或名額滿）。
    lookback=False：不回找之前的圖片（按了提問卡答案、學到的說法：已知是文字記帳）。"""
    allow_lookback = lookback
    with db.read() as conn:
        roster = Roster(conn, ctx.group_id)
    sender = roster.by_user.get(ctx.user_id or "")
    registered = sender is not None and bool(sender["registered"])
    text = normalize(ctx.text)
    members = member_refs(roster)
    if not registered:
        # 未登記者：跟帳無關的訊息回固定一句、介紹／加入等指令照常；記帳一律請他先登記
        if intent and ctx.user_id and not ctx.quoted_id and not RECENT_N.fullmatch(text):
            parsed = parse_entry(text, roster.names(), local_date(settings, ctx.event_at))
            return IntentPlan(parsed, None, _llm_text(ctx, roster), members,
                              local_date(settings, ctx.event_at))
        return Reply([NOT_REGISTERED], {"error": "not_registered"})
    if not sender["active"]:
        return Reply(["你已被停用，請洽管理員"], {"error": "inactive"})

    mode, count = None, 1
    if m := RECENT_N.fullmatch(text):
        mode, text = "recent", m[2]
        count = int(m[1]) if m[1].isdigit() else _CN[m[1]]
        if not 1 <= count <= settings.max_images_per_request:
            return Reply([f"一次最多記 {settings.max_images_per_request} 張"], {"error": "too_many_images"})
    today = local_date(settings, ctx.event_at)
    parsed = parse_entry(text, roster.names(), today)
    # 回找之前的圖片：只有分攤子句、原文沒有任何像金額的東西（1.2k、中文數字、算式都算金額 → 交給模型）
    lookback = (allow_lookback and parsed.error is None and parsed.amount is None and not parsed.needs_llm
                and parsed.has_split_semantics and not parsed.amount_hint)
    if intent and mode is None and not ctx.quoted_id and not lookback:
        return IntentPlan(parsed, sender["member_id"], _llm_text(ctx, roster), members, today)
    if parsed.error:
        return Reply([parsed.error], {"error": "parse"})
    if ctx.quoted_id:
        mode = "quote"
    elif mode is None:
        if (parsed.amount is not None or parsed.needs_llm) and not parsed.has_entry_signal:
            return Reply([NO_SIGNAL], {"error": "no_entry_signal"})
        if parsed.amount is not None:
            mode = "text"
        elif parsed.needs_llm:
            return Reply(["金額寫了不只一個，請只寫一個，例：晚餐 120 全部分"], {"error": "ambiguous_amount"})
        elif lookback:
            mode = "lookback"
        else:
            from ..commands import help_reply
            return help_reply(settings, "看不懂這則指令。\n\n", {"error": "unknown_command"})

    pick = pick_currency(parsed, settings.default_currency)   # 幣別（§5.5；規則路徑沒有模型的 M）
    try:
        payer_id, participant_ids = resolve_split(roster, ctx, sender, parsed, roster.max_split(settings))
        override = None
        if parsed.amount is not None:
            if mode == "recent":
                raise EntryError("多張圖片不能指定單一金額；請引用單張圖片補金額")
            # 文字記帳：幣別已決定（含沒寫＝預設幣別）→ 照該幣別驗；未定 → 最寬。
            # 引用收據補金額：只有原文明寫的幣別（R）才先驗；沒寫 → 最寬，等讀圖決定幣別後由寫入驗證把關
            check = pick.code if mode == "text" else parsed.currency
            override = ledger.parse_amount_minor(parsed.amount, check, max_minor=settings.max_amount_minor)
        elif parsed.needs_llm:
            raise EntryError("金額寫了不只一個，請只寫一個")
    except UnknownMember as exc:
        fallback = (IntentPlan(parsed, sender["member_id"], _llm_text(ctx, roster), members, today)
                    if mode == "lookback" and intent and parsed.description else None)
        return _unknown(db, settings, ctx, exc, split_info(roster, ctx, parsed, exc.name), mode, count, fallback)
    except EntryError as exc:
        return Reply([str(exc)], {"error": "entry"})
    except AmountError as exc:
        return Reply([exc.message], {"error": "amount"})

    occurred = (parsed.occurred_on or today).isoformat()
    if mode == "text":
        item = NewExpense(
            payer_member_id=payer_id, participant_ids=participant_ids, amount_minor=override,
            currency=pick.code or "", occurred_on=occurred,
            source="text", source_item_index=0, description=parsed.description)
        if pick.foreign:
            return foreign_choice(db, settings, ctx, item, pick.foreign)
        if pick.ask:
            return currency_choice(db, settings, ctx, item, pick.ask)
        return commit_text(db, settings, ctx, roster, item)

    p = EntryPlan(
        mode=mode, sender_id=sender["member_id"], payer_id=payer_id,
        payer_explicit=parsed.payer is not None, participant_ids=participant_ids,
        split_explicit=parsed.split is not None and parsed.split.kind not in ("default", "all"),
        roster_ids=[r["member_id"] for r in roster.active],
        default_ids=[r["member_id"] for r in roster.default], occurred_on=occurred,
        date_explicit=parsed.occurred_on is not None, user_text=_llm_text(ctx, roster),
        members=members,
        count=count, quoted_id=ctx.quoted_id, description=parsed.description,
        override_minor=override if mode == "quote" else None,
        # 引用圖片時文字寫的幣別是手動覆蓋；單獨 $／¥ 有歧義 → 不覆蓋，照收據讀到的幣別
        override_currency=parsed.currency if mode == "quote" and not parsed.foreign else None,
        foreign=parsed.foreign,
        **_symbol_fields(parsed, pick, mode),
    )
    if mode == "lookback" and intent and parsed.description:
        # 回找圖片只是猜測：句子不只分攤子句（「買了3瓶水 大家分」）時，找不到圖就當文字記帳交給模型讀
        # （下載中的圖之後才確定找不到 → worker 用同一個 text_fallback）
        p.text_fallback = IntentPlan(parsed, sender["member_id"], _llm_text(ctx, roster), members, today)
    if ctx.images is not None:          # 「名單上沒有這個人」的卡按下後重跑：只用出卡前選定的那幾張（§5.4-F）
        p.text_fallback = None
    with db.read() as conn:
        selected = pinned_images(conn, ctx, ctx.images) if ctx.images is not None \
            else select_images(conn, settings, ctx, p)
    if isinstance(selected, str) and selected != PENDING:
        if p.text_fallback is not None:
            return p.text_fallback
        return Reply([selected], {"error": "image_selection"})
    p.pending = selected == PENDING
    p.images = [] if p.pending else selected
    return p


IMAGE_MODES = ("quote", "lookback", "recent")


def _unknown(db: Database, settings: Settings, ctx: Ctx, exc: UnknownMember, info: dict, mode: str, count: int,
             fallback: IntentPlan | None) -> Reply | IntentPlan | UnknownWait:
    """規則路徑遇到名單上沒有的名字（virtual-members §5.4-F）：用到圖片的先照現有規則選圖（選圖在出卡前），
    選不出來 → 不出卡，照現有流程（有文字備援交給模型路徑，沒有回選圖訊息）；選到 → 圖片訊息編號存進題目。
    重跑時又碰到下一個名字 → 沿用題目存的那幾張（ctx.images）。還在下載 → UnknownWait（worker 在時限內等）。"""
    if mode not in IMAGE_MODES:
        return member_choice(db, settings, ctx, exc, info)
    wait = UnknownWait(mode, ctx.quoted_id, count, exc, info, fallback if ctx.images is None else None)
    with db.read() as conn:
        selected = pinned_images(conn, ctx, ctx.images) if ctx.images is not None \
            else select_images(conn, settings, ctx, wait)
    if selected == PENDING:
        return wait
    if isinstance(selected, str):
        if wait.text_fallback is not None:
            return wait.text_fallback
        return Reply([selected], {"error": "image_selection"})
    return member_choice(db, settings, ctx, exc, info, [i.message_id for i in selected])


def split_info(roster: Roster, ctx: Ctx, parsed, name: str) -> dict:
    """規則解析出來的分法對到 §5.4-B 表的哪一列（§5.4-F 第一張表）。row：2 明寫名單有她、3 被排除的是她、
    4 沒寫誰分／全部／排除的是別人、5 明寫名單沒有她；N 人分：same（N＝預設名單人數）、plus（＝人數＋1）、off（其他）。
    n＝出題當下的預設名單人數；names＝第 5 列卡片上列出的分攤者。"""
    key = norm_name(name)
    split = parsed.split
    n = len(roster.default)

    def her(w) -> bool:
        return w.kind == "name" and norm_name(w.value) == key
    if split is None or split.kind in ("default", "all"):
        return {"row": 4, "n": n}
    if split.kind == "exclude":
        return {"row": 3 if any(her(w) for w in split.people) else 4, "n": n}
    if split.kind == "count":
        row = "same" if split.count == n else "plus" if split.count == n + 1 else "off"
        return {"row": row, "n": n, "count": split.count}
    if any(her(w) for w in split.people):
        return {"row": 2, "n": n}
    return {"row": 5, "n": n, "names": [_who_label(roster, ctx, w) for w in split.people]}


def _who_label(roster: Roster, ctx: Ctx, w) -> str:
    if w.kind == "me":
        return "你"
    if w.kind == "mention":
        idx = int(w.value)
        uid = ctx.mentions[idx] if idx < len(ctx.mentions) else None
        row = roster.by_user.get(uid) if uid else None
        return ledger.label(row) if row is not None else "@某人"
    row = roster.by_name.get(norm_name(w.value))
    if row is not None and ctx.user_id and row["line_user_id"] == ctx.user_id:
        return "你"
    return ledger.label(row) if row is not None else w.value


def _llm_text(ctx: Ctx, roster: Roster) -> str:
    def name(m: re.Match) -> str:
        idx = int(m[1])
        uid = ctx.mentions[idx] if idx < len(ctx.mentions) else None
        row = roster.by_user.get(uid) if uid else None
        return "@" + (ledger.label(row) if row is not None else "某人")
    return " ".join(PLACEHOLDER.sub(name, ctx.text).split())


def _symbol_fields(parsed, pick, mode: str) -> dict:
    """引用收據＋單獨 $／¥（沒有明寫幣別）：可接受的收據幣別，與收據不符時照文字路徑規則的結果（§5.5）。"""
    if mode != "quote" or parsed.currency or parsed.foreign or not parsed.bare:
        return {}
    from .. import currency as cur
    sym = parsed.bare[0]
    codes = ("JPY", "CNY") if sym == "¥" else tuple(c for c in cur.CODES if cur.get(c).dollar)
    return {"symbol_codes": codes, "symbol_code": pick.code, "symbol_ask": pick.ask}
