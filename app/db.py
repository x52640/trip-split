"""SQLite：schema、migration（PRAGMA user_version）與連線。

每次操作開一條短連線；寫入一律 BEGIN IMMEDIATE 短交易。
網路操作（下載、LINE 回覆、LLM）不得包在交易內。
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

log = logging.getLogger(__name__)

SCHEMA_V1 = """
CREATE TABLE groups (
  group_id TEXT PRIMARY KEY,
  name TEXT,
  fx_rate TEXT,
  roster_ready INTEGER NOT NULL DEFAULT 0 CHECK (roster_ready IN (0,1)),
  ledger_version INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL
);

CREATE TABLE members (
  member_id INTEGER PRIMARY KEY,
  group_id TEXT NOT NULL REFERENCES groups(group_id),
  line_user_id TEXT NOT NULL,
  display_name TEXT NOT NULL,
  nickname TEXT,
  nickname_norm TEXT,
  aliases TEXT NOT NULL DEFAULT '[]',
  registered INTEGER NOT NULL DEFAULT 0 CHECK (registered IN (0,1)),
  active INTEGER NOT NULL DEFAULT 0 CHECK (active IN (0,1)),
  UNIQUE (group_id, line_user_id),
  UNIQUE (group_id, nickname_norm)
);

CREATE TABLE event_jobs (
  webhook_event_id TEXT PRIMARY KEY,
  group_id TEXT NOT NULL REFERENCES groups(group_id),
  event_type TEXT NOT NULL,
  payload_json TEXT NOT NULL,
  event_at TEXT NOT NULL,
  first_received_at TEXT NOT NULL,
  deadline_at TEXT,
  state TEXT NOT NULL CHECK (state IN
    ('queued','processing','completed','rejected','expired','failed')),
  result_json TEXT,
  reply_status TEXT NOT NULL DEFAULT 'pending' CHECK (reply_status IN
    ('pending','sent','failed','unknown','skipped')),
  error_code TEXT,
  updated_at TEXT NOT NULL
);

CREATE TABLE expenses (
  expense_id INTEGER PRIMARY KEY,
  group_id TEXT NOT NULL REFERENCES groups(group_id),
  seq_no INTEGER NOT NULL CHECK (seq_no > 0),
  payer_member_id INTEGER NOT NULL REFERENCES members(member_id),
  amount_minor INTEGER NOT NULL CHECK (amount_minor > 0),
  currency TEXT NOT NULL CHECK (currency IN ('MYR','TWD')),
  merchant TEXT,
  description TEXT,
  category TEXT,
  occurred_on TEXT NOT NULL,
  source TEXT NOT NULL CHECK (source IN ('image','text')),
  source_event_id TEXT NOT NULL REFERENCES event_jobs(webhook_event_id),
  source_item_index INTEGER NOT NULL CHECK (source_item_index >= 0),
  raw_extraction TEXT,
  needs_review INTEGER NOT NULL DEFAULT 0 CHECK (needs_review IN (0,1)),
  status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','deleted')),
  created_by TEXT NOT NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE (group_id, seq_no),
  UNIQUE (source_event_id, source_item_index)
);

CREATE TABLE expense_shares (
  expense_id INTEGER NOT NULL REFERENCES expenses(expense_id),
  member_id INTEGER NOT NULL REFERENCES members(member_id),
  share_minor INTEGER NOT NULL CHECK (share_minor >= 0),
  PRIMARY KEY (expense_id, member_id)
);

CREATE TABLE images (
  message_id TEXT PRIMARY KEY,
  group_id TEXT NOT NULL REFERENCES groups(group_id),
  line_user_id TEXT NOT NULL,
  path TEXT NOT NULL,
  content_type TEXT NOT NULL,
  event_at TEXT NOT NULL,
  received_at TEXT NOT NULL,
  expense_id INTEGER REFERENCES expenses(expense_id),
  purged_at TEXT
);

CREATE TABLE audit_log (
  id INTEGER PRIMARY KEY,
  group_id TEXT NOT NULL REFERENCES groups(group_id),
  expense_id INTEGER REFERENCES expenses(expense_id),
  source_event_id TEXT NOT NULL REFERENCES event_jobs(webhook_event_id),
  action TEXT NOT NULL,
  by_user TEXT NOT NULL,
  before_json TEXT,
  after_json TEXT,
  at TEXT NOT NULL
);

CREATE INDEX jobs_by_state ON event_jobs(state, first_received_at);
CREATE INDEX images_by_sender ON images(group_id, line_user_id, event_at);
CREATE INDEX expenses_by_day ON expenses(group_id, occurred_on, status);
"""

# v2（M3）：唯一 LLM 名額。保留與接受命令在同一短交易完成（SPEC §6.3）。
SCHEMA_V2 = """
CREATE TABLE llm_slot (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  event_id TEXT,
  acquired_at TEXT,
  expires_at TEXT
);
INSERT INTO llm_slot (id) VALUES (1);
CREATE INDEX images_unlinked ON images(expense_id, received_at)
"""

# v3：LLM 名額改為 N 個（LLM_SLOTS），每列＝一個持有中的名額；保留仍在同一短交易內完成。
SCHEMA_V3 = """
DROP TABLE llm_slot;
CREATE TABLE llm_slots (
  event_id TEXT PRIMARY KEY,
  acquired_at TEXT NOT NULL,
  expires_at TEXT NOT NULL
)
"""

# v4（M4b）：還款與一般帳共用 expenses（同一個 #編號序列、audit、改／刪）。
# 還款存成：payer＝還錢的人，唯一一筆 expense_shares＝收錢的人（份額＝金額）。
SCHEMA_V4 = """
ALTER TABLE expenses ADD COLUMN kind TEXT NOT NULL DEFAULT 'expense'
  CHECK (kind IN ('expense','repayment'))
