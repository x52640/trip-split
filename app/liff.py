"""M4c LIFF 記帳表單：連結簽章、固定格式訊息（格式化／解析）、表單資料、ID token 驗證。

流程：群組裡 @我 記帳 → 卡片按鈕開 https://liff.line.me/{LIFF_ID}?t=<token>
→ 表單 POST /liff/api/form 取得成員名單（唯讀）→ 送出時 liff.sendMessages 以使用者名義發
「📝 記帳：晚餐 1200 TWD｜付：Remus｜分：全部｜日期：2026-12-08」
→ 機器人不需 @ 就認得這個格式，照一般文字記帳寫入（身分來自 webhook 簽章）。

記帳卡〔✏️ 修改〕：同一個表單多帶 e=編號 → API 回 edit 預填 → 送出「✏️ 修改 #12：…｜分：…（或 不變）｜日期：…」
→ 機器人免 @ 辨識，走打字「改 #N」同一套權限與 ledger.update_expense（commands/liff_form.liff_edit）。

格式只有這裡一份（Python）；app/static/liff/add.js 的 buildMessage／buildEdit 必須產生完全相同的字串（有測試比對）。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import time
from dataclasses import dataclass
from datetime import datetime

import httpx

from . import currency, ledger
from .config import Settings

PREFIX = "📝 記帳："
EDIT_PREFIX = "✏️ 修改 #"                         # 記帳卡〔✏️ 修改〕開的表單送出「✏️ 修改 #12：…」
KEEP = "不變"                                     # 修改訊息的「分：不變」＝保留原本的分攤（自訂分攤的帳）
OPEN_WORDS = {"記帳", "add", "記一筆", "填表", "填單", "表單"}     # @我 ＋這些字（沒有金額）→ 表單卡片
SPLIT_WORD = "分帳"                               # @我 分帳 → 填表記帳／看結算 二選一
LEDGER_WORDS = {"帳本", "網頁帳本"}                 # @我 ＋這些字 → 網頁帳本（M5）卡片
ALL = "全部"
TOKEN_TTL_SEC = 30 * 86400
DEFAULT_DESCRIPTION = "未填名目"
MAX_DESCRIPTION = 40                              # 同文字記帳的描述上限
BAD_TEXT = re.compile(r"[｜：、\r\n]")             # 名字／名目裡不能有的字（會破壞格式）
VERIFY_URL = "https://api.line.me/oauth2/v2.1/verify"

_BODY = (r"(?:(?P<desc>[^｜\r\n]+?) )?(?P<amount>\d+(?:\.\d+)?) (?P<cur>[A-Z]{3})"
         r"｜付：(?P<payer>[^｜\r\n]+)｜分：(?P<split>[^｜\r\n]+)｜日期：(?P<date>\d{4}-\d{2}-\d{2})$")
_MESSAGE = re.compile(r"^📝 記帳：" + _BODY)
TRIP_WORD = "｜旅程碼 "                            # 修改訊息尾端的旅程記號（§5.7a；舊表單沒帶）
_TRIP = r"(?:｜旅程碼 (?P<tr>[0-9a-z]{1,16}))?"
_EDIT_MESSAGE = re.compile(r"^✏️ 修改 #(?P<seq>\d{1,9})：" + _BODY.removesuffix("$") + _TRIP + "$")


class FormatError(ValueError):
    """訊息格式不對（訊息文字可直接回給使用者）。"""


@dataclass(frozen=True)
class FormEntry:
    amount: str                     # 照打的十進位字串（無千分位）
    currency: str
    payer: str
    splitters: tuple[str, ...] | None   # None＝全部
    date: str                       # YYYY-MM-DD
    description: str = ""


@dataclass(frozen=True)
class EditEntry:
    """「✏️ 修改 #N：…」＝這筆帳改成表單上的樣子。keep_split＝「分：不變」（保留原本的分攤，例如自訂分攤）。"""
    seq: int
    entry: FormEntry                # entry.splitters 在 keep_split 時是 None（沒有意義）
    keep_split: bool = False
    tr: str | None = None           # 旅程碼（開表單時群組的 trip_ref）；None＝舊表單沒帶（只在 legacy 群組有效）


