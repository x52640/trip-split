"""LLM 判斷出的指令 → 確認卡；確認後依序執行固定指令。"""

from __future__ import annotations

import re

from .. import entries, ledger, liff, virtual
from ..config import Settings
from ..context import Ctx, Reply, respond
from ..db import Database
from ..entries import Roster
from ..text_parser import PLACEHOLDER, norm_name, normalize

from .common import EDIT_RE, FX_CMD_RE, FX_SUB_RE, REPAY_RE, SETTLE_RE, _is_admin, combine, dataclasses_replace, write
from . import family, member_card
from .members import ADD_MEMBER_WORDS, add_guide, confirm_roster, list_members, register, set_active
from .views import details
from .expenses import confirm_expense, delete_expense, edit_expense
from .settle_fx import fx_quotes_cmd, set_fx, settle, settle_prefix, settle_words
from .repayment import repay
from .aliases import (ALIAS_FORBIDDEN, _ALIAS_CHANGE_WORDS, _alias_args, _alias_other, alias_cmd, forbidden_text,
                      may_edit)
from .natural import defers_to_llm
from .help_menu import INTRO_WORDS, intro_for, ledger_reply, liff_open_reply, liff_split_reply
from .learned import forget_learned
from .onboarding import JOIN_WORDS, join_card

READ_ONLY = {"成員", "明細", "結算", "說明", "選單", "設定", "學到的", "介紹", "帳本", "加人", "加入", "後台", "收款帳號"}
COMMAND_FORMATS = {
    "我是": "我是 阿明", "別名": "別名 R Re", "成員停用": "成員停用 阿明", "成員啟用": "成員啟用 阿明",
    "確認": "確認 #12", "改": "改 #12 金額 350", "刪": "刪 #12", "還款": "還款 我 給 阿明 700", "匯率": "匯率 JPY 0.21",
    "忘記": "忘記 3", "加成員": family.FORMAT, "成員改名": member_card.RENAME_FORMAT,
}
FORM_OFF = "這個群組還沒開記帳表單，直接跟我說就好，例：@我 晚餐 120 全部分"
FORGET_RE = re.compile(r"忘記\s*#?\s*(\d{1,9})")


def command_card(conn, settings: Settings, ctx: Ctx, lines: list[str] | str,
                 title: str = "🛠 要這樣設定嗎？", notes: list[str] | None = None, model: bool = False) -> Reply:
    """「要這樣設定嗎？」：列出每一行完整指令（沒變化的略過並註明），按「✅ 執行」才照一般指令跑。"""
    from .. import choices
    from ..flex import choice_message, choice_quick
    lines = [lines] if isinstance(lines, str) else lines
    me = ledger.member_by_user(conn, ctx.group_id, ctx.user_id or "")
    roster = Roster(conn, ctx.group_id)
    run_lines, notes = [], list(notes or [])
    for line in lines:
        if (m := re.fullmatch(r"我是 (.+)", line)) and me is not None and me["registered"] \
                and me["nickname_norm"] == norm_name(m[1]):
            notes.append(f"・暱稱維持 {ledger.label(me)}（不用改）")
            continue
        run_lines.append(line)
    if not run_lines:
        return Reply(["\n".join(["沒有需要改的", *[n.lstrip("・") for n in notes]])], {"command": "commands",
                                                                                       "noop": True})
    label = "✅ 全部執行" if len(lines) > 1 else "✅ 執行"
    options = [("run", label), ("cancel", "取消")]
    payload = {"lines": run_lines, "mentions": list(ctx.mentions), **({"model": True} if model else {})}
    token = choices.create(conn, ctx, "command", payload, options)
    shown = [re.sub(r"⟦\d+⟧", "@某人", x) for x in run_lines]
    read = [f"指令：{x}" + (f"（改 {ledger.label(o)} 的別名）" if (o := _alias_other(roster, ctx, line)) else "")
            for x, line in zip(shown, run_lines)] + notes
    question = f"按「{label}」才會生效"
    hint = "也可以直接打：" + "／".join(f"@我 {x}" for x in shown)
    reply = Reply(["\n".join([title, *read, question, hint])], {"choice": "command", "choice_id": token},
                  quick=choice_quick(token, options))
    if settings.settle_flex:
        msg = choice_message(title, read, question, options, token, note=hint)
        if msg is not None:
            reply.messages = [msg]
    return reply


CONFLICT_FORM = "要一起改金額和分攤，請用表單一次改"