"""

# v5：換匯收據算出的匯率（只供「匯率 平均」參考，不是帳；結算匯率仍只由管理員「匯率 X」設定）。
SCHEMA_V5 = """
CREATE TABLE fx_quotes (
  quote_id INTEGER PRIMARY KEY,
  group_id TEXT NOT NULL REFERENCES groups(group_id),
  source_message_id TEXT NOT NULL,
  twd_minor INTEGER NOT NULL CHECK (twd_minor > 0),
  myr_minor INTEGER NOT NULL CHECK (myr_minor > 0),
  rate TEXT NOT NULL,
  merchant TEXT,
  created_by TEXT NOT NULL,
  source_event_id TEXT NOT NULL REFERENCES event_jobs(webhook_event_id),
  at TEXT NOT NULL,
  UNIQUE (group_id, source_message_id)
)
"""

# v6：機器人送出的記帳結果訊息 id → 帳目編號（使用者引用回覆那則訊息就能改／確認／刪，不用打 #N）。
# 只存 LINE 回給我們的訊息 id，30 天後清掉。
SCHEMA_V6 = """
CREATE TABLE bot_messages (
  group_id TEXT NOT NULL REFERENCES groups(group_id),
  message_id TEXT NOT NULL,
  seq_no INTEGER NOT NULL,
  at TEXT NOT NULL,
  PRIMARY KEY (group_id, message_id, seq_no)
);
CREATE INDEX bot_messages_at ON bot_messages(at)
"""

# v7：等使用者按按鈕回答的問題（多筆清單要合併或分開、幣別、成員是誰…）。
# payload＝已解析好的待記帳內容（JSON）；30 分鐘過期；只有建立者或管理員能選。
SCHEMA_V7 = """
CREATE TABLE pending_choices (
  choice_id TEXT PRIMARY KEY,
  group_id TEXT NOT NULL REFERENCES groups(group_id),
  user_id TEXT NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ('list','currency','member','clarify')),
  payload TEXT NOT NULL,
  state TEXT NOT NULL DEFAULT 'open' CHECK (state IN ('open','done','cancelled')),
  created_at TEXT NOT NULL,
  expires_at TEXT NOT NULL,
  resolved_at TEXT
);
CREATE INDEX pending_choices_user ON pending_choices(group_id, user_id, state)
"""

# v8：pending_choices 加 kind 'multi'（一句話多筆的預覽確認）。SQLite 不能改 CHECK → 換表搬資料。
SCHEMA_V8 = """
CREATE TABLE pending_choices_v8 (
  choice_id TEXT PRIMARY KEY,
  group_id TEXT NOT NULL REFERENCES groups(group_id),
  user_id TEXT NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ('list','currency','member','clarify','multi')),
  payload TEXT NOT NULL,
  state TEXT NOT NULL DEFAULT 'open' CHECK (state IN ('open','done','cancelled')),
  created_at TEXT NOT NULL,
  expires_at TEXT NOT NULL,
  resolved_at TEXT
);
INSERT INTO pending_choices_v8 SELECT choice_id, group_id, user_id, kind, payload, state, created_at, expires_at,
  resolved_at FROM pending_choices;
DROP TABLE pending_choices;
ALTER TABLE pending_choices_v8 RENAME TO pending_choices;
CREATE INDEX pending_choices_user ON pending_choices(group_id, user_id, state)
"""

# v9：pending_choices.kind 不再用 CHECK 限制（新增題型不必每次換表；程式端驗證），加入 'command'（確認後執行指令）。
SCHEMA_V9 = """
CREATE TABLE pending_choices_v9 (
  choice_id TEXT PRIMARY KEY,
  group_id TEXT NOT NULL REFERENCES groups(group_id),
  user_id TEXT NOT NULL,
  kind TEXT NOT NULL,
  payload TEXT NOT NULL,
  state TEXT NOT NULL DEFAULT 'open' CHECK (state IN ('open','done','cancelled')),
  created_at TEXT NOT NULL,
  expires_at TEXT NOT NULL,
  resolved_at TEXT
);
INSERT INTO pending_choices_v9 SELECT choice_id, group_id, user_id, kind, payload, state, created_at, expires_at,
  resolved_at FROM pending_choices;
