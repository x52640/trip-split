"""設定網頁（2026-12-16，SPEC §16-8「設定網頁」）：管理員在網頁一次填好國家、旅程日期、人數，群組裡只留結果。

- 開頁：POST /liff/api/setup（main.py）→ setup_data：能不能改（同精靈權限：管理員本人或共同管理員）、
  目前設定（預填）、可選國家、日期與人數規則（唯讀）。
- 送出：網頁以管理員名義在群組發「⚙️ 設定：國家 馬來西亞｜出發 2027-01-10｜回程 2027-01-18｜人數 4｜群組碼 K7Q2」
  （格式在 app/liff.py；修改時只帶有變的欄位，另有「結算後@」「加／移除共同管理員」（settings-cleanup §2）；群組碼不符＝別的群組的連結 → 不寫）→ 機器人免 @ 辨識 → liff_setup：身分是 webhook 的發訊者，權限重查；
  驗證與套用用 setup.py 精靈同一套（start_error／end_error／dates_values／members_error／apply_members）。
- 回覆：第一次設定 → 一張給大家看的卡（設定摘要＋加入進度＋〔🙋 我要加入記帳〕）；剛好讓名單自動確認 →
  摘要＋開始使用卡（同精靈）。之後修改 → 「✅ 設定已更新」＋摘要卡。錯誤一律附〔⚙️ 開始設定〕（開回網頁）。
"""

from __future__ import annotations

import hmac
from datetime import date, datetime
from zoneinfo import ZoneInfo

from .. import currency, group_conf, ledger, liff
from ..config import Settings
from ..context import Ctx, Reply
from ..group_conf import COUNTRIES, MAX_MEMBERS, MIN_MEMBERS, SETTLE_CURRENCIES, SETTLE_ORIGINAL

from .onboarding import WIZARD_STEPS, join_card


def _country_code(name: str) -> str | None:
    return group_conf.country_by_name(name)


def _today_in(tz_name: str) -> date:
    return datetime.now(ZoneInfo(tz_name)).date()


def settle_options() -> list[dict]:
    """設定網頁的結算幣別下拉：台幣、原幣分開，其餘幣別照幣別表順序（value 同設定訊息：代碼或 original）。"""
    codes = ["TWD", SETTLE_ORIGINAL, *(c for c in currency.SETTLE_CODES if c != "TWD")]
    return [{"value": v, "label": group_conf.settle_label(v)} for v in codes]


def setup_data(db, settings: Settings, group_id: str, user_id: str) -> dict:
    """設定網頁開頁時的資料（唯讀；不含 userId）。settings 要先套這個群組的設定（group_conf.for_group）。"""
    from .. import setup  # setup.py 匯入時會載入 commands（避免循環匯入）
    with db.read() as conn:
        conf = group_conf.load(conn, group_id, settings)
        if not setup._can_edit(settings, conf, user_id):
            return {"canEdit": False}
        active = len(ledger.default_roster(conn, group_id))     # 人數下限比的是預設名單
        first = conf.setup_step in WIZARD_STEPS
        # 共同管理員名單只給管理員本人；共同管理員、第一次設定 → 回應裡沒有這個欄位（settings-cleanup §2）
        people = ({"coAdmins": [{"id": mid, "name": name, "msgName": liff.setup_name(name), "on": on}
                                for mid, name, on in setup._coadmin_members(conn, settings, conf)]}
                  if settings.is_owner_admin(user_id) and not first else {})
    return {
        "canEdit": True,
        "groupCode": liff.group_code(settings, group_id),
        "firstTime": first,
        "current": {"country": conf.country if conf.country in COUNTRIES else None,
                    "start": conf.trip_start.isoformat() if conf.trip_start else None,
                    "end": conf.trip_end.isoformat() if conf.trip_end else None,
                    "members": conf.expected_members, "settle": conf.settle_currency,
                    "mentions": conf.settle_mentions},
        **people,
        # 每個國家各自的「今天」（§5.6）：前端依選的國家驗日期，跟送出時機器人用新國家時區驗的一致
        "countries": [{"code": c, "name": n, "flag": f, "currency": cur, "currencyName": currency.name(cur),
                       "today": _today_in(tz).isoformat()} for c, (n, f, cur, tz) in COUNTRIES.items()],
        "settleOptions": settle_options(),
        # 日期欄的說明（settlement-report §5.9）：GROUP_DELETION=on 才講刪除；off／dry_run 不公告不會執行的事
        "datesHint": ("回程日＋21 天後整個帳本（帳、收據、成員）會刪除，刪除前會提醒大家下載報告。"
                      "還沒確定：保留到這趟開始＋60 天，之後可以再改。回程日可以先空著。"
                      if settings.base.group_deletion == "on" else "回程日可以先空著，之後可以再改。"),
        "rules": {"today": setup._today(conf).isoformat(), "startPastDays": setup.START_PAST_DAYS,
                  "startFutureDays": setup.START_FUTURE_DAYS, "maxTripDays": setup.MAX_TRIP_DAYS,
                  "endPastDays": setup.END_PAST_DAYS, "minMembers": MIN_MEMBERS, "maxMembers": MAX_MEMBERS,
                  "registered": active},
    }