def is_form_message(text: str) -> bool:
    return isinstance(text, str) and text.startswith(PREFIX)


def is_edit_message(text: str) -> bool:
    return isinstance(text, str) and text.startswith(EDIT_PREFIX)


def _body(e: FormEntry, keep_split: bool = False) -> str:
    names = [e.payer, *(() if keep_split else (e.splitters or ()))]
    if any(not n or BAD_TEXT.search(n) for n in names):
        raise FormatError("成員名字含有 ｜ ： 、 或換行，不能用表單記帳")
    if not keep_split and e.splitters is not None and not e.splitters:
        raise FormatError("至少要有一位分攤者")
    desc = " ".join(e.description.split())
    if BAD_TEXT.search(desc) or len(desc) > MAX_DESCRIPTION:
        raise FormatError(f"名目不能有 ｜ ： 、，最多 {MAX_DESCRIPTION} 字")
    split = KEEP if keep_split else ALL if e.splitters is None else "、".join(e.splitters)
    head = f"{desc} " if desc else ""
    return f"{head}{e.amount} {e.currency}｜付：{e.payer}｜分：{split}｜日期：{e.date}"


def format_message(e: FormEntry) -> str:
    return PREFIX + _body(e)


def format_edit(e: EditEntry) -> str:
    if e.tr is not None and not re.fullmatch(r"[0-9a-z]{1,16}", e.tr):
        raise FormatError("旅程碼不對，請重新按〔✏️ 修改〕")
    return f"{EDIT_PREFIX}{e.seq}：" + _body(e.entry, e.keep_split) + (TRIP_WORD + e.tr if e.tr else "")


def _entry(m: re.Match, keep_ok: bool = False) -> tuple[FormEntry, bool]:
    split = m["split"].strip()
    keep = keep_ok and split == KEEP
    splitters = None if split == ALL or keep else tuple(n.strip() for n in split.split("、"))
    if splitters is not None and any(not n for n in splitters):
        raise FormatError("分攤者名單格式不對，請重新填表")
    desc = (m["desc"] or "").strip()
    if len(desc) > MAX_DESCRIPTION:
        raise FormatError(f"名目最多 {MAX_DESCRIPTION} 字")
    return FormEntry(m["amount"], m["cur"], m["payer"].strip(), splitters, m["date"], desc), keep


def parse_message(text: str) -> FormEntry:
    m = _MESSAGE.match(text.strip())
    if not m:
        raise FormatError("表單訊息格式不對（請不要手動修改送出的文字），請重新填表")
    return _entry(m)[0]


def edit_seq(text: str) -> int | None:
    """修改訊息裡的編號（格式壞了也盡量讀出來，讓錯誤卡的〔重新填表〕能開回同一筆）。"""
    m = re.match(r"^✏️ 修改 #(\d{1,9})", text.strip()) if isinstance(text, str) else None
    return int(m[1]) if m else None


def parse_edit(text: str) -> EditEntry:
    m = _EDIT_MESSAGE.match(text.strip())
    if not m:
        raise FormatError("修改訊息格式不對（請不要手動修改送出的文字），請重新按〔✏️ 修改〕")
    entry, keep = _entry(m, keep_ok=True)
    return EditEntry(int(m["seq"]), entry, keep, m["tr"])


# ---- 加入網頁（2026-12-16）：「🙋 加入：Remus｜別名：R、林林」（沒別名就不帶「｜別名：」段）----
# app/static/liff/join.js 的 buildJoin 必須產生完全相同的字串（tests/test_liff_join.py 用 node 比對）。

JOIN_PREFIX = "🙋 加入："
JOIN_ALIAS = "｜別名："
_JOIN_MESSAGE = re.compile(r"^🙋 加入：(?P<name>[^｜\r\n]+?)(?:｜別名：(?P<aliases>[^｜\r\n]+))?$")


@dataclass(frozen=True)
class JoinEntry:
    name: str
    aliases: tuple[str, ...] = ()


def is_join_message(text: str) -> bool:
    return isinstance(text, str) and text.startswith(JOIN_PREFIX)


