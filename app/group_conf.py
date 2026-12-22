"""M4d 群組設定：每個群組自己的幣別、時區、人數、保存期限…（group_settings 表）。

- load()：讀一個群組的設定；欄位沒設（NULL）或沒有那一列 → 用 .env 的值（Settings）。
- for_group()：把群組設定套進 Settings（dataclasses.replace），之後的程式照舊讀 settings.default_currency、
  tz_display、expected_member_count、image_retention_until、settle_mentions、max_split、is_admin()、
  is_owner_admin()（群組管理者 owner_user_id 只在仍是已核准的群組管理者時算數，見 hosts.py）。
- bootstrap()：啟動時把 ALLOWED_GROUP_IDS 裡的群組補成已啟用（用當下 .env 的值；已經有那一列就不動）。
  之後 group_settings.enabled 才是白名單（webhook、worker、LIFF 連結都看它）。
"""

from __future__ import annotations

import dataclasses
import json
import secrets
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import currency
from .config import Settings
from .db import Database, utc_iso

# 國家 → (名稱, 旗子, 預設幣別, 時區)（多幣別規格 §5.6）。一國一個時區：多時區國家拆成多個選項。
# - 國家只決定「沒寫幣別時的預設幣別」與時區，不限制能記哪些幣別（D3）。
# - key 存進 group_settings.country（v19 起沒有 CHECK，由程式驗證：不在這張表 → 當「未設定」）。
#   已經存進資料庫的 key 不要改名。
# - 名稱要唯一（設定網頁送出的「⚙️ 設定：國家 ○○」用名稱辨識），不能含「｜」「：」「、」。
# - 順序＝按鈕順序：沒有 LIFF 時精靈先列前 COMMON_COUNTRIES 個，其餘放〔🌏 更多國家〕。
COUNTRIES = {
    "TW": ("台灣", "🇹🇼", "TWD", "Asia/Taipei"),
    "MY": ("馬來西亞", "🇲🇾", "MYR", "Asia/Kuala_Lumpur"),
    "JP": ("日本", "🇯🇵", "JPY", "Asia/Tokyo"),
    "KR": ("韓國", "🇰🇷", "KRW", "Asia/Seoul"),
    "TH": ("泰國", "🇹🇭", "THB", "Asia/Bangkok"),
    "SG": ("新加坡", "🇸🇬", "SGD", "Asia/Singapore"),
    "HK": ("香港", "🇭🇰", "HKD", "Asia/Hong_Kong"),
    "MO": ("澳門", "🇲🇴", "MOP", "Asia/Macau"),
    "CN": ("中國", "🇨🇳", "CNY", "Asia/Shanghai"),
    "VN": ("越南", "🇻🇳", "VND", "Asia/Ho_Chi_Minh"),
    "ID": ("印尼（雅加達）", "🇮🇩", "IDR", "Asia/Jakarta"),
    "PH": ("菲律賓", "🇵🇭", "PHP", "Asia/Manila"),
    "US-W": ("美西（洛杉磯）", "🇺🇸", "USD", "America/Los_Angeles"),
    "US-E": ("美東（紐約）", "🇺🇸", "USD", "America/New_York"),
    "GB": ("英國", "🇬🇧", "GBP", "Europe/London"),
    "FR": ("法國", "🇫🇷", "EUR", "Europe/Paris"),
    "DE": ("德國", "🇩🇪", "EUR", "Europe/Berlin"),
    "IT": ("義大利", "🇮🇹", "EUR", "Europe/Rome"),
    "ES": ("西班牙", "🇪🇸", "EUR", "Europe/Madrid"),
    "NL": ("荷蘭", "🇳🇱", "EUR", "Europe/Amsterdam"),
    "AT": ("奧地利", "🇦🇹", "EUR", "Europe/Vienna"),
    "BE": ("比利時", "🇧🇪", "EUR", "Europe/Brussels"),
    "PT": ("葡萄牙", "🇵🇹", "EUR", "Europe/Lisbon"),
    "GR": ("希臘", "🇬🇷", "EUR", "Europe/Athens"),
    "IE": ("愛爾蘭", "🇮🇪", "EUR", "Europe/Dublin"),
    "FI": ("芬蘭", "🇫🇮", "EUR", "Europe/Helsinki"),
    "AU-E": ("澳洲東岸（雪梨）", "🇦🇺", "AUD", "Australia/Sydney"),
    "NZ": ("紐西蘭", "🇳🇿", "NZD", "Pacific/Auckland"),
    "CA-E": ("加拿大東岸（多倫多）", "🇨🇦", "CAD", "America/Toronto"),
    "CA-W": ("加拿大西岸（溫哥華）", "🇨🇦", "CAD", "America/Vancouver"),
    "CH": ("瑞士", "🇨🇭", "CHF", "Europe/Zurich"),
}
COMMON_COUNTRIES = 8                # 沒有 LIFF 的按鈕精靈：第一張卡列前 8 個，其餘〔🌏 更多國家〕分頁
MIN_MEMBERS, MAX_MEMBERS = 2, 12
MIN_SPLIT_LIMIT = 4                 # 每筆分攤上限＝人數，但不低於 4（舊行為：1–4 人）
RETENTION_AFTER_TRIP_DAYS = 21      # 保存期限＝回程日＋21 天
RETENTION_NO_DATES_DAYS = 60        # 沒填回程日＝這趟起算日（trip_started_at，沒有就啟用日）＋60 天
DELETE_NOTICE_DAYS = 7              # 預告推播後至少 7 天才刪；還沒預告時顯示的刪除日也至少是今天＋7
# 結算幣別（group_settings.settle_currency）：original（原幣分開）或能當結算幣別的幣別（合併成它；多幣別規格 §5.4；沒有兆豐牌價的不行）
SETTLE_ORIGINAL = "original"
SETTLE_CURRENCIES = (SETTLE_ORIGINAL, *currency.SETTLE_CODES)
SETTLE_DEFAULT = "TWD"


