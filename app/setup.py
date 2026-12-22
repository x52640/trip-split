"""M4d 群組自助設定（SPEC §16-8）：啟用卡、設定精靈（國家→日期→人數）、「@我 設定」摘要卡與修改按鈕。

按鈕都是 postback：data＝cmd=setup&step=…（＆v=值、m=成員編號、w=1 表示在精靈裡、做完接下一步）。
日期用 LINE datetimepicker（mode=date），選到的日期在 postback.params.date。
權限（2026-12-16 起以群組為準）：
- 未啟用群組：〔✅ 啟用記帳〕誰都能按——擁有者／已核准的群組管理者直接啟用並成為這個群組的管理者，
  其他人＝送出待核准申請（hosts.py）；〔退出群組〕誰都能按（要再確認一次）。
- 已啟用群組：共同管理員指派、停用、退出 → 「管理員本人」＝擁有者（ADMIN_USER_IDS）或這個群組的群組管理者
  （settings.is_owner_admin）；國家、日期、人數、結算後 @ → 再加上共同管理員；看摘要 → 任何人（唯讀）。
每張卡片都有純文字備援（按鈕改放 quick reply）。

設定網頁（2026-12-16，有 LIFF 時）：啟用後不出精靈，改一張〔⚙️ 開始設定〕（開 /setup 網頁）；摘要卡的設定
按鈕換成一顆〔⚙️ 修改設定〕；中途接回也給〔⚙️ 開始設定〕。網頁送出「⚙️ 設定：…」→ commands/liff_setup.py，
驗證與套用跟精靈同一套（下面的 start_error／end_error／dates_values／apply_members）。

〔停用或刪除〕（step=stop，settings-cleanup §4）：延後、停用、現在就刪收在這一張（purge.stop_view），只有管理員本人能開；
裡面的按鈕照舊各自再驗一次權限。舊卡片上的〔⏸ 停用記帳〕〔🛡 共同管理員〕…等按鈕照常能用。
"""

from __future__ import annotations

import json
import re
from datetime import UTC, date, datetime, timedelta
from urllib.parse import parse_qs, urlencode
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import currency, flex, group_conf, hosts, ledger, liff
from .config import Settings
from .commands.common import combine
from .context import Ctx, Reply
from .group_conf import COMMON_COUNTRIES, COUNTRIES, MAX_MEMBERS, MIN_MEMBERS, SETTLE_ORIGINAL, GroupConf

STEPS = {"enable", "later", "leave", "leave_yes", "country", "country_page", "start", "end", "dates_skip", "end_skip",
         "members", "mentions", "settle_cur", "settle_pick", "settle_other", "show", "edit", "coadmin",
         "coadmin_toggle", "stop", "disable", "disable_yes"}
OWNER_STEPS = {"enable", "later", "leave", "leave_yes", "coadmin", "coadmin_toggle", "stop", "disable", "disable_yes"}
PRE_ENABLE_STEPS = {"enable", "later", "leave", "leave_yes"}     # 未啟用群組誰都能按（啟用＝沒核准就送申請）
EDIT_STEPS = {"country", "country_page", "start", "end", "dates_skip", "end_skip", "members", "mentions", "settle_cur",
              "settle_pick", "settle_other", "edit"}
COUNTRY_PAGE_SIZE = 12          # 〔🌏 更多國家〕每頁幾國（＋1 顆翻頁＝13，quick reply 上限）
EDIT_FIELDS = {"country", "dates", "members"}
START_PAST_DAYS, START_FUTURE_DAYS = 30, 365     # 出發日：今天前 30 天～一年內
MAX_TRIP_DAYS = 90                               # 回程日－出發日
END_PAST_DAYS = 14                               # 回程日最早兩週前（保存期限才不會一設就到期）
COUNTRY_NOTE = "已記的帳不變；只影響之後新記帳的預設幣別與「今天」的日期。"
WIZARD_INTRO = "設定共 3 步、約 1 分鐘，都用按鈕：① 國家 ② 旅程日期 ③ 人數；之後大家按一下就加入記帳。"
WIZARD_DONE = "設定好了！下一步：請每個要一起分帳的人按下面加入卡的〔🙋 我要加入記帳〕"
ENABLE_TITLE = "要在這個群組啟用記帳嗎？"
NOT_OWNER = "只有管理員本人可以做這個（共同管理員不行）"
ENABLE_NOTE = "我在啟用前不會記下大家的對話；用不到請按〔退出群組〕"
NOT_ADMIN = "只有管理員或共同管理員可以修改設定"
WEB_START_LABEL = "⚙️ 開始設定"                  # 設定網頁（2026-12-16，有 LIFF 時）
WEB_EDIT_LABEL = "⚙️ 修改設定"
WEB_INTRO = "管理員請按下面〔⚙️ 開始設定〕設定國家、旅程日期、人數（約 1 分鐘）"
WEB_NOTE = "設定好我會把結果貼出來，大家再各按一下加入記帳"
STOP_LABEL = "停用或刪除"
SETTLE_LABEL = "💱 結算幣別"
SETTLE_TEXT_WORD = "結算幣別"          # 〔其他幣別…〕之後打字：@我 結算幣別 日圓
SETTLE_OTHER_LABEL = "其他幣別…"


def settle_note(value: str) -> str:
    """改完結算幣別後的說明（摘要卡灰字）。"""
    if value == SETTLE_ORIGINAL:
        return "「結算」每個幣別分開算；要合併成一個幣別打「結算 台幣」（或其他幣別，例「結算 日圓」）。"
    return (f"「結算」會把其他幣別的帳換成 {value} 一起算（匯率：管理員設定 → 換匯收據平均 → 兆豐牌價）；"
            f"要看原幣打「原幣結算」。要固定匯率：@我 匯率 幣別 數字（1 外幣＝多少 {value}）")


# ---- postback 解析 ----