def run_lines(conn, settings: Settings, ctx: Ctx, lines: list[str], model: bool = False) -> Reply:
    """依序執行（同一交易內，各自 SAVEPOINT）；一個失敗不影響其他，最後一張總結卡。
    遇到要按按鈕才完成的指令（加成員 → 新增卡）停在那裡：總結列出前面做完的、這一行、後面「還沒做」的，
    後面接那張卡（原樣）；不標成 ✅（virtual-members §5.13）。"""
    out = ["🛠 執行結果"]
    failed = 0
    conflict_cards: list[Reply] = []     # 改金額撞到指定金額：保留〔✏️ 修改〕（image-custom-split §5.1）；成員提匯率：保留〔確認匯率〕
    for i, line in enumerate(lines):
        conn.execute(f"SAVEPOINT cmd{i}")
        try:
            r = inline(conn, settings, dataclasses_replace(ctx, text=line), line, model=model)
        except (ledger.LedgerError, entries.EntryError) as exc:
            r = Reply([str(exc)], {"error": "ledger"})
        proposed = r.result.get("error") == "fx_propose"      # 成員提的匯率：等管理員按卡片，不算失敗（UB-01）
        if "error" in r.result:
            conn.execute(f"ROLLBACK TO cmd{i}")
            failed += not proposed
        conn.execute(f"RELEASE cmd{i}")
        if r.result.get("choice") == family.ASK_KIND:   # 新增卡：停在這裡，卡原樣回出去
            out.append(f"⏸ {re.sub(r'⟦\\d+⟧', '@某人', line)}")
            out.append("・請在下一張卡選要怎麼加入")
            rest = lines[i + 1:]
            out += [f"⏳ 還沒做：{re.sub(r'⟦\\d+⟧', '@某人', x)}" for x in rest]
            if rest:
                out.append("（還沒做的，選完之後請再打一次）")
            summary = Reply(["\n".join(out)], {"command": "commands", "failed": failed, "count": len(lines),
                                               "stopped": i, "choice": r.result["choice"],
                                               "choice_id": r.result["choice_id"]})
            return combine(settings, summary, r, *conflict_cards)     # 加成員卡緊接總結（「請在下一張卡選」），前面撞到指定金額的〔✏️ 修改〕排後面
        first = (r.texts[0] if r.texts else "").split("\n")[0]
        mark = "⏸" if proposed else "❌" if "error" in r.result else "✅"
        out.append(f"{mark} {re.sub(r'⟦\\d+⟧', '@某人', line)}")
        out.append(f"・{first}")
        if proposed and r.messages:
            conflict_cards.append(Reply([], {}, messages=r.messages))
        if r.result.get("split_conflict") and r.result.get("edit_url"):
            if r.messages:                # 錯誤原因已在總結卡裡：這張只給按鈕
                from .. import flex
                from ..flex.entry_cards import EDIT_LABEL
                card = flex.text_card(CONFLICT_FORM,
                                      [flex.uri_button(EDIT_LABEL, r.result["edit_url"])])
                conflict_cards.append(Reply([], {}, messages=[card] if card else None))
            else:
                out.append(f"・或用表單一次改：{r.result['edit_url']}")
    if failed:
        out.append(f"（{failed} 個沒有成功，其他已完成）")
    summary = Reply(["\n".join(out)], {"command": "commands", "failed": failed, "count": len(lines)})
    return combine(settings, summary, *conflict_cards) if conflict_cards else summary


def inline(conn, settings: Settings, ctx: Ctx, text: str, model: bool = False) -> Reply:
    """在呼叫端的交易內執行一行固定指令（不結束事件）；跟 run() 同一套函式、同樣的權限與驗證。
    model：這行是模型抽好的指令（確認卡按下）→ 加成員的名字只照名字規則驗，不再當成一句話猜（raw=False）。"""
    text = normalize(text)
    if text == "別名" or text.startswith("別名 "):
        return alias_cmd(conn, settings, ctx, text[2:].strip())
    if text.startswith("我是"):
        return register(conn, settings, ctx, text[2:].strip())
    if m := family.ADD_RE.fullmatch(text):
        return family.ask_card(conn, settings, ctx, m[1], raw=not model)
    if text == "成員":
        return list_members(conn, settings, ctx)
    if m := member_card.RENAME_RE.fullmatch(text):
        return member_card.rename(conn, settings, ctx, m[1])
    if m := member_card.CARD_RE.fullmatch(text):
        return member_card.card_by_name(conn, settings, ctx, m[1])
    if text in INTRO_WORDS:
        return intro_for(conn, settings, ctx)
    if text in ADD_MEMBER_WORDS:
        return add_guide(conn, settings, ctx)
    if text in JOIN_WORDS:
        return join_card(conn, settings, ctx)
    if text == "名單確認":
        return confirm_roster(conn, settings, ctx)
    if m := re.fullmatch(r"成員(停用|啟用)\s*(.*)", text):
        return set_active(conn, settings, ctx, m[1] == "啟用", m[2])
    if text.startswith("明細"):
        return details(conn, settings, ctx, text[2:].strip())
    if text.startswith("確認"):
        return confirm_expense(conn, settings, ctx, text[2:].strip())
    text = settle_prefix(text)
    if (m := SETTLE_RE.match(text)) and (req := settle_words(m[1].split())) is not None:
        # 這條路不連網：合併用管理員匯率／換匯收據／bot 最近查到的牌價
        return settle(conn, settings, ctx, target=req[0], detail=req[1])
    if REPAY_RE.match(text):
        return repay(conn, settings, ctx, text[2:].strip())
    if FX_CMD_RE.match(text) and (m := FX_SUB_RE.fullmatch(text[2:].strip())):
        return fx_quotes_cmd(conn, settings, ctx, m[1], m[2])
    if FX_CMD_RE.match(text) and text[2:].strip():
        return set_fx(conn, settings, ctx, text[2:].strip())
    if m := FORGET_RE.fullmatch(text):
        return forget_learned(conn, settings, ctx, int(m[1]))
    if m := EDIT_RE.match(text):
        rest = text[len(m[1]):].strip()
        if m[1] in ("刪", "刪除"):
            return delete_expense(conn, settings, ctx, rest)
        return edit_expense(conn, settings, ctx, rest)
    return Reply([f"「{text}」要單獨打一次"], {"error": "format"})