def country_by_name(name: str | None) -> str | None:
    """國家名稱（COUNTRIES 的名稱，例「日本」）→ key；不認得 → None。"""
    name = (name or "").strip()
    return next((c for c, v in COUNTRIES.items() if v[0] == name), None)


def settle_label(value: str | None) -> str:
    """結算幣別的顯示：「原幣分開」／「台幣合併（TWD）」。"""
    if value == SETTLE_ORIGINAL:
        return "原幣分開"
    code = value if currency.can_settle(value) else SETTLE_DEFAULT
    return f"{currency.name(code)}合併（{code}）"


@dataclass(frozen=True)
class GroupConf:
    group_id: str
    exists: bool                    # group_settings 有這一列
    enabled: bool
    country: str | None
    currency: str
    tz: str
    trip_start: date | None
    trip_end: date | None
    expected_members: int
    retention_until: date
    settle_mentions: bool
    co_admins: frozenset[str]
    setup_step: str | None
    enabled_at: str | None
    settle_currency: str = "TWD"    # 「結算」預設：幣別代碼（合併成那個幣別，預設 TWD）／original（原幣分開）
    owner_user_id: str | None = None    # 啟用這個群組的人（群組管理者）；None＝舊群組（擁有者的）
    owner_active: bool = False          # owner 仍有權限（是擁有者，或 hosts 裡仍是 approved）
    suspended_at: str | None = None     # 擁有者暫停的時間（v20）；None＝沒有暫停
    suspend_prev_enabled: int | None = None   # 暫停當下 enabled 的值（0／1）；沒有暫停＝None
    # 到期刪除（v21，settlement-report §5.1）
    trip_started_at: str | None = None        # 這趟的起算時間（UTC）；沒填回程日＝它的當地日期＋60
    delete_extended: bool = False             # 〔延後 14 天〕用過沒
    delete_notice_at: str | None = None       # 預告推播成功的時間（UTC）
    delete_announced_on: date | None = None   # 最近一次公告過的刪除日（當地日期）
    delete_requested_at: str | None = None    # 管理員按了〔確定刪除〕的時間
    delete_last_try_on: date | None = None    # 排程最近一次嘗試的當地日期
    bot_left_at: str | None = None            # bot 已不在群組的時間
    trip_ref: str | None = None               # groups.trip_ref（§5.7a；按鈕／連結帶的旅程記號）
    extra_split: int = 0                      # 啟用中但不在預設名單的人數（virtual-members §5.5；只用來算 max_split）

    @property
    def max_split(self) -> int:
        return split_limit(self.expected_members, self.extra_split)