DROP TABLE pending_choices;
ALTER TABLE pending_choices_v9 RENAME TO pending_choices;
CREATE INDEX pending_choices_user ON pending_choices(group_id, user_id, state)
"""

# v10：學到的說法（語義不明 → 選項 → 記住）；learned_messages＝哪則機器人回覆是「依之前的選擇」回的
SCHEMA_V10 = """
CREATE TABLE learned_phrases (
  id INTEGER PRIMARY KEY,
  group_id TEXT NOT NULL REFERENCES groups(group_id),
  phrase_norm TEXT NOT NULL,
  example_text TEXT NOT NULL DEFAULT '',
  resolved_json TEXT NOT NULL,
  options_json TEXT NOT NULL DEFAULT '[]',
  executable INTEGER NOT NULL DEFAULT 0 CHECK (executable IN (0,1)),
  hits INTEGER NOT NULL DEFAULT 0,
  created_by TEXT NOT NULL,
  created_at TEXT NOT NULL,
  last_used_at TEXT,
  last_used_by TEXT,
  disabled INTEGER NOT NULL DEFAULT 0 CHECK (disabled IN (0,1)),
  UNIQUE (group_id, phrase_norm)
);
CREATE TABLE learned_messages (
  group_id TEXT NOT NULL,
  message_id TEXT NOT NULL,
  learned_id INTEGER NOT NULL REFERENCES learned_phrases(id),
  at TEXT NOT NULL,
  PRIMARY KEY (group_id, message_id)
)
"""

# v11（M4d）：每個群組自己的設定（管理員在群組用按鈕設）。沒有這一列＝未啟用；欄位 NULL＝用 .env 的預設值。
# co_admin_user_ids：JSON 陣列（LINE userId）；setup_step：設定精靈進度（enable／country／dates／members／done）。
SCHEMA_V11 = """
CREATE TABLE group_settings (
  group_id TEXT PRIMARY KEY REFERENCES groups(group_id),
  enabled INTEGER NOT NULL DEFAULT 0 CHECK (enabled IN (0,1)),
  country TEXT CHECK (country IN ('MY','TW')),
  currency TEXT CHECK (currency IN ('MYR','TWD')),
  tz TEXT,
  trip_start TEXT,
  trip_end TEXT,
  expected_members INTEGER CHECK (expected_members > 0),
  retention_until TEXT,
  settle_mentions INTEGER CHECK (settle_mentions IN (0,1)),
  co_admin_user_ids TEXT NOT NULL DEFAULT '[]',
  setup_step TEXT,
  enabled_at TEXT,
  updated_at TEXT NOT NULL
)
"""

# v12（§7.5）：機器人問發話者的問題（記帳句看不懂、事實檢查沒過）→ 送出的訊息 id。
# 原發話者長按回覆那則訊息就能回答（不用 @）；payload＝原句（含 mention 位置）、給 LLM 的原句、已問答過的紀錄、
# 這次的問題；rounds＝已經問了幾次。24 小時後清掉；保存期限到期時一併刪（retention.py）。
SCHEMA_V12 = """
CREATE TABLE clarify_messages (
  group_id TEXT NOT NULL,
  message_id TEXT NOT NULL,
  user_id TEXT NOT NULL,
  payload TEXT NOT NULL,
  rounds INTEGER NOT NULL DEFAULT 1,
  at TEXT NOT NULL,
  PRIMARY KEY (group_id, message_id)
);
CREATE INDEX clarify_messages_at ON clarify_messages(at)
"""

# v13（§8.4a 指定金額分攤）：
# - expense_shares.fixed＝這份是使用者指定的「總共負擔」（1），或平分剩下的錢（0）。
# - expense_shares.item_minor＝歸這人的個人品項金額（「酒 600 是阿明的」；0＝沒有），份額＝品項＋平分的部分。
# 只看份額分不出「誰是指定的、品項多少」（例 280：R 指定 100、M 平分剩下的 180），改金額時要靠這兩欄重算。
# 既有的帳全部是平分 → 預設 0。
SCHEMA_V13 = """
ALTER TABLE expense_shares ADD COLUMN fixed INTEGER NOT NULL DEFAULT 0 CHECK (fixed IN (0,1));
ALTER TABLE expense_shares ADD COLUMN item_minor INTEGER NOT NULL DEFAULT 0 CHECK (item_minor >= 0)
"""



def schema_v14(conn: sqlite3.Connection) -> None:
    """v14（§8.4a 通用分攤格式，2026-12-10）：expenses.split_spec＝分攤規格 JSON
    {"portions": [{"amount": 最小單位, "members": [member_id…]}…], "rest": [member_id…]}；NULL＝平分。
    v13 的指定金額轉進來：fixed=1 的人 → portion {他的份額, [他]}，他不在 rest；item_minor>0 的人 →
    portion {品項金額, [他]}，他也在 rest；rest＝fixed=0 的人。算出來的份額跟 v13 存的一樣。
    expense_shares.fixed／item_minor 不刪、之後不再寫（保留是為了退回 v13 版程式碼時還能寫入）。"""
    conn.execute("ALTER TABLE expenses ADD COLUMN split_spec TEXT")
    rows = conn.execute("SELECT expense_id, member_id, share_minor, fixed, item_minor FROM expense_shares "
                        "WHERE expense_id IN (SELECT expense_id FROM expense_shares WHERE fixed=1 OR item_minor>0) "
                        "ORDER BY expense_id, member_id").fetchall()
    specs: dict[int, dict] = {}
    for r in rows:
        spec = specs.setdefault(r[0], {"portions": [], "rest": []})
        if r[3]:
            spec["portions"].append({"amount": r[2], "members": [r[1]]})
        else:
            spec["rest"].append(r[1])
            if r[4] > 0:
                spec["portions"].append({"amount": r[4], "members": [r[1]]})
    for eid, spec in specs.items():
        conn.execute("UPDATE expenses SET split_spec=? WHERE expense_id=?",
                     (json.dumps(spec, separators=(",", ":")), eid))


# v15（2026-12-10 結算幣別）：
# - group_settings.settle_currency：「結算」預設 TWD（合併台幣）或 original（原幣分開）；既有群組一律 TWD。
# - fx_live_quotes：bot 最近一次查到的兆豐現鈔牌價（不分群組；每個幣別一列，查詢成功就覆蓋）。
#   網頁帳本不連網，改讀這張表；LINE 結算查不到牌價時也退用它。字串存 Decimal；fetched_at＝UTC 查詢時間。
SCHEMA_V15 = """
ALTER TABLE group_settings ADD COLUMN settle_currency TEXT NOT NULL DEFAULT 'TWD'
  CHECK (settle_currency IN ('TWD','original'));
