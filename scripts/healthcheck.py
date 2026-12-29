#!/usr/bin/env python3
"""獨立健康檢查（擁有者後台規格 §5.6）：LaunchAgent local.line-bot.healthcheck 每 5 分鐘跑一次。

不在 bot 程序裡、不 import app.config（bot 的設定或 import 壞掉時照樣能跑）；只用標準函式庫＋httpx，
另外 import 只用標準函式庫的 app/usage_stats.py（跟後台同一組統計），import 失敗其他檢查照跑。

設定：跟 scripts/backup.py 同一個讀法（ENV_FILE 或 <專案>/.env；環境變數只要存在、即使是空字串也蓋掉 .env，
同 app/config.py 的 Settings.load）。DATA_DIR 相對路徑以專案根目錄為準。
同一台機器跑好幾份服務時，每份各自的 .env 可以改這三個（沒設或值不合法＝用預設；不合法另寫一行 stderr）：
  HEALTHCHECK_APP_PORT  查本機哪個 port（預設 8790）
  HEALTHCHECK_DB_NAME   <DATA_DIR> 底下的資料庫檔名，不能帶路徑（預設 ledger.db）
  HEALTHCHECK_PREFIX    通知的開頭，一行、最多 40 字（預設「🧾 記帳機器人｜」）

檢查項（每項：ok 正常／bad 異常／unknown 未知／skip 略過）：
  app     GET http://127.0.0.1:<HEALTHCHECK_APP_PORT>/healthz → 200 且 JSON 是 {"ok": true}
  public  GET <PUBLIC_BASE_URL>/healthz → 同上；沒設 PUBLIC_BASE_URL 就略過
  worker  app_heartbeat.worker_at 在 2 分鐘內（started_at 不到 2 分鐘的不算）
  stuck   event_jobs 沒有 queued／processing 超過 10 分鐘的事件
  backup  <DATA_DIR>/backup-status.json 讀得到、最後一次本機成功在 26 小時內、最後一次不是本機失敗，
          而且備份的 DB（LEDGER_DB）就是 bot 用的 DB（<DATA_DIR>/<HEALTHCHECK_DB_NAME>）
  disk    DATA_DIR 所在磁碟剩餘 ≥ 2 GB
DB 用唯讀連線（mode=ro＋query_only）開，查完立刻關，之後才做網路動作；DB 鎖住或打不開 → worker、stuck 算未知。

通知（Telegram，同步送；token 不寫 log）：狀態檔 <DATA_DIR>/healthcheck.json（原子寫入）。
  每項分開存 observed（這次結果）與 announced（最後一次「成功送出」的通知講的狀態）。
  連續 2 次異常或連續 3 次未知＝確認異常 → announced 是正常就發異常通知；已經是異常、距上次滿 6 小時 → 再提醒。
  這次正常而 announced 是異常 → 發「已恢復」。只有送出成功才更新 announced／last_sent_at，送不出去下次再試。
  <DATA_DIR>/healthcheck.pause 存在且沒過期 → 不發異常／恢復通知（observed 照常更新）；到期後照上面的比較補發。
    內容是 ISO 時間 → 到那個時間（沒寫時區當 TZ_DISPLAY），但最多到「檔案修改時間＋24 小時」；
    空檔或看不懂 → 檔案修改時間＋30 分鐘。
  Telegram 沒設定 → 通知只寫進 log、當作已送（同 app 的 Notifier）。
  每日彙總：TZ_DISPLAY 09:00 之後的第一次執行發「昨日彙總」，一天一則（送失敗下次再試）；
    HEALTHCHECK_DAILY_SUMMARY=0 關掉。台幣＝美金 × USAGE_USD_TWD（預設 32）。

    .venv/bin/python scripts/healthcheck.py
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

SCRIPTS_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = SCRIPTS_DIR.parent
# 直接執行時 sys.path[0] 是 scripts/；補上專案根目錄才 import 得到 app.usage_stats。
# app/__init__.py 是空的，所以只會載入 app.usage_stats 本身，不會拖進 app.config 等其他模組。
for _p in (str(SCRIPTS_DIR), str(PROJECT_ROOT)):
    if _p not in sys.path:
        sys.path.insert(1 if _p == str(PROJECT_ROOT) else 0, _p)

import backup  # noqa: E402 — 同一份 .env 讀法（setting）與備份 DB 路徑（default_db）

try:
    from app import usage_stats  # noqa: E402
except Exception as _exc:   # noqa: BLE001 — 統計模組壞掉，其他檢查照跑
    print(f"[healthcheck] 載入 app.usage_stats 失敗：{type(_exc).__name__}", file=sys.stderr)
    usage_stats = None

DEFAULT_APP_PORT = 8790
DEFAULT_DB_NAME = "ledger.db"
TELEGRAM_API = "https://api.telegram.org"
HTTP_TIMEOUT_SEC = 5
DB_TIMEOUT_SEC = 5
DEFAULT_PREFIX = "🧾 記帳機器人｜"
MAX_PREFIX = 40
DEFAULT_TZ = "Asia/Kuala_Lumpur"
STATE_FILE = "healthcheck.json"
# <DATA_DIR> 建不起來或寫不進去時的備援位置（不然計數每輪歸零，永遠到不了「連續 2 次」）
FALLBACK_STATE = PROJECT_ROOT / "logs" / STATE_FILE
PAUSE_FILE = "healthcheck.pause"
WORKER_STALE = timedelta(minutes=2)
STUCK_AFTER = timedelta(minutes=10)
FAILED_WINDOW = timedelta(hours=24)
BACKUP_STALE = timedelta(hours=26)
DISK_MIN_FREE = 2 * 1024 ** 3
BAD_CONFIRM = 2          # 連續幾次異常才通知
UNKNOWN_CONFIRM = 3      # 連續幾次未知才通知
REMIND_AFTER = timedelta(hours=6)
PAUSE_MAX = timedelta(hours=24)
PAUSE_DEFAULT = timedelta(minutes=30)
SUMMARY_HOUR = 9
MAX_FILE_BYTES = 64 * 1024

OK, BAD, UNKNOWN, SKIP = "ok", "bad", "unknown", "skip"
ITEMS = ("app", "public", "worker", "stuck", "backup", "disk")
LABELS = {"app": "App", "public": "對外網址", "worker": "worker", "stuck": "卡住的事件",
          "backup": "備份", "disk": "磁碟空間"}
MODE_NAMES = {"off": "讀圖停用", "subscription": "只用訂閱", "api": "只用 API", "routed": "訂閱＋API"}
OWNER_NAME = "我"
NO_NAME = "（還不知道名字）"
NO_GROUP_NAME = "（群組名稱不明）"


# ---- 設定 ----

@dataclass
class Config:
    data_dir: Path
    backup_db: Path
    tz: str = DEFAULT_TZ
    public_base_url: str = ""
    telegram_token_file: str = ""
    telegram_chat_id: str = ""
    daily_summary: bool = True
    usd_twd: float = 32.0
    admin_user_ids: frozenset[str] = frozenset()
    claude_bin: str = ""
    claude_token_file: str = ""
    api_key_file: str = ""
    app_port: int = DEFAULT_APP_PORT
    db_name: str = DEFAULT_DB_NAME
    prefix: str = DEFAULT_PREFIX

    @property
    def app_db(self) -> Path:
        return self.data_dir / self.db_name

    @property
    def local_healthz(self) -> str:
        return f"http://127.0.0.1:{self.app_port}/healthz"


def _data_dir(value: str) -> Path:
    path = Path(value or "data").expanduser()
    return (path if path.is_absolute() else PROJECT_ROOT / path).resolve()


def _tz(value: str) -> str:
    try:
        ZoneInfo(value or DEFAULT_TZ)
        return value or DEFAULT_TZ
    except (ValueError, KeyError):
        print(f"[healthcheck] TZ_DISPLAY 看不懂，改用 {DEFAULT_TZ}", file=sys.stderr)
        return DEFAULT_TZ


def _usd_twd(value: str) -> float:
    try:
        v = float(value) if value else 32.0
    except ValueError:
        return 32.0
    return v if 0 < v < float("inf") else 32.0


def _app_port(value: str) -> int:
    if not value:
        return DEFAULT_APP_PORT
    if value.isascii() and value.isdigit() and len(value) <= 5 and 1 <= int(value) <= 65535:
        return int(value)
    print(f"[healthcheck] HEALTHCHECK_APP_PORT 不是 1～65535 的整數，改用 {DEFAULT_APP_PORT}", file=sys.stderr)
    return DEFAULT_APP_PORT


def _db_name(value: str) -> str:
    if not value:
        return DEFAULT_DB_NAME
    if value.isprintable() and value not in (".", "..") and Path(value).name == value:
        return value
    print(f"[healthcheck] HEALTHCHECK_DB_NAME 只能是檔名（不含路徑），改用 {DEFAULT_DB_NAME}", file=sys.stderr)
    return DEFAULT_DB_NAME


def _prefix(value: str) -> str:
    if not value:
        return DEFAULT_PREFIX
    if value.isprintable() and len(value) <= MAX_PREFIX:
        return value
    print(f"[healthcheck] HEALTHCHECK_PREFIX 要是一行、最多 {MAX_PREFIX} 字，改用預設", file=sys.stderr)
    return DEFAULT_PREFIX


def load_config() -> Config:
    s = backup.setting
    return Config(
        data_dir=_data_dir(s("DATA_DIR")),
        backup_db=backup.default_db(),
        tz=_tz(s("TZ_DISPLAY")),
        public_base_url=s("PUBLIC_BASE_URL").rstrip("/"),
        telegram_token_file=str(Path(v).expanduser()) if (v := s("TELEGRAM_BOT_TOKEN_FILE")) else "",
        telegram_chat_id=s("TELEGRAM_CHAT_ID"),
        daily_summary=s("HEALTHCHECK_DAILY_SUMMARY").lower() not in ("0", "false", "no", "off"),
        usd_twd=_usd_twd(s("USAGE_USD_TWD")),
        admin_user_ids=frozenset(x.strip() for x in s("ADMIN_USER_IDS").split(",") if x.strip()),
        claude_bin=s("CLAUDE_BIN"),
        claude_token_file=s("CLAUDE_CODE_OAUTH_TOKEN_FILE"),
        api_key_file=s("ANTHROPIC_API_KEY_FILE"),
        app_port=_app_port(s("HEALTHCHECK_APP_PORT")),
        db_name=_db_name(s("HEALTHCHECK_DB_NAME")),
        prefix=_prefix(s("HEALTHCHECK_PREFIX")),
    )


def llm_mode(cfg: Config) -> str:
    """同 app/system_status.py 的 llm_mode（off／subscription／api／routed）。"""
    if not cfg.claude_bin or not (cfg.claude_token_file or cfg.api_key_file):
        return "off"
    if not cfg.claude_token_file:
        return "api"
    return "routed" if cfg.api_key_file else "subscription"


# ---- 時間 ----

def utc_iso(dt: datetime) -> str:
    """跟 app.db.utc_iso 同一個格式（UTC、毫秒、Z），可直接跟 DB 的時間字串比較。"""
    dt = dt.astimezone(UTC)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def parse_time(value) -> datetime | None:
    """ISO 時間（要有時區）→ datetime；看不懂或沒時區 → None。"""
    if not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else None


def fmt_local(dt: datetime, tz: str) -> str:
    return dt.astimezone(ZoneInfo(tz)).strftime("%m/%d %H:%M")


# ---- 唯讀 DB ----

@dataclass
class DbFacts:
    heartbeat: bool = False
    started_at: str | None = None
    worker_at: str | None = None
    stuck: int = 0
    failed_24h: int = 0
    route: dict | None = None
    usage: dict | None = None          # 每日彙總的用量；None＝讀不到
    usage_error: str = ""


def open_ro(path: Path) -> sqlite3.Connection:
    """唯讀連線：mode=ro＋query_only（不用 immutable，那會讀到舊資料；不用 app.db 的讀寫連線）。"""
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=DB_TIMEOUT_SEC)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
    except BaseException:
        conn.close()
        raise
    return conn


def read_db(cfg: Config, now: datetime, want_usage: bool) -> DbFacts | None:
    """讀心跳、卡住／失敗事件、模型路由（＋每日彙總要的用量）；DB 鎖住或打不開 → None（那幾項算未知）。"""
    try:
        conn = open_ro(cfg.app_db)
    except sqlite3.Error as exc:
        print(f"[healthcheck] 開不了資料庫：{type(exc).__name__}", file=sys.stderr)
        return None
    try:
        facts = _db_facts(conn, cfg, now)
        if want_usage:
            _usage_facts(conn, cfg, now, facts)
        return facts
    except sqlite3.Error as exc:
        print(f"[healthcheck] 讀資料庫失敗：{type(exc).__name__}", file=sys.stderr)
        return None
    finally:
        conn.close()


def _db_facts(conn: sqlite3.Connection, cfg: Config, now: datetime) -> DbFacts:
    facts = DbFacts()
    hb = conn.execute("SELECT started_at, worker_at FROM app_heartbeat WHERE id=1").fetchone()
    if hb is not None:
        facts.heartbeat, facts.started_at, facts.worker_at = True, hb["started_at"], hb["worker_at"]
    facts.stuck = conn.execute("SELECT COUNT(*) FROM event_jobs WHERE state IN ('queued','processing') "
                               "AND updated_at<?", (utc_iso(now - STUCK_AFTER),)).fetchone()[0]
    facts.failed_24h = conn.execute("SELECT COUNT(*) FROM event_jobs WHERE state IN ('failed','expired') "
                                    "AND updated_at>=?", (utc_iso(now - FAILED_WINDOW),)).fetchone()[0]
    if llm_mode(cfg) == "routed":
        r = conn.execute("SELECT mode, retry_at FROM llm_route WHERE id=1").fetchone()
        facts.route = {"mode": r["mode"], "retry_at": r["retry_at"]} if r is not None else None
    return facts


def _usage_facts(conn: sqlite3.Connection, cfg: Config, now: datetime, facts: DbFacts) -> None:
    """昨天的全站用量、前 7 天、昨天前 3 名群組（數字全來自 app/usage_stats.py）。失敗只影響用量那段。"""
    if usage_stats is None:
        facts.usage_error = "讀不到（統計模組載入失敗）"
        return
    try:
        yesterday = usage_stats.local_day(now, cfg.tz) - timedelta(days=1)
        y_range = usage_stats.day_range(yesterday, cfg.tz)
        week = usage_stats.day_range(yesterday - timedelta(days=7), cfg.tz, 7)
        top = [{**_who(conn, cfg, gid), "calls": d["calls"]}
               for gid, d in usage_stats.top_groups(conn, *y_range, 3)]
        facts.usage = {"day": yesterday, "stats": usage_stats.stats(conn, *y_range),
                       "prev_week": usage_stats.stats(conn, *week), "top": top}
    except Exception as exc:   # noqa: BLE001 — 用量讀不到，其他照發
        print(f"[healthcheck] 讀用量失敗：{type(exc).__name__}", file=sys.stderr)
        facts.usage_error = "讀不到資料庫"


def _who(conn: sqlite3.Connection, cfg: Config, group_id: str) -> dict:
    """群組名＋開的人（同後台：owner_user_id 是 NULL 或屬於 ADMIN_USER_IDS＝擁有者「我」）。
    已刪除的群組（deleted:<代號>）：名稱「已刪除的群組（M/D）」、開的人看墓碑 deleted_groups.owner_user_id。"""
    if group_id.startswith("deleted:"):
        t = conn.execute("SELECT owner_user_id, deleted_at FROM deleted_groups WHERE ref=?", (group_id,)).fetchone()
        name = usage_stats.deleted_label(t["deleted_at"] if t else None, cfg.tz)
        return _opener(conn, cfg, name, t["owner_user_id"] if t else None)
    g = conn.execute("SELECT g.name, gs.owner_user_id FROM groups g LEFT JOIN group_settings gs "
                     "ON gs.group_id=g.group_id WHERE g.group_id=?", (group_id,)).fetchone()
    name = (g["name"] if g is not None else None) or NO_GROUP_NAME
    return _opener(conn, cfg, name, g["owner_user_id"] if g is not None else None)


def _opener(conn: sqlite3.Connection, cfg: Config, name: str, owner: str | None) -> dict:
    if not owner or owner in cfg.admin_user_ids:
        return {"group": name, "opener": OWNER_NAME, "note": ""}
    h = conn.execute("SELECT display_name, note FROM hosts WHERE line_user_id=?", (owner,)).fetchone()
    if h is None:
        return {"group": name, "opener": NO_NAME, "note": ""}
    return {"group": name, "opener": h["display_name"] or NO_NAME, "note": h["note"] or ""}


# ---- 檢查項 ----

def check_http(client: httpx.Client, url: str) -> tuple[str, str]:
    try:
        resp = client.get(url)
    except Exception as exc:   # noqa: BLE001 — 連不上、網址格式錯（httpx.InvalidURL 不是 HTTPError）都算這項異常
        return BAD, f"連不上（{type(exc).__name__}）"
    if resp.status_code != 200:
        return BAD, f"HTTP {resp.status_code}"
    try:
        body = resp.json()
    except ValueError:
        body = None
    # 要剛好是 {"ok": true}（ok 必須是 JSON true；{"ok": 1} 在 Python 裡 == True，所以用 is）
    if not isinstance(body, dict) or set(body) != {"ok"} or body["ok"] is not True:
        return BAD, "回應內容不對"
    return OK, ""


def check_worker(facts: DbFacts | None, now: datetime) -> tuple[str, str]:
    if facts is None:
        return UNKNOWN, "讀不到資料庫"
    worker = parse_time(facts.worker_at)
    if worker is not None and now - worker <= WORKER_STALE:
        return OK, ""
    started = parse_time(facts.started_at)
    if started is not None and now - started < WORKER_STALE:
        return OK, "剛啟動"
    if not facts.heartbeat:
        return BAD, "沒有心跳紀錄"
    return BAD, "超過 2 分鐘沒有心跳" if worker is not None else "啟動後一直沒有心跳"


def check_stuck(facts: DbFacts | None) -> tuple[str, str]:
    if facts is None:
        return UNKNOWN, "讀不到資料庫"
    return (BAD, f"{facts.stuck} 個事件卡住超過 10 分鐘") if facts.stuck else (OK, "")


def read_backup_status(cfg: Config) -> dict | None:
    """<DATA_DIR>/backup-status.json；不存在、壞掉、欄位不對 → None。"""
    raw = _read_json(cfg.app_db.resolve().parent / backup.STATUS_FILE)   # 跟 backup.py 寫的位置同一個基準
    if raw is None:
        return None
    code = raw.get("exit")
    if (not isinstance(code, int) or isinstance(code, bool) or code not in (0, 1, 2)
            or parse_time(raw.get("attempt_at")) is None):
        return None
    return {"exit": code, "local_ok_at": parse_time(raw.get("local_ok_at")),
            "mirror": raw.get("mirror") if raw.get("mirror") in ("off", "ok", "failed", "warn") else None,
            "error": raw.get("error") if isinstance(raw.get("error"), str) else None,
            "source_id": raw.get("source_id") if isinstance(raw.get("source_id"), str) else None}


def same_db(cfg: Config) -> bool:
    """備份的 DB（LEDGER_DB，預設 <專案>/data/ledger.db）跟 bot 用的（cfg.app_db）是不是同一個檔。"""
    try:
        return cfg.backup_db.resolve() == cfg.app_db.resolve()
    except OSError:
        return False


def check_backup(cfg: Config, status: dict | None, now: datetime) -> tuple[str, str]:
    if not same_db(cfg):
        return BAD, "備份的不是 bot 用的資料庫（LEDGER_DB 與 DATA_DIR 不一致）"
    if status is None:
        return BAD, "讀不到備份狀態"
    # 狀態檔記的是哪個 DB 的備份（backup.py --db 指定別的 DB 也會寫同一個檔）；舊檔沒有 source_id 也算異常
    if status.get("source_id") != backup.source_id(cfg.app_db):
        return BAD, "備份狀態檔不是 bot 用的資料庫的備份"
    if status["exit"] == 1:
        return BAD, f"最後一次本機備份失敗（{status['error'] or '原因不明'}）"
    ok_at = status["local_ok_at"]
    if ok_at is None or now - ok_at > BACKUP_STALE:
        return BAD, "超過 26 小時沒有成功的本機備份"
    return OK, ""


def check_disk(cfg: Config) -> tuple[str, str]:
    try:
        free = shutil.disk_usage(cfg.data_dir).free
    except OSError:
        return UNKNOWN, "讀不到磁碟空間"
    return (BAD, f"剩 {free / 1024 ** 3:.1f} GB") if free < DISK_MIN_FREE else (OK, "")


def run_checks(cfg: Config, facts: DbFacts | None, backup_status: dict | None, client: httpx.Client,
               now: datetime) -> dict[str, tuple[str, str]]:
    public = (check_http(client, f"{cfg.public_base_url}/healthz") if cfg.public_base_url
              else (SKIP, "沒設 PUBLIC_BASE_URL"))
    return {"app": check_http(client, cfg.local_healthz), "public": public,
            "worker": check_worker(facts, now), "stuck": check_stuck(facts),
            "backup": check_backup(cfg, backup_status, now), "disk": check_disk(cfg)}


# ---- 通知狀態 ----

def new_item() -> dict:
    return {"observed": None, "detail": "", "bad_streak": 0, "unknown_streak": 0, "first_bad_at": None,
            "recovered_at": None, "announced": OK, "last_sent_at": None}


def load_state(*paths: Path) -> dict:
    """讀狀態檔；給好幾個位置（<DATA_DIR> 與備援）時取 checked_at 較新的那份。"""
    found = [d for d in (_read_json(p) for p in paths) if d is not None]
    found.sort(key=lambda d: parse_time(d.get("checked_at")) or datetime.min.replace(tzinfo=UTC))
    data = found[-1] if found else {}
    items = data.get("items") if isinstance(data.get("items"), dict) else {}
    state = {"items": {}, "summary_day": data.get("summary_day") if isinstance(data.get("summary_day"), str) else None}
    for name in ITEMS:
        item = new_item()
        old = items.get(name)
        if isinstance(old, dict):
            item.update({k: old[k] for k in item if k in old})
        if item["announced"] not in (OK, BAD):
            item["announced"] = OK
        state["items"][name] = item
    return state


def observe(item: dict, observed: str, detail: str, now: datetime) -> None:
    """記下這次結果（不管有沒有送通知）。連續計數只算同一種結果；異常開始時間在 recovery 通知送出前保留。"""
    item["observed"], item["detail"] = observed, detail
    if observed == BAD:
        item["bad_streak"], item["unknown_streak"] = item["bad_streak"] + 1, 0
    elif observed == UNKNOWN:
        item["bad_streak"], item["unknown_streak"] = 0, item["unknown_streak"] + 1
    else:
        item["bad_streak"] = item["unknown_streak"] = 0
    if observed in (BAD, UNKNOWN):
        item["first_bad_at"] = item["first_bad_at"] or utc_iso(now)
        item["recovered_at"] = None
    elif observed == OK:
        if item["announced"] == BAD:
            item["recovered_at"] = item["recovered_at"] or utc_iso(now)
        else:
            item["first_bad_at"] = item["recovered_at"] = None


def confirmed_bad(item: dict) -> bool:
    return item["bad_streak"] >= BAD_CONFIRM or item["unknown_streak"] >= UNKNOWN_CONFIRM


def due(item: dict, now: datetime) -> str | None:
    """這一項要送什麼：alert（新的異常）／remind（仍異常、滿 6 小時）／recover（恢復）／None。"""
    if item["observed"] == OK and item["announced"] == BAD:
        return "recover"
    if not confirmed_bad(item):
        return None
    if item["announced"] != BAD:
        return "alert"
    last = parse_time(item["last_sent_at"])
    return "remind" if last is None or now - last >= REMIND_AFTER else None


def mark_sent(item: dict, kind: str, now: datetime) -> None:
    item["last_sent_at"] = utc_iso(now)
    if kind == "recover":
        item["announced"] = OK
        item["first_bad_at"] = item["recovered_at"] = None
    else:
        item["announced"] = BAD


def alert_text(state: dict, todo: dict[str, str], cfg: Config, now: datetime) -> str:
    heads = {"alert": "⚠️ 異常", "remind": "⏰ 仍然異常", "recover": "✅ 已恢復"}
    lines = [f"{cfg.prefix}健康檢查"]
    for kind in ("alert", "remind", "recover"):
        names = [n for n in ITEMS if todo.get(n) == kind]
        if not names:
            continue
        lines.append(f"{heads[kind]}：")
        for n in names:
            item = state["items"][n]
            lines.append(f"・{_item_line(n, item, kind, cfg, now)}")
    return "\n".join(lines)


def _item_line(name: str, item: dict, kind: str, cfg: Config, now: datetime) -> str:
    since = parse_time(item["first_bad_at"])
    if kind == "recover":
        end = parse_time(item["recovered_at"]) or now
        minutes = int((end - since).total_seconds() // 60) if since else None
        return f"{LABELS[name]}（異常持續 {minutes} 分鐘）" if minutes is not None else LABELS[name]
    detail = item["detail"] or ("檢查結果不明" if item["observed"] == UNKNOWN else "異常")
    when = f"（從 {fmt_local(since, cfg.tz)} 起）" if since else ""
    return f"{LABELS[name]}：{detail}{when}"


# ---- 暫停 ----

def pause_until(path: Path, tz: str) -> datetime | None:
    """暫停檔的到期時間；檔案不存在 → None。內容是 ISO 時間 → 那個時間（沒時區當 tz），最多到修改時間＋24 小時；
    空檔、看不懂、讀檔失敗 → 修改時間＋30 分鐘（看不懂／讀不到另寫一行 log）。"""
    try:
        mtime = datetime.fromtimestamp(path.stat().st_mtime, UTC)
    except FileNotFoundError:
        return None
    except OSError as exc:
        print(f"[healthcheck] 讀不到暫停檔的修改時間：{type(exc).__name__}（當作沒有暫停）", file=sys.stderr)
        return None
    try:
        with path.open("rb") as f:
            text = f.read(200).decode("utf-8").strip()
    except (OSError, UnicodeDecodeError) as exc:
        print(f"[healthcheck] 讀不到暫停檔：{type(exc).__name__}（暫停到修改時間＋30 分鐘）", file=sys.stderr)
        return mtime + PAUSE_DEFAULT
    if not text:
        return mtime + PAUSE_DEFAULT
    try:
        until = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        print("[healthcheck] 暫停檔內容看不懂（暫停到修改時間＋30 分鐘）", file=sys.stderr)
        return mtime + PAUSE_DEFAULT
    if until.tzinfo is None:
        until = until.replace(tzinfo=ZoneInfo(tz))
    return min(until, mtime + PAUSE_MAX)


def paused(cfg: Config, now: datetime) -> bool:
    until = pause_until(cfg.data_dir / PAUSE_FILE, cfg.tz)
    return until is not None and now < until


# ---- 每日彙總 ----

def summary_due(cfg: Config, state: dict, now: datetime) -> bool:
    local = now.astimezone(ZoneInfo(cfg.tz))
    return cfg.daily_summary and local.hour >= SUMMARY_HOUR and state["summary_day"] != local.date().isoformat()


def _money(usd: float, cfg: Config) -> str:
    return f"約 ${usd:.2f}／NT${usd * cfg.usd_twd:,.0f}"


def summary_text(cfg: Config, facts: DbFacts | None, results: dict, backup_status: dict | None,
                 now: datetime) -> str:
    yesterday = now.astimezone(ZoneInfo(cfg.tz)).date() - timedelta(days=1)
    lines = [f"{cfg.prefix}昨日彙總（{yesterday.month}/{yesterday.day}）"]
    lines += _usage_lines(facts, cfg)
    lines.append("系統：")
    if results["app"][0] != OK:
        lines.append("・app 沒有回應")
    bad = [n for n in ITEMS if n != "app" and results[n][0] in (BAD, UNKNOWN)]
    if bad:
        for n in bad:
            obs, detail = results[n]
            lines.append(f"・{LABELS[n]}：{'未知' if obs == UNKNOWN else '異常'}{('（' + detail + '）') if detail else ''}")
    elif results["app"][0] == OK:
        lines.append("・各檢查項都正常")
    lines.append(f"・最後一次本機備份：{_backup_line(backup_status, cfg)}")
    lines.append(f"・模型路由：{_mode_line(cfg, facts)}")
    lines.append(f"・過去 24 小時失敗事件：{facts.failed_24h if facts is not None else '讀不到資料庫'}")
    return "\n".join(lines)


def _usage_lines(facts: DbFacts | None, cfg: Config) -> list[str]:
    if facts is None:
        return ["用量：讀不到資料庫"]
    if facts.usage is None:
        return [f"用量：{facts.usage_error or '讀不到'}"]
    u = facts.usage
    s, prev = u["stats"], u["prev_week"]
    avg = prev["calls"] / 7
    line = (f"用量：{s['calls']} 次模型呼叫（讀圖 {s['image']}／文字 {s['text']}／換匯 {s['fx']}），"
            f"{_money(s['cost_usd'], cfg)}；前 7 天平均 {avg:.1f} 次／天")
    out = [line]
    if s["cost_missing"]:
        out.append(f"（另有 {s['cost_missing']} 次沒有金額）")
    if u["top"]:
        out.append("用量前 3 名群組：")
        for i, t in enumerate(u["top"], 1):
            who = t["opener"] + (f"（{t['note']}）" if t["note"] else "")
            out.append(f"{i}. 「{t['group']}」{who} {t['calls']} 次")
    return out


def _backup_line(status: dict | None, cfg: Config) -> str:
    if status is None:
        return "讀不到備份狀態"
    ok_at = status["local_ok_at"]
    when = fmt_local(ok_at, cfg.tz) if ok_at else "沒有紀錄"
    mirror = {"off": "沒設鏡像", "ok": "鏡像正常", "failed": "鏡像失敗", "warn": "鏡像有警告"}.get(
        status["mirror"], "鏡像狀態不明")
    failed = "；最後一次本機備份失敗" if status["exit"] == 1 else ""
    return f"{when}（{mirror}）{failed}"


def _mode_line(cfg: Config, facts: DbFacts | None) -> str:
    mode = llm_mode(cfg)
    text = MODE_NAMES[mode]
    if mode == "routed" and facts is not None and facts.route:
        text += f"（目前：{'API' if facts.route['mode'] == 'api' else '訂閱'}）"
    return text


# ---- Telegram ----

def send_telegram(cfg: Config, client: httpx.Client, text: str) -> bool:
    """同步送一則；成功回 True。token 每次從檔案讀，不寫 log（例外字串遮罩）。
    Telegram 沒設定 → 只寫 log、當作已送（同 app 的 Notifier；不然每 5 分鐘重印一次）。"""
    if not (cfg.telegram_token_file and cfg.telegram_chat_id):
        print(f"[healthcheck] Telegram 未設定，只寫 log：{text}")
        return True
    token = ""
    try:
        token = Path(cfg.telegram_token_file).read_text(encoding="utf-8").strip()
        if not token or any(c.isspace() for c in token):
            raise ValueError("Telegram token 檔內容不合法")
        resp = client.post(f"{TELEGRAM_API}/bot{token}/sendMessage",
                           json={"chat_id": cfg.telegram_chat_id, "text": text})
        if resp.status_code == 200:
            return True
        print(f"[healthcheck] Telegram 發送失敗：HTTP {resp.status_code}", file=sys.stderr)
    except Exception as exc:   # noqa: BLE001 — 送不出去下次再試
        msg = f"{type(exc).__name__}: {exc}"
        if token:
            msg = msg.replace(token, "[masked-token]")
        print(f"[healthcheck] Telegram 發送失敗：{msg[:300]}", file=sys.stderr)
    return False


# ---- 檔案 ----

def _read_json(path: Path) -> dict | None:
    try:
        if path.stat().st_size > MAX_FILE_BYTES:
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def save_state(path: Path, state: dict) -> bool:
    """目錄不存在先建；暫存檔＋os.replace 原子寫入。成功回 True；失敗只寫 stderr。"""
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, path)
        return True
    except OSError as exc:
        print(f"[healthcheck] 寫狀態檔失敗：{type(exc).__name__}", file=sys.stderr)
        return False
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def persist(cfg: Config, state: dict) -> None:
    """先存 <DATA_DIR>/healthcheck.json（後台讀這份）；存不進去改存備援位置。"""
    if not save_state(cfg.data_dir / STATE_FILE, state):
        save_state(FALLBACK_STATE, state)


# ---- 主流程 ----

@dataclass
class Run:
    results: dict = field(default_factory=dict)
    sent_alert: str | None = None
    sent_summary: str | None = None


def run_once(cfg: Config, now: datetime, transport: httpx.BaseTransport | None = None) -> Run:
    state = load_state(cfg.data_dir / STATE_FILE, FALLBACK_STATE)
    want_summary = summary_due(cfg, state, now)
    facts = read_db(cfg, now, want_summary)          # 查完就關，之後才連網
    backup_status = read_backup_status(cfg)
    run = Run()
    try:
        with httpx.Client(timeout=HTTP_TIMEOUT_SEC, transport=transport, follow_redirects=False) as client:
            run.results = run_checks(cfg, facts, backup_status, client, now)
            for name, (obs, detail) in run.results.items():
                observe(state["items"][name], obs, detail, now)
            if not paused(cfg, now):
                todo = {n: k for n in ITEMS if (k := due(state["items"][n], now))}
                if todo:
                    text = alert_text(state, todo, cfg, now)
                    if send_telegram(cfg, client, text):
                        run.sent_alert = text
                        for n, kind in todo.items():
                            mark_sent(state["items"][n], kind, now)
            if want_summary:
                text = summary_text(cfg, facts, run.results, backup_status, now)
                if send_telegram(cfg, client, text):
                    run.sent_summary = text
                    state["summary_day"] = now.astimezone(ZoneInfo(cfg.tz)).date().isoformat()
    finally:
        state["checked_at"] = utc_iso(now)
        persist(cfg, state)
    _log(run, now)
    return run


def _log(run: Run, now: datetime) -> None:
    """全部正常又沒送東西就不寫（每 5 分鐘一次，log 不輪替）。"""
    bad = {n: r for n, r in run.results.items() if r[0] not in (OK, SKIP)}
    if not bad and not run.sent_alert and not run.sent_summary:
        return
    parts = " ".join(f"{n}={r[0]}" for n, r in run.results.items())
    sent = "".join([" 已送異常／恢復通知" if run.sent_alert else "", " 已送每日彙總" if run.sent_summary else ""])
    print(f"[healthcheck] {utc_iso(now)} {parts}{sent}")


def main(argv: list[str] | None = None) -> int:
    if argv is None:
        argv = sys.argv[1:]
    if argv and argv[0] in ("-h", "--help"):
        print(__doc__)
        return 0
    run_once(load_config(), datetime.now(UTC))
    return 0


if __name__ == "__main__":
    sys.exit(main())