def format_join(e: JoinEntry) -> str:
    name = e.name.strip()
    aliases = [a.strip() for a in e.aliases if a.strip()]
    if not name:
        raise FormatError("請填名字")
    if any(BAD_TEXT.search(n) for n in [name, *aliases]):
        raise FormatError("名字和別名不能有 ｜ ： 、 或換行")
    return JOIN_PREFIX + name + (JOIN_ALIAS + "、".join(aliases) if aliases else "")


def parse_join(text: str) -> JoinEntry:
    m = _JOIN_MESSAGE.match(text.strip())
    if not m or not m["name"].strip():
        raise FormatError("加入訊息格式不對（請不要手動修改送出的文字）")
    aliases = tuple(a.strip() for a in (m["aliases"] or "").split("、")) if m["aliases"] else ()
    if any(not a for a in aliases):
        raise FormatError("別名格式不對（請不要手動修改送出的文字）")
    return JoinEntry(m["name"].strip(), aliases)


# ---- 設定網頁（2026-12-16）：「⚙️ 設定：國家 馬來西亞｜出發 2027-01-10｜回程 2027-01-18｜人數 4｜結算 TWD｜群組碼 K7Q2」----
# 結算＝結算幣別（多幣別 §5.4）：幣別代碼或「原幣分開」；舊網頁不帶這段（不動）。
# 日期沒定寫「未定」。第一次設定帶全部欄位；之後修改只帶跟開頁時不同的欄位（國家／日期〔出發＋回程一起〕／人數，
# 至少一段），沒帶的機器人不動（兩位管理員同時開表單，舊的那份不會蓋掉別人剛改的欄位）。
# 群組碼＝群組 id 的 HMAC 取 4 碼（group_code）：機器人比對 webhook 的群組，貼錯群組不會套用。
# app/static/liff/setup.js 的 buildSetup 必須產生完全相同的字串（tests/test_liff_setup.py 比對）。

SETUP_PREFIX = "⚙️ 設定："
UNDECIDED = "未定"
SETUP_CODE = "群組碼 "
_SETUP_MESSAGE = re.compile(r"^⚙️ 設定：(?:國家 (?P<country>[^｜\r\n]+)｜)?"
                            r"(?:出發 (?P<start>\d{4}-\d{2}-\d{2}|未定)｜回程 (?P<end>\d{4}-\d{2}-\d{2}|未定)｜)?"
                            r"(?:人數 (?P<members>\d{1,2})｜)?(?:結算 (?P<settle>原幣分開|[A-Z]{3})｜)?"
                            r"群組碼 (?P<code>[A-Z2-7]{4})$")
SETUP_SETTLE_ORIGINAL = "原幣分開"      # 設定訊息裡的 original


@dataclass(frozen=True)
class SetupEntry:
    code: str                       # 群組碼（group_code）
    country: str | None = None      # 國家名稱（group_conf.COUNTRIES 的名稱，例「馬來西亞」）；None＝沒帶（不動）
    start: str | None = None        # YYYY-MM-DD；dates=True 時 None＝未定
    end: str | None = None
    members: int | None = None      # None＝沒帶（不動）
    dates: bool = False             # 有沒有帶日期段（出發＋回程一起）
    settle: str | None = None       # 結算幣別：幣別代碼或 "original"；None＝沒帶（不動）

    @property
    def complete(self) -> bool:
        return self.country is not None and self.dates and self.members is not None


def is_setup_message(text: str) -> bool:
    return isinstance(text, str) and text.startswith(SETUP_PREFIX)


def _iso_or_none(value: str | None) -> str | None:
    if value is None:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%d").date().isoformat() if len(value) == 10 else None
    except ValueError:
        return None