CREATE TABLE fx_live_quotes (
  code TEXT PRIMARY KEY,
  cash_buy TEXT NOT NULL,
  cash_sell TEXT NOT NULL,
  quoted_at TEXT NOT NULL,
  fetched_at TEXT NOT NULL
)
"""

# v16（2026-12-16 群組管理者）：擁有者（ADMIN_USER_IDS）指派朋友當「群組管理者」，朋友在自己的群組啟用記帳。
# - group_settings.owner_user_id：啟用這個群組的人（LINE userId）；NULL＝舊群組（擁有者的，行為不變）。
# - hosts：已核准的群組管理者（approved／revoked）；display_name 只給後台顯示，note＝擁有者產生邀請時寫的備註。
# - host_requests：未啟用群組裡沒核准的人按〔✅ 啟用記帳〕＝申請（同一人＋同一群組只有一列）。
# - host_invites：後台產生的一次性邀請連結（nonce＋到期 unix 秒；簽章在 liff.py purpose=invite）。
# - host_audit：後台／CLI／群組裡對管理者的所有變更（核准、拒絕、撤銷、邀請、啟用…）。
SCHEMA_V16 = """
ALTER TABLE group_settings ADD COLUMN owner_user_id TEXT;
CREATE INDEX group_settings_owner ON group_settings(owner_user_id);
CREATE TABLE hosts (
  host_id INTEGER PRIMARY KEY,
  line_user_id TEXT NOT NULL UNIQUE,
  display_name TEXT NOT NULL DEFAULT '',
  note TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL CHECK (status IN ('approved','revoked')),
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE host_requests (
  request_id INTEGER PRIMARY KEY,
  line_user_id TEXT NOT NULL,
  display_name TEXT NOT NULL DEFAULT '',
  group_id TEXT NOT NULL,
  group_name TEXT NOT NULL DEFAULT '',
  state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending','approved','rejected')),
  created_at TEXT NOT NULL,
  decided_at TEXT,
  UNIQUE (line_user_id, group_id)
);
CREATE INDEX host_requests_state ON host_requests(state, created_at);
CREATE TABLE host_invites (
  invite_id INTEGER PRIMARY KEY,
  nonce TEXT NOT NULL UNIQUE,
  note TEXT NOT NULL DEFAULT '',
  client_req TEXT UNIQUE,
  created_at TEXT NOT NULL,
  expires_at INTEGER NOT NULL,
  used_at TEXT,
  used_by INTEGER REFERENCES hosts(host_id),
  cancelled_at TEXT
);
CREATE TABLE host_audit (
  id INTEGER PRIMARY KEY,
  at TEXT NOT NULL,
  actor TEXT NOT NULL,
  action TEXT NOT NULL,
  host_id INTEGER,
  detail_json TEXT
)
"""

# v17（2026-12-16 群組數上限）：每位群組管理者最多能「同時啟用」幾個群組（1–10）。
# - hosts.max_groups：他的上限；計數＝group_settings.owner_user_id＝他且 enabled=1 的群組（擁有者不受限）。
# - host_invites.max_groups：產生邀請時設定，兌換時成為他的上限。
# 既有的群組管理者、邀請一律補預設 3（ADD COLUMN 的 DEFAULT 直接套到既有列）。
SCHEMA_V17 = """
ALTER TABLE hosts ADD COLUMN max_groups INTEGER NOT NULL DEFAULT 3 CHECK (max_groups BETWEEN 1 AND 10);
ALTER TABLE host_invites ADD COLUMN max_groups INTEGER NOT NULL DEFAULT 3 CHECK (max_groups BETWEEN 1 AND 10)
"""

# v18（2026-12-16 額度快用完改用 API）：LLM 呼叫走訂閱還是 API 的路由狀態，只有一列（id=1）。
# retry_at＝mode=api 時何時起試回訂閱（utc_iso；NULL 或格式壞＝已到期）；reason＝切到 API 的原因；
# detail＝通知／log 用摘要（不含使用者內容）；auth_failed_at＝最近一次判定訂閱權杖失效的時間；
# version＝寫入切到 API 的訊號、試回名額、切回訂閱時 +1（試回靠它判斷期間有沒有新證據）；
# missing_report_noticed_at＝上次發「沒拿到用量資料」通知的時間（限頻）。規則見 app/extractor/route.py。
SCHEMA_V18 = """
CREATE TABLE llm_route (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  mode TEXT NOT NULL DEFAULT 'subscription' CHECK (mode IN ('subscription','api')),
  retry_at TEXT,
  reason TEXT CHECK (reason IS NULL OR reason IN ('seven_day','five_hour','rejected','auth')),
  detail TEXT,
  auth_failed_at TEXT,
  version INTEGER NOT NULL DEFAULT 0,
  missing_report_noticed_at TEXT,
  updated_at TEXT NOT NULL
);
INSERT INTO llm_route (id, mode, updated_at) VALUES (1, 'subscription', strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
"""

# v19（2026-12-17 多幣別，多幣別規格 §5.10，原文未收錄在公開版）：
# 四個擋新幣別的 CHECK 不能 ALTER → 照 SQLite 官方改表程序重建 expenses、group_settings、fx_quotes
# （建新表 → 依欄位名複製、保留原 id → DROP 舊表 → RENAME → 重建索引）。migrate() 在交易外先關 foreign_keys，
# COMMIT 前跑 foreign_key_check。帳目數值完全不動（D4）。
# - expenses.currency：只檢查格式（三個大寫字母）；支不支援由程式（app/currency.py）驗，之後加幣別不用再換表。
# - group_settings：country 拿掉 CHECK（程式驗）；currency 同上；settle_currency＝'original' 或幣別代碼。
# - fx_quotes：換匯收據改成不分方向的幣別對 cur1 < cur2（依代碼排序）＋各自的 minor；paid_code＝客人付出的幣別
#   （只顯示；舊資料 NULL）；rate＝1 cur1 = ? cur2（顯示用）；excluded＝1 不列入平均。舊列 → (MYR, myr_minor,
#   TWD, twd_minor)（MYR < TWD，rate 意義不變）。
# - fx_live_quotes.batch：兆豐同一次查詢的批次 id（交叉匯率兩端要同一批，D12）；舊列設成 fetched_at。
# - fx_rates_set：管理員匯率「1 code = num／den base」；groups.fx_rate 非空 → (MYR, TWD, fx_rate, 1, 'migration')。
#   之後不再讀寫 groups.fx_rate（D11；欄位留著不刪）。
_V19_EXPENSES = """
CREATE TABLE expenses_v19 (
  expense_id INTEGER PRIMARY KEY,
  group_id TEXT NOT NULL REFERENCES groups(group_id),
  seq_no INTEGER NOT NULL CHECK (seq_no > 0),
  payer_member_id INTEGER NOT NULL REFERENCES members(member_id),
  amount_minor INTEGER NOT NULL CHECK (amount_minor > 0),
  currency TEXT NOT NULL CHECK (currency GLOB '[A-Z][A-Z][A-Z]'),
  merchant TEXT,
  description TEXT,
  category TEXT,
  occurred_on TEXT NOT NULL,
  source TEXT NOT NULL CHECK (source IN ('image','text')),
  source_event_id TEXT NOT NULL REFERENCES event_jobs(webhook_event_id),
  source_item_index INTEGER NOT NULL CHECK (source_item_index >= 0),
  raw_extraction TEXT,
  needs_review INTEGER NOT NULL DEFAULT 0 CHECK (needs_review IN (0,1)),
  status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','deleted')),
  created_by TEXT NOT NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  kind TEXT NOT NULL DEFAULT 'expense' CHECK (kind IN ('expense','repayment')),
  split_spec TEXT,
  UNIQUE (group_id, seq_no),
  UNIQUE (source_event_id, source_item_index)
)"""

_V19_GROUP_SETTINGS = """
CREATE TABLE group_settings_v19 (
  group_id TEXT PRIMARY KEY REFERENCES groups(group_id),
  enabled INTEGER NOT NULL DEFAULT 0 CHECK (enabled IN (0,1)),
  country TEXT,
  currency TEXT CHECK (currency GLOB '[A-Z][A-Z][A-Z]'),
  tz TEXT,
  trip_start TEXT,
  trip_end TEXT,
  expected_members INTEGER CHECK (expected_members > 0),
  retention_until TEXT,
  settle_mentions INTEGER CHECK (settle_mentions IN (0,1)),
  co_admin_user_ids TEXT NOT NULL DEFAULT '[]',
  setup_step TEXT,
  enabled_at TEXT,
  updated_at TEXT NOT NULL,
  settle_currency TEXT NOT NULL DEFAULT 'TWD'
    CHECK (settle_currency = 'original' OR settle_currency GLOB '[A-Z][A-Z][A-Z]'),
  owner_user_id TEXT
)"""

_V19_FX_QUOTES = """
CREATE TABLE fx_quotes_v19 (
  quote_id INTEGER PRIMARY KEY,
  group_id TEXT NOT NULL REFERENCES groups(group_id),
  source_message_id TEXT NOT NULL,
  cur1 TEXT NOT NULL CHECK (cur1 GLOB '[A-Z][A-Z][A-Z]'),
  cur1_minor INTEGER NOT NULL CHECK (cur1_minor > 0),
  cur2 TEXT NOT NULL CHECK (cur2 GLOB '[A-Z][A-Z][A-Z]'),
  cur2_minor INTEGER NOT NULL CHECK (cur2_minor > 0),
  paid_code TEXT CHECK (paid_code IS NULL OR paid_code IN (cur1, cur2)),
  rate TEXT NOT NULL,
  excluded INTEGER NOT NULL DEFAULT 0 CHECK (excluded IN (0,1)),
  merchant TEXT,
  created_by TEXT NOT NULL,
  source_event_id TEXT NOT NULL REFERENCES event_jobs(webhook_event_id),
  at TEXT NOT NULL,
  CHECK (cur1 < cur2),
  UNIQUE (group_id, source_message_id)
)"""

_V19_FX_RATES_SET = """
CREATE TABLE fx_rates_set (
  group_id TEXT NOT NULL REFERENCES groups(group_id),
  code TEXT NOT NULL CHECK (code GLOB '[A-Z][A-Z][A-Z]'),
  base TEXT NOT NULL CHECK (base GLOB '[A-Z][A-Z][A-Z]'),
  num TEXT NOT NULL,
  den TEXT NOT NULL,
  by_user TEXT NOT NULL,
  at TEXT NOT NULL,
  CHECK (code <> base),
  PRIMARY KEY (group_id, code, base)
)"""


def _rebuild(conn: sqlite3.Connection, table: str, create_sql: str, columns: dict[str, str]) -> None:
    """SQLite 官方改表程序：新表 → 依欄位名複製（columns：新欄位 → 舊表的取值運算式）→ DROP → RENAME。
    呼叫端負責重建索引。需要 foreign_keys OFF（migrate 已處理），否則 DROP 被引用的表會失敗。"""
    new = f"{table}_v19"
    conn.execute(create_sql)
    cols = ", ".join(columns)
    exprs = ", ".join(columns.values())
    conn.execute(f"INSERT INTO {new} ({cols}) SELECT {exprs} FROM {table}")   # 表名、欄位名都是程式內固定字串
    conn.execute(f"DROP TABLE {table}")
    conn.execute(f"ALTER TABLE {new} RENAME TO {table}")


def schema_v19(conn: sqlite3.Connection) -> None:
    same = lambda names: {n: n for n in names}      # noqa: E731
    _rebuild(conn, "expenses", _V19_EXPENSES, same(
        ["expense_id", "group_id", "seq_no", "payer_member_id", "amount_minor", "currency", "merchant",
         "description", "category", "occurred_on", "source", "source_event_id", "source_item_index",
         "raw_extraction", "needs_review", "status", "created_by", "created_at", "updated_at", "kind",
         "split_spec"]))
    conn.execute("CREATE INDEX expenses_by_day ON expenses(group_id, occurred_on, status)")
    _rebuild(conn, "group_settings", _V19_GROUP_SETTINGS, same(
        ["group_id", "enabled", "country", "currency", "tz", "trip_start", "trip_end", "expected_members",
         "retention_until", "settle_mentions", "co_admin_user_ids", "setup_step", "enabled_at", "updated_at",
         "settle_currency", "owner_user_id"]))
    conn.execute("CREATE INDEX group_settings_owner ON group_settings(owner_user_id)")
    _rebuild(conn, "fx_quotes", _V19_FX_QUOTES, {
        "quote_id": "quote_id", "group_id": "group_id", "source_message_id": "source_message_id",
        "cur1": "'MYR'", "cur1_minor": "myr_minor", "cur2": "'TWD'", "cur2_minor": "twd_minor",
        "paid_code": "NULL", "rate": "rate", "excluded": "0", "merchant": "merchant", "created_by": "created_by",
        "source_event_id": "source_event_id", "at": "at"})
    conn.execute("ALTER TABLE fx_live_quotes ADD COLUMN batch TEXT")
    conn.execute("UPDATE fx_live_quotes SET batch = fetched_at")
    conn.execute(_V19_FX_RATES_SET)
    conn.execute("INSERT INTO fx_rates_set (group_id, code, base, num, den, by_user, at) "
                 "SELECT group_id, 'MYR', 'TWD', fx_rate, '1', 'migration', ? FROM groups "
                 "WHERE fx_rate IS NOT NULL AND fx_rate <> ''", (utc_iso(),))


# v20（2026-12-18 擁有者後台補完，擁有者後台規格 §5.1、§5.3、§5.4、§5.5）：一次加好整個功能要的表與欄位。
# - llm_usage：每個真的起來的模型子程序一列（只有數字與群組，不存訊息內容）。token 四欄一起有或一起 NULL；
#   NULL＝不知道（沒有 result 事件、欄位缺），0＝真的是 0。cost_usd NULL＝不知道。
# - usage_alerts：用量暴增通知去重。scope＝'group:<group_id>' 或 'all'（不用 NULL：複合主鍵允許 NULL，去重會失效）；
#   day＝那一列 at 在 TZ_DISPLAY 的日期；kind 目前只有 calls。
# - group_settings.suspended_at／suspend_prev_enabled：擁有者暫停的時間、暫停當下 enabled 的值（0／1）。
# - app_heartbeat：單列（id=1）程序啟動時間、pid、版本、worker 最後心跳。
SCHEMA_V20 = """
CREATE TABLE llm_usage (
  usage_id INTEGER PRIMARY KEY,
  at TEXT NOT NULL,
  group_id TEXT,
  kind TEXT NOT NULL CHECK (kind IN ('image','text','fx')),
  route TEXT NOT NULL CHECK (route IN ('subscription','api')),
  model TEXT NOT NULL,
  outcome TEXT NOT NULL CHECK (outcome IN ('ok','error','timeout','cancelled')),
  input_tokens INTEGER,
  output_tokens INTEGER,
  cache_read_tokens INTEGER,
  cache_write_tokens INTEGER,
  cost_usd REAL
);
CREATE INDEX llm_usage_by_group ON llm_usage(group_id, at);
CREATE INDEX llm_usage_by_at ON llm_usage(at);
CREATE TABLE usage_alerts (
  scope TEXT NOT NULL,
  day TEXT NOT NULL,
  kind TEXT NOT NULL,
  at TEXT NOT NULL,
  PRIMARY KEY (scope, day, kind)
);
ALTER TABLE group_settings ADD COLUMN suspended_at TEXT;
ALTER TABLE group_settings ADD COLUMN suspend_prev_enabled INTEGER CHECK (suspend_prev_enabled IN (0,1));
CREATE TABLE app_heartbeat (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  started_at TEXT,
  pid INTEGER,
  version TEXT,
  worker_at TEXT
)
"""

# v21（2026-12-18 最終報告＋到期自動刪除，settlement-report 規格 §5.1、§5.5、§5.5c、§5.7a）：一次加好整個功能要的欄位與表。
# - group_settings.trip_started_at：這趟的起算時間（UTC）；「沒填回程日＝起算日＋60」用它（enabled_at 另有「啟用過沒」
#   的用途，不動）。既有列回填＝enabled_at；〔結束這趟〕時改成當下。
# - group_settings.delete_extended：〔延後 14 天〕用過沒（0／1，只能一次）。
# - group_settings.delete_notice_at：刪除前 7 天的預告推播成功的時間（UTC）；NULL＝還沒預告（安全閥：bot 在群組就不刪）。
# - group_settings.delete_announced_on：最近一次對使用者公告過的刪除日（群組當地日期）；實際刪除日不會早於它（只升不降）。
# - group_settings.delete_requested_at：管理員按〔確定刪除〕的時間；worker 下一輪才真的刪，期間不收新事件。
# - group_settings.delete_last_try_on：排程最近一次嘗試的群組當地日期（同一天成功一次就不再處理）。
# - group_settings.bot_left_at：bot 已不在群組的時間（退群成功或被踢）；之後收到這群組任何事件就清掉。
# - groups.trip_ref：旅程記號（隨機 6 碼；group_conf.new_trip_ref），放進記帳卡 postback、修改連結、刪除按鈕與簽章連結，
#   換旅程或刪除重建後舊卡／舊連結對不上。既有列＝'legacy'（上線前沒帶記號的舊卡只在 legacy 群組有效）。
# - pending_file_deletes：刪不掉、要重試的檔案。kind＝file：本機檔案的完整路徑；mirror：備份鏡像的收據，
#   path 存 message_id 檔名（鏡像端目錄由 scripts/backup.py 決定）。
# - deleted_groups：整群刪除的墓碑。ref＝llm_usage 改寫成的匿名代號（deleted:<12 碼>）；不存 groupId、不存群組名稱。
# 升上 v21 時 migrate() 在 COMMIT 後另跑一次 VACUUM（交易內不能 VACUUM），清掉開 secure_delete 之前留下的歷史空頁。
SCHEMA_V21 = """
ALTER TABLE group_settings ADD COLUMN trip_started_at TEXT;
ALTER TABLE group_settings ADD COLUMN delete_extended INTEGER NOT NULL DEFAULT 0 CHECK (delete_extended IN (0,1));
ALTER TABLE group_settings ADD COLUMN delete_notice_at TEXT;
ALTER TABLE group_settings ADD COLUMN delete_announced_on TEXT;
ALTER TABLE group_settings ADD COLUMN delete_requested_at TEXT;
ALTER TABLE group_settings ADD COLUMN delete_last_try_on TEXT;
ALTER TABLE group_settings ADD COLUMN bot_left_at TEXT;
UPDATE group_settings SET trip_started_at = enabled_at;
ALTER TABLE groups ADD COLUMN trip_ref TEXT;
UPDATE groups SET trip_ref = 'legacy';
CREATE TABLE pending_file_deletes (
  id INTEGER PRIMARY KEY,
  path TEXT NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ('file','mirror')),
  at TEXT NOT NULL
);
CREATE TABLE deleted_groups (
  ref TEXT PRIMARY KEY,
  owner_user_id TEXT,
  deleted_at TEXT NOT NULL,
  reason TEXT NOT NULL
)
"""
VACUUM_AT = 21          # 從這版以前升上來（含全新 DB）時，COMMIT 後 VACUUM 一次

# v22（2026-12-19「幫家人或朋友加入」，virtual-members 規格 §5.2）：members 一次加好兩期要的五欄，全部 ADD COLUMN
# （不重建表；既有列＝真人、算進全部分）。
# - kind：line＝真人、virtual＝別人代加入（沒有 LINE 帳號）、void＝作廢列。「是不是真人」只看這一欄（app/virtual.py）。
#   代加入的列 line_user_id 存合成值 virtual:<隨機碼>、作廢列 void:<隨機碼>（NOT NULL＋UNIQUE 照舊成立）；
#   合成值不給使用者、模型、報告看。
# - in_default：算不算進「全部分」。
# - caretaker_id：負責人（只有 kind='virtual' 才有值；程式保證指向同群組有效的真人，外鍵只保證編號存在）。
#   ADD COLUMN 帶 REFERENCES 時 SQLite 要求預設值是 NULL，所以這欄不給 DEFAULT。
# - settle_joint：跟負責人一起結算（v23 起才會是 1）。
# - claim_info：本人接手當下的快照（JSON；第二期才寫）。NULL＝沒被接手過。
SCHEMA_V22 = """
ALTER TABLE members ADD COLUMN kind TEXT NOT NULL DEFAULT 'line' CHECK (kind IN ('line','virtual','void'));
ALTER TABLE members ADD COLUMN in_default INTEGER NOT NULL DEFAULT 1 CHECK (in_default IN (0,1));
ALTER TABLE members ADD COLUMN caretaker_id INTEGER REFERENCES members(member_id);
ALTER TABLE members ADD COLUMN settle_joint INTEGER NOT NULL DEFAULT 0 CHECK (settle_joint IN (0,1));
ALTER TABLE members ADD COLUMN claim_info TEXT
"""

# v23（2026-12-22「一起結算」，joint-settlement 規格 §5.1）：members 加兩欄（ADD COLUMN；既有列＝沒有組）。
# - settle_group：真人的組號＝組內真人最小的 member_id；沒有組＝NULL。代加入的人不填，由負責人推出來（settle_joint）。
# - settle_rev：有人離開組、或被邀的人按〔不要〕時 +1；邀請按鈕帶著它判斷過期。
SCHEMA_V23 = """
ALTER TABLE members ADD COLUMN settle_group INTEGER;
ALTER TABLE members ADD COLUMN settle_rev INTEGER NOT NULL DEFAULT 0
"""

# v24（2026-12-22 收款帳號，remittance-info 規格 §5.1）：members 加兩欄（ADD COLUMN；NULL＝沒填）。本人在網頁填
# （app/remit.py），敏感資料：只給還款網頁裡要付錢的人與本人看。
SCHEMA_V24 = """
ALTER TABLE members ADD COLUMN remit_bank TEXT;
ALTER TABLE members ADD COLUMN remit_account TEXT
"""

# 第 N 個元素把 user_version 從 N 升到 N+1；只能往後加，不改舊的。字串＝SQL（以 ; 分句），函式＝收 conn 的轉換。
MIGRATIONS: list = [SCHEMA_V1, SCHEMA_V2, SCHEMA_V3, SCHEMA_V4, SCHEMA_V5, SCHEMA_V6, SCHEMA_V7, SCHEMA_V8, SCHEMA_V9,
                    SCHEMA_V10, SCHEMA_V11, SCHEMA_V12, SCHEMA_V13, schema_v14, SCHEMA_V15, SCHEMA_V16, SCHEMA_V17,
                    SCHEMA_V18, schema_v19, SCHEMA_V20, SCHEMA_V21, SCHEMA_V22, SCHEMA_V23,
                    SCHEMA_V24]


class MigrationError(RuntimeError):
    """migration 後外鍵檢查有結果（資料有孤兒列）；整個 migration 已 ROLLBACK。"""


def utc_iso(dt: datetime | None = None) -> str:
    """固定格式 UTC 時間字串（可直接字串比較大小）。"""
    dt = (dt or datetime.now(UTC)).astimezone(UTC)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def parse_iso(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


IGNORED_EVENT_KEYS = ("type", "timestamp", "webhookEventId", "mode", "source", "deliveryContext")
IGNORED_MESSAGE_KEYS = ("id", "type", "quotedMessageId")


def ignored_stub(payload: dict) -> dict:
    """機器人沒理的訊息（沒 @、不是給機器人的）：只留之後用得到的欄位（事件 id、類型、時間、發話者、
    message id／類型／引用的 id），訊息文字、mention、貼圖內容等全部丟掉（隱私；SPEC §9.3）。"""
    out = {k: payload[k] for k in IGNORED_EVENT_KEYS if k in payload}
    if isinstance(payload.get("message"), dict):
        out["message"] = {k: payload["message"][k] for k in IGNORED_MESSAGE_KEYS if k in payload["message"]}
    out["stripped"] = True
    return out


def close_event(conn: sqlite3.Connection, event_id: str, state: str, reply_status: str | None,
                error_code: str | None = None, result: dict | None = None, ignored: bool = False) -> None:
    """結束事件並清掉 payload 內的 reply token（呼叫端持有交易）。只碰 event_jobs：沒有分帳那些表的資料庫也能用。
    ignored：機器人沒理的訊息 → payload 只留 ignored_stub（不留訊息文字）。
    分帳的事件一律走 finish_job，直接呼叫這支會漏掉作廢下一題。"""
    row = conn.execute(
        "SELECT payload_json FROM event_jobs WHERE webhook_event_id=?", (event_id,)
    ).fetchone()
    payload = json.loads(row["payload_json"])
    payload.pop("replyToken", None)
    if ignored and payload.get("type") == "message":
        payload = ignored_stub(payload)
    conn.execute(
        "UPDATE event_jobs SET state=?, reply_status=COALESCE(?, reply_status), "
        "error_code=?, result_json=?, payload_json=?, updated_at=? WHERE webhook_event_id=?",
        (state, reply_status, error_code,
         json.dumps(result, ensure_ascii=False) if result is not None else None,
         json.dumps(payload, ensure_ascii=False), utc_iso(), event_id),
    )


def finish_job(conn: sqlite3.Connection, event_id: str, state: str, reply_status: str | None,
               error_code: str | None = None, result: dict | None = None, ignored: bool = False) -> None:
    """分帳的結束事件：close_event＋作廢沒送出的下一題（同一個交易，呼叫端持有）。
    沒做完就結束（過期、逾時、出錯）→ 這個事件在「接著記這筆」或長按回覆的提問底下出了但沒送出的下一題作廢：
    原本那張卡可以再按（提問可以再回覆），那題還開著的話打字會答到它，再按卡片就記兩筆（RD-05、RD-07）。"""
    close_event(conn, event_id, state, reply_status, error_code, result, ignored)
    if state in ("expired", "failed"):
        conn.execute(
            "UPDATE pending_choices SET state='cancelled', resolved_at=? WHERE state='open' AND choice_id IN ("
            "SELECT json_extract(payload, '$.next_choice') FROM pending_choices WHERE kind='vm_go' AND state='open' "
            "AND group_id=(SELECT group_id FROM event_jobs WHERE webhook_event_id=?) "
            "AND json_extract(payload, '$.next_by_event')=? "
            "UNION ALL SELECT json_extract(payload, '$.next_choice') FROM clarify_messages "
            "WHERE group_id=(SELECT group_id FROM event_jobs WHERE webhook_event_id=?) "
            "AND json_extract(payload, '$.by_event')=?)", (utc_iso(), event_id, event_id, event_id, event_id))


def save_understanding(conn: sqlite3.Connection, event_id: str, text: str) -> None:
    """模型對這則訊息的理解（TEXT_SCHEMA 的 understanding，含訊息內容）存在事件原文 payload_json 的
    llm_understanding：到期整群刪除（app/deletion.py）時跟原文一起刪掉。app log 不記內容。"""
    conn.execute("UPDATE event_jobs SET payload_json=json_set(payload_json, '$.llm_understanding', ?) "
                 "WHERE webhook_event_id=?", (text, event_id))


def connect(path: Path) -> sqlite3.Connection:
    # isolation_level=None：自行用 BEGIN 控制交易
    conn = sqlite3.connect(path, timeout=5, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    # 刪除的內容當場清零（不留在空頁、被每日備份帶走；settlement-report §5.5）
    conn.execute("PRAGMA secure_delete = ON")
    return conn


def _vacuum(conn: sqlite3.Connection) -> None:
    conn.execute("VACUUM")


def vacuum_marker(path: Path) -> Path:
    """「VACUUM 還沒成功」的記號檔（DB 同目錄）；在就代表下次 migrate() 要再試。"""
    return path.with_name(path.name + ".vacuum-pending")


def migrate(path: Path, migrations: list | None = None, vacuum_at: int = VACUUM_AT) -> int:
    """把資料庫升到最新版，回傳版本。migrations：None＝分帳的 MIGRATIONS；別的資料庫傳自己的清單。
    vacuum_at：從這版以前升上來時 VACUUM 一次；0＝完全不做（VACUUM_AT 是分帳的版本號，傳自己的清單時要一起傳）。"""
    steps = MIGRATIONS if migrations is None else migrations
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = connect(path)
    try:
        # 重建被外鍵引用的表（v19）要關外鍵；交易內改不了，所以在 BEGIN 前關（只影響這條連線，平常照舊 ON）
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute("BEGIN IMMEDIATE")
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        for i in range(version, len(steps)):
            step = steps[i]
            if callable(step):
                step(conn)
            else:
                for stmt in step.split(";"):
                    if stmt.strip():
                        conn.execute(stmt)
            conn.execute(f"PRAGMA user_version = {i + 1}")
        if version < len(steps) and (bad := conn.execute("PRAGMA foreign_key_check").fetchall()):
            raise MigrationError(f"外鍵檢查失敗（{len(bad)} 列），例：{tuple(bad[0])}")
        pending = vacuum_marker(path)
        if version < vacuum_at <= len(steps):
            pending.touch()         # COMMIT 前先留記號：提交後、VACUUM 前當機，下次啟動照樣會補跑
        conn.execute("COMMIT")
        final = conn.execute("PRAGMA user_version").fetchone()[0]
        if vacuum_at and pending.exists():
            try:
                _vacuum(conn)       # 交易外才能跑；升上來那次跑一次，失敗就留記號、下次啟動再試
                pending.unlink(missing_ok=True)
            except sqlite3.Error as e:      # 例：備份正在讀 → 忙碌。migration 已提交，不擋啟動
                log.warning("v%d VACUUM 失敗（migration 已完成，下次啟動再試）：%s", vacuum_at, e)
                pending.touch()
        return final
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


class Database:
    def __init__(self, path: Path):
        self.path = path

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        conn = connect(self.path)
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def snapshot(self) -> Iterator[sqlite3.Connection]:
        """唯讀一致性讀取（網頁帳本）：query_only 連線＋單一讀取交易，交易內每個查詢看到同一個版本（WAL）。
        結束一律 ROLLBACK，不寫任何東西。"""
        conn = connect(self.path)
        try:
            conn.execute("PRAGMA query_only = ON")
            conn.execute("BEGIN")
            # BEGIN 還沒固定版本，第一次讀才算；查 sqlite_master 是因為每個資料庫都有
            conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchall()
            yield conn
        finally:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            conn.close()

    @contextmanager
    def write(self) -> Iterator[sqlite3.Connection]:
        """BEGIN IMMEDIATE 短交易；例外時 rollback。"""
        conn = connect(self.path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()