def _error(settings: Settings, ctx: Ctx, text: str, code: str, label: str) -> Reply:
    """設定失敗：原因＋〔⚙️ 開始設定〕（開回網頁重填）。卡片關著 → 文字＋quick reply。"""
    from .. import flex, setup
    act = setup.web_action(settings, ctx.group_id, label)
    text = f"{text}\n按下面〔{label}〕重新設定" if act else text
    btns = [{"type": "button", "style": "primary", "height": "sm", "flex": 1, "action": act}] if act else None
    msg = flex.text_card(text, btns, flex.RED) if settings.settle_flex else None
    return Reply([text], {"command": "liff_setup", "error": code}, messages=[msg] if msg else None,
                 quick=None if msg or not act else [act])


WRONG_GROUP = "這是別的群組的設定連結，請在這個群組 @我 設定 重開"
NOT_OWNER = "只有管理員本人可以改共同管理員，這次的設定都沒有改"
KEEP_MARK = "\x00keep\x00"            # 先佔位，寫入後換成 purge.keep_suffix


def liff_setup(conn, settings: Settings, ctx: Ctx, raw: str) -> Reply:
    """群組裡收到「⚙️ 設定：…」（不用 @；只在有 LIFF 時辨識）。全部檢查過才寫（不會只改一半）。
    群組碼不符（別的群組的連結、貼錯群組）→ 不寫。修改時沒帶的欄位不動（舊表單不會蓋掉別人剛改的）。"""
    from .. import setup  # setup.py 匯入時會載入 commands（避免循環匯入）
    conf = group_conf.load(conn, ctx.group_id, settings)
    first = conf.setup_step in WIZARD_STEPS
    label = setup.WEB_START_LABEL if first else setup.WEB_EDIT_LABEL
    try:
        e = liff.parse_setup(raw)
    except liff.FormatError as exc:
        return _error(settings, ctx, str(exc), "liff_format", label)
    if not ctx.user_id:
        return Reply(["無法辨識你的 LINE 身分，請稍後再試"], {"command": "liff_setup", "error": "no_user_id"})
    if not conf.enabled:
        return Reply([], {"command": "liff_setup", "error": "disabled"})
    if not hmac.compare_digest(e.code, liff.group_code(settings, ctx.group_id)):
        return Reply([WRONG_GROUP], {"command": "liff_setup", "error": "wrong_group"})
    if not setup._can_edit(settings, conf, ctx.user_id):     # 一般成員：不給重開網頁的按鈕（開了也不能送）
        return Reply([setup.NOT_ADMIN], {"command": "liff_setup", "error": "forbidden"})
    if (e.add_admins or e.remove_admins) and not settings.is_owner_admin(ctx.user_id):     # 整句拒絕，人數等也不改
        return Reply([NOT_OWNER], {"command": "liff_setup", "error": "not_owner"})
    if first and e.edit_only:
        return _error(settings, ctx, "第一次設定只填國家、旅程日期、人數、結算幣別", "liff_format", label)
    if first and not e.complete:
        return _error(settings, ctx, "第一次設定要一起填國家、旅程日期、人數", "liff_format", label)

    code = _country_code(e.country) if e.country is not None else conf.country
    if code is None:
        text = (f"⚠ 不認得國家「{e.country}」，請在網頁的國家選單重新選"
                if e.country is not None else "⚠ 這個群組還沒設定國家，請在網頁選國家")
        return _error(settings, ctx, text, "country", label)
    tz_name = COUNTRIES[code][3]
    today = _today_in(tz_name)
    if e.settle is not None and e.settle not in SETTLE_CURRENCIES:
        return _error(settings, ctx, f"⚠ 結算幣別不支援「{e.settle}」", "settle", label)
    if e.dates:
        start = date.fromisoformat(e.start) if e.start else None
        end = date.fromisoformat(e.end) if e.end else None
        if end is not None and start is None:
            return _error(settings, ctx, "⚠ 有回程日就要先填出發日", "date", label)
        if start is not None and start != conf.trip_start and (bad := setup.start_error(start, today)):
            return _error(settings, ctx, bad, "date", label)
        if end is not None and (bad := setup.end_error(end, start, today, check_past=end != conf.trip_end)):
            return _error(settings, ctx, bad, "date", label)
    else:
        start, end = conf.trip_start, conf.trip_end
    if e.members is not None:
        if not MIN_MEMBERS <= e.members <= MAX_MEMBERS:
            return _error(settings, ctx, f"⚠ 人數要在 {MIN_MEMBERS}–{MAX_MEMBERS} 人", "members", label)
        if bad := setup.members_error(e.members, len(ledger.default_roster(conn, ctx.group_id))):
            return _error(settings, ctx, bad, "too_few", label)
    # 共同管理員：每個人都要是現在可以指派的人、名字跟開頁時一樣；有一個不符就整句不改
    listed = {mid: (name, on) for mid, name, on in setup._coadmin_members(conn, settings, conf)}
    wanted: dict[int, bool] = {}
    for people, on in ((e.add_admins, True), (e.remove_admins, False)):
        for mid, name in people:
            if mid not in listed or liff.setup_name(listed[mid][0]) != name:
                return _error(settings, ctx, f"⚠ 找不到「{name}」（可能改了名字、停用或離開了），這次的設定都沒有改",
                              "coadmin", label)
            if listed[mid][1] != on:             # 已經是那樣的人不算變動
                wanted[mid] = on

    changes: list[str] = []
    values: dict = {}
    if code != conf.country:
        values.update(setup.country_values(conf, code))      # 沒有回程日 → 保存期限用新時區重算
        line = f"✅ 國家：{setup._country_label(code)}（幣別 {values['currency']}）"
        if "retention_until" in values and values["retention_until"] != conf.retention_until.isoformat() \
                and not (start != conf.trip_start or end != conf.trip_end):
            line += KEEP_MARK
        changes.append(line)
    if start != conf.trip_start or end != conf.trip_end:
        values.update(setup.dates_values(conf, today, start, end, ZoneInfo(tz_name)))
        trip = f"{start.isoformat()} ～ {end.isoformat() if end else '回程未定'}" if start else "還沒確定"
        changes.append(f"✅ 旅程：{trip}{KEEP_MARK}")
    if e.settle is not None and e.settle != conf.settle_currency:
        values["settle_currency"] = e.settle
        changes.append(f"✅ 結算幣別：{group_conf.settle_label(e.settle)}")
    if e.mentions is not None and e.mentions != conf.settle_mentions:
        values["settle_mentions"] = int(e.mentions)
        changes.append(f"✅ 結算後 @ 要付錢的人：{'開' if e.mentions else '關'}")
    for word, on in (("加入", True), ("移除", False)):
        if names := [listed[mid][0] for mid, v in wanted.items() if v is on]:
            changes.append(f"✅ 共同管理員：{word}{'、'.join(names)}")
    if first:
        values["setup_step"] = "done"
    if values:
        group_conf.update(conn, ctx.group_id, **values)
    if wanted:
        setup.write_coadmins(conn, ctx, conf, wanted)
    if any(KEEP_MARK in c for c in changes):     # 「（帳本保留到 M/D）」用寫入後的設定算；off／dry_run 不寫日期
        from .. import purge
        suffix = purge.keep_suffix(conn, settings, ctx.group_id)
        changes = [c.replace(KEEP_MARK, suffix) for c in changes]
    done, confirmed = "", None
    if e.members is not None:
        members_changed = e.members != conf.expected_members
        done, confirmed = setup.apply_members(conn, settings, ctx, conf, e.members)
        if members_changed or confirmed is not None:
            changes.append(done)

    # 回覆用更新後的群組設定（同一次改了國家又自動確認名單：開始使用卡的預設幣別要是新的）
    fresh = group_conf.apply(settings, group_conf.load(conn, ctx.group_id, settings))
    if first:
        return _first_reply(conn, fresh, ctx, confirmed, done)
    from .members import confirmed_reply
    has_entries = setup._has_entries(conn, ctx.group_id)
    reply = setup.summary(conn, fresh, ctx, note=setup.COUNTRY_NOTE if "country" in values and has_entries else None,
                          prefix="\n".join(changes) if changes else "設定沒有變動")
    reply.result = {**reply.result, "command": "liff_setup", "changed": len(changes)}
    return confirmed_reply(fresh, ctx, reply) if confirmed is not None else reply