def format_setup(e: SetupEntry) -> str:
    parts = []
    if e.country is not None:
        country = e.country.strip()
        if not country or BAD_TEXT.search(country):
            raise FormatError("請選國家")
        parts.append(f"國家 {country}")
    if e.dates:
        for d in (e.start, e.end):
            if d is not None and _iso_or_none(d) != d:
                raise FormatError("日期格式不對")
        parts += [f"出發 {e.start or UNDECIDED}", f"回程 {e.end or UNDECIDED}"]
    if e.members is not None:
        if isinstance(e.members, bool) or not isinstance(e.members, int) or not 0 < e.members < 100:
            raise FormatError("人數不對")
        parts.append(f"人數 {e.members}")
    if e.settle is not None:
        if e.settle != "original" and not re.fullmatch(r"[A-Z]{3}", e.settle):
            raise FormatError("結算幣別不對")
        parts.append(f"結算 {SETUP_SETTLE_ORIGINAL if e.settle == 'original' else e.settle}")
    if not parts:
        raise FormatError("設定沒有變動")
    if not re.fullmatch(r"[A-Z2-7]{4}", e.code or ""):
        raise FormatError("群組碼不對，請回群組重新開啟")
    return SETUP_PREFIX + "｜".join([*parts, SETUP_CODE + e.code])


def parse_setup(text: str) -> SetupEntry:
    m = _SETUP_MESSAGE.match(text.strip()) if isinstance(text, str) else None
    if not m or (m["country"] is None and m["start"] is None and m["members"] is None and m["settle"] is None) \
            or (m["country"] is not None and not m["country"].strip()):
        raise FormatError("設定訊息格式不對（請不要手動修改送出的文字）")
    start, end = (None if m[k] in (None, UNDECIDED) else m[k] for k in ("start", "end"))
    if any(d is not None and _iso_or_none(d) != d for d in (start, end)):
        raise FormatError("日期不對（請不要手動修改送出的文字）")
    settle = "original" if m["settle"] == SETUP_SETTLE_ORIGINAL else m["settle"]
    return SetupEntry(m["code"], m["country"].strip() if m["country"] else None, start, end,
                      int(m["members"]) if m["members"] else None, m["start"] is not None, settle)


def group_code(settings: Settings, group_id: str) -> str:
    """設定訊息尾端的群組碼：群組 id 的 HMAC（專用 key）→ base32 前 4 碼。只防貼錯群組，不是密碼。"""
    sig = hmac.new(_key(settings, "setup_code"), group_id.encode(), hashlib.sha256).digest()
    return base64.b32encode(sig).decode()[:4]


# ---- 連結 token：base64url(groupId | 到期 | HMAC) ----
# purpose：form＝記帳表單（M4c）、ledger＝網頁帳本（M5）、invite＝群組管理者邀請連結（subject 是邀請 nonce，
# 不是 groupId；hosts.py）、join＝加入網頁、setup＝設定網頁（2026-12-16）、report＝報告下載連結（settlement-report
# §5.6，subject＝groupId:trip_ref，見 make_trip_token）；金鑰不同，互相打不開。
# setup_code 不是 token：設定訊息的群組碼（group_code）。admin_group 也不是 token：後台的群組代號（hosts.group_ref）。
_PURPOSES = {"form": b"liff-link-v1", "ledger": b"liff-ledger-v1", "invite": b"liff-host-invite-v1",
             "join": b"liff-join-v1", "setup": b"liff-setup-v1", "report": b"liff-report-v1",
             "setup_code": b"liff-setup-group-code-v1", "admin_group": b"admin-group-ref-v1"}


def _key(settings: Settings, purpose: str = "form") -> bytes:
    return hmac.new(settings.line_channel_secret.encode(), _PURPOSES[purpose], hashlib.sha256).digest()


def sign_token(settings: Settings, subject: str, exp: int, purpose: str = "form") -> str:
    """固定到期時間（unix 秒）的連結 token；同樣的 subject＋exp 每次算出一樣的字串（後台可重新顯示邀請連結）。"""
    payload = f"{subject}|{int(exp)}".encode()
    sig = hmac.new(_key(settings, purpose), payload, hashlib.sha256).digest()
    return base64.urlsafe_b64encode(payload + b"|" + sig).decode().rstrip("=")


def make_token(settings: Settings, group_id: str, now: float | None = None, purpose: str = "form") -> str:
    exp = int((now if now is not None else time.time()) + TOKEN_TTL_SEC)
    return sign_token(settings, group_id, exp, purpose)