def parse(event: dict) -> tuple[str, dict] | None:
    """cmd=setup&step=… → (step, params)；格式不對 → None（忽略）。datetimepicker 的日期放 params['date']。"""
    pb = event.get("postback") or {}
    data = pb.get("data")
    if not isinstance(data, str) or len(data) > 300 or not data.startswith("cmd=setup"):
        return None
    q = parse_qs(data)
    if q.get("cmd", [""])[0] != "setup":
        return None
    step = q.get("step", [""])[0]
    if step not in STEPS:
        return None
    params: dict = {"w": q.get("w", ["0"])[0] == "1"}
    v = q.get("v", [""])[0]
    if step == "country" and v not in COUNTRIES:
        return None
    if step == "country_page" and not (v.isdigit() and 0 <= int(v) <= _country_pages()):
        return None
    if step == "members" and not (v.isdigit() and MIN_MEMBERS <= int(v) <= MAX_MEMBERS):
        return None
    if step == "mentions" and v not in ("0", "1"):
        return None
    if step == "settle_cur" and v not in group_conf.SETTLE_CURRENCIES:     # original 或能當結算幣別的（舊卡 TWD／original）
        return None
    if step == "edit" and v not in EDIT_FIELDS:
        return None
    if step == "coadmin_toggle":
        m = q.get("m", [""])[0]
        if not re.fullmatch(r"[1-9]\d{0,8}", m):
            return None
        params["m"] = int(m)
    if step in ("start", "end"):
        d = (pb.get("params") or {}).get("date")
        if not isinstance(d, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", d):
            return None
        try:
            params["date"] = date.fromisoformat(d)
        except ValueError:
            return None
    params["v"] = v
    return step, params


# ---- 按鈕 ----

def _data(step: str, **kw) -> str:
    return "cmd=setup&" + urlencode({"step": step, **{k: v for k, v in kw.items() if v not in (None, "")}})


def pb(label: str, step: str, display: str | None = None, **kw) -> dict:
    return flex.postback_action(label[:20], _data(step, **kw), display or f"（{label}）")


def date_action(label: str, step: str, initial: date, lo: date, hi: date, w: bool) -> dict:
    initial = min(max(initial, lo), hi)
    return {"type": "datetimepicker", "label": label[:20], "data": _data(step, w="1" if w else None),
            "mode": "date", "initial": initial.isoformat(), "min": lo.isoformat(), "max": hi.isoformat()}


def _button(action: dict, primary: bool = False) -> dict:
    return {"type": "button", "style": "primary" if primary else "secondary", "height": "sm", "flex": 1,
            "action": action}


def card(title: str, lines: list[str], actions: list[dict], accent: str = flex.DARK, per_row: int = 2,
         primary: int = 0, note: str | None = None, warn: str | None = None, note_last: bool = False,
         sections: list[tuple[str, str, dict]] | None = None) -> dict | None:
    """設定卡片：標題、「標籤：值」兩欄、灰色說明、按鈕（前 primary 顆用主色）。超過限制 → None。
    warn：內文最前面一行紅字粗體。note_last：灰色說明放在按鈕下面。
    sections：[(小標, 說明, 按鈕)…]，每顆按鈕放在自己那段下面（lines 只給 altText，actions 不另外排在底部）。"""
    if sections:
        body = [part for head, text, action in sections for part in _section(head, text, action)]
        actions = []
    else:
        body = flex._text_lines(lines) or [flex._t("—", "sm", color=flex.GREY)]
    if warn:
        body.insert(0, flex._t(warn, "md", weight="bold", color=flex.RED, wrap=True))
    if note and not note_last:
        body.append(flex._t(note, "xxs", color=flex.GREY, wrap=True, margin="md"))
    bubble = {"type": "bubble", "size": "mega",
              "header": {"type": "box", "layout": "vertical", "contents": [
                  flex._t(title, "md", weight="bold", color=accent, wrap=True)]},
              "body": {"type": "box", "layout": "vertical", "spacing": "none", "contents": body}}
    if actions:
        btns = [_button(a, i < primary) for i, a in enumerate(actions)]
        bubble["footer"] = {"type": "box", "layout": "vertical", "spacing": "sm",
                            "contents": flex._button_rows(btns, per_row)}
        if note and note_last:
            bubble["footer"]["contents"].append(flex._t(note, "xxs", color=flex.GREY, wrap=True, margin="md"))
    alt = "\n".join([title, *([warn] if warn else []), *lines])
    return flex.message([bubble], alt if len(alt) <= flex.MAX_ALT else alt[: flex.MAX_ALT - 1] + "…")


def _section(head: str, text: str, action: dict) -> list[dict]:
    button = {k: v for k, v in _button(action).items() if k != "flex"}
    return [flex._sep(), {"type": "box", "layout": "vertical", "spacing": "sm", "margin": "md", "contents": [
        flex._t(head, "md", weight="bold", color=flex.DARK, wrap=True), flex._t(text, "sm", wrap=True), button]}]


def view_card(view: tuple) -> dict | None:
    """(title, lines, actions, opts) → 卡片（opts 的鍵＝card 的參數）。"""
    title, lines, actions, opts = view
    return card(title, lines, actions, **opts)


def _text(title: str, lines: list[str], note: str | None, actions: list[dict], warn: str | None = None) -> str:
    out = [title] + ([warn] if warn else []) + list(lines) + ([note] if note else [])
    if actions:
        out.append("（請按下方按鈕）")
    return "\n".join(out)


# ---- 各張卡片（純函式；flex_preview 也用）。回傳 (title, lines, actions, opts) ----

def enable_view() -> tuple:
    """未啟用群組的卡（bot 被邀進群組、或有人 @我）：誰都看得到、誰都能按。"""
    return (ENABLE_TITLE, ["我可以幫這個群組記帳、分帳、結算。啟用後用按鈕設定國家、旅程日期、人數。",
                           "・這是私人記帳機器人，要擁有者核准的人才能啟用",
                           "・已核准的人：按〔✅ 啟用記帳〕直接開始設定",
                           "・還沒核准：按〔✅ 啟用記帳〕會送出申請，擁有者核准後再按一次"],
            [pb("✅ 啟用記帳", "enable"), pb("👋 退出群組", "leave")],
            {"per_row": 1, "primary": 1, "note": ENABLE_NOTE})


def leave_view() -> tuple:
    return ("確定要我退出這個群組？", ["退出後要再用，得重新邀請我進群組。"],
            [pb("👋 確定退出", "leave_yes"), pb("取消", "later")], {"per_row": 2, "primary": 1, "accent": flex.RED})


def _country_pages() -> int:
    """〔🌏 更多國家〕有幾頁（第 0 頁＝常用前 COMMON_COUNTRIES 個）。"""
    rest = max(0, len(COUNTRIES) - COMMON_COUNTRIES)
    return -(-rest // COUNTRY_PAGE_SIZE)


def _country_slice(page: int) -> list[str]:
    codes = list(COUNTRIES)
    if page <= 0:
        return codes[:COMMON_COUNTRIES]
    lo = COMMON_COUNTRIES + (page - 1) * COUNTRY_PAGE_SIZE
    return codes[lo:lo + COUNTRY_PAGE_SIZE]


def country_view(w: bool, current: str | None, has_entries: bool, page: int = 0) -> tuple:
    """選國家（沒有 LIFF 的按鈕精靈、〔🌏 改國家〕）：第 0 頁＝常用前 8 個＋〔🌏 更多國家〕；之後每頁 12 個＋翻頁。
    最後一頁的翻頁鈕回第 0 頁，全部國家都能用按鈕選到。"""
    page = max(0, min(page, _country_pages()))
    lines = ([WIZARD_INTRO] if w and page == 0 else []) + [
        "預設幣別、時區跟著國家走（例：日本＝JPY、東京時間）；其他幣別的帳照樣可以記。"]
    if current in COUNTRIES:
        lines.append(f"目前：{_country_label(current)}")
    wv = "1" if w else None
    actions = [pb(f"{COUNTRIES[c][1]} {COUNTRIES[c][0]}", "country", v=c, w=wv) for c in _country_slice(page)]
    if _country_pages():
        nxt = page + 1 if page < _country_pages() else 0
        actions.append(pb("🌏 更多國家" if nxt else "🌏 常用國家", "country_page",
                          "（更多國家）" if nxt else "（常用國家）", v=str(nxt), w=wv))
    step = "① " if w else ""
    more = f"（{page + 1}/{_country_pages() + 1}）" if page else ""
    return (f"{step}要去哪個國家？{more}", lines, actions,
            {"per_row": 2, "note": COUNTRY_NOTE if has_entries else "沒有的國家：選幣別相同的國家，之後可再改"})


def start_view(w: bool, today: date, current: date | None, deletion: bool = False) -> tuple:
    """deletion：GROUP_DELETION=on（到期整群刪除；settlement-report §5.9）才講刪除日怎麼算。"""
    lo, hi = today - timedelta(days=START_PAST_DAYS), today + timedelta(days=START_FUTURE_DAYS)
    lines = ["回程日＋21 天後整個帳本（帳、收據、成員）會刪除；刪除前會提醒大家下載報告。"] if deletion else []
    if current:
        lines.append(f"目前出發日：{current.isoformat()}")
    return (("② " if w else "") + "出發日是哪天？", lines,
            [date_action("📅 選出發日", "start", current or today, lo, hi, w),
             pb("還沒確定", "dates_skip", w="1" if w else None)],
            {"per_row": 1, "primary": 1, "note": "還沒確定：帳本保留到這趟開始＋60 天，之後可在「@我 設定」改"
             if deletion else "還沒確定也沒關係，之後可在「@我 設定」改"})


def end_view(w: bool, start: date, today: date, current: date | None) -> tuple:
    lo = max(start, today - timedelta(days=END_PAST_DAYS))
    hi = start + timedelta(days=MAX_TRIP_DAYS)
    return (("② " if w else "") + "回程日是哪天？", [f"出發日：{start.isoformat()}"],
            [date_action("📅 選回程日", "end", current or max(lo, start + timedelta(days=5)), lo, hi, w),
             pb("還沒確定", "end_skip", w="1" if w else None)],
            {"per_row": 1, "primary": 1})


def members_view(w: bool, current: int, active: int) -> tuple:
    lines = ["幾個人一起分帳？沒進群組的家人朋友如果也算一份，也算進來。"]
    if w:
        lines.append("選完我會貼一張加入卡：每個人按一下就加入，人到齊就能開始記帳。")
    if active:
        lines.append(f"目前已登記：{active} 人")
    return (("③ " if w else "") + "總共幾個人？", lines,
            [pb(str(n), "members", f"（{n} 人）", v=str(n), w="1" if w else None)
             for n in range(MIN_MEMBERS, MAX_MEMBERS + 1)],
            {"per_row": 4, "note": f"目前設定 {current} 人；不能少於已登記人數"})


def summary_lines(view: dict) -> list[str]:
    trip = f"{view['start']} ～ {view['end']}" if view["start"] or view["end"] else "還沒確定"
    trip = trip.replace("None", "?")
    return [f"國家：{view['country']}", f"幣別：{view['currency']}（新記帳預設）", f"時區：{view['tz']}",
            f"旅程：{trip}", *([f"保存到：{view['retention']}"] if view.get("retention") else []), f"人數：{view['members']} 人（每筆最多 {view['max_split']} 人分）",
            f"結算幣別：{group_conf.settle_label(view.get('settle_currency'))}",
            f"結算後 @：{'開' if view['mentions'] else '關'}",
            f"共同管理員：{'、'.join(view['co_admins']) or '無'}"]


def web_action(settings: Settings, group_id: str, label: str = WEB_START_LABEL) -> dict | None:
    """開設定網頁的 uri 按鈕；沒有 LIFF → None（照舊精靈／修改按鈕）。"""
    url = liff.setup_url(settings, group_id)
    return {"type": "uri", "label": label, "uri": url} if url else None


def web_start_view(action: dict, title: str = "✅ 已啟用記帳！") -> tuple:
    """有設定網頁：啟用成功／設定中途接回的那一張卡（只一顆〔⚙️ 開始設定〕）。"""
    return (title, [WEB_INTRO], [action], {"per_row": 1, "primary": 1, "accent": flex.GREEN, "note": WEB_NOTE})


def summary_view(view: dict, can_edit: bool, owner: bool, note: str | None = None, web: dict | None = None,
                 purge_actions: list[dict] | None = None, remind: str | None = None) -> tuple:
    """web：有設定網頁 → 只給一顆〔⚙️ 修改設定〕（綠色；國家、日期、人數、結算幣別、結算後 @、共同管理員都在網頁裡）；
    沒有 → 每一項設定各一顆按鈕（沒有別的入口）。
    purge_actions：接在後面的〔🏁 結束這趟〕〔停用或刪除〕／〔⏳ 延後 14 天〕（purge.purge_buttons）。
    remind：§5.2 的「📦 帳本將在 M/D 刪除，請先下載報告」（灰字最後一行）。"""
    actions = []
    if can_edit:
        actions = [web] if web is not None else [
            pb("🌏 改國家", "edit", v="country"), pb("📅 改日期", "edit", v="dates"), pb("👥 改人數", "edit", v="members"),
            pb("🔔 結算後@ " + ("關掉" if view["mentions"] else "打開"), "mentions", v="0" if view["mentions"] else "1"),
            pb(SETTLE_LABEL, "settle_pick"), *([pb("🛡 共同管理員", "coadmin")] if owner else [])]
    actions += purge_actions or []
    if note:
        tail = note
    elif not can_edit:
        tail = "只有管理員或共同管理員可以修改"
    elif view.get("retention"):
        tail = "（保存到＝回程日＋21 天；到期整個帳本刪除，刪除前會提醒大家下載報告）"
    else:
        tail = "（改設定不影響已經記的帳）"
    if remind:
        tail = f"{tail}\n{remind}"
    return ("⚙️ 群組設定", summary_lines(view), actions,
            {"per_row": 1 if web is not None else 2, "primary": 1 if web is not None else 0, "note": tail})


def coadmin_view(members: list[tuple[int, str, bool]]) -> tuple:
    lines = ["共同管理員可以：名單確認、設匯率、成員停用、改刪別人的帳、改國家／日期／人數。",
             "不能：指派共同管理員、停用記帳、退出群組。"]
    actions = [pb(("✅ " if on else "＋ ") + name, "coadmin_toggle", f"（{'取消' if on else '設'}共同管理員 {name}）",
                  m=str(mid)) for mid, name, on in members[:MAX_MEMBERS]]
    if not members:
        lines.append("還沒有人加入；請大家先按加入卡的〔🙋 我要加入記帳〕（@我 加入 叫出）")
    actions.append(pb("完成", "show", "（看設定）"))
    return ("🛡 共同管理員（按名字切換）", lines, actions, {"per_row": 2, "note": "✅＝已是共同管理員"})


def settle_view(current: str, default_currency: str) -> tuple:
    """〔💱 結算幣別〕：台幣／群組預設幣別（不同時）／原幣分開／其他幣別…（打字回答）。✅＝目前的設定。"""
    opts = ["TWD"] + ([default_currency] if default_currency != "TWD" and currency.can_settle(default_currency)
                      else []) + [SETTLE_ORIGINAL]
    if current not in opts:                    # 目前是其他幣別（例 USD）：也列出來，看得到現在是哪個
        opts.insert(-1, current)

    def label(v: str) -> str:
        text = "原幣分開" if v == SETTLE_ORIGINAL else f"{currency.name(v)}合併"
        return ("✅ " if v == current else "") + text
    actions = [pb(label(v), "settle_cur", f"（結算：{group_conf.settle_label(v)}）", v=v) for v in opts]
    actions.append(pb(SETTLE_OTHER_LABEL, "settle_other", "（結算：其他幣別）"))
    lines = [f"目前：{group_conf.settle_label(current)}",
             "合併：把其他幣別的帳換成這個幣別一起算（匯率：管理員設定 → 換匯收據平均 → 兆豐牌價）",
             "原幣分開：每個幣別各自結算"]
    return ("💱 「結算」要用哪個幣別？", lines, actions,
            {"per_row": 2, "note": "只改「結算」的預設；隨時可以打「結算 台幣」「原幣結算」看另一種"})


def _settle_names() -> str:
    return "、".join(f"{currency.name(c)} {c}" for c in currency.SETTLE_CODES)


def settle_other_view() -> tuple:
    """〔其他幣別…〕：打字回答（不用懂代碼，中文名也可以）。"""
    names = _settle_names()
    return ("💱 要合併成哪個幣別？", [f"請打：@我 {SETTLE_TEXT_WORD} 日圓（中文名或代碼都可以）", f"可以選：{names}"],
            [pb("↩ 回上一步", "settle_pick", "（結算幣別）")], {"per_row": 1})


def disable_view(keep: str = "帳本會保留") -> tuple:
    """keep：purge.keep_phrase（GROUP_DELETION=on →「帳本保留到 M/D」，到期照樣刪除）。"""
    return ("確定停用這個群組的記帳？", [f"{keep}；停用後我只會回「要啟用嗎」的卡，不會記帳。",
                                   "要恢復：管理員 @我 → 按〔✅ 啟用記帳〕。"],
            [pb("⏸ 確定停用", "disable_yes"), pb("取消", "show", "（看設定）")],
            {"per_row": 2, "primary": 1, "accent": flex.RED})


def build(view: tuple, settings: Settings, result: dict, prefix: str | None = None) -> Reply:
    title, lines, actions, opts = view
    lines = ([prefix] if prefix else []) + list(lines)
    msg = view_card((title, lines, actions, opts)) if settings.settle_flex else None
    text = _text(title, lines, opts.get("note"), actions, opts.get("warn"))
    return Reply([text], {"command": "setup", **result}, messages=[msg] if msg else None,
                 quick=None if msg else (actions[:13] or None))


# ---- 讀資料 ----

def _tz(conf: GroupConf):
    try:
        return ZoneInfo(conf.tz)
    except ZoneInfoNotFoundError:
        return ZoneInfo("Asia/Taipei")


def _today(conf: GroupConf) -> date:
    return datetime.now(_tz(conf)).date()


def _country_label(code: str | None) -> str:
    if code not in COUNTRIES:
        return "未設定"
    name, flag, *_ = COUNTRIES[code]
    return f"{flag} {name}"


def view_of(conn, conf: GroupConf) -> dict:
    names = {r["line_user_id"]: ledger.label(r) for r in conn.execute(
        "SELECT * FROM members WHERE group_id=? AND registered=1 AND kind='line'", (conf.group_id,)).fetchall()}
    return {"country": _country_label(conf.country), "currency": conf.currency, "tz": conf.tz,
            "start": conf.trip_start.isoformat() if conf.trip_start else None,
            "end": conf.trip_end.isoformat() if conf.trip_end else None,
            "retention": None, "members": conf.expected_members,
            "max_split": conf.max_split, "mentions": conf.settle_mentions, "settle_currency": conf.settle_currency,
            "co_admins": sorted(names.get(u, "（已離開）") for u in conf.co_admins)}


def _has_entries(conn, group_id: str) -> bool:
    return conn.execute("SELECT 1 FROM expenses WHERE group_id=? LIMIT 1", (group_id,)).fetchone() is not None


def _can_edit(settings: Settings, conf: GroupConf, user_id: str | None) -> bool:
    return settings.is_owner_admin(user_id) or (bool(user_id) and user_id in conf.co_admins)


# ---- 指令入口（呼叫端持有交易：commands.write）----

def enable_prompt(conn, settings: Settings, ctx: Ctx) -> Reply:
    """未啟用群組裡任何人 @我（任何話）→ 啟用卡（沒核准的人按了＝送申請）。
    只有擁有者／已核准的群組管理者 @我 才建 group_settings 列（陌生人亂 @ 不留設定）。"""
    if not ctx.user_id:
        return Reply([], {"command": "setup", "error": "forbidden"})
    if _suspended(conn, ctx.group_id):
        # 擁有者暫停中：不管誰 @我 都不寫 setup_step（保留暫停前的精靈進度）；不是擁有者 → 暫停說明
        if not settings.is_global_owner(ctx.user_id):
            return _suspended_reply(conn, settings, ctx, "enable_prompt")
        return build(_with_purge(conn, settings, ctx, enable_view()), settings, {"step": "enable_prompt"})
    if hosts.is_approved(conn, settings, ctx.user_id):
        group_conf.ensure_row(conn, ctx.group_id)
        group_conf.update(conn, ctx.group_id, setup_step="enable")
    return build(_with_purge(conn, settings, ctx, enable_view()), settings, {"step": "enable_prompt"})


def _with_purge(conn, settings: Settings, ctx: Ctx, view: tuple) -> tuple:
    """啟用過、現在沒啟用（停用／暫停／撤銷）的群組：卡片多〔⬇️ 下載報告〕〔🗑 現在就刪〕（settlement-report §5.4）
    與「帳本保留到 M/D」（§5.9）。從沒啟用過 → 原樣。"""
    from . import purge
    conf = group_conf.load(conn, ctx.group_id, settings)
    extra = purge.disabled_actions(settings, conf)
    if not extra:
        return view
    title, lines, actions, opts = view
    lines = [*lines, f"・停用中：{purge.keep_phrase(settings, conf)}；不再用了可以按〔🗑 現在就刪〕"
                     "（管理員本人；先〔⬇️ 下載報告〕留紀錄）"]
    return title, lines, [*actions, *extra], opts


def join_reply(conn, settings: Settings, ctx: Ctx) -> Reply:
    """bot 被邀進未啟用的群組（join 事件）→ 主動回啟用卡（說明私人機器人、要核准）。
    擁有者暫停中的群組：不是擁有者（join 事件通常沒有 userId）→ 暫停說明。"""
    if _suspended(conn, ctx.group_id) and not settings.is_global_owner(ctx.user_id):
        return _suspended_reply(conn, settings, ctx, "join")
    return build(enable_view(), settings, {"step": "join"})


def _suspended(conn, group_id: str) -> bool:
    row = conn.execute("SELECT suspended_at FROM group_settings WHERE group_id=?", (group_id,)).fetchone()
    return row is not None and row["suspended_at"] is not None


def _suspended_reply(conn, settings: Settings, ctx: Ctx, step: str) -> Reply:
    """擁有者暫停中：說明（on →「帳本保留到 M/D」）＋〔⬇️ 下載報告〕〔🗑 現在就刪〕（Q15、§5.4；啟用過才有）。"""
    from . import purge
    conf = group_conf.load(conn, ctx.group_id, settings)
    text = hosts.suspended_text(purge.keep_phrase(settings, conf))
    result = {"command": "setup", "step": step, "error": "suspended"}
    extra = purge.disabled_actions(settings, conf)
    if not extra:
        return Reply([text], result)
    return build(("⏸ 記帳已被擁有者暫停", [text], extra, {"per_row": 1}), settings, result)


def summary(conn, settings: Settings, ctx: Ctx, note: str | None = None, prefix: str | None = None) -> Reply:
    """設定摘要卡。呼叫端持有寫入交易：GROUP_DELETION=on 時這裡可能寫 delete_announced_on（§5.2 提醒）。"""
    from . import purge
    remind = purge.remind(conn, settings, ctx.group_id)          # 先寫公告日，下面讀到的設定才一致
    conf = group_conf.load(conn, ctx.group_id, settings)
    can = _can_edit(settings, conf, ctx.user_id)
    owner = settings.is_owner_admin(ctx.user_id)
    web = web_action(settings, ctx.group_id, WEB_EDIT_LABEL) if can and conf.enabled else None
    view = view_of(conn, conf)
    if purge.deletion_on(settings) and conf.exists:
        view["retention"] = purge.md(group_conf.shown_delete_on(conf, purge.today_of(conf)))
    actions = purge.purge_buttons(settings, conf, can, owner)
    return build(summary_view(view, can, owner, note, web, actions, remind), settings,
                 {"step": "show", "editable": can}, prefix)


# ---- 驗證與套用（精靈按鈕和設定網頁共用）----

def start_error(d: date, today: date) -> str | None:
    if not today - timedelta(days=START_PAST_DAYS) <= d <= today + timedelta(days=START_FUTURE_DAYS):
        return f"⚠ {d.isoformat()} 不行：出發日要在 {START_PAST_DAYS} 天前到一年內"
    return None


def end_error(d: date, start: date, today: date, check_past: bool = True) -> str | None:
    """check_past＝False：回程日沒改（設定網頁原樣送回），不再用「最早 14 天前」擋已經過去的旅程。"""
    if d < start:
        return f"⚠ 回程日不能早於出發日 {start.isoformat()}"
    if d > start + timedelta(days=MAX_TRIP_DAYS) or (check_past and d < today - timedelta(days=END_PAST_DAYS)):
        return f"⚠ {d.isoformat()} 不行：旅程最長 {MAX_TRIP_DAYS} 天，回程日最早 {END_PAST_DAYS} 天前"
    return None


def dates_values(conf: GroupConf, today: date, start: date | None, end: date | None, tzinfo=None) -> dict:
    """旅程日期要寫的欄位（含保存期限：回程日＋21 天；沒回程日＝這趟起算日＋60 天）。
    tzinfo：算起算日用的時區（同一次也改了國家 → 新國家的時區；預設＝群組目前時區）。"""
    if end is not None:
        keep = group_conf.retention_for(end, today)
    else:
        keep = group_conf.retention_for(None, group_conf.trip_started_on(conf, tzinfo or _tz(conf), today))
    return {"trip_start": start.isoformat() if start else None, "trip_end": end.isoformat() if end else None,
            "retention_until": keep.isoformat()}


def country_values(conf: GroupConf, code: str, now: datetime | None = None) -> dict:
    """改國家要寫的欄位：國家、預設幣別、時區；沒有回程日 → 保存期限用新時區的起算日重算（§5.6）。
    起算日（trip_started_at，沒有就啟用日）與都沒紀錄時的備援日（「今天」）一律用新國家的時區算。now：測試用（UTC aware）。"""
    _, _, cur, tz_name = COUNTRIES[code]
    values = {"country": code, "currency": cur, "tz": tz_name}
    if conf.trip_end is None and code != conf.country:
        tz = ZoneInfo(tz_name)
        day = group_conf.trip_started_on(conf, tz, (now or datetime.now(UTC)).astimezone(tz).date())
        values["retention_until"] = group_conf.retention_for(None, day).isoformat()
    return values


def settle_value(word: str) -> str | None:
    """打字的結算幣別（「日圓」「JPY」「原幣」）→ settle_currency 的值；不認得、或不能當結算幣別 → None。"""
    word = word.strip()
    if word in ("原幣", "原幣分開", "原币", "分開", "original"):
        return SETTLE_ORIGINAL
    code = currency.from_alias(word)
    return code if currency.can_settle(code) else None


def apply_settle(conn, settings: Settings, ctx: Ctx, value: str) -> Reply:
    """寫結算幣別（呼叫端已驗權限與值）→ 摘要卡＋說明。"""
    group_conf.update(conn, ctx.group_id, settle_currency=value)
    return summary(conn, settings, ctx, prefix=f"✅ 結算幣別：{group_conf.settle_label(value)}",
                   note=settle_note(value))


def settle_text(conn, settings: Settings, ctx: Ctx, arg: str) -> Reply:
    """「@我 結算幣別 日圓」（〔💱 結算幣別〕→〔其他幣別…〕之後打字）；沒寫幣別 → 出選擇卡。"""
    conf = group_conf.load(conn, ctx.group_id, settings)
    if not _can_edit(settings, conf, ctx.user_id):
        return _err(settings, NOT_ADMIN, "forbidden")
    if not arg.strip():
        return build(settle_view(conf.settle_currency, conf.currency), settings, {"step": "settle_pick"})
    value = settle_value(arg)
    if value is None:
        other = currency.from_alias(arg)
        head = "⚠ " + (currency.NO_SETTLE.format(code=other) if other else f"不認得「{arg.strip()}」這個幣別")
        return Reply([f"{head}\n可以選：{_settle_names()}"],
                     {"command": "setup", "step": "settle_text", "error": "currency"})
    return apply_settle(conn, settings, ctx, value)


def members_error(n: int, active: int) -> str | None:
    if n < active:
        return f"⚠ 「全部分」已經有 {active} 人，人數不能設成 {n}；要先停用成員，或把人切出全部分（@我 成員 名字）"
    return None


def apply_members(conn, settings: Settings, ctx: Ctx, conf: GroupConf, n: int, extra: dict | None = None
                  ) -> tuple[str, list | None]:
    """寫人數（＋extra 欄位）；人數變了而名單已確認又對不上 → 撤銷確認；已登記人數＝新人數 → 自動確認。
    回傳 (「✅ 人數：…」那行, 自動確認的名單或 None)。呼叫端先用 members_error 檢查。"""
    from .commands import members
    active = ledger.default_roster(conn, ctx.group_id)          # 人數設定比的是預設名單（算進全部分的人）
    group_conf.update(conn, ctx.group_id, expected_members=n, **(extra or {}))
    unconfirmed = ""
    if n != conf.expected_members and ledger.roster_ready(conn, ctx.group_id) and n != len(active):
        conn.execute("UPDATE groups SET roster_ready=0 WHERE group_id=?", (ctx.group_id,))
        ledger.bump_version(conn, ctx.group_id)
        unconfirmed = "；名單需重新確認"
    confirmed = members.auto_confirm(conn, settings, ctx)       # 已登記人數剛好＝新人數 → 自動確認名單
    done = f"✅ 人數：{n} 人（每筆最多 {group_conf.max_split(conn, settings, ctx.group_id)} 人分）{unconfirmed}"
    if confirmed is not None:
        done = f"{done.removesuffix(unconfirmed)}\n{members.confirmed_line(confirmed, auto=True)}"
    return done, confirmed


def write_coadmins(conn, ctx: Ctx, conf: GroupConf, wanted: dict[int, bool]) -> None:
    """共同管理員加減＋audit（每人一筆）。wanted：member_id → 要不要當；對現在的名單（conf）加減，沒提到的人不動，
    已經是那樣的人不寫。權限、是不是可以指派的人由呼叫端先驗（按鈕：handle；設定網頁：liff_setup）。"""
    co = set(conf.co_admins)
    done = []
    for mid, on in wanted.items():
        uid = conn.execute("SELECT line_user_id FROM members WHERE group_id=? AND member_id=?",
                           (ctx.group_id, mid)).fetchone()["line_user_id"]
        if (uid in co) != on:
            (co.add if on else co.discard)(uid)
            done.append((mid, on))
    if not done:
        return
    group_conf.update(conn, ctx.group_id, co_admin_user_ids=json.dumps(sorted(co)))
    for mid, on in done:
        ledger.audit(conn, ctx.group_id, ctx.event_id, "member", ctx.user_id or "", None,
                     {"member_id": mid, "co_admin": int(not on)}, {"member_id": mid, "co_admin": int(on)})


def _deleting(settings: Settings) -> bool:
    from . import purge
    return purge.deletion_on(settings)


def _keep_suffix(conn, settings: Settings, group_id: str) -> str:
    from . import purge
    return purge.keep_suffix(conn, settings, group_id)


def _err(settings: Settings, text: str, code: str) -> Reply:
    return Reply([text], {"command": "setup", "error": code})


def handle(conn, settings: Settings, ctx: Ctx, step: str, params: dict) -> Reply:
    conf = group_conf.load(conn, ctx.group_id, settings)
    uid = ctx.user_id
    if not conf.enabled:
        if not uid:
            return Reply([], {"command": "setup", "error": "disabled"})
        if step == "stop" and settings.is_owner_admin(uid):      # 舊卡：停用中一樣找得到〔🗑 現在就刪〕（同 @我 的卡）
            return enable_prompt(conn, settings, ctx)
        if step not in PRE_ENABLE_STEPS:
            if hosts.enable_check(conn, settings, conf, uid) not in ("ok", "limit"):
                return Reply([], {"command": "setup", "error": "disabled"})
            return build(enable_view(), settings, {"step": "enable_prompt"}, "這個群組還沒啟用記帳")
        if step == "enable":
            check = hosts.enable_check(conn, settings, conf, uid)
            if check == "suspended":          # 擁有者暫停中：不 claim、不寫任何欄位
                return _suspended_reply(conn, settings, ctx, "enable")
            if check == "other":
                return Reply([hosts.OTHER_OWNER], {"command": "setup", "step": "enable", "error": "other_owner"})
            if check == "limit":
                hosts.touch_name(conn, uid, params.get("display_name"))
                return Reply([hosts.limit_message(conn, uid, _deleting(settings))], {"command": "setup", "step": "enable",
                                                                "error": "host_limit"})
            if check == "apply":
                code, text = hosts.apply(conn, ctx.group_id, uid, params.get("display_name"),
                                         params.get("group_name"))
                return Reply([text], {"command": "setup", "step": "apply", "apply": code})
            hosts.touch_name(conn, uid, params.get("display_name"))
            hosts.claim(conn, settings, conf, uid, params.get("group_name"))
    elif step in OWNER_STEPS and not settings.is_owner_admin(uid):
        return _err(settings, NOT_OWNER, "forbidden")
    if step in EDIT_STEPS and not _can_edit(settings, conf, uid):
        return _err(settings, NOT_ADMIN, "forbidden")
    w = bool(params.get("w"))
    today = _today(conf)

    if step == "show":
        return summary(conn, settings, ctx)
    if step == "later":
        return Reply(["好，要啟用時管理員再 @我 一次"], {"command": "setup", "step": "later"})
    if step == "leave":
        return build(leave_view(), settings, {"step": "leave"})
    if step == "leave_yes":
        if conf.exists:
            group_conf.update(conn, ctx.group_id, enabled=0, setup_step="left")
        return Reply(["👋 我先離開了，謝謝！要再用請重新邀請我"], {"command": "setup", "step": "leave_yes",
                                                               "leave_group": True})
    if step == "enable":
        if conf.enabled:
            return summary(conn, settings, ctx, prefix="這個群組已經啟用了")
        now = datetime.now(UTC)
        local = now.astimezone(_tz(conf)).date()
        if conf.suspended_at:       # 只有擁有者到得了這裡（enable_check）：在場手動覆寫＝清掉暫停
            hosts.log(conn, uid, "group_resume", None, group=ctx.group_id, result="owner_enable")
        stamp = now.strftime("%Y-%m-%dT%H:%M:%S.000Z")
        # 這趟的起算時間：第一次啟用＝現在；重新啟用照舊（同一趟，「沒回程日＋60」不因停用再啟用而重來）
        started = conf.trip_started_at or stamp
        start_day = group_conf.local_day(started, _tz(conf)) or local
        group_conf.update(conn, ctx.group_id, enabled=1, enabled_at=stamp, trip_started_at=started,
                          setup_step="country", suspended_at=None, suspend_prev_enabled=None,
                          retention_until=group_conf.retention_for(conf.trip_end, start_day).isoformat())
        if (web := web_action(settings, ctx.group_id)) is not None:     # 有設定網頁：只回一張〔⚙️ 開始設定〕
            return build(web_start_view(web), settings, {"step": "enable", "web": True})
        return build(country_view(True, conf.country, _has_entries(conn, ctx.group_id)), settings,
                     {"step": "enable"}, "✅ 已啟用記帳！接著設定三件事")
    if step == "edit":
        field = params["v"]
        if field == "country":
            return build(country_view(False, conf.country, _has_entries(conn, ctx.group_id)), settings,
                         {"step": "edit_country"})
        if field == "dates":
            return build(start_view(False, today, conf.trip_start, _deleting(settings)), settings,
                         {"step": "edit_dates"})
        return build(members_view(False, conf.expected_members, len(ledger.default_roster(conn, ctx.group_id))),
                     settings, {"step": "edit_members"})
    if step == "country_page":
        return build(country_view(w, conf.country, _has_entries(conn, ctx.group_id), int(params["v"])), settings,
                     {"step": "country_page", "page": int(params["v"])})
    if step == "country":
        code = params["v"]
        values = country_values(conf, code)
        group_conf.update(conn, ctx.group_id, **values, **({"setup_step": "dates"} if w else {}))
        done = f"✅ 國家：{_country_label(code)}（幣別 {values['currency']}）"
        if "retention_until" in values and values["retention_until"] != conf.retention_until.isoformat():
            done += _keep_suffix(conn, settings, ctx.group_id)
        if w:
            conf = group_conf.load(conn, ctx.group_id, settings)
            return build(start_view(True, _today(conf), conf.trip_start, _deleting(settings)), settings,
                         {"step": "country"}, done)
        note = COUNTRY_NOTE if _has_entries(conn, ctx.group_id) else None
        return summary(conn, settings, ctx, note=note, prefix=done)
    if step == "start":
        d = params["date"]
        if bad := start_error(d, today):
            return build(start_view(w, today, conf.trip_start, _deleting(settings)), settings,
                         {"step": "start", "error": "date"}, bad)
        group_conf.update(conn, ctx.group_id, trip_start=d.isoformat())
        cur_end = conf.trip_end if conf.trip_end and conf.trip_end >= d else None
        return build(end_view(w, d, today, cur_end), settings, {"step": "start"}, f"✅ 出發日：{d.isoformat()}")
    if step == "end":
        d = params["date"]
        start = conf.trip_start
        if start is None:
            return build(start_view(w, today, None, _deleting(settings)), settings, {"step": "end", "error": "no_start"},
                         "請先選出發日")
        if bad := end_error(d, start, today):
            return build(end_view(w, start, today, None), settings, {"step": "end", "error": "date"}, bad)
        values = dates_values(conf, today, start, d)
        keep = values["retention_until"]
        group_conf.update(conn, ctx.group_id, trip_end=values["trip_end"], retention_until=keep,
                          **({"setup_step": "members"} if w else {}))
        return _after_dates(conn, settings, ctx, w, f"✅ 旅程：{start.isoformat()} ～ {d.isoformat()}"
                            + _keep_suffix(conn, settings, ctx.group_id))
    if step in ("dates_skip", "end_skip"):
        keep = group_conf.retention_for(None, group_conf.trip_started_on(conf, _tz(conf), today))
        values = {"trip_end": None, "retention_until": keep.isoformat()}
        if step == "dates_skip":
            values["trip_start"] = None
        group_conf.update(conn, ctx.group_id, **values, **({"setup_step": "members"} if w else {}))
        return _after_dates(conn, settings, ctx, w, "✅ 日期之後再說" + _keep_suffix(conn, settings, ctx.group_id))
    if step == "members":
        n = int(params["v"])
        active = ledger.default_roster(conn, ctx.group_id)
        if bad := members_error(n, len(active)):
            return build(members_view(w, conf.expected_members, len(active)), settings,
                         {"step": "members", "error": "too_few"}, bad)
        from .commands import members, onboarding
        done, confirmed = apply_members(conn, settings, ctx, conf, n, {"setup_step": "done"} if w else None)
        reply = summary(conn, settings, ctx, note="設定好了！" if w and confirmed else WIZARD_DONE if w else None,
                        prefix=done)
        if confirmed is not None:                                    # 摘要＋開始使用卡（2 則）
            return members.confirmed_reply(settings, ctx, reply)
        if w:                                                        # 精靈最後一步：摘要＋加入卡（2 則）
            return combine(settings, reply, onboarding.join_card(conn, settings, ctx))
        return reply
    if step == "mentions":
        on = params["v"] == "1"
        group_conf.update(conn, ctx.group_id, settle_mentions=int(on))
        return summary(conn, settings, ctx, prefix=f"✅ 結算後 @ 要付錢的人：{'開' if on else '關'}")
    if step == "settle_pick":
        return build(settle_view(conf.settle_currency, conf.currency), settings, {"step": "settle_pick"})
    if step == "settle_other":
        return build(settle_other_view(), settings, {"step": "settle_other"})
    if step == "settle_cur":
        return apply_settle(conn, settings, ctx, params["v"])
    if step == "coadmin":
        return build(coadmin_view(_coadmin_members(conn, settings, conf)), settings, {"step": "coadmin"})
    if step == "coadmin_toggle":
        # 共同管理員只能是真人（kind='line'；virtual-members §5.2 鐵則 5）
        row = conn.execute("SELECT * FROM members WHERE group_id=? AND member_id=? AND registered=1 "
                           "AND kind='line'", (ctx.group_id, params["m"])).fetchone()
        if row is None or not row["line_user_id"]:
            return build(coadmin_view(_coadmin_members(conn, settings, conf)), settings,
                         {"step": "coadmin", "error": "member"}, "⚠ 找不到這位成員")
        on = row["line_user_id"] not in conf.co_admins
        write_coadmins(conn, ctx, conf, {row["member_id"]: on})
        conf = group_conf.load(conn, ctx.group_id, settings)
        return build(coadmin_view(_coadmin_members(conn, settings, conf)), settings, {"step": "coadmin_toggle"},
                     f"✅ {ledger.label(row)} {'設為' if on else '不再是'}共同管理員")
    if step == "stop":
        from . import purge
        return build(purge.stop_view(settings, conf), settings, {"step": "stop"})
    if step == "disable":
        from . import purge
        return build(disable_view(purge.keep_phrase(settings, conf)), settings, {"step": "disable"})
    if step == "disable_yes":
        from . import purge
        group_conf.update(conn, ctx.group_id, enabled=0)
        return Reply([f"⏸ 已停用這個群組的記帳（{purge.keep_phrase(settings, conf)}）。要恢復：管理員 @我 → 啟用"],
                     {"command": "setup", "step": "disable_yes"})
    return Reply([], {"command": "setup", "error": "format"})


def resume(conn, settings: Settings, ctx: Ctx, conf: GroupConf, prefix: str) -> Reply:
    """設定中途接回（onboarding.nudge）：照 setup_step 出精靈那一步的卡（精靈模式：做完接下一步）。"""
    step = conf.setup_step
    if (web := web_action(settings, ctx.group_id)) is not None:       # 有設定網頁：〔⚙️ 開始設定〕那一張
        return build(web_start_view(web, "⏳ 設定還沒做完"), settings, {"step": "resume", "at": step, "web": True},
                     prefix)
    if step == "country":
        view = country_view(True, conf.country, _has_entries(conn, ctx.group_id))
    elif step == "dates":
        view = start_view(True, _today(conf), conf.trip_start, _deleting(settings))
    else:
        view = members_view(True, conf.expected_members, len(ledger.default_roster(conn, ctx.group_id)))
    return build(view, settings, {"step": "resume", "at": step}, prefix)


def _after_dates(conn, settings: Settings, ctx: Ctx, w: bool, done: str) -> Reply:
    if w:
        conf = group_conf.load(conn, ctx.group_id, settings)
        return build(members_view(True, conf.expected_members, len(ledger.default_roster(conn, ctx.group_id))),
                     settings, {"step": "dates"}, done)
    return summary(conn, settings, ctx, prefix=done)


def _coadmin_members(conn, settings: Settings, conf: GroupConf) -> list[tuple[int, str, bool]]:
    rows = conn.execute("SELECT * FROM members WHERE group_id=? AND registered=1 AND active=1 AND kind='line' "
                        "ORDER BY member_id", (conf.group_id,)).fetchall()
    return [(r["member_id"], ledger.label(r), r["line_user_id"] in conf.co_admins) for r in rows
            if not settings.is_owner_admin(r["line_user_id"])]