def _low_risk(db: Database, ctx: Ctx, line: str) -> bool:
    """LLM 判斷出、可以不經確認卡直接跑的單一指令（風險低、可自己改回）：
    幫自己加別名（不是刪、不是指定別人）；改自己的暱稱（跟現在一樣的留給確認卡回「不用改」）。"""
    with db.read() as conn:
        roster = Roster(conn, ctx.group_id)
    me = roster.by_user.get(ctx.user_id or "")
    if line.startswith("別名 "):
        words = line[3:].split()
        if _ALIAS_CHANGE_WORDS.search(ctx.text or ""):
            return False
        return bool(words) and me is not None and words[0] != "刪" and not PLACEHOLDER.search(line) \
            and all(norm_name(w) not in roster.by_name for w in words)
    if m := re.fullmatch(r"我是 (\S+)", line):
        return me is None or not me["registered"] or me["nickname_norm"] != norm_name(m[1])
    return False


def _form_reply(db: Database, settings: Settings, ctx: Ctx, name: str) -> Reply | Ctx:
    """表單／分帳（唯讀）：跟打字「@我 記帳」「@我 分帳」同一張卡；群組沒設定 LIFF → 表單回一句、分帳改看結算。"""
    url = liff.form_url(settings, ctx.group_id)
    if name == "分帳":
        if not url:
            return dataclasses_replace(ctx, text="結算", quoted_id=None)
        return respond(db, settings, ctx, liff_split_reply(settings, url))
    if not url:
        return respond(db, settings, ctx, Reply([FORM_OFF], {"intent": "command", "command": "liff_open",
                                                             "liff": False}))
    return respond(db, settings, ctx, liff_open_reply(settings, url))