def split_limit(expected_members: int, extra: int = 0) -> int:
    """每筆分攤上限＝人數設定＋啟用中但不在預設名單的人數（extra），最少 4、最多 12（virtual-members §5.5）。
    加 extra：「全部加小宇」這種明寫的名單會比人數設定多，不能被上限擋。"""
    return max(MIN_SPLIT_LIMIT, min(MAX_MEMBERS, expected_members + extra))


def extra_split(conn: sqlite3.Connection, group_id: str) -> int:
    """啟用中但不在預設名單（只在指定時才算）的人數。"""
    from . import ledger
    return sum(1 for r in ledger.active_roster(conn, group_id) if not r["in_default"])    # 同一次查詢算，不會算出負的


def max_split(conn: sqlite3.Connection, settings: Settings, group_id: str) -> int:
    """「當下資料庫」的每筆分攤上限。記帳／改帳寫入的路都用這個，不用 settings.max_split：那是事件開始時載入的，
    同一個事件裡人數設定或名單變了（改人數後接著改帳、加了人接著記這筆）它還是舊的。"""
    expected = stored_expected(conn, group_id) or settings.base.expected_member_count
    return split_limit(expected, extra_split(conn, group_id))


def stored_expected(conn: sqlite3.Connection, group_id: str) -> int | None:
    """資料庫裡的人數設定；沒設 → None（呼叫端用 .env 的值，同 load()）。"""
    row = conn.execute("SELECT expected_members FROM group_settings WHERE group_id=?", (group_id,)).fetchone()
    return row["expected_members"] if row is not None else None


def _date(value: str | None) -> date | None:
    try:
        return date.fromisoformat(value) if value else None
    except ValueError:
        return None


def load(conn: sqlite3.Connection, group_id: str, settings: Settings) -> GroupConf:
    env = settings.base
    row = conn.execute("SELECT * FROM group_settings WHERE group_id=?", (group_id,)).fetchone()
    trip_ref = current_trip_ref(conn, group_id)
    if row is None:
        return GroupConf(group_id, False, False, None, env.default_currency, env.tz_display, None, None,
                         env.expected_member_count, env.image_retention_until, env.settle_mentions,
                         frozenset(), None, None, SETTLE_DEFAULT, trip_ref=trip_ref,
                         extra_split=extra_split(conn, group_id))
    try:
        co = frozenset(u for u in json.loads(row["co_admin_user_ids"] or "[]") if isinstance(u, str))
    except ValueError:
        co = frozenset()
    owner = row["owner_user_id"] or None
    owner_active = bool(owner) and (owner in env.admin_user_ids or conn.execute(
        "SELECT 1 FROM hosts WHERE line_user_id=? AND status='approved'", (owner,)).fetchone() is not None)
    return GroupConf(
        group_id=group_id, exists=True, enabled=bool(row["enabled"]), country=row["country"],
        currency=row["currency"] or env.default_currency, tz=row["tz"] or env.tz_display,
        trip_start=_date(row["trip_start"]), trip_end=_date(row["trip_end"]),
        expected_members=row["expected_members"] or env.expected_member_count,
        retention_until=_date(row["retention_until"]) or env.image_retention_until,
        settle_mentions=env.settle_mentions if row["settle_mentions"] is None else bool(row["settle_mentions"]),
        co_admins=co, setup_step=row["setup_step"], enabled_at=row["enabled_at"],
        settle_currency=row["settle_currency"] if row["settle_currency"] in SETTLE_CURRENCIES else SETTLE_DEFAULT,
        owner_user_id=owner, owner_active=owner_active,
        suspended_at=row["suspended_at"], suspend_prev_enabled=row["suspend_prev_enabled"],
        trip_started_at=row["trip_started_at"], delete_extended=bool(row["delete_extended"]),
        delete_notice_at=row["delete_notice_at"], delete_announced_on=_date(row["delete_announced_on"]),
        delete_requested_at=row["delete_requested_at"], delete_last_try_on=_date(row["delete_last_try_on"]),
        bot_left_at=row["bot_left_at"], trip_ref=trip_ref, extra_split=extra_split(conn, group_id))


def apply(settings: Settings, conf: GroupConf) -> Settings:
    env = settings.base
    return dataclasses.replace(
        env, default_currency=conf.currency, tz_display=conf.tz, expected_member_count=conf.expected_members,
        image_retention_until=conf.retention_until, settle_mentions=conf.settle_mentions,
        max_split=conf.max_split, co_admin_user_ids=conf.co_admins, settle_currency=conf.settle_currency,
        group_owner_user_id=(conf.owner_user_id or "") if conf.owner_active else "",
        group=conf, env_base=env)


