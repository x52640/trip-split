"""最終報告（settlement-report §5.6）：離線可開的單一檔案 HTML＋Excel（.xlsx）。

- 內容同網頁帳本但不以任何人為視角：數字全部來自 ledger_web.build(me_id=None)（＝settle.derive()、currency 的
  格式），這裡只負責排版，不另算一套。
- HTML：伺服器直接輸出靜態頁，沒有 <script>、不載任何外部資源（CSP meta 再擋一次）；互動只用 <details> 與頁內錨點；
  CSS 內嵌；收據轉 WebP（長邊 1600 px、品質 75）用 data: 內嵌。原圖不在 →「沒有收據檔」；轉檔失敗 → 嵌原圖。
  所有使用者字串一律 html.escape。
- Excel：標準函式庫 zipfile 手寫最小 OOXML（inlineStr，不用 sharedStrings）；分頁 明細／結算／成員；
  金額存數值（主單位），依幣別小數位套 #,##0 或 #,##0.00。
- 連結（§5.6、§5.7a、Q6）：purpose report 的簽章，subject＝groupId:trip_ref，30 分鐘（bearer）。下載時在唯讀
  snapshot 交易裡比對群組「現在」的旅程記號；不符、過期、偽造、群組刪除中、從沒啟用過 → 呼叫端一律 404。
- 每次即時產生、不存檔；同時只產生一份（全程序一把鎖，非阻塞取；忙碌 → BUSY）。
"""

from __future__ import annotations

import base64
import html
import io
import re
import threading
import zipfile
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from urllib.parse import quote

from . import currency, group_conf, joint, ledger_web, liff
from .config import Settings
from .settle import signed

REPORT_TTL_SEC = 30 * 60
RECEIPT_LONG_EDGE = 1600
WEBP_QUALITY = 75
BUSY = "有人正在下載，請稍後再按"
LINK_NOTE = "連結 30 分鐘內有效，請不要轉傳（拿到連結的人都能下載）"
NO_RECEIPT = "沒有收據檔"
KINDS = {"html": ("text/html; charset=utf-8", "html"),
         "xlsx": ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "xlsx")}

_LOCK = threading.Lock()


# ---- 連結 ----

def make_link_token(settings: Settings, group_id: str, trip_ref: str, now: float | None = None) -> str:
    return liff.make_trip_token(settings, group_id, trip_ref, REPORT_TTL_SEC, "report", now)


