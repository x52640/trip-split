"""到期刪除的使用者端（settlement-report 規格 §5.2、§5.3、§5.4、§5.7、§5.9）。

- 提醒（§5.2）：GROUP_DELETION=on 時，回程日（沒填＝實際刪除日前 21 天）起到刪除日，只在結算卡、網頁帳本卡、
  設定摘要卡最後一行灰字「📦 帳本將在 M/D 刪除，請先下載報告」，並在同一個寫入交易把 delete_announced_on
  推到這個日期（只升不降）。off／dry_run 不附、不寫（不對使用者公告不會執行的日期，§5.0）。
- 預告卡（§5.3）：worker 推播用（notice_message）；標題、會刪什麼、bot 會退群、備份 X 天後完全清除、按鈕。
- 按鈕 cmd=purge&step=…&tr=<旅程記號>[&at=發卡時間]（§5.4）：未啟用群組也收（main.setup_event）。
  延後 14 天＝管理員本人＋共同管理員；現在就刪、結束這趟＝只有管理員本人（同 setup.OWNER_STEPS）。
  〔停用或刪除〕卡（stop_view，settings-cleanup §4）用 cmd=setup&step=stop 開，裡面是這裡的按鈕＋停用記帳。
  旅程記號不符 → 舊按鈕提示、什麼都不改；兩顆「確定」10 分鐘內有效。
- 現在就刪（§5.5 手動）：只寫 delete_requested_at＋回覆；真正刪除由 worker 下一輪做（core.run_retention）。
- 結束這趟（§5.7）：只限啟用中群組；資料部分在 deletion.end_trip（跟整群刪除共用刪表清單與刪檔）。
- 文案（§5.9）：「停用／暫停＝帳本保留」→ on 時「帳本保留到 M/D」；off／dry_run 不寫日期（keep_phrase）。
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from urllib.parse import parse_qs, urlencode

from . import flex, group_conf, ledger, liff
from .config import Settings
from .context import Ctx, Reply
from .db import utc_iso
from .group_conf import GroupConf, STALE_BUTTON, delete_on, shown_delete_on

STEPS = {"extend", "now", "now_yes", "end", "end_yes", "cancel"}
OWNER_STEPS = {"now", "now_yes", "end", "end_yes"}       # 只有管理員本人（共同管理員不行）
CONFIRM_TTL_SEC = 10 * 60          # 〔確定刪除〕〔確定結束這趟〕從發卡起幾秒內有效
EXTEND_DAYS = 14
REMIND_BEFORE_DAYS = 21            # 沒填回程日：實際刪除日前幾天開始附提醒（同回程日＋21 的長度）

REPORT_LABEL = "⬇️ 下載報告"
REPORT_FIRST_LABEL = "⬇️ 先下載報告"            # 結束這趟的確認卡
END_WARN = "⚠ 這趟的帳會全部消失，不能復原。"
EXTEND_LABEL = "⏳ 延後 14 天"
NOW_LABEL = "🗑 現在就刪"
END_LABEL = "🏁 結束這趟、開新旅程"
DATES_LABEL = "⚙️ 填旅程日期"

NOT_ADMIN = "只有管理員或共同管理員可以延後"
NOT_OWNER = "只有管理員本人可以做這個（共同管理員不行）"
NOT_ENABLED = "請先啟用記帳（管理員 @我 → 按〔✅ 啟用記帳〕）"
BUSY = "還有訊息在處理，請過一分鐘再按"
DELETING = "這個群組的帳本已經在刪除了"
NO_SCHEDULE = "目前沒有排定自動刪除，不用延後"


# ---- 小工具 ----

def deletion_on(settings: Settings) -> bool:
    """GROUP_DELETION=on：才對使用者公告刪除日、附提醒、推預告。"""
    return settings.base.group_deletion == "on"


def md(day: date) -> str:
    return f"{day.month}/{day.day}"


def today_of(conf: GroupConf, now: datetime | None = None) -> date:
    return (now or datetime.now(UTC)).astimezone(group_conf.zone(conf)).date()


def keep_phrase(settings: Settings, conf: GroupConf | None, now: datetime | None = None) -> str:
    """「帳本保留到 M/D」（on，用對使用者顯示的刪除日）／「帳本會保留」（off／dry_run 或群組沒設定）。"""
    if conf is None or not conf.exists or not deletion_on(settings):
        return "帳本會保留"
    return f"帳本保留到 {md(shown_delete_on(conf, today_of(conf, now)))}"


def keep_suffix(conn, settings: Settings, group_id: str) -> str:
    """改日期／國家之後的「（帳本保留到 M/D）」：on 才有（用寫入後的設定重算）；off／dry_run → 空字串。"""
    if not deletion_on(settings):
        return ""
    conf = group_conf.load(conn, group_id, settings)
    return f"（帳本保留到 {md(shown_delete_on(conf, today_of(conf)))}）" if conf.exists else ""


def backup_days(settings: Settings) -> int:
    return settings.base.backup_purge_days


def reminder_day(settings: Settings, conf: GroupConf, now: datetime | None = None) -> date | None:
    """§5.2：該附提醒 → 要公告的刪除日（＝對使用者顯示的刪除日）；不該附 → None。"""
    if not deletion_on(settings) or not conf.exists or conf.enabled_at is None or conf.delete_requested_at:
        return None
    today = today_of(conf, now)
    start = conf.trip_end if conf.trip_end is not None else delete_on(conf) - timedelta(days=REMIND_BEFORE_DAYS)
    if today < start:
        return None
    return shown_delete_on(conf, today)


def remind(conn, settings: Settings, group_id: str, now: datetime | None = None) -> str | None:
    """結算卡、網頁帳本卡、設定摘要卡要附的那行；同時把 delete_announced_on 推到這個日期（只升不降）。
    呼叫端持有寫入交易（跟回覆同一個 job 的交易）。不該附 → None、什麼都不寫。"""
    conf = group_conf.load(conn, group_id, settings)
    day = reminder_day(settings, conf, now)
    if day is None:
        return None
    announce(conn, group_id, day)
    return f"📦 帳本將在 {md(day)} 刪除，請先下載報告"


def announce(conn, group_id: str, day: date) -> None:
    conn.execute("UPDATE group_settings SET delete_announced_on=?, updated_at=? WHERE group_id=? "
                 "AND (delete_announced_on IS NULL OR delete_announced_on<?)",
                 (day.isoformat(), utc_iso(), group_id, day.isoformat()))


def with_reminder(conn, settings: Settings, group_id: str, reply: Reply) -> Reply:
    """回覆加提醒那行：文字最後一則的最後一行；卡片加在第一張 Flex（結算卡；後面可能跟著 @ 的文字訊息）
    最後一個 bubble 的 footer。不該附 → 原樣。"""
    line = remind(conn, settings, group_id)
    if line is None:
        return reply
    reply.texts = [*reply.texts[:-1], reply.texts[-1] + "\n" + line] if reply.texts else [line]
    if reply.messages:
        msgs = list(reply.messages)
        i = next((k for k, m in enumerate(msgs) if isinstance(m, dict) and m.get("type") == "flex"), len(msgs) - 1)
        msgs[i] = flex.add_note(msgs[i], line)
        reply.messages = msgs
    return reply


# ---- 按鈕 ----

def data(step: str, tr: str | None, at: int | None = None) -> str:
    return "cmd=purge&" + urlencode({"step": step, **({"tr": tr} if tr else {}),
                                     **({"at": str(int(at))} if at is not None else {})})


def pb(label: str, step: str, tr: str | None, at: int | None = None, display: str | None = None) -> dict:
    return flex.postback_action(label, data(step, tr, at), display or f"（{label}）")


def report_action(settings: Settings, group_id: str, label: str = REPORT_LABEL) -> dict | None:
    url = liff.report_url(settings, group_id)
    return {"type": "uri", "label": label, "uri": url} if url else None


def parse(event: dict) -> tuple[str, dict] | None:
    """cmd=purge&step=…&tr=…&at=… → (step, {"tr", "at"})；格式不對 → None（忽略）。"""
    raw = (event.get("postback") or {}).get("data")
    if not isinstance(raw, str) or len(raw) > 200 or not raw.startswith("cmd=purge"):
        return None
    q = parse_qs(raw)
    if q.get("cmd", [""])[0] != "purge":
        return None
    step = q.get("step", [""])[0]
    if step not in STEPS:
        return None
    at = q.get("at", [""])[0]
    if at and not re.fullmatch(r"\d{1,12}", at):
        return None
    return step, {"tr": q.get("tr", [None])[0], "at": int(at) if at else None}


def purge_buttons(settings: Settings, conf: GroupConf, can_extend: bool, owner: bool) -> list[dict]:
    """設定摘要卡最後幾顆（settings-cleanup §3）。啟用中：管理員本人＝〔🏁 結束這趟〕〔停用或刪除〕（延後收在裡面）；
    共同管理員開不了那張，所以直接給〔⏳ 延後 14 天〕（可以延後時）。
    沒啟用：〔停用或刪除〕按了沒用，照舊直接給延後、現在就刪；從沒啟用過 → 沒有。"""
    from . import setup
    tr = conf.trip_ref
    if owner and conf.enabled:
        return [pb(END_LABEL, "end", tr), setup.pb(setup.STOP_LABEL, "stop")]
    if not conf.enabled and not conf.enabled_at:
        return []
    out = [pb(EXTEND_LABEL, "extend", tr)] if can_extend and extendable(settings, conf) else []
    return out + ([pb(NOW_LABEL, "now", tr)] if owner else [])


def extendable(settings: Settings, conf: GroupConf) -> bool:
    """現在按〔延後 14 天〕會成功：會自動刪除（on、啟用過）而且這趟還沒延後過。"""
    return deletion_on(settings) and conf.enabled_at is not None and not conf.delete_extended


def extended_day(conf: GroupConf, today: date) -> date:
    """按下〔延後 14 天〕之後的刪除日（卡片上寫的、真的寫進去的都用這個）。"""
    return shown_delete_on(conf, today) + timedelta(days=EXTEND_DAYS)


def stop_view(settings: Settings, conf: GroupConf, now: datetime | None = None) -> tuple:
    """〔停用或刪除〕卡（settings-cleanup §4）：延後（不能延後時整段不出現）、停用、現在就刪，各一句說明＋一顆按鈕。"""
    from . import setup
    today, tr = today_of(conf, now), conf.trip_ref
    sections = []
    if extendable(settings, conf):
        sections.append(("⏳ 晚一點再刪", f"刪除日從 {md(shown_delete_on(conf, today))} 延到 {md(extended_day(conf, today))}，"
                         "每趟只能延一次。", pb("延後 14 天", "extend", tr)))
    sections += [("⏸ 先不記帳", f"{keep_phrase(settings, conf, now)}，之後可以再啟用。", setup.pb("停用記帳", "disable")),
                 ("🗑 以後都不用了", "刪掉整個帳本和成員名單，我也會退出群組。", pb("現在就刪", "now", tr))]
    return (setup.STOP_LABEL, [f"{head}：{text}" for head, text, _ in sections], [a for *_, a in sections],
            {"sections": sections})


# ---- 預告卡（§5.3）----

def notice_view(settings: Settings, conf: GroupConf, day: date) -> tuple:
    """推播的預告卡。settings：套過這個群組設定的 Settings（產生連結用）。後面幾顆按了才查權限。"""
    lines = [f"到 {md(day)} 我會刪掉這個群組的所有帳、成員名單、收據照片、修改紀錄，刪完我會退出群組。",
             "要留紀錄請先按〔⬇️ 下載報告〕（網頁、Excel 各一份）。",
             f"・備份裡的副本會在刪除後 {backup_days(settings)} 天內輪替消失"]
    actions = [a for a in (report_action(settings, conf.group_id),) if a]
    tr = conf.trip_ref
    actions += [pb(EXTEND_LABEL, "extend", tr), pb(NOW_LABEL, "now", tr)]
    if conf.enabled:
        actions.append(pb(END_LABEL, "end", tr))
    note = "⏳ 延後只能一次（管理員或共同管理員）；🗑、🏁 只有管理員本人能按"
    if conf.trip_end is None and conf.enabled:          # Q8：沒填回程日
        lines.append("・還沒填回程日：填了回程日就改成回程日＋21 天")
        if (web := _dates_action(settings, conf)) is not None:
            actions.append(web)
    return (f"📦 這趟帳本將在 {md(day)} 刪除", lines, actions,
            {"per_row": 1, "primary": 1 if actions and actions[0]["type"] == "uri" else 0, "note": note})


def _dates_action(settings: Settings, conf: GroupConf) -> dict | None:
    from . import setup
    url = liff.setup_url(settings, conf.group_id)
    if url:
        return {"type": "uri", "label": DATES_LABEL, "uri": url}
    return setup.pb(DATES_LABEL, "edit", v="dates")


def notice_message(settings: Settings, conf: GroupConf, day: date) -> list:
    """推播要送的訊息（Flex；關閉 Flex 或超過限制 → 純文字＋quick reply 按鈕）。
    跟 reply 一樣用 with_quick_reply 把 Reply.quick 掛到最後一則（純文字退路的按鈕都放在 quick，不能丟）。"""
    from . import setup
    from .flex import with_quick_reply
    from .format import pack
    reply = setup.build(notice_view(settings, conf, day), settings, {"command": "purge", "step": "notice"})
    return with_quick_reply(reply.messages[:5] if reply.messages else pack(reply.texts)[:5], reply.quick)


# ---- 指令（呼叫端持有寫入交易：commands.write）----

@dataclass
class Outcome:
    """handle 的副產品：結束這趟要在交易提交後刪的檔。"""
    pending: list = field(default_factory=list)


def _stale(step: str) -> Reply:
    return Reply([STALE_BUTTON], {"command": "purge", "step": step, "error": "stale_trip"})


def _err(text: str, step: str, code: str) -> Reply:
    return Reply([text], {"command": "purge", "step": step, "error": code})


def _fresh(at: int | None, now: float) -> bool:
    return at is not None and now - CONFIRM_TTL_SEC <= at <= now + 60


def handle(conn, settings: Settings, ctx: Ctx, step: str, params: dict, out: Outcome | None = None,
           now: float | None = None) -> Reply:
    from . import deletion, setup
    now = time.time() if now is None else now
    conf = group_conf.load(conn, ctx.group_id, settings)
    uid = ctx.user_id
    if not conf.exists or not group_conf.trip_ref_ok(conf.trip_ref, params.get("tr")):
        return _stale(step)                         # 上一趟（或刪除重邀前）的按鈕：什麼都不改
    if conf.delete_requested_at:
        return _err(DELETING, step, "deleting")
    if step == "cancel":
        return Reply(["好，不動。"], {"command": "purge", "step": "cancel"})
    owner = settings.is_owner_admin(uid)
    if step in ("end", "end_yes") and not conf.enabled:
        return _err(NOT_ENABLED, step, "disabled")      # 未啟用群組：舊的〔結束這趟〕不清任何資料
    if step in OWNER_STEPS and not owner:
        return _err(NOT_OWNER, step, "forbidden")
    today = today_of(conf, datetime.fromtimestamp(now, UTC))

    if step == "extend":
        if not (owner or (uid and uid in conf.co_admins)):
            return _err(NOT_ADMIN, step, "forbidden")
        if not deletion_on(settings):
            return _err(NO_SCHEDULE, step, "off")
        if conf.delete_extended:
            return _err(f"已經延後過一次了（{md(shown_delete_on(conf, today))} 刪除）", step, "already")
        day = extended_day(conf, today)
        group_conf.update(conn, ctx.group_id, delete_announced_on=day.isoformat(), delete_extended=1)
        return Reply([f"⏳ 好，改成 {md(day)} 刪除（只能延後這一次）"],
                     {"command": "purge", "step": "extend", "day": day.isoformat()})

    if step == "now":
        return setup.build(now_view(settings, conf, int(now)), settings, {"command": "purge", "step": "now"})
    if step == "end":
        return setup.build(end_view(conn, settings, conf, int(now)), settings, {"command": "purge", "step": "end"})

    if not _fresh(params.get("at"), now):
        label = NOW_LABEL if step == "now_yes" else END_LABEL
        return _err(f"這顆確定按鈕超過 10 分鐘了，請重新按一次〔{label}〕", step, "expired")
    if deletion.busy(conn, ctx.group_id, exclude=(ctx.event_id,)):
        return _err(BUSY, step, "busy")
    if step == "now_yes":
        # 手動刪除（§5.5）：只標記；回覆送出後 worker 下一輪刪資料、退群。刪除中的群組 webhook 不再收事件
        group_conf.update(conn, ctx.group_id, delete_requested_at=utc_iso())
        return Reply(["🗑 好，這個群組的帳本已刪除，我也會退出群組。掰掰！"],
                     {"command": "purge", "step": "now_yes"})
    # end_yes：結束這趟（§5.7）
    stamp = utc_iso(datetime.fromtimestamp(now, UTC))
    keep = group_conf.retention_for(None, today).isoformat()          # 沒填回程日＝新的起算日＋60
    done = deletion.end_trip(conn, settings.base, ctx.group_id, stamp, keep)
    if out is not None:
        out.pending = done.pop("pending")
    fresh = group_conf.apply(settings, group_conf.load(conn, ctx.group_id, settings))
    head = "✅ 上一趟已結束。接著設定新旅程"
    if (web := setup.web_action(fresh, ctx.group_id)) is not None:   # 國家預填上一趟（設定網頁讀目前設定）
        reply = setup.build(setup.web_start_view(web, head), fresh,
                            {"step": "trip_end", "web": True},
                            "成員名單保留了暱稱：設定好之後每個人再按一下加入就好")
    else:
        reply = setup.build(setup.country_view(True, conf.country, False), fresh, {"step": "trip_end"}, head)
    reply.result.update({"command": "purge", "step": "end_yes", "expenses": done["expenses"],
                         "images": done["images"]})
    return reply


def now_view(settings: Settings, conf: GroupConf, at: int) -> tuple:
    tr = conf.trip_ref
    actions = [a for a in (report_action(settings, conf.group_id),) if a]
    actions += [pb("🗑 確定刪除", "now_yes", tr, at), pb("取消", "cancel", tr)]
    lines = ["會刪掉這個群組的所有帳、成員名單、收據照片、修改紀錄。刪掉之後不能復原，我也會退出群組。",
             "要留紀錄請先按〔⬇️ 下載報告〕。",
             f"・備份裡的副本會在 {backup_days(settings)} 天內輪替消失",
             "・〔確定刪除〕10 分鐘內有效"]
    return ("🗑 確定現在就刪掉這個群組的帳本？", lines, actions,
            {"per_row": 1, "primary": 0, "accent": flex.RED})


def end_view(conn, settings: Settings, conf: GroupConf, at: int) -> tuple:
    from .commands.settle_fx import compute
    gid, tr = conf.group_id, conf.trip_ref
    n = conn.execute("SELECT COUNT(*) FROM expenses WHERE group_id=? AND status='active'", (gid,)).fetchone()[0]
    m = conn.execute("SELECT COUNT(*) FROM images WHERE group_id=? AND expense_id IS NOT NULL AND purged_at IS NULL",
                     (gid,)).fetchone()[0]
    derivs, *_ = compute(conn, group_conf.apply(settings, conf), gid, ledger.settle_expenses(conn, gid))   # 同「結算」
    family = conn.execute("SELECT 1 FROM members WHERE group_id=? AND kind='virtual' AND registered=1 LIMIT 1",
                          (gid,)).fetchone() is not None
    return end_card(settings, conf, at, n, m, any(d.transfers for d in derivs), family)


FAMILY_LINE = "幫忙加入的家人朋友，新旅程按一下就能加回。"     # virtual-members §5.12（不說「代加入」，§5.0）


def end_card(settings: Settings, conf: GroupConf, at: int, n: int, m: int, unsettled: bool,
             family: bool = False) -> tuple:
    """確認卡（settings-cleanup §5）。沒有報告連結（沒設定網頁帳本）→ 不提下載，確定鈕也不變成綠色主鈕。
    family：這趟有幫忙加入的家人朋友（kind='virtual' 且已加入）→ 多一句新旅程怎麼加回。"""
    tr = conf.trip_ref
    report = report_action(settings, conf.group_id, REPORT_FIRST_LABEL)
    lines = [f"會清掉 {n} 筆帳、{m} 張收據和修改紀錄。"]
    if unsettled:
        lines.append("還有人沒結清，結束後就查不到誰欠誰了。")
    lines.append("我會留在群組，大家的暱稱也會留著；新旅程每個人再按一下加入就好。")
    if family:
        lines.append(FAMILY_LINE)
    actions = [report] if report else []
    actions += [pb("🏁 已下載，確定結束這趟" if report else "🏁 確定結束這趟", "end_yes", tr, at), pb("取消", "cancel", tr)]
    return ("🏁 結束這趟、開新旅程？", lines, actions,
            {"per_row": 1, "primary": 1 if report else 0, "warn": END_WARN + ("請先下載報告！" if report else ""),
             "note": "確定鈕 10 分鐘內有效", "note_last": True})


def disabled_actions(settings: Settings, conf: GroupConf) -> list[dict]:
    """未啟用（停用／暫停／撤銷）但啟用過的群組 @我 回的卡要附的：〔⬇️ 下載報告〕〔🗑 現在就刪〕（§5.4）。"""
    if not conf.exists or conf.enabled or conf.enabled_at is None or conf.delete_requested_at:
        return []
    return [a for a in (report_action(settings, conf.group_id),) if a] + [pb(NOW_LABEL, "now", conf.trip_ref)]


def run(db, settings: Settings, ctx: Ctx, step: str, params: dict, on_checkpoint_fail=None) -> Reply:
    """一個寫入交易處理按鈕並結束事件；結束這趟的檔案在交易提交之後刪（失敗的留給每小時 retry_files）。
    on_checkpoint_fail：wal_checkpoint 沒完成時呼叫（worker 設 _checkpoint_pending，跟整群刪除同一個每小時重試）。"""
    from . import commands, deletion
    out = Outcome()
    reply = commands.write(db, settings, ctx, lambda conn: handle(conn, settings, ctx, step, params, out))
    if out.pending:
        try:
            deletion.remove_files(db, out.pending)
        except Exception:   # noqa: BLE001 — 待刪列在交易裡寫好了，retry_files 會接手
            import logging
            logging.getLogger(__name__).exception("結束這趟後刪檔失敗，之後重試")
        if not deletion.checkpoint(db) and on_checkpoint_fail is not None:
            on_checkpoint_fail()
    return reply
