"""LLM 判斷出的指令 → 確認卡；確認後依序執行固定指令。"""

from __future__ import annotations

import re

from .. import entries, ledger, liff
from ..config import Settings
from ..context import Ctx, Reply, respond
from ..db import Database
from ..entries import Roster
from ..text_parser import PLACEHOLDER, norm_name, normalize

from .common import EDIT_RE, FX_CMD_RE, FX_SUB_RE, REPAY_RE, SETTLE_RE, _is_admin, dataclasses_replace, write
from .members import ADD_MEMBER_WORDS, add_guide, confirm_roster, list_members, register, set_active
from .views import details
from .expenses import confirm_expense, delete_expense, edit_expense
from .settle_fx import fx_quotes_cmd, set_fx, settle, settle_prefix, settle_words
from .repayment import repay
from .aliases import ALIAS_FORBIDDEN, _ALIAS_CHANGE_WORDS, _alias_args, _alias_other, alias_cmd
from .natural import defers_to_llm
from .help_menu import INTRO_WORDS, intro_for, ledger_reply, liff_open_reply, liff_split_reply
from .learned import forget_learned
from .onboarding import JOIN_WORDS, join_card

READ_ONLY = {"成員", "明細", "結算", "說明", "選單", "設定", "學到的", "介紹", "帳本", "加人", "加入", "後台"}
COMMAND_FORMATS = {
    "我是": "我是 阿明", "別名": "別名 R Re", "成員停用": "成員停用 阿明", "成員啟用": "成員啟用 阿明",
    "確認": "確認 #12", "改": "改 #12 金額 350", "刪": "刪 #12", "還款": "還款 我 給 阿明 700", "匯率": "匯率 JPY 0.21",
    "忘記": "忘記 3",
}
FORM_OFF = "這個群組還沒開記帳表單，直接跟我說就好，例：@我 晚餐 120 全部分"
FORGET_RE = re.compile(r"忘記\s*#?\s*(\d{1,9})")


def command_card(conn, settings: Settings, ctx: Ctx, lines: list[str] | str,
                 title: str = "🛠 要這樣設定嗎？", notes: list[str] | None = None) -> Reply:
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
    token = choices.create(conn, ctx, "command", {"lines": run_lines, "mentions": list(ctx.mentions)}, options)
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


def run_lines(conn, settings: Settings, ctx: Ctx, lines: list[str]) -> Reply:
    """依序執行（同一交易內，各自 SAVEPOINT）；一個失敗不影響其他，最後一張總結卡。"""
    out = ["🛠 執行結果"]
    failed = 0
    for i, line in enumerate(lines):
        conn.execute(f"SAVEPOINT cmd{i}")
        try:
            r = inline(conn, settings, dataclasses_replace(ctx, text=line), line)
        except (ledger.LedgerError, entries.EntryError) as exc:
            r = Reply([str(exc)], {"error": "ledger"})
        if "error" in r.result:
            conn.execute(f"ROLLBACK TO cmd{i}")
            failed += 1
        conn.execute(f"RELEASE cmd{i}")
        first = (r.texts[0] if r.texts else "").split("\n")[0]
        mark = "❌" if "error" in r.result else "✅"
        out.append(f"{mark} {re.sub(r'⟦\\d+⟧', '@某人', line)}")
        out.append(f"・{first}")
    if failed:
        out.append(f"（{failed} 個沒有成功，其他已完成）")
    return Reply(["\n".join(out)], {"command": "commands", "failed": failed, "count": len(lines)})


def inline(conn, settings: Settings, ctx: Ctx, text: str) -> Reply:
    """在呼叫端的交易內執行一行固定指令（不結束事件）；跟 run() 同一套函式、同樣的權限與驗證。"""
    text = normalize(text)
    if text == "別名" or text.startswith("別名 "):
        return alias_cmd(conn, settings, ctx, text[2:].strip())
    if text.startswith("我是"):
        return register(conn, settings, ctx, text[2:].strip())
    if text == "成員":
        return list_members(conn, settings, ctx)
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
    表單／分帳／學到的／介紹：唯讀，直接回；忘記 N：會改資料（管理員）→ 確認卡；沒給編號 → 列出學到的說法。"""
    if len(cmds) == 1 and cmds[0][0] in ("表單", "分帳"):
        return _form_reply(db, settings, ctx, cmds[0][0])
    if len(cmds) == 1 and cmds[0][0] == "帳本":            # 網頁帳本卡（唯讀）
        return write(db, settings, ctx, lambda conn: ledger_reply(settings, ctx.group_id, conn))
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
        args = " ".join((args or "").replace("@", " ").split())[:60]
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
        if name in ("名單確認", "學到的", "介紹", "帳本", "加人", "加入", "後台"):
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
    skipped = []
    if not _is_admin(settings, ctx):              # 幫別人改別名只有管理員能做：先拿掉，不放進確認卡
        with db.read() as conn:
            roster = Roster(conn, ctx.group_id)
        skipped = [x for x in lines if _alias_other(roster, ctx, x) is not None]
        lines = [x for x in lines if x not in skipped]
        if skipped and not lines and not missing:
            return respond(db, settings, ctx, Reply([ALIAS_FORBIDDEN], {"intent": "command", "error": "forbidden"}))
    if not lines:
        fmts = "／".join(f"@我 {COMMAND_FORMATS.get(n, n)}" for n in missing)
        return respond(db, settings, ctx, Reply([f"要這樣做的話請打：{fmts}"],
                                                {"intent": "command", "error": "format"}))
    skip_notes = [f"・{x}：只有管理員可以幫別人設別名（略過）" for x in skipped]
    return write(db, settings, ctx, lambda conn: command_card(conn, settings, ctx, lines, notes=skip_notes))