def llm_commands(db: Database, settings: Settings, ctx: Ctx, cmds: list[tuple[str, str | None]]) -> Reply | Ctx:
    """LLM 判斷出的固定指令：只有一個而且唯讀 → 直接跑（回傳 Ctx 讓 worker 重跑）；
    其他（會寫入、或一句多個）→ 確認卡；缺參數 → 教格式。
    表單／分帳／學到的／介紹：唯讀，直接回；忘記 N：會改資料（管理員）→ 確認卡；沒給編號 → 列出學到的說法。
    加成員：沒給名字＝加人步驟卡；只有它一個 → 直接回新增卡（那張卡本身就要按，不再多一張確認卡）；
    名字被截斷（參數超過 60 字）→ 回格式說明，不拿截斷的名字去加（virtual-members §5.13）。"""
    def clean(args, keep_at: bool = False):
        # 加成員的名字不把 @ 換成空白：「A@B」要整個交給名字規則擋，不能拆成 A、B 兩個人
        return " ".join((args if keep_at else (args or "").replace("@", " ")).split()) if args else ""
    if any(name == "加成員" and len(clean(args, True)) > 60 for name, args in cmds):
        return respond(db, settings, ctx, Reply([f"名字太長了，請分次打：@我 {family.FORMAT}（一次最多 {family.MAX_BATCH} 個）"],
                                                {"intent": "command", "command": family.COMMAND, "error": "format"}))
    cmds = [("加人", None) if name == "加成員" and not clean(args, True) else (name, args) for name, args in cmds]
    if len(cmds) == 1 and cmds[0][0] == "加成員":          # 新增卡（題目；按下時照現況重驗）
        return write(db, settings, ctx, lambda conn: family.ask_card(conn, settings, ctx, clean(cmds[0][1], True), raw=False))
    if len(cmds) == 1 and cmds[0][0] == "成員" and clean(cmds[0][1]):    # 成員 奶奶 → 成員卡（找不到 → 名單）
        target = clean(cmds[0][1])[:60]
        return write(db, settings, ctx, lambda conn: member_card.card_by_name(conn, settings, ctx, target,
                                                                              fallback_list=True))
    if len(cmds) == 1 and cmds[0][0] in ("表單", "分帳"):
        return _form_reply(db, settings, ctx, cmds[0][0])
    if len(cmds) == 1 and cmds[0][0] == "帳本":            # 網頁帳本卡（唯讀）
        return write(db, settings, ctx, lambda conn: ledger_reply(settings, ctx.group_id, conn))
    if len(cmds) == 1 and cmds[0][0] == "收款帳號":        # 收款帳號小卡（唯讀，沒登記也能看）
        from .help_menu import remit_reply
        return respond(db, settings, ctx, remit_reply(settings, ctx.group_id))
    if len(cmds) == 1 and cmds[0][0] == "後台":            # 擁有者後台入口卡（不是擁有者 → 一句話）
        from .help_menu import admin_entry_reply
        return respond(db, settings, ctx, admin_entry_reply(settings, ctx))
    if len(cmds) == 1 and cmds[0][0] == "介紹":            # 自我介紹卡（唯讀，沒登記也能看）
        return write(db, settings, ctx, lambda conn: intro_for(conn, settings, ctx))
    if len(cmds) == 1 and cmds[0][0] == "加人":            # 加人步驟卡（唯讀，沒登記也能看）
        return write(db, settings, ctx, lambda conn: add_guide(conn, settings, ctx))
    if len(cmds) == 1 and cmds[0][0] == "加入":            # 加入卡（唯讀，沒登記也能看）
        return write(db, settings, ctx, lambda conn: join_card(conn, settings, ctx))
    lines, missing = [], []
    for name, args in cmds:
        args = clean(args, name == "加成員")[:60]
        if name == "別名":
            args = _alias_args(args)
        if name == "忘記":
            if not _is_admin(settings, ctx):
                return respond(db, settings, ctx, Reply(["只有管理員可以讓我忘記說法"],
                                                        {"intent": "command", "error": "forbidden"}))
            num = re.search(r"\d{1,9}", args)
            if num is None and len(cmds) == 1:     # 沒說哪一個：先列出來（每列有「忘記」按鈕）
                return dataclasses_replace(ctx, text="學到的", quoted_id=None)
            args = num[0] if num else ""
        if name in ("名單確認", "學到的", "介紹", "帳本", "加人", "加入", "後台", "收款帳號"):
            args = ""
        elif not args and name not in READ_ONLY and name != "匯率":
            missing.append(name)
            continue
        lines.append(f"{name} {args}".strip())
    if len(cmds) == 1 and lines:
        name, line = cmds[0][0], lines[0]
        if name in READ_ONLY or line in ("匯率", "匯率 平均", "匯率 清單") or _low_risk(db, ctx, line):
            if defers_to_llm(line):               # 重跑會又交給 LLM（繞圈）→ 直接用規則跑這一行（回格式提示）
                return write(db, settings, ctx, lambda conn: inline(conn, settings, dataclasses_replace(
                    ctx, text=line, quoted_id=None), line))
            return dataclasses_replace(ctx, text=line, quoted_id=None)
    skipped, others = [], {}
    if not _is_admin(settings, ctx):              # 幫別人改別名只有管理員或他的負責人能做：先拿掉，不放進確認卡
        with db.read() as conn:
            roster = Roster(conn, ctx.group_id)
            me = roster.by_user.get(ctx.user_id or "")
            others = {x: o for x in lines if (o := _alias_other(roster, ctx, x)) is not None}
            skipped = [x for x, o in others.items() if not may_edit(conn, settings, ctx, me, o)]
            forbidden = forbidden_text(others[skipped[0]]) if skipped else ALIAS_FORBIDDEN
        lines = [x for x in lines if x not in skipped]
        if skipped and not lines and not missing:
            return respond(db, settings, ctx, Reply([forbidden], {"intent": "command", "error": "forbidden"}))
    if not lines:
        fmts = "／".join(f"@我 {COMMAND_FORMATS.get(n, n)}" for n in missing)
        return respond(db, settings, ctx, Reply([f"要這樣做的話請打：{fmts}"],
                                                {"intent": "command", "error": "format"}))
    skip_notes = [f"・{x}：只有管理員或{ledger.label(others[x])}的負責人可以設別名（略過）" if virtual.is_virtual(others[x])
                  else f"・{x}：只有管理員可以幫別人設別名（略過）" for x in skipped]
    return write(db, settings, ctx, lambda conn: command_card(conn, settings, ctx, lines, notes=skip_notes,
                                                                     model=True))