def check_token(settings: Settings, token: str, now: float | None = None, purpose: str = "form") -> str | None:
    """回傳 groupId；簽章錯、過期 → None。群組是否仍啟用由呼叫端查 group_settings（main.liff_form）。"""
    if not isinstance(token, str) or not 10 <= len(token) <= 300:
        return None
    try:
        raw = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
        gid_b, exp_b, sig = raw.split(b"|", 2)
        gid, exp = gid_b.decode(), int(exp_b)
    except (ValueError, UnicodeDecodeError):
        return None
    good = hmac.new(_key(settings, purpose), gid_b + b"|" + exp_b, hashlib.sha256).digest()
    if not hmac.compare_digest(good, sig):
        return None
    if exp < (now if now is not None else time.time()):
        return None
    return gid


# ---- 帶旅程記號的簽章（settlement-report §5.7a）：subject＝groupId:trip_ref ----
# 結束這趟或整群刪除重建後群組換了記號，舊連結就拿不到新旅程的資料。驗簽之後呼叫端要在讀資料的交易裡用
# group_conf.trip_matches(conn, gid, tr) 比對群組「現在」的記號，不符一律 404。第 4 批的報告連結直接用。

def make_trip_token(settings: Settings, group_id: str, trip_ref: str, ttl_sec: int, purpose: str,
                    now: float | None = None) -> str:
    if not trip_ref or ":" in group_id or "|" in trip_ref or ":" in trip_ref:
        raise ValueError("bad trip token subject")
    exp = int((now if now is not None else time.time()) + ttl_sec)
    return sign_token(settings, f"{group_id}:{trip_ref}", exp, purpose)


def check_trip_token(settings: Settings, token: str, purpose: str, now: float | None = None
                     ) -> tuple[str, str] | None:
    """(groupId, trip_ref)；簽章錯、過期、格式不對 → None。記號跟群組現在的對不對得上由呼叫端查。"""
    subject = check_token(settings, token, now, purpose)
    if subject is None or subject.count(":") != 1:
        return None
    gid, tr = subject.split(":")
    return (gid, tr) if gid and tr else None


def group_ok(settings: Settings, group_id: str) -> bool:
    """settings 已套群組設定 → 看該群組是否啟用；沒套（直接用 .env）→ ALLOWED_GROUP_IDS。"""
    conf = settings.group
    if conf is not None:
        return conf.group_id == group_id and conf.enabled
    return group_id in settings.allowed_group_ids


def form_url(settings: Settings, group_id: str) -> str | None:
    if not settings.liff_enabled or not group_ok(settings, group_id):
        return None
    return f"https://liff.line.me/{settings.liff_id}?t={make_token(settings, group_id)}"


def edit_url(settings: Settings, group_id: str, seq: int) -> str | None:
    """記帳卡〔✏️ 修改〕：同一個表單 LIFF，多帶 e=編號 → 表單預填這筆帳、送出「✏️ 修改 #N：…」。
    連結 token 跟記帳表單一樣 30 天有效；過期後表單頁提示打「@我 改 #N」拿新的按鈕。"""
    url = form_url(settings, group_id)
    if not url:
        return None
    from .group_conf import trip_ref_of
    tr = trip_ref_of(settings)                         # 旅程記號（§5.7a）：開表單、送出時比對；legacy 群組不帶
    return f"{url}&e={int(seq)}" + (f"&tr={tr}" if tr else "")


def join_url(settings: Settings, group_id: str) -> str | None:
    """〔🙋 我要加入記帳〕的加入網頁（2026-12-16）：記帳表單同一個 LIFF app 的子路徑 /join → /liff/add/join。
    token purpose＝join（跟表單連結互相打不開）。沒設定 LIFF 或群組沒啟用 → None（照舊 postback 一鍵加入）。"""
    if not settings.liff_enabled or not group_ok(settings, group_id):
        return None
    return f"https://liff.line.me/{settings.liff_id}/join?t={make_token(settings, group_id, purpose='join')}"