def _first_reply(conn, settings: Settings, ctx: Ctx, confirmed: list | None, done: str) -> Reply:
    """第一次設定完：一張給大家看的卡（摘要＋加入進度＋〔🙋 我要加入記帳〕）；名單剛好自動確認 → 摘要＋開始使用卡。"""
    from .. import setup  # setup.py 匯入時會載入 commands（避免循環匯入）
    from .members import confirmed_reply
    if confirmed is not None:
        reply = setup.summary(conn, settings, ctx, note="設定好了！", prefix=done)
        reply.result = {**reply.result, "command": "liff_setup", "first": True}
        return confirmed_reply(settings, ctx, reply)
    conf = group_conf.load(conn, ctx.group_id, settings)
    trip = (f"{conf.trip_start.isoformat()} ～ {conf.trip_end.isoformat() if conf.trip_end else '回程未定'}"
            if conf.trip_start else "還沒確定")
    head = [f"國家：{setup._country_label(conf.country)}（幣別 {conf.currency}）", f"旅程：{trip}",
            f"人數：{conf.expected_members} 人", f"結算幣別：{group_conf.settle_label(conf.settle_currency)}",
            "・要改設定：管理員 @我 設定"]
    return join_card(conn, settings, ctx, shrink=False, title="⚙️ 設定好了！大家來加入記帳", head=head,
                     result={"command": "liff_setup", "first": True})