def for_group(db: Database, settings: Settings, group_id: str) -> Settings:
    """這個群組的有效設定（每個事件讀一次；SQLite 讀很快，不另外快取）。"""
    with db.read() as conn:
        return apply(settings, load(conn, group_id, settings))


def is_enabled(conn: sqlite3.Connection, group_id: str | None) -> bool:
    if not group_id:
        return False
    row = conn.execute("SELECT enabled FROM group_settings WHERE group_id=?", (group_id,)).fetchone()
    return bool(row and row["enabled"])


def enabled_in(db: Database, group_id: str | None) -> bool:
    with db.read() as conn:
        return is_enabled(conn, group_id)


def _country_of(currency: str, tz_name: str) -> str | None:
    for code, (_, _, cur, tz_) in COUNTRIES.items():
        if cur == currency and tz_ == tz_name:
            return code
    return None


def bootstrap(db: Database, settings: Settings) -> int:
    """ALLOWED_GROUP_IDS → 已啟用（用目前 .env 的值）；已存在的設定一律不動。回傳新增幾個群組。冪等。"""
    env = settings.base
    if not env.allowed_group_ids:
        return 0
    now = utc_iso()
    added = 0
    with db.write() as conn:
        for gid in sorted(env.allowed_group_ids):
            ensure_group(conn, gid, now)
            added += conn.execute(
                "INSERT OR IGNORE INTO group_settings (group_id, enabled, country, currency, tz, expected_members, "
                "retention_until, settle_mentions, setup_step, enabled_at, trip_started_at, updated_at) "
                "VALUES (?, 1, ?, ?, ?, ?, ?, ?, 'done', ?, ?, ?)",
                (gid, _country_of(env.default_currency, env.tz_display), env.default_currency, env.tz_display,
                 env.expected_member_count, env.image_retention_until.isoformat(), int(env.settle_mentions),
                 now, now, now)).rowcount
    return added


# ---- 旅程記號（groups.trip_ref，settlement-report §5.7a）----

STALE_BUTTON = "這個按鈕已經停用了。打「@我 選單」看現在能做的事"     # 舊按鈕（含上一趟的）共用提示
LEGACY_TRIP_REF = "legacy"          # v21 以前就有的群組；沒帶記號的舊卡只在這種群組有效


def new_trip_ref() -> str:
    """隨機 6 碼（小寫十六進位，不會撞到 'legacy'）。"""
    return secrets.token_hex(3)


def trip_ref_ok(stored: str | None, given: str | None) -> bool:
    """按鈕／連結帶的記號（given）跟群組目前的（stored）對不對得上。
    stored 是 NULL → 一律不符（不當 legacy）；given 沒帶 → 只有 legacy 群組算符（上線前的舊卡）；
    任何怪輸入（非字串、超長、非 ASCII）→ 不符，不丟例外。"""
    if not isinstance(stored, str) or not stored:
        return False
    if given is None or given == "":
        return stored == LEGACY_TRIP_REF
    if not isinstance(given, str) or len(given) > 32:
        return False
    try:
        return secrets.compare_digest(stored.encode(), given.encode())     # bytes：非 ASCII 也不丟例外
    except UnicodeEncodeError:          # 落單的 surrogate（例 "\ud800"）
        return False


def current_trip_ref(conn: sqlite3.Connection, group_id: str | None) -> str | None:
    """群組目前的旅程記號；沒有 groups 列 → None（一律不符）。"""
    if not group_id:
        return None
    row = conn.execute("SELECT trip_ref FROM groups WHERE group_id=?", (group_id,)).fetchone()
    return row[0] if row is not None else None


def trip_ref_of(settings) -> str | None:
    """已套群組設定的 Settings → 按鈕／連結要帶的旅程記號；沒套群組設定 → None（不帶 tr）。
    legacy 群組也不帶（沒帶 tr 在 legacy 群組本來就有效；按鈕格式跟上線前一樣）。"""
    tr = getattr(getattr(settings, "group", None), "trip_ref", None)
    return None if tr == LEGACY_TRIP_REF else tr