def setup_url(settings: Settings, group_id: str) -> str | None:
    """〔⚙️ 開始設定〕／〔⚙️ 修改設定〕的設定網頁（2026-12-16）：同一個 LIFF app 的子路徑 /setup → /liff/add/setup。
    token purpose＝setup。沒設定 LIFF → None（照舊精靈按鈕）。
    不看 group_ok：剛按〔✅ 啟用記帳〕的那個交易裡 settings 還是「未啟用」；呼叫端只在已啟用時給，開頁 API 再查一次。"""
    if not settings.liff_enabled or not group_id:
        return None
    return f"https://liff.line.me/{settings.liff_id}/setup?t={make_token(settings, group_id, purpose='setup')}"


def ledger_url(settings: Settings, group_id: str) -> str | None:
    """網頁帳本（M5）的 LIFF 連結；沒設定 LIFF_LEDGER_ID 或群組沒啟用 → None。"""
    if not settings.ledger_enabled or not group_ok(settings, group_id):
        return None
    return f"https://liff.line.me/{settings.liff_ledger_id}?t={make_token(settings, group_id, purpose='ledger')}"


def report_url(settings: Settings, group_id: str) -> str | None:
    """〔⬇️ 下載報告〕：開網頁帳本 LIFF 帶 a=report（settlement-report §5.6）。未啟用（停用／暫停／撤銷）但啟用過的
    群組也給（Q15：帳本頁只顯示下載按鈕）；沒設定網頁帳本、沒套群組設定、從沒啟用過 → None。"""
    conf = settings.group
    if not settings.ledger_enabled or conf is None or conf.group_id != group_id \
            or not (conf.enabled or conf.enabled_at):
        return None
    return (f"https://liff.line.me/{settings.liff_ledger_id}"
            f"?t={make_token(settings, group_id, purpose='ledger')}&a=report")


# ---- 表單資料（唯讀；不回傳 LINE userId）----

def form_data(db, settings: Settings, group_id: str, user_id: str) -> dict | None:
    """user_id 必須是該群組已登記、啟用的成員；否則 None。"""
    from .context import tz
    with db.read() as conn:
        rows = ledger.active_roster(conn, group_id)
        ready = ledger.roster_ready(conn, group_id)
        used = ledger.used_currencies(conn, group_id)
    me = next((r for r in rows if r["line_user_id"] == user_id), None)
    if me is None:
        return None
    return {
        "members": [{"id": r["member_id"], "name": ledger.label(r)} for r in rows],
        "me": me["member_id"],
        "currencies": form_currencies(settings, used),
        "currencyNames": {c: currency.name(c) for c in currency.CODES},
        "defaultCurrency": settings.default_currency,
        "today": datetime.now(tz(settings)).date().isoformat(),
        "rosterReady": bool(ready),
        "maxSplit": settings.max_split,
        "maxDescription": MAX_DESCRIPTION,
    }


def form_currencies(settings: Settings, used: list[str]) -> list[str]:
    """記帳表單的幣別下拉（§5.8）：群組預設幣別、結算幣別（原幣分開不算）、這個群組用過的幣別置頂，
    其餘依中文名排序。"""
    top = [settings.default_currency]
    if currency.is_supported(settings.settle_currency):
        top.append(settings.settle_currency)
    top = list(dict.fromkeys(c for c in [*top, *used] if currency.is_supported(c)))
    rest = sorted((c for c in currency.CODES if c not in top), key=lambda c: (currency.name(c), c))
    return top + rest


def clean_description(text: str | None) -> str:
    """名目放進表單／訊息前的樣子：去掉會破壞格式的字、空白收成一格、最多 MAX_DESCRIPTION 字。"""
    return " ".join(BAD_TEXT.sub(" ", text or "").split())[:MAX_DESCRIPTION]


REPAY_NO_FORM = "#{seq} 是還款，表單不能改。請長按那張卡片回覆，打 金額 350 或 收款人 Remus"