def links(settings: Settings, group_id: str, trip_ref: str, now: float | None = None) -> dict:
    """report-link API 回的相對網址（下載頁＋兩個檔）；LIFF 頁用 location 補成絕對網址再 openWindow。"""
    tok = make_link_token(settings, group_id, trip_ref, now)
    return {"page": f"/liff/report/{tok}", "html": f"/liff/report/{tok}/html",
            "xlsx": f"/liff/report/{tok}/xlsx", "ttlMin": REPORT_TTL_SEC // 60}


def available(conf) -> bool:
    """群組在、沒在刪除中、啟用中或啟用過（停用／暫停／撤銷也可，Q15）。"""
    return bool(conf.exists and not conf.delete_requested_at and (conf.enabled or conf.enabled_at))


# ---- 讀資料（唯讀 snapshot 交易）----

@dataclass
class ReportData:
    group_name: str
    trip_start: date | None
    trip_end: date | None
    snap: dict                     # ledger_web.build(me_id=None, receipt_files=True)
    generated: datetime


def collect(db, settings: Settings, group_id: str, trip_ref: str, now: datetime | None = None
            ) -> ReportData | None:
    """同一個唯讀交易：群組狀態、旅程記號、帳、份額、audit。不可下載 → None。"""
    now = now or datetime.now(UTC)
    with db.snapshot() as conn:
        conf = group_conf.load(conn, group_id, settings)
        if not available(conf) or not group_conf.trip_matches(conn, group_id, trip_ref):
            return None
        gs = group_conf.apply(settings, conf)
        row = conn.execute("SELECT name FROM groups WHERE group_id=?", (group_id,)).fetchone()
        snap = ledger_web.build(conn, gs, group_id, None, now, receipt_files=True)
    return ReportData((row["name"] if row else None) or "", conf.trip_start, conf.trip_end, snap, now)


def group_name_for(db, settings: Settings, token: str) -> str | None:
    """連結有效（簽章、期限、旅程記號、群組狀態）→ 群組名稱（可能是空字串）；否則 None。
    下載頁與下載檔（取鎖之前）都先用它驗：舊旅程／刪除中的連結不論忙不忙一律 404。"""
    parsed = liff.check_trip_token(settings, token, "report")
    if parsed is None:
        return None
    gid, tr = parsed
    with db.snapshot() as conn:
        conf = group_conf.load(conn, gid, settings)
        if not available(conf) or not group_conf.trip_matches(conn, gid, tr):
            return None
        row = conn.execute("SELECT name FROM groups WHERE group_id=?", (gid,)).fetchone()
    return (row["name"] if row else None) or ""


@dataclass
class Output:
    body: bytes
    media_type: str
    filename: str


def generate(db, settings: Settings, token: str, kind: str, now: datetime | None = None) -> Output | str | None:
    """下載：有效 → Output；忙碌 → BUSY；其他（簽章、期限、記號、群組狀態、kind）→ None（呼叫端 404）。"""
    if kind not in KINDS:
        return None
    parsed = liff.check_trip_token(settings, token, "report")
    if parsed is None or group_name_for(db, settings, token) is None:     # 先驗再取鎖（忙碌也不透露連結有效）
        return None
    if not _LOCK.acquire(blocking=False):
        return BUSY
    try:
        data = collect(db, settings, *parsed, now)      # 取鎖後在讀資料的交易裡再驗一次（中間可能結束這趟）
        if data is None:
            return None
        body = render_html(data, embed_receipts(data.snap)) if kind == "html" else render_xlsx(data)
    finally:
        _LOCK.release()
    media, ext = KINDS[kind]
    return Output(body, media, filename(data.group_name, data.snap["today"], ext))


# ---- 檔名 ----

_BAD_NAME = re.compile(r"[\x00-\x1f\x7f-\x9f\"'`\\/:*?<>|;%\u2028\u2029\u200b-\u200f\u202a-\u202e\u2066-\u2069]")


def safe_name(text: str, limit: int = 40) -> str:
    """檔名片段：濾掉換行、引號、路徑字元、控制字元、方向控制字元；空白收成一格；最多 limit 字。"""
    clean = " ".join(_BAD_NAME.sub(" ", text or "").split()).strip(" .")
    return clean[:limit].strip(" .")


def filename(group_name: str, day: str, ext: str) -> str:
    """day：群組當地的產生日期（YYYY-MM-DD，快照的 today）。"""
    base = safe_name(group_name) or "旅程帳本"
    return f"{base}_報告_{day}.{ext}"


def content_disposition(name: str, ext: str) -> str:
    return f"attachment; filename=\"report.{ext}\"; filename*=UTF-8''{quote(name, safe='')}"


# ---- 收據（交易外轉檔）----

def _to_webp(raw: bytes) -> bytes:
    from PIL import Image, ImageOps
    with Image.open(io.BytesIO(raw)) as im:
        im = ImageOps.exif_transpose(im)
        im.thumbnail((RECEIPT_LONG_EDGE, RECEIPT_LONG_EDGE))
        if im.mode not in ("RGB", "RGBA"):
            im = im.convert("RGBA" if "A" in im.mode or "transparency" in im.info else "RGB")
        out = io.BytesIO()
        im.save(out, "WEBP", quality=WEBP_QUALITY, method=4)
    return out.getvalue()


def embed_one(path: Path, mime: str | None) -> str | None:
    """收據檔 → data: 網址；檔案讀不到 → None（顯示「沒有收據檔」）；轉檔失敗 → 嵌原圖（MIME 不明就當沒有）。"""
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    try:
        return "data:image/webp;base64," + base64.b64encode(_to_webp(raw)).decode()
    except Exception:   # noqa: BLE001 — 壞圖、格式不支援、Pillow 沒裝：退回原圖，不讓整份失敗
        if mime not in ledger_web.RECEIPT_MIMES:
            return None
        return f"data:{mime};base64," + base64.b64encode(raw).decode()


def embed_receipts(snap: dict) -> dict[int, list[str | None]]:
    """#編號 → 每張收據的 data: 網址（None＝沒有收據檔）。"""
    return {e["seq"]: [embed_one(Path(p), m) for p, m in e.get("receipt_files") or []]
            for e in snap["expenses"] if e["receipt"] == "available"}


# ---- 共用小工具 ----

def _e(text) -> str:
    return html.escape("" if text is None else str(text), quote=True)


def _one_line(text: str | None) -> str:
    return " ".join((text or "").split())


def _amt(cur: str | None, minor: int) -> str:
    """同 ledger.js fmt（負號用「−」）。"""
    return currency.format_amount(cur, minor).replace("-", "−")


def _money(cur: str, minor: int) -> str:
    return f"{cur} {_amt(cur, minor)}"


def _names(snap: dict) -> dict[int, str]:
    return {m["id"]: m["name"] for m in snap["members"]}


def rate_line(merged: dict) -> str:
    """同 ledger.js rateLine。要管理員操作的 note 不放進報告（快照已固定）。"""
    return "用的匯率：" + "；".join(r["label"].removeprefix("匯率 ") for r in merged["rates"])


def rate_times(rate: dict) -> str:
    """同 ledger.js rateTimes：顯示的匯率四捨五入過（≠ num／den）就寫「約」。"""
    exact = Fraction(rate["rate"]) * Fraction(rate["den"]) == Fraction(rate["num"])
    return ("× " if exact else "× 約 ") + rate["rate"]


def no_fx_text(snap: dict) -> str:
    """缺匯率的提示（不用快照的 fx_hint：報告裡不叫人去群組操作，快照已固定）。"""
    if snap.get("fx_unsafe"):
        return snap["fx_unsafe"] + "。"
    codes = snap.get("fx_missing_codes") or ["外幣"]
    return f"結算成 {snap['settle_currency']} 需要匯率（缺 {'、'.join(codes)}），下面用原幣分開結算。"


PICK_TITLE = "兩種付法，選一種就好"
PICK_SUB = "不要兩種都轉，會重複付錢"
FOLD_TITLE = "想用原本的幣別付？看各幣別分開付"
ORIG_MATRIX_TITLE = "🧮 原幣分開的推演（參考）"
MATRIX_SUB = "每人那欄＝這筆他該負擔多少。人多時往右滑看其他人 →"


def two_ways(snap: dict) -> dict | None:
    """同 ledger.js twoWays：群組設原幣分開、又有合併可以參考，兩邊都要轉帳 → {"a": [金額…], "b": 金額}，否則 None。
    群組設合併時原幣是收起來的（folded），不用人二選一。
    全部轉帳都是同一對人同方向才給金額（方向不同時加在一起會誤導），其他情況金額是空的。"""
    if snap["settle_currency"] != "original":
        return None
    orig = [d for d in snap["settlements"] if d["transfers"]]
    merged = [d for d in (snap["merged"] or {}).get("settlements", []) if d["transfers"]]
    if not orig or not merged:
        return None
    side = party(snap, str)                              # 每個幣別的代表可能是單位裡不同的人
    if len({(side(t["from"]), side(t["to"])) for d in orig + merged for t in d["transfers"]}) > 1:
        return {"a": [], "b": ""}
    a, b = ([_money(d["currency"], d["transfers"][0]["amount"]) for d in ds] for ds in (orig, merged))
    return {"a": a, "b": b[0]}


def party(snap: dict, name):
    """同 ledger.js party：轉帳兩端要寫的名字，一起結算的人寫單位名稱「阿明＋小美」，其他人用 name(編號)。"""
    joined = {m: u["name"] for u in snap.get("units", []) for m in u["ids"]}
    return lambda mid: joined.get(mid) or name(mid)


def unit_lines(snap: dict, d: dict) -> list[str]:
    """同 ledger.js unitLines：「一起結算」那段，每個單位一行「阿明 −1,200、小美 +300 → 合計 −900」。
    在這個幣別都沒有帳的單位不列；0 寫「不用收付」，同聊天室（joint.net_parts）；合計在轉帳裡沒有這個單位時也是 0（台幣只剩幾角）。"""
    cur, nets, out = d["currency"], {p["id"]: p["net"] for p in d["people"]}, []
    due, moving = {p["id"]: p["due"] for p in d["people"]}, {m for t in d["transfers"] for m in (t["from"], t["to"])}
    for u in snap.get("units", []):
        if any(m in nets for m in u["ids"]):
            total = sum(nets.get(m, 0) for m in u["ids"]) if moving & set(u["ids"]) else 0
            out.append(joint.net_parts(u["ids"], due, cur, dict(zip(u["ids"], u["names"], strict=True)))
                       + f" → 合計 {signed(total, cur) if total else '不用收付'}")
    return out


def folded(snap: dict) -> bool:
    """同 ledger.js folded：群組設合併結算、而且算得出來 → 各幣別分開付收起來（JS-03）。
    群組設原幣分開、或缺匯率沒有合併結算時不收。"""
    return snap["settle_currency"] != "original" and bool((snap["merged"] or {}).get("settlements"))


def fold_note(snap: dict) -> str:
    """同 ledger.js foldNote：點開各幣別分開付，第一眼看到的提醒。"""
    base = snap["merged"]["base"]
    return f"跟上面換成{'台幣' if base == 'TWD' else f' {base} '}的付法選一種就好，兩種都轉會重複付錢"


def all_in(cur: str) -> str:
    """同 ledger.js allIn。"""
    return f"全部換成{'台幣' if cur == 'TWD' else ' ' + cur}"


def settle_title(d: dict, merged: bool, dual: bool, fold: bool) -> tuple[str, str]:
    """同 ledger.js settleTitle：(A／B 標籤, 標題)；沒有二選一時沒有標籤，收起來的原幣（fold）也寫「各幣別分開付」。"""
    if merged:
        return ("B", f"{all_in(d['currency'])}，一次付") if dual else ("", all_in(d["currency"]))
    return "A" if dual else "", f"{'各幣別分開付' if dual or fold else '結算'}｜{d['currency']}"


def matrix_title(d: dict, merged: bool, dual: bool) -> tuple[str, str]:
    """同 ledger.js matrixTitle。"""
    return (("B" if merged else "A") if dual else "",
            f"🧮 每筆怎麼算（{all_in(d['currency']) if merged else d['currency']}）")


def sections(snap: dict, orig_title: str) -> list[tuple[str, dict | None, bool]]:
    """結算區塊順序（同 ledger.js sectionsInOrder）：(小標或提示, 推演 JSON, 是不是合併)；推演 None＝小標／提示列。"""
    merged = [("", d, True) for d in (snap["merged"] or {}).get("settlements", [])]
    orig = [("", d, False) for d in snap["settlements"]]
    if snap["settle_currency"] == "original":
        return orig + merged
    if merged:
        return merged + ([(orig_title, None, False)] if orig else []) + orig
    hint = [(no_fx_text(snap), None, False)] if snap.get("fx_missing") or snap.get("fx_unsafe") else []
    return hint + orig


def paid_parts(d: dict, member: int) -> tuple[int, int, int]:
    """同 ledger.js paidParts：(付的帳, 還出去, 收到還款)，從推演的列加總；付的帳＋還出去−收到＝people.paid。"""
    mine = [r for r in d["rows"] if r["payer"] == member]
    return (sum(r["amount"] for r in mine if r["kind"] != "repayment"),
            sum(r["amount"] for r in mine if r["kind"] == "repayment"),
            sum(v for r in d["rows"] if r["kind"] == "repayment" for m, v in r["shares"] if m == member))


def person_formula(d: dict, p: dict) -> str:
    """同 ledger.js personFormula。"""
    cur = d["currency"]
    paid, out, got = paid_parts(d, p["id"])
    return (f"付了 {_amt(cur, paid)}" + (f" ＋ 已還款 {_amt(cur, out)}" if out else "")
            + (f" − 已收到還款 {_amt(cur, got)}" if got else "") + f" − 該負擔 {_amt(cur, p['owed'])}")


def net_text(net: int, cur: str) -> str:
    """同 ledger.js netText。"""
    return f"還要{'收' if net > 0 else '付'} {_amt(cur, abs(net))}" if net else "不用收付"


def net_cell(net: int, cur: str) -> str:
    """同 ledger.js netCell。"""
    return f"{'收' if net > 0 else '付'} {_amt(cur, abs(net))}" if net else "0"


def transfer_empty(d: dict) -> str:
    """同 ledger.js transferEmpty。"""
    return f"換算成 {d['currency']} 後不用轉帳" if d.get("offset") else "已結清 🎉"


def row_notes(row: dict, exp: dict, cur: str, merged: dict | None, name) -> list[str]:
    """同 ledger.js rowNotes：項目下面的小字（誰付的；換算過的帳再加原幣 × 匯率）。exp：快照 expenses 的同一筆。"""
    who = name(row["payer"])
    out = [f"{who} 還給 " + "、".join(name(m) for m, _ in row["shares"]) if row["kind"] == "repayment" else f"{who} 付"]
    if exp["currency"] != cur:
        rate = next(r for r in merged["rates"] if r["code"] == exp["currency"])
        out.append(f"{_money(exp['currency'], exp['amount'])} {rate_times(rate)}")
    return out


def matrix_cell(row: dict, member: int, cur: str) -> str:
    """同 ledger.js matrixCell。"""
    share = next((v for m, v in row["shares"] if m == member), None)
    if row["kind"] == "repayment" and row["payer"] == member:
        return f"還 {_amt(cur, row['amount'])}"
    if share is None:
        return "—"
    return ("收 " if row["kind"] == "repayment" else "") + _amt(cur, share)


def _md(d: datetime | date) -> str:
    return f"{d.month}/{d.day}"


def _trip_text(data: ReportData) -> str:
    if data.trip_start is None and data.trip_end is None:
        return "旅程日期未填"
    return f"旅程 {data.trip_start.isoformat() if data.trip_start else '未定'} ～ " \
           f"{data.trip_end.isoformat() if data.trip_end else '未定'}"


# ---- HTML ----

CSS = """
:root{--green:#06C755;--text:#111;--grey:#8c8c8c;--line:#e5e5e5;--bg:#f5f6f7;--red:#e5383b;
--amber:#b26a00;--chip:#f0f2f4}
*{box-sizing:border-box}
body{margin:0;font:15px/1.5 -apple-system,"PingFang TC","Noto Sans TC","Microsoft JhengHei",sans-serif;color:var(--text);
background:var(--bg)}
main{max-width:760px;margin:0 auto;padding:12px 12px 40px}
h1{font-size:20px;margin:4px 0}
h2{font-size:16px;margin:22px 4px 8px}
h3{font-size:14px;margin:12px 0 6px}
.card{background:#fff;border-radius:12px;padding:12px 14px;margin-bottom:12px}
.card>h3:first-child{margin-top:0;font-size:15px}
.sub{font-size:12px;color:var(--grey)}
.big{font-size:24px;font-weight:700;font-variant-numeric:tabular-nums}
.num{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
.pos{color:#059c43}.neg{color:var(--red)}
table{border-collapse:collapse;width:100%}
th,td{padding:5px 4px;border-bottom:1px solid var(--line);font-size:14px;vertical-align:top}
th{font-weight:500;color:var(--grey);font-size:12px;text-align:left}
th.num{text-align:right}
.banner{background:#fff4e5;color:var(--amber);border-radius:10px;padding:8px 12px;margin:8px 0;font-size:13px}
nav.toc{display:flex;flex-wrap:wrap;gap:6px;margin:8px 0}
nav.toc a{background:var(--chip);color:var(--text);text-decoration:none;border-radius:8px;padding:4px 10px;font-size:13px}
.pick{background:#eafaf0;border-radius:12px;padding:12px 14px;margin-bottom:12px}
.pick .r{display:flex;justify-content:space-between;gap:8px;padding:6px 0;border-top:1px solid #cdebd8}
.pick .sub{margin-bottom:6px}.pick .r b{text-align:right}
.ab{display:inline-block;background:var(--green);color:#fff;border-radius:6px;padding:0 7px;font-size:13px;
font-weight:700;margin-right:6px}
.person{padding:8px 0;border-top:1px solid #eee}
.person .n{display:flex;justify-content:space-between;gap:8px;font-weight:700}
.person .n span:first-child{min-width:0;overflow-wrap:anywhere}.person .n span:last-child{white-space:nowrap}
.person .f{font-size:13px;color:#555;overflow-wrap:anywhere}
.transfer{padding:8px 10px;background:var(--chip);border-radius:8px;margin-top:6px;overflow-wrap:anywhere}
.joint{padding:10px 0 4px;border-top:1px solid #eee}
.joint .f{font-size:13px;color:#555;overflow-wrap:anywhere}
details.fold>summary{list-style:none;cursor:pointer;background:#fff;border-radius:12px;padding:13px 14px;margin-bottom:12px;
font-weight:600;display:flex;justify-content:space-between;gap:8px}
details.fold>summary::-webkit-details-marker{display:none}
details.fold>summary::after{content:"";flex:none;width:8px;height:8px;margin:6px 4px 0;border:solid #777;
border-width:0 2px 2px 0;transform:rotate(45deg)}
details.fold[open]>summary::after{transform:rotate(-135deg);margin-top:10px}
details.fold>summary:focus-visible{outline:3px solid #2F6FED}
.scroll{overflow-x:auto;-webkit-overflow-scrolling:touch}
table.matrix{width:max-content;min-width:100%}
table.matrix th,table.matrix td{font-size:12px;white-space:nowrap}
table.matrix th:first-child,table.matrix td:first-child{position:sticky;left:0;background:#fff;z-index:1;width:10em;
min-width:10em;max-width:10em;white-space:normal;overflow-wrap:anywhere;box-shadow:1px 0 0 var(--line)}
table.matrix .g{color:#777;font-size:11px}
table.matrix tr.foot td,table.matrix tr.foot td:first-child{font-weight:600;background:#fafafa}
details.item{background:#fff;border-radius:10px;padding:8px 12px;margin-bottom:8px}
details.item summary{cursor:pointer;list-style-position:outside}
.l1{display:flex;gap:8px}.l1 .d{flex:1;font-weight:600;overflow-wrap:anywhere}
.l2{font-size:12px;color:var(--grey);overflow-wrap:anywhere}
.kv{display:flex;gap:8px;font-size:14px;padding:2px 0}.kv .k{color:var(--grey);width:64px;flex:none}
.kv span{overflow-wrap:anywhere}
.tag{display:inline-block;font-size:11px;border-radius:6px;padding:0 6px;background:var(--chip);color:var(--grey);
margin-left:4px;font-weight:400}
.tag.pending{background:#fff4e5;color:var(--amber)}
.hist{font-size:13px;padding:4px 0;border-bottom:1px solid var(--line)}.hist .t{color:var(--grey);font-size:12px}
img.receipt{display:block;max-width:100%;height:auto;border-radius:8px;margin-top:8px;background:var(--chip)}
.note{font-size:12px;color:var(--grey);margin-top:6px}
.empty{color:var(--grey);text-align:center;padding:16px 0}
@media print{details.item{break-inside:avoid}
details.fold>summary{display:block}
details.fold>summary::after,details.fold[open]>summary::after{content:none}
details.fold:not([open])>summary::after{content:"（各幣別分開付誰轉給誰沒有印出來；要印的話先點開這一段再列印）";display:block;
width:auto;height:auto;margin:0;border:0;transform:none;font-size:12px;font-weight:400;color:#555}}
"""

CSP = "default-src 'none'; style-src 'unsafe-inline'; img-src data:; base-uri 'none'; form-action 'none'"


def _title(tag: str, text: str) -> str:
    return "<h3>" + (f"<span class=ab>{tag}</span>" if tag else "") + f"{_e(text)}</h3>"


def _sign_class(net: int) -> str:
    return "pos" if net > 0 else "neg" if net < 0 else ""


def _pick_box(snap: dict) -> str:
    """二選一的說明框；只有一種付法 → 空字串。"""
    ways = two_ways(snap)
    if ways is None:
        return ""
    base = snap["merged"]["base"]
    rows = (("A", "各幣別分開付", "<br>＋ ".join(ways["a"])), ("B", f"{all_in(base)}，一次付", ways["b"]))
    return (f"<div class=pick><b>{PICK_TITLE}</b><div class=sub>{PICK_SUB}</div>" + "".join(
        f"<div class=r><span><span class=ab>{tag}</span>{_e(text)}</span><b>{amounts}</b></div>"
        for tag, text, amounts in rows) + "</div>")


def _people(d: dict, name) -> str:
    cur = d["currency"]
    return "".join(
        f"<div class=person><div class=n><span>{_e(name(p['id']))}</span>"
        f"<span class=\"{_sign_class(p['due'])}\">{net_text(p['due'], cur)}</span></div>"
        f"<div class=f>{person_formula(d, p)}</div></div>" for p in d["people"])


def _together(snap: dict, d: dict) -> str:
    """「一起結算」那段；沒有單位 → 空字串。"""
    lines = "".join(f"<div class=f>{_e(t)}</div>" for t in unit_lines(snap, d))
    return f"<div class=joint><b>一起結算</b>{lines}</div>" if lines else ""


def _transfers(d: dict, name) -> str:
    if not d["transfers"]:
        return f"<div class=\"transfer pos\">{_e(transfer_empty(d))}</div>"
    return "".join(f"<div class=transfer>👉 {_e(name(t['from']))} → {_e(name(t['to']))} "
                   f"<b>{_money(d['currency'], t['amount'])}</b></div>" for t in d["transfers"])


def _matrix(d: dict, name, exps: dict[int, dict], merged: dict | None) -> str:
    cur, people = d["currency"], d["people"]
    head = "<tr><th>項目</th><th class=num>金額</th>" + "".join(
        f"<th class=num>{_e(name(p['id']))}</th>" for p in people) + "</tr>"
    body = []
    for r in d["rows"]:
        exp = exps[r["seq"]]
        label = "💸還款" if r["kind"] == "repayment" else (exp["description"] or "—")
        notes = "".join(f"<div class=g>{_e(t)}</div>" for t in row_notes(r, exp, cur, merged, name))
        cells = "".join(f"<td class=num>{matrix_cell(r, p['id'], cur)}</td>" for p in people)
        body.append(f"<tr><td>#{r['seq']} {_e(label)}{notes}</td><td class=num>{_amt(cur, r['amount'])}</td>{cells}</tr>")

    def foot(label, cells):
        return f"<tr class=foot><td>{label}</td><td></td>" + "".join(cells) + "</tr>"
    feet = (foot("該負擔", [f"<td class=num>{_amt(cur, p['owed'])}</td>" for p in people])
            + foot("付了＋還出去−收到還款", [f"<td class=num>{_amt(cur, p['paid'])}</td>" for p in people])
            + foot("還要收／付", [f"<td class=\"num {_sign_class(p['due'])}\">{net_cell(p['due'], cur)}</td>"
                             for p in people]))
    return (f"<div class=sub>{MATRIX_SUB}</div><div class=scroll><table class=matrix>{head}{''.join(body)}{feet}"
            "</table></div>")


def _share_line(e: dict, name) -> str:
    if e["kind"] == "repayment":
        return f"{name(e['payer'])} 還給 " + "、".join(name(m) for m, _ in e["shares"])
    vals = {v for _, v in e["shares"]}
    if len(vals) == 1:
        return "分：" + "、".join(name(m) for m, _ in e["shares"]) + f"（每人 {_amt(e['currency'], e['shares'][0][1])}）"
    return "分：" + "、".join(f"{name(m)} {_amt(e['currency'], v)}" for m, v in e["shares"])


def _expense(e: dict, snap: dict, name, receipts: dict[int, list[str | None]]) -> str:
    cat = snap["categories"].get(e["category"], "")
    tags = (" <span class=\"tag pending\">待確認</span>" if e["pending"] else "") + \
        (" <span class=tag>🧾</span>" if e["receipt"] == "available" else "")
    summary = (f"<summary><div class=l1><span class=d>#{e['seq']} {_e(e['description'] or '—')}{tags}</span>"
               f"<span class=num>{_money(e['currency'], e['amount'])}</span></div>"
               f"<div class=l2>{_e(e['date'])}｜{_e(cat)}｜付：{_e(name(e['payer']))}</div>"
               f"<div class=l2>{_e(_share_line(e, name))}</div></summary>")

    def kv(k, v):
        return f"<div class=kv><span class=k>{k}</span><span>{_e(v)}</span></div>"
    parts = [kv("金額", _money(e["currency"], e["amount"])), kv("日期", e["date"]), kv("分類", cat)]
    if e.get("merchant"):
        parts.append(kv("商家", e["merchant"]))
    parts.append(kv("付款人", name(e["payer"])))
    parts.append("<h3>每人份額</h3><table>" + "".join(
        f"<tr><td>{_e(name(m))}</td><td class=num>{_amt(e['currency'], v)}</td></tr>" for m, v in e["shares"])
        + "</table>")
    if e.get("split_note"):
        parts.append(f"<div class=note>分攤說明：{_e(e['split_note'])}</div>")
    if e["receipt"] == "available":
        parts.append("<h3>收據</h3>")
        for k, url in enumerate(receipts.get(e["seq"]) or [None]):
            if url is None:
                parts.append(f"<div class=note>🧾 {NO_RECEIPT}</div>")
            else:
                parts.append(f"<img class=receipt alt=\"收據 #{e['seq']}（第 {k + 1} 張）\" src=\"{_e(url)}\">")
    elif e["receipt"] == "purged":
        parts.append(f"<div class=note>🧾 {NO_RECEIPT}</div>")
    parts.append("<h3>修改紀錄</h3>")
    parts += [f"<div class=hist><div class=t>{_e(h['at'])}</div>{_e(h['text'])}</div>" for h in e["history"]] \
        or ["<div class=note>沒有紀錄</div>"]
    return f"<details class=item id=\"e{e['seq']}\">{summary}{''.join(parts)}</details>"


def render_html(data: ReportData, receipts: dict[int, list[str | None]] | None = None) -> bytes:
    snap, receipts = data.snap, receipts or {}
    names = _names(snap)

    def name(mid) -> str:
        return names.get(mid, f"成員{mid}") if mid is not None else "?"
    group = _one_line(data.group_name) or "旅程帳本"
    day = datetime.fromisoformat(snap["today"])
    pending_n = snap["pending"]["count"]
    out = ["<!DOCTYPE html><html lang=\"zh-Hant\"><head><meta charset=\"utf-8\">",
           f"<meta http-equiv=\"Content-Security-Policy\" content=\"{CSP}\">",
           "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">",
           "<meta name=\"referrer\" content=\"no-referrer\">",
           f"<title>{_e(group)}｜旅程帳本報告 {_md(day)}</title><style>{CSS}</style></head><body><main>",
           f"<div class=card id=top><h1>📒 {_e(group)}</h1>",
           f"<div class=sub>{_e(_trip_text(data))}</div>",
           f"<div class=sub>產生時間 {_e(snap['snapshot_local'])}（{_e(snap['timezone'])}）｜"
           f"待確認 {pending_n} 筆｜共 {len(snap['expenses'])} 筆帳</div>",
           f"<div class=banner>這是 {_md(day)} 產生的快照：之後在群組改的帳不會出現在這份檔案。</div>",
           "<nav class=toc><a href=\"#overview\">總覽</a><a href=\"#settle\">結算</a><a href=\"#daily\">每日</a>"
           "<a href=\"#list\">明細</a><a href=\"#pending\">待確認</a><a href=\"#members\">成員</a></nav></div>"]

    # 總覽
    out.append("<h2 id=overview>總覽</h2>")
    if not snap["expenses"]:
        out.append("<div class=\"card empty\">這趟沒有記任何帳。</div>")
    for s in snap["spending"]:
        cats = "".join(f"<tr><td>{_e(snap['categories'].get(c, c))}</td><td class=num>{_amt(s['currency'], v)}</td></tr>"
                       for c, v in s["by_category"])
        out.append(f"<div class=card><div class=sub>總支出（已確認，不含還款）</div>"
                   f"<div class=big>{_money(s['currency'], s['total'])}</div><div class=sub>{s['count']} 筆</div>"
                   f"<table>{cats}</table></div>")
    if pending_n:
        amounts = "、".join(_money(c, v) for c, v in snap["pending"]["amounts"])
        out.append(f"<div class=banner>⚠ 另有 {pending_n} 筆待確認（{amounts}）沒算進總支出與結算，"
                   f"列在<a href=\"#pending\">待確認</a>。</div>")

    # 結算
    out.append("<h2 id=settle>結算</h2>")
    secs = sections(snap, FOLD_TITLE)
    if not secs:
        out.append("<div class=\"card empty\">沒有已確認的帳可以結算。</div>")
    dual, fold, exps = two_ways(snap) is not None, folded(snap), {e["seq"]: e for e in snap["expenses"]}
    out.append(_pick_box(snap))
    for text, d, is_merged in secs:
        if d is None:                       # 收起各幣別分開付的開頭（它們都排在最後），或缺匯率／金額過大的提示
            out.append(f"<details class=fold><summary><span>{FOLD_TITLE}</span></summary><div class=banner>"
                       f"{_e(fold_note(snap))}</div>" if fold else f"<div class=banner>{_e(text)}</div>")
            continue
        out.append("<div class=card>" + _title(*settle_title(d, is_merged, dual, fold))
                   + (f"<div class=sub>{_e(rate_line(snap['merged']))}</div>" if is_merged else "")
                   + _people(d, name) + _together(snap, d) + _transfers(d, party(snap, name)) + "</div>")
    if fold and snap["settlements"]:
        out.append("</details>")
    for text, d, is_merged in sections(snap, ORIG_MATRIX_TITLE):
        if d is not None:
            out.append("<div class=card>" + _title(*matrix_title(d, is_merged, dual))
                       + _matrix(d, name, exps, snap["merged"]) + "</div>")
        elif text == ORIG_MATRIX_TITLE:     # 缺匯率的提示上面已經有了
            out.append(f"<h3>{_e(text)}</h3>")
    if snap["settlements"]:
        out.append("<div class=note>結算只是報表，不代表已付款。</div>")

    # 每日
    out.append("<h2 id=daily>每日</h2>")
    for s in snap["spending"]:
        rows = "".join(f"<tr><td>{_e(day_)}</td><td class=num>{_amt(s['currency'], v)}</td></tr>"
                       for day_, v in s["daily"])
        out.append(f"<div class=card><h3>📅 每日花費 {_e(s['currency'])}</h3><table>{rows}</table>"
                   "<div class=note>已確認的消費，不含還款與待確認。</div></div>")
    if not snap["spending"]:
        out.append("<div class=\"card empty\">沒有已確認的消費。</div>")

    # 明細、待確認
    confirmed = [e for e in snap["expenses"] if not e["pending"]]
    pending = [e for e in snap["expenses"] if e["pending"]]
    out.append(f"<h2 id=list>明細（{len(confirmed)} 筆）</h2><div class=note>點一筆看份額、分攤說明、收據、修改紀錄。</div>")
    out += [_expense(e, snap, name, receipts) for e in confirmed] or ["<div class=\"card empty\">沒有已確認的帳。</div>"]
    out.append(f"<h2 id=pending>待確認（{len(pending)} 筆，沒算進結算）</h2>")
    out += [_expense(e, snap, name, receipts) for e in pending] or ["<div class=\"card empty\">沒有待確認的帳。</div>"]

    # 成員
    out.append("<h2 id=members>成員</h2><div class=card><table>" + "".join(
        f"<tr><td>{_e(m['name'])}</td><td class=sub>{'' if m['active'] else '已停用'}</td></tr>"
        for m in snap["members"]) + "</table></div>")
    out.append(f"<div class=note><a href=\"#top\">回到最上面</a>｜產生時間 {_e(snap['snapshot_local'])}"
               f"（{_e(snap['timezone'])}）</div></main></body></html>")
    return "".join(out).encode("utf-8")


# ---- Excel（.xlsx，手寫 OOXML）----

_XML_BAD = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")
MAX_CELL = 32767
S_TEXT, S_INT, S_DEC, S_HEAD, S_WRAP, S_INT_SIGNED, S_DEC_SIGNED = range(7)      # styles.xml 的 cellXfs 索引


_ESCAPE_LIKE = re.compile(r"_(?=x[0-9A-Fa-f]{4}_)")


def _x(text) -> str:
    """XML 字串：去掉 XML 不允許的字元；字面的 _xHHHH_ 依 OOXML 規則把開頭底線編成 _x005F_（否則 Excel 會解碼，
    例 _x0041_ 變 A）；escape & < > " '。"""
    raw = _XML_BAD.sub("", "" if text is None else str(text))[:MAX_CELL]
    return html.escape(_ESCAPE_LIKE.sub("_x005F_", raw), quote=True)


def _col(i: int) -> str:
    """0 → A、25 → Z、26 → AA。"""
    s = ""
    i += 1
    while i:
        i, r = divmod(i - 1, 26)
        s = chr(65 + r) + s
    return s


@dataclass(frozen=True)
class Num:
    """金額：minor（最小單位整數）＋幣別 → 存主單位數值、依幣別小數位套格式；signed＝正數也寫 +。"""
    minor: int
    cur: str | None
    signed: bool = False


@dataclass(frozen=True)
class Wrap:
    """多行文字（儲存格自動換行、靠上對齊）：明細的修改紀錄。"""
    text: str


def _cell(ref: str, value, style: int | None = None) -> str:
    if value is None or value == "" or value == Wrap(""):
        return ""
    if isinstance(value, Wrap):
        value, style = value.text, S_WRAP
    if isinstance(value, Num):
        v = str(Decimal(value.minor).scaleb(-2))
        whole = currency.unit(value.cur) == 100 and value.minor % 100 == 0
        s = (S_INT_SIGNED if whole else S_DEC_SIGNED) if value.signed else (S_INT if whole else S_DEC)
        return f"<c r=\"{ref}\" s=\"{s}\"><v>{v}</v></c>"
    if isinstance(value, int) and not isinstance(value, bool):
        return f"<c r=\"{ref}\"><v>{value}</v></c>"
    st = f" s=\"{style}\"" if style else ""
    return f"<c r=\"{ref}\" t=\"inlineStr\"{st}><is><t xml:space=\"preserve\">{_x(value)}</t></is></c>"


def _sheet(rows: list[list], widths: list[int] | None = None, head_rows: set[int] = frozenset(),
           freeze: bool = False, autofilter: bool = False) -> str:
    out = ["<?xml version=\"1.0\" encoding=\"UTF-8\" standalone=\"yes\"?>",
           "<worksheet xmlns=\"http://schemas.openxmlformats.org/spreadsheetml/2006/main\">"]
    if freeze:
        out.append("<sheetViews><sheetView workbookViewId=\"0\"><pane ySplit=\"1\" topLeftCell=\"A2\" "
                   "activePane=\"bottomLeft\" state=\"frozen\"/></sheetView></sheetViews>")
    if widths:
        out.append("<cols>" + "".join(f"<col min=\"{i + 1}\" max=\"{i + 1}\" width=\"{w}\" customWidth=\"1\"/>"
                                      for i, w in enumerate(widths)) + "</cols>")
    out.append("<sheetData>")
    for r, row in enumerate(rows, 1):
        style = S_HEAD if r in head_rows else None
        cells = "".join(_cell(f"{_col(c)}{r}", v, style) for c, v in enumerate(row))
        out.append(f"<row r=\"{r}\">{cells}</row>")
    out.append("</sheetData>")
    if autofilter:                          # OOXML 規定在 sheetData 之後
        out.append(f"<autoFilter ref=\"A1:{_col(len(rows[0]) - 1)}{len(rows)}\"/>")
    out.append("</worksheet>")
    return "".join(out)


_STYLES = (
    "<?xml version=\"1.0\" encoding=\"UTF-8\" standalone=\"yes\"?>"
    "<styleSheet xmlns=\"http://schemas.openxmlformats.org/spreadsheetml/2006/main\">"
    "<numFmts count=\"4\"><numFmt numFmtId=\"164\" formatCode=\"#,##0\"/>"
    "<numFmt numFmtId=\"165\" formatCode=\"#,##0.00\"/>"
    "<numFmt numFmtId=\"166\" formatCode=\"+#,##0;-#,##0;0\"/>"
    "<numFmt numFmtId=\"167\" formatCode=\"+#,##0.00;-#,##0.00;0.00\"/></numFmts>"
    "<fonts count=\"2\"><font><sz val=\"11\"/><name val=\"Calibri\"/></font>"
    "<font><b/><sz val=\"11\"/><name val=\"Calibri\"/></font></fonts>"
    "<fills count=\"2\"><fill><patternFill patternType=\"none\"/></fill>"
    "<fill><patternFill patternType=\"gray125\"/></fill></fills>"
    "<borders count=\"1\"><border><left/><right/><top/><bottom/><diagonal/></border></borders>"
    "<cellStyleXfs count=\"1\"><xf numFmtId=\"0\" fontId=\"0\" fillId=\"0\" borderId=\"0\"/></cellStyleXfs>"
    "<cellXfs count=\"7\"><xf numFmtId=\"0\" fontId=\"0\" fillId=\"0\" borderId=\"0\" xfId=\"0\"/>"
    "<xf numFmtId=\"164\" fontId=\"0\" fillId=\"0\" borderId=\"0\" xfId=\"0\" applyNumberFormat=\"1\"/>"
    "<xf numFmtId=\"165\" fontId=\"0\" fillId=\"0\" borderId=\"0\" xfId=\"0\" applyNumberFormat=\"1\"/>"
    "<xf numFmtId=\"0\" fontId=\"1\" fillId=\"0\" borderId=\"0\" xfId=\"0\" applyFont=\"1\"/>"
    "<xf numFmtId=\"0\" fontId=\"0\" fillId=\"0\" borderId=\"0\" xfId=\"0\" applyAlignment=\"1\">"
    "<alignment wrapText=\"1\" vertical=\"top\"/></xf>"
    "<xf numFmtId=\"166\" fontId=\"0\" fillId=\"0\" borderId=\"0\" xfId=\"0\" applyNumberFormat=\"1\"/>"
    "<xf numFmtId=\"167\" fontId=\"0\" fillId=\"0\" borderId=\"0\" xfId=\"0\" applyNumberFormat=\"1\"/></cellXfs>"
    "<cellStyles count=\"1\"><cellStyle name=\"Normal\" xfId=\"0\" builtinId=\"0\"/></cellStyles>"
    "</styleSheet>")

SHEET_NAMES = ("明細", "結算", "成員")
XLSX_PICK = "兩種付法選一種就好，不要都轉"
XLSX_OTHER = "另一種付法：各幣別分開付"         # Excel 沒有收合：標題就講明是另一種付法，後面接同一句提醒


def _workbook_files(sheets: list[str]) -> dict[str, str]:
    ns = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    ct = ("<?xml version=\"1.0\" encoding=\"UTF-8\" standalone=\"yes\"?>"
          "<Types xmlns=\"http://schemas.openxmlformats.org/package/2006/content-types\">"
          "<Default Extension=\"rels\" ContentType=\"application/vnd.openxmlformats-package.relationships+xml\"/>"
          "<Default Extension=\"xml\" ContentType=\"application/xml\"/>"
          "<Override PartName=\"/xl/workbook.xml\" "
          "ContentType=\"application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml\"/>"
          "<Override PartName=\"/xl/styles.xml\" "
          "ContentType=\"application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml\"/>"
          + "".join(f"<Override PartName=\"/xl/worksheets/sheet{i}.xml\" "
                    "ContentType=\"application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml\"/>"
                    for i in range(1, len(sheets) + 1)) + "</Types>")
    rels = ("<?xml version=\"1.0\" encoding=\"UTF-8\" standalone=\"yes\"?>"
            "<Relationships xmlns=\"http://schemas.openxmlformats.org/package/2006/relationships\">"
            f"<Relationship Id=\"rId1\" Type=\"{ns}/officeDocument\" Target=\"xl/workbook.xml\"/></Relationships>")
    wb = ("<?xml version=\"1.0\" encoding=\"UTF-8\" standalone=\"yes\"?>"
          "<workbook xmlns=\"http://schemas.openxmlformats.org/spreadsheetml/2006/main\" "
          f"xmlns:r=\"{ns}\"><sheets>"
          + "".join(f"<sheet name=\"{_x(n)}\" sheetId=\"{i}\" r:id=\"rId{i}\"/>"
                    for i, n in enumerate(SHEET_NAMES[:len(sheets)], 1)) + "</sheets></workbook>")
    wb_rels = ("<?xml version=\"1.0\" encoding=\"UTF-8\" standalone=\"yes\"?>"
               "<Relationships xmlns=\"http://schemas.openxmlformats.org/package/2006/relationships\">"
               + "".join(f"<Relationship Id=\"rId{i}\" Type=\"{ns}/worksheet\" Target=\"worksheets/sheet{i}.xml\"/>"
                         for i in range(1, len(sheets) + 1))
               + f"<Relationship Id=\"rId{len(sheets) + 1}\" Type=\"{ns}/styles\" Target=\"styles.xml\"/>"
               "</Relationships>")
    files = {"[Content_Types].xml": ct, "_rels/.rels": rels, "xl/workbook.xml": wb,
             "xl/_rels/workbook.xml.rels": wb_rels, "xl/styles.xml": _STYLES}
    files.update({f"xl/worksheets/sheet{i}.xml": s for i, s in enumerate(sheets, 1)})
    return files


def xlsx_rows(data: ReportData) -> tuple[list[list], list[list], list[list]]:
    """(明細, 結算, 成員) 的列；金額是 Num。測試直接驗這些數字跟 settle.derive() 一致。"""
    snap = data.snap
    names = _names(snap)

    def name(mid) -> str:
        return names.get(mid, f"成員{mid}") if mid is not None else "?"
    members = snap["members"]

    def by_member(shares: dict, cur: str) -> list:
        return [Num(shares[m["id"]], cur) if m["id"] in shares else None for m in members]
    merged = snap["merged"]
    base = merged["base"] if merged else None
    converted = {r["seq"]: r for d in (merged or {}).get("settlements", []) for r in d["rows"]}

    detail = [["編號", "日期", "狀態", "分類", "說明", "商家", "幣別", "金額", "付款人", "還款給", "分攤說明",
               *[f"{m['name']} 份額" for m in members],
               *([f"換算 {base}", *[f"{m['name']} {base}" for m in members]] if merged else []), "修改紀錄"]]
    for e in snap["expenses"]:
        repay = e["kind"] == "repayment"            # 還款不是份額：收款的人另外一欄，份額欄留空
        row = [e["seq"], e["date"], "待確認（未計入結算）" if e["pending"] else "已確認",
               snap["categories"].get(e["category"], e["category"]), e["description"], e.get("merchant"),
               e["currency"], Num(e["amount"], e["currency"]), name(e["payer"]),
               "、".join(name(m) for m, _ in e["shares"]) if repay else None, e.get("split_note"),
               *by_member({} if repay else dict(e["shares"]), e["currency"])]
        if merged:
            c = converted.get(e["seq"])             # 待確認的帳不在合併結算裡 → 留空
            row += [Num(c["amount"], base) if c else None, *by_member(dict(c["shares"]) if c and not repay else {}, base)]
        detail.append([*row, Wrap("\n".join(f"{h['at']} {h['text']}" for h in e["history"]))])

    settle: list[list] = [[f"{_one_line(data.group_name) or '旅程帳本'}｜產生時間 {snap['snapshot_local']}（{snap['timezone']}）"
                           f"｜這是 {_md(datetime.fromisoformat(snap['today']))} 產生的快照"]]
    if snap["pending"]["count"]:
        settle.append([f"另有 {snap['pending']['count']} 筆待確認沒算進結算"])
    dual, fold, side = two_ways(snap) is not None, folded(snap), party(snap, name)
    if dual:
        settle.append([XLSX_PICK])
    for text, d, is_merged in sections(snap, f"{XLSX_OTHER}（{fold_note(snap)}）" if fold else ""):
        settle.append([])
        if d is None:
            settle.append([text])
            continue
        settle.append([" ".join(filter(None, settle_title(d, is_merged, dual, fold)))])
        if is_merged:
            settle.append([rate_line(merged)])
        cur = d["currency"]
        settle.append(["成員", "幣別", "付的帳", "還出去", "收到還款", "該負擔", "還要收(+)／付(−)"])
        for p in d["people"]:
            settle.append([name(p["id"]), cur, *[Num(v, cur) for v in paid_parts(d, p["id"])], Num(p["owed"], cur),
                           Num(p["due"], cur, signed=True)])
        settle += [[f"一起結算：{t}"] for t in unit_lines(snap, d)]
        settle.append(["轉帳：付款的人", "幣別", "金額", "收款的人"])
        if not d["transfers"]:
            settle.append([f"換算成 {cur} 後不用轉帳" if d.get("offset") else "已結清"])
        for t in d["transfers"]:
            settle.append([side(t["from"]), cur, Num(t["amount"], cur), side(t["to"])])
    if not snap["settlements"]:
        settle.append(["沒有已確認的帳可以結算"])

    roster = [["成員", "狀態"]] + [[m["name"], "啟用" if m["active"] else "已停用"] for m in members]
    return detail, settle, roster


def render_xlsx(data: ReportData) -> bytes:
    detail, settle, roster = xlsx_rows(data)
    settle_heads = {i for i, row in enumerate(settle, 1) if row and row[0] in ("成員", "轉帳：付款的人")}
    sheets = [_sheet(detail, [6, 11, 10, 10, 24, 18, 6, 12, 10, 10, 24] + [12] * (len(detail[0]) - 12) + [60],
                     {1}, True, True),
              _sheet(settle, [20, 8, 14, 14, 14, 14, 18], settle_heads),
              _sheet(roster, [20, 10], {1})]
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for path, text in _workbook_files(sheets).items():      # [Content_Types].xml 第一個
            z.writestr(zipfile.ZipInfo(path, (1980, 1, 1, 0, 0, 0)), text.encode("utf-8"),
                       compress_type=zipfile.ZIP_DEFLATED)
    return buf.getvalue()


# ---- 下載頁（外部瀏覽器開；不需要 JS）----

def download_page(token: str, group_name: str) -> str:
    tok = _e(token)
    group = _e(_one_line(group_name) or "旅程帳本")
    return ("<!DOCTYPE html><html lang=\"zh-Hant\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
            "<meta name=\"referrer\" content=\"no-referrer\">"
            f"<meta http-equiv=\"Content-Security-Policy\" content=\"{CSP}\">"
            f"<title>下載報告｜{group}</title><style>{CSS}"
            "a.btn{display:block;text-align:center;text-decoration:none;border-radius:10px;padding:12px;"
            "margin:10px 0;font-weight:600;background:var(--green);color:#fff}a.btn.alt{background:var(--chip);"
            "color:var(--text)}</style></head><body><main><div class=card>"
            f"<h1>⬇️ 下載報告</h1><div class=sub>{group}</div>"
            f"<a class=btn href=\"/liff/report/{tok}/html\">下載網頁版（含收據照片）</a>"
            f"<a class=\"btn alt\" href=\"/liff/report/{tok}/xlsx\">下載 Excel</a>"
            f"<div class=banner>{_e(LINK_NOTE)}。</div>"
            "<div class=note>網頁版是一個 .html 檔，沒網路也能開（iPhone 在「檔案」App、Android 在「下載」裡）；"
            "收據照片都在裡面。過期了就回 LINE 再按一次〔⬇️ 下載報告〕。</div>"
            "</div></main></body></html>")


def message_page(text: str, status_title: str = "請稍後再試") -> str:
    return ("<!DOCTYPE html><html lang=\"zh-Hant\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
            f"<title>{_e(status_title)}</title><style>{CSS}</style></head><body><main><div class=card>"
            f"<h1>{_e(status_title)}</h1><p>{_e(text)}</p>"
            "<div class=note>按瀏覽器的「上一頁」回到下載頁再按一次。</div></div></main></body></html>")