def trip_matches(conn: sqlite3.Connection, group_id: str | None, given: str | None) -> bool:
    """按鈕／連結帶的記號跟群組「現在」的記號對得上（在呼叫端的交易裡讀，結束這趟之後立刻失效）。"""
    return trip_ref_ok(current_trip_ref(conn, group_id), given)


def ensure_group(conn: sqlite3.Connection, group_id: str, now: str | None = None) -> None:
    """groups 列不在就建（帶新的 trip_ref）；已經在就不動。所有建 groups 列的地方都走這裡。"""
    conn.execute("INSERT OR IGNORE INTO groups (group_id, created_at, trip_ref) VALUES (?, ?, ?)",
                 (group_id, now or utc_iso(), new_trip_ref()))


# ---- 寫入（呼叫端持有交易）----

def ensure_row(conn: sqlite3.Connection, group_id: str) -> None:
    now = utc_iso()
    ensure_group(conn, group_id, now)
    conn.execute("INSERT OR IGNORE INTO group_settings (group_id, enabled, updated_at) VALUES (?, 0, ?)",
                 (group_id, now))


_FIELDS = {"enabled", "country", "currency", "tz", "trip_start", "trip_end", "expected_members", "retention_until",
           "settle_mentions", "co_admin_user_ids", "setup_step", "enabled_at", "settle_currency", "owner_user_id",
           "suspended_at", "suspend_prev_enabled", "trip_started_at", "delete_extended", "delete_notice_at",
           "delete_announced_on", "delete_requested_at", "delete_last_try_on", "bot_left_at"}


def update(conn: sqlite3.Connection, group_id: str, **values) -> None:
    assert values and set(values) <= _FIELDS
    ensure_row(conn, group_id)
    sets = ", ".join(f"{k}=?" for k in values)        # 欄位名來自固定白名單
    conn.execute(f"UPDATE group_settings SET {sets}, updated_at=? WHERE group_id=?",
                 (*values.values(), utc_iso(), group_id))


def local_day(iso: str | None, tzinfo) -> date | None:
    """UTC 時間字串 → 當地日期；None 或壞掉 → None。"""
    if iso:
        try:
            return datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(tzinfo).date()
        except ValueError:
            pass
    return None


def enabled_on(conf: GroupConf, tzinfo, fallback: date) -> date:
    """啟用日（群組當地日期）；沒紀錄 → fallback。"""
    return local_day(conf.enabled_at, tzinfo) or fallback


def trip_started_on(conf: GroupConf, tzinfo, fallback: date) -> date:
    """這趟的起算日（群組當地日期）：trip_started_at → 沒有就啟用日 → 都沒有就 fallback。
    「沒填回程日＝起算日＋60」一律用它（settlement-report §5.1）。"""
    return local_day(conf.trip_started_at, tzinfo) or enabled_on(conf, tzinfo, fallback)


def retention_for(trip_end: date | None, start_day: date) -> date:
    if trip_end is not None:
        return trip_end + timedelta(days=RETENTION_AFTER_TRIP_DAYS)
    return start_day + timedelta(days=RETENTION_NO_DATES_DAYS)


# ---- 刪除日（settlement-report §5.1：唯一算法，排程、提醒、預告卡都看這裡）----

def delete_on(conf: GroupConf) -> date:
    """實際刪除日（群組當地日期）＝max(保存期限, 預告推播當地日＋7, 公告過的刪除日)。
    ⇒ 永遠不會比公告過的日期早；改回程日、停用再啟用都只能讓它變晚。"""
    days = [conf.retention_until]
    if (notice := local_day(conf.delete_notice_at, zone(conf))) is not None:
        days.append(notice + timedelta(days=DELETE_NOTICE_DAYS))
    if conf.delete_announced_on is not None:
        days.append(conf.delete_announced_on)
    return max(days)


def shown_delete_on(conf: GroupConf, today: date) -> date:
    """對使用者顯示的刪除日：還沒預告＝max(實際刪除日, 今天＋7)（不印過去的日期）；已預告＝實際刪除日。
    today：群組當地的今天。"""
    day = delete_on(conf)
    if conf.delete_notice_at is None:
        return max(day, today + timedelta(days=DELETE_NOTICE_DAYS))
    return day


def zone(conf: GroupConf):
    """群組時區；名稱壞掉 → Asia/Taipei（同 setup._tz）。"""
    try:
        return ZoneInfo(conf.tz)
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("Asia/Taipei")