def edit_data(db, settings: Settings, group_id: str, user_id: str, seq: int, trip: str | None = None
              ) -> dict | str | None:
    """〔✏️ 修改〕預填用：只回這一筆要的欄位（不含 userId）；不能改 → 錯誤訊息字串；
    連結的旅程記號（trip）跟群組現在的不符 → None（§5.7a）。回傳的 tr＝群組現在的記號，送出時帶回來再比對一次。
    權限先在這裡講清楚（建立者或管理員），送出時 webhook 那邊還會照舊再檢查一次。"""
    from . import group_conf
    with db.snapshot() as conn:     # 旅程記號與帳在同一個讀取交易：中間結束這趟又記新帳，舊連結也讀不到新帳
        current = group_conf.current_trip_ref(conn, group_id)
        if not group_conf.trip_ref_ok(current, trip):
            return None
        exp = ledger.expense_by_seq(conn, group_id, seq)
        if exp is None:
            return f"找不到 #{seq}"
        if exp["status"] != "active":
            return f"#{seq} 已刪除，不能修改"
        if exp["kind"] == "repayment":
            return REPAY_NO_FORM.format(seq=seq)
        if exp["created_by"] != user_id and not settings.is_admin(user_id):
            return f"只有建立者或管理員可以修改 #{seq}"
        v = ledger.expense_view(conn, group_id, seq)
        ids = [r["member_id"] for r in conn.execute(
            "SELECT member_id FROM expense_shares WHERE expense_id=? ORDER BY member_id", (exp["expense_id"],))]
        active = {r["member_id"]: ledger.label(r) for r in ledger.active_roster(conn, group_id)}
        names = ledger.all_names(conn, group_id)
    gone = [names.get(m, f"成員{m}") for m in ids if m not in active]
    note = None
    if v["custom"]:
        note = f"這筆是自訂分攤（{v['split_note']}），表單只改金額、名目、付款人、日期，分法保留原樣"
    elif gone:
        note = f"分攤者有已停用的成員（{'、'.join(gone)}），表單不能改分攤，其他欄位照常改"
    return {
        "seq": seq,
        "description": clean_description(exp["description"]),
        "merchant": exp["merchant"] or "",
        "amount": ledger.format_minor(exp["amount_minor"]),
        "currency": exp["currency"],
        "payer": {"id": exp["payer_member_id"], "name": v["payer"]},
        "splitters": ids,
        "splitLocked": note is not None,
        "splitNote": note,
        "date": exp["occurred_on"],
        "needsReview": bool(exp["needs_review"]),
        "tr": current,
    }


class VerifyError(Exception):
    pass


class LineIdTokenVerifier:
    """POST https://api.line.me/oauth2/v2.1/verify（id_token, client_id）→ userId（sub）。
    identity() 另回顯示名稱（群組管理者邀請頁用；沒有 profile scope 就是空字串）。"""

    def __init__(self, channel_id: str, transport: httpx.AsyncBaseTransport | None = None):
        self.channel_id = channel_id
        self._client = httpx.AsyncClient(timeout=8, transport=transport)

    async def __call__(self, id_token: str) -> str:
        return (await self.identity(id_token))[0]

    async def identity(self, id_token: str) -> tuple[str, str]:
        """(userId, 顯示名稱)；名稱只有 LIFF app 有勾 profile scope 時 ID token 才有，沒有就空字串。"""
        try:
            r = await self._client.post(VERIFY_URL, data={"id_token": id_token, "client_id": self.channel_id})
        except httpx.HTTPError as exc:
            raise VerifyError("network") from exc
        if r.status_code != 200:
            raise VerifyError(f"status {r.status_code}")
        try:
            body = r.json()
        except ValueError as exc:
            raise VerifyError("json") from exc
        sub = body.get("sub") if isinstance(body, dict) else None
        if not isinstance(sub, str) or not sub or str(body.get("aud")) != self.channel_id:
            raise VerifyError("claims")
        name = body.get("name")
        return sub, " ".join(name.split())[:40] if isinstance(name, str) else ""

    async def aclose(self) -> None:
        await self._client.aclose()


async def identity(verifier, id_token: str) -> tuple[str, str]:
    """驗 ID token → (userId, 顯示名稱)。測試注入的驗證器只回 userId 也可以（名稱空字串）。"""
    ident = getattr(verifier, "identity", None)
    if ident is not None:
        return await ident(id_token)
    return await verifier(id_token), ""
