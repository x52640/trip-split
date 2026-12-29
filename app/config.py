"""設定：讀環境變數與 .env（環境變數優先）。機密可改用 *_FILE 指向檔案。"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from .currency import CODES


def _parse_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip()
        if value[:1] in ("'", '"') and value[-1:] == value[:1] and len(value) >= 2:
            value = value[1:-1]
        else:
            # 去掉行尾註解（「值  # 說明」）
            for sep in (" #", "\t#"):
                if sep in value:
                    value = value.split(sep, 1)[0].rstrip()
            if value.startswith("#"):
                value = ""
        values[key.strip()] = value
    return values


def _secret(env: dict[str, str], name: str) -> str:
    plain = env.get(name, "").strip()
    file_path = env.get(f"{name}_FILE", "").strip()
    if plain and file_path:
        raise ValueError(f"{name} 與 {name}_FILE 只能擇一設定")
    if file_path:
        plain = Path(file_path).expanduser().read_text(encoding="utf-8").strip()
    if not plain:
        raise ValueError(f"缺少 {name}（或 {name}_FILE）")
    return plain


def _optional_secret(env: dict[str, str], name: str) -> str:
    """跟 _secret 一樣（值或 *_FILE 擇一），但沒設定回空字串。"""
    if not (env.get(name, "").strip() or env.get(f"{name}_FILE", "").strip()):
        return ""
    return _secret(env, name)


def _csv(value: str) -> frozenset[str]:
    return frozenset(v.strip() for v in value.split(",") if v.strip())


def _currency(value: str) -> str:
    """DEFAULT_CURRENCY：幣別表裡任何一個（多幣別 §5.1）。"""
    value = value.strip().upper()
    if value not in CODES:
        raise ValueError(f"DEFAULT_CURRENCY 只能是支援的幣別（{'、'.join(CODES)}）")
    return value


def _base_url(value: str, name: str) -> str:
    """對外網址（例 https://linebot.example.com）：空白＝沒設定；要 https、不能帶路徑以外的查詢／錨點。"""
    value = value.strip().rstrip("/")
    if value and (not value.startswith("https://") or len(value) <= len("https://") or any(c in value for c in "?#")):
        raise ValueError(f"{name} 必須是 https:// 開頭的網址（不含 ? 或 #），例 https://linebot.example.com")
    return value


def _abs_path(value: str, name: str) -> str:
    value = value.strip()
    if value and not Path(value).is_absolute():
        raise ValueError(f"{name} 必須是絕對路徑")
    return value


def _fraction(value: str, name: str, default: float) -> float:
    """門檻：0 < 值 ≤ 1（空白＝預設）。"""
    raw = value.strip()
    try:
        v = float(raw) if raw else default
    except ValueError:
        raise ValueError(f"{name} 必須是 0 到 1 之間的數字（例 0.95）") from None
    if not (0 < v <= 1):     # NaN 也擋掉
        raise ValueError(f"{name} 必須大於 0 且不超過 1（例 0.95）")
    return v


def _positive_int(value: str, name: str, default: int) -> int:
    """正整數（空白＝預設）。"""
    raw = value.strip()
    try:
        v = int(raw) if raw else default
    except ValueError:
        raise ValueError(f"{name} 必須是正整數（例 {default}）") from None
    if v < 1:
        raise ValueError(f"{name} 必須是正整數（例 {default}）")
    return v


GROUP_DELETION_MODES = ("off", "dry_run", "on")     # 第一個＝預設


def _choice(value: str, name: str, choices: tuple[str, ...]) -> str:
    """固定選項之一（不分大小寫；空白＝第一個）。"""
    v = value.strip().lower() or choices[0]
    if v not in choices:
        raise ValueError(f"{name} 只能是 {'／'.join(choices)}（目前：{value.strip()}）")
    return v


def _positive_float(value: str, name: str, default: float) -> float:
    """正數（空白＝預設）。"""
    raw = value.strip()
    try:
        v = float(raw) if raw else default
    except ValueError:
        raise ValueError(f"{name} 必須是正數（例 {default:g}）") from None
    if not (0 < v < float("inf")):     # NaN 也擋掉
        raise ValueError(f"{name} 必須是正數（例 {default:g}）")
    return v


def _backup_purge_days(env: dict[str, str]) -> int:
    """備份完全清除天數（只拿來寫文案；scripts/backup.py 自己讀同樣的變數）。壞值 → 預設 14，不擋啟動。"""
    def num(name: str, default: int) -> int:
        try:
            v = int((env.get(name) or "").strip() or default)
        except ValueError:
            return default
        return v if v > 0 else default
    keep = num("BACKUP_KEEP_DAYS", 14)
    if (env.get("BACKUP_MIRROR_DIR") or "").strip():
        return max(keep, num("BACKUP_MIRROR_KEEP_DAYS", keep))
    return keep


def _path_or_empty(env: dict[str, str], name: str) -> str:
    return _abs_path(str(Path(v).expanduser()) if (v := env.get(name, "").strip()) else "", name)


@dataclass(frozen=True)
class Settings:
    line_channel_secret: str
    line_channel_access_token: str
    allowed_group_ids: frozenset[str]
    data_dir: Path
    command_budget_sec: float = 40
    reply_reserve_sec: float = 5
    max_image_bytes: int = 10 * 1024 * 1024
    image_download_timeout_sec: float = 20
    image_download_concurrency: int = 2
    # M3：成員、記帳、讀圖
    admin_user_ids: frozenset[str] = frozenset()
    expected_member_count: int = 4
    default_currency: str = "MYR"
    max_amount_minor: int = 100_000_000
    tz_display: str = "Asia/Kuala_Lumpur"
    image_lookback_min: float = 10
    image_unlinked_ttl_min: float = 30
    settle_mentions: bool = True    # 結算後加一則 @ 誰要轉給誰（textV2）
    image_retention_until: date = date(2027, 1, 31)   # 這天（TZ_DISPLAY）起刪已入帳收據圖片與事件原文
    max_images_per_request: int = 3
    claude_bin: str = ""                 # 絕對路徑；空白＝讀圖功能停用
    claude_token_file: str = ""          # 只存路徑；權杖每次呼叫時才讀
    claude_model: str = "sonnet"
    claude_text_model: str = ""          # 空白＝同 claude_model
    extract_timeout_sec: float = 30
    extract_text_timeout_sec: float = 25
    settle_flex: bool = True             # 結算、說明用 Flex 卡片（False＝純文字）
    llm_slots: int = 3                   # 讀圖與文字意圖共用的 LLM 名額
    sandbox_dir: Path | None = None
    # 額度快用完改用 API（spec quota-api-fallback §5.1）：API 金鑰檔空白＝不啟用切換（只用訂閱）
    anthropic_api_key_file: str = ""     # 只存路徑；金鑰每次呼叫時才讀
    quota_switch_five_hour: float = 0.95
    quota_switch_seven_day: float = 0.95
    telegram_bot_token_file: str = ""    # 兩個都設才發 Telegram 通知；沒設只寫 log
    telegram_chat_id: str = ""
    # ChatGPT（openai-fallback 規格 §5.9）：空白＝關閉
    openai_credentials_file: str = ""    # 只存路徑；憑證每次用時才讀
    openai_model: str = "gpt-6.2-sol"
    # 模型用量（擁有者後台規格 §5.2、§5.3）：暴增通知只看呼叫次數；金額估算的台幣匯率
    usage_alert_group_daily_calls: int = 100     # 單一群組一天（TZ_DISPLAY）的模型呼叫次數門檻
    usage_alert_total_daily_calls: int = 300     # 全部群組一天的門檻
    usage_alert_skip_owner: bool = False         # 1＝擁有者自己的群組不發單群組通知（全站照算）
    usage_usd_twd: float = 32.0                  # 估算金額的台幣匯率（台幣＝美金 × 這個）
    app_version: str = ""                        # 部署時寫進 .env 的版本字串（後台系統狀態顯示；空白＝不顯示）
    # 到期自動刪除總開關（settlement-report §5.0）：off＝不推預告、不自動刪；dry_run＝只算清單通知擁有者；on＝真的做
    group_deletion: str = "off"
    # 備份裡的副本幾天內完全消失（settlement-report §5.8）＝max(BACKUP_KEEP_DAYS, 鏡像有開時 BACKUP_MIRROR_KEEP_DAYS)
    backup_purge_days: int = 14
    # M4c：LIFF 記帳表單（兩個都設才啟用；連結簽章金鑰由 LINE_CHANNEL_SECRET 衍生）
    liff_id: str = ""
    line_login_channel_id: str = ""
    # M5：網頁帳本（另一個 LIFF app，同一個 LINE Login 頻道；LIFF_LEDGER_ID＋LINE_LOGIN_CHANNEL_ID 都設才啟用）
    liff_ledger_id: str = ""
    ledger_signing_key: str = ""         # 收據短效網址的 HMAC 金鑰；空白＝由 LINE_CHANNEL_SECRET 衍生
    # 說明網頁（GET /help）的對外網址前綴；空白＝聊天裡的說明照舊回多張說明卡（頁面本身照樣提供）
    public_base_url: str = ""
    # M4d：群組設定套用後的值（group_conf.for_group 產生；.env 載入時都是預設）
    max_split: int = 4                                  # 每筆分攤上限（群組人數，最少 4）
    co_admin_user_ids: frozenset[str] = frozenset()     # 該群組的共同管理員
    group_owner_user_id: str = ""                       # 該群組的「群組管理者」（啟用的人、且仍是已核准的；2026-12-16）
    settle_currency: str = "TWD"                        # 「結算」預設：TWD＝合併台幣、original＝原幣分開（群組設定）
    group: object | None = None                         # group_conf.GroupConf；None＝沒套群組設定
    env_base: object | None = None                      # 套用群組設定前的 .env 設定（Settings）
    bot_name: str = ""                                  # 機器人在 LINE 上的顯示名稱（worker 向 LINE 查到才有）

    def __repr__(self) -> str:  # 避免機密進 log
        return f"Settings(groups={len(self.allowed_group_ids)}, data_dir={self.data_dir})"

    def is_admin(self, user_id: str | None) -> bool:
        """管理員：擁有者（ADMIN_USER_IDS，任何群組）、這個群組的群組管理者、或這個群組的共同管理員。"""
        return bool(user_id) and (user_id in self.admin_user_ids or user_id == self.group_owner_user_id
                                  or user_id in self.co_admin_user_ids)

    def is_owner_admin(self, user_id: str | None) -> bool:
        """這個群組的「管理員本人」：擁有者（ADMIN_USER_IDS），或這個群組的群組管理者（只在他啟用的群組）。
        指派共同管理員、停用群組、退出群組用這個；共同管理員不算。"""
        return bool(user_id) and (user_id in self.admin_user_ids or user_id == self.group_owner_user_id)

    def is_global_owner(self, user_id: str | None) -> bool:
        """只有 ADMIN_USER_IDS 本人（任何群組都一樣）：後台、指派群組管理者、除錯／示範指令。"""
        return bool(user_id) and user_id in self.admin_user_ids

    @property
    def base(self) -> "Settings":
        return self.env_base or self  # type: ignore[return-value]

    @property
    def liff_enabled(self) -> bool:
        return bool(self.liff_id and self.line_login_channel_id)

    @property
    def ledger_enabled(self) -> bool:
        return bool(self.liff_ledger_id and self.line_login_channel_id)

    @property
    def db_path(self) -> Path:
        return self.data_dir / "ledger.db"

    @property
    def llm_prefer_file(self) -> Path:
        """擁有者選「先用哪個 AI」的開關檔（app/extractor/prefer.py）；有設 openai_credentials_file 才會讀。"""
        return self.data_dir / "llm-prefer.json"

    @property
    def learning_log(self) -> Path:
        """語義不明／學到的說法審查紀錄（不含 userId）。"""
        return self.data_dir.parent / "logs" / "learning.jsonl"

    @property
    def images_dir(self) -> Path:
        return self.data_dir / "images"

    @property
    def sandbox_root(self) -> Path:
        return self.sandbox_dir or (self.data_dir.parent / "sandbox")

    @classmethod
    def load(cls, env_file: str | Path | None = None) -> "Settings":
        env_path = Path(env_file or os.environ.get("ENV_FILE", ".env"))
        env = {**_parse_env_file(env_path), **os.environ}
        return cls(
            line_channel_secret=_secret(env, "LINE_CHANNEL_SECRET"),
            line_channel_access_token=_secret(env, "LINE_CHANNEL_ACCESS_TOKEN"),
            allowed_group_ids=_csv(env.get("ALLOWED_GROUP_IDS", "")),
            data_dir=Path(env.get("DATA_DIR") or "data").expanduser().resolve(),
            command_budget_sec=float(env.get("COMMAND_BUDGET_SEC") or 40),
            reply_reserve_sec=float(env.get("REPLY_RESERVE_SEC") or 5),
            max_image_bytes=int(env.get("MAX_IMAGE_BYTES") or 10 * 1024 * 1024),
            image_download_timeout_sec=float(env.get("IMAGE_DOWNLOAD_TIMEOUT_SEC") or 20),
            image_download_concurrency=int(env.get("IMAGE_DOWNLOAD_CONCURRENCY") or 2),
            admin_user_ids=_csv(env.get("ADMIN_USER_IDS", "")),
            expected_member_count=int(env.get("EXPECTED_MEMBER_COUNT") or 4),
            default_currency=_currency(env.get("DEFAULT_CURRENCY") or "MYR"),
            max_amount_minor=int(env.get("MAX_AMOUNT_MINOR") or 100_000_000),
            tz_display=env.get("TZ_DISPLAY") or "Asia/Kuala_Lumpur",
            image_lookback_min=float(env.get("IMAGE_LOOKBACK_MIN") or 10),
            image_unlinked_ttl_min=float(env.get("IMAGE_UNLINKED_TTL_MIN") or 30),
            settle_mentions=(env.get("SETTLE_MENTIONS") or "1").lower() not in ("0", "false", "no"),
            image_retention_until=date.fromisoformat(env.get("IMAGE_RETENTION_UNTIL") or "2027-01-31"),
            max_images_per_request=int(env.get("MAX_IMAGES_PER_REQUEST") or 3),
            claude_bin=_abs_path(env.get("CLAUDE_BIN", ""), "CLAUDE_BIN"),
            claude_token_file=_abs_path(
                str(Path(v).expanduser()) if (v := env.get("CLAUDE_CODE_OAUTH_TOKEN_FILE", "").strip()) else "",
                "CLAUDE_CODE_OAUTH_TOKEN_FILE"),
            claude_model=(env.get("CLAUDE_MODEL") or "sonnet").strip(),
            extract_timeout_sec=float(env.get("EXTRACT_TIMEOUT_SEC") or 30),
            claude_text_model=(env.get("CLAUDE_TEXT_MODEL") or "").strip(),
            extract_text_timeout_sec=float(env.get("EXTRACT_TEXT_TIMEOUT_SEC") or 25),
            settle_flex=(env.get("SETTLE_FLEX") or "1").strip().lower() not in ("0", "false", "no", "off"),
            llm_slots=max(1, int(env.get("LLM_SLOTS") or 3)),
            sandbox_dir=Path(v).expanduser().resolve() if (v := env.get("SANDBOX_DIR", "").strip()) else None,
            anthropic_api_key_file=_path_or_empty(env, "ANTHROPIC_API_KEY_FILE"),
            quota_switch_five_hour=_fraction(env.get("QUOTA_SWITCH_FIVE_HOUR", ""), "QUOTA_SWITCH_FIVE_HOUR", 0.95),
            quota_switch_seven_day=_fraction(env.get("QUOTA_SWITCH_SEVEN_DAY", ""), "QUOTA_SWITCH_SEVEN_DAY", 0.95),
            telegram_bot_token_file=_path_or_empty(env, "TELEGRAM_BOT_TOKEN_FILE"),
            telegram_chat_id=(env.get("TELEGRAM_CHAT_ID") or "").strip(),
            openai_credentials_file=_path_or_empty(env, "OPENAI_CREDENTIALS_FILE"),
            openai_model=(env.get("OPENAI_MODEL") or "").strip() or "gpt-6.2-sol",
            usage_alert_group_daily_calls=_positive_int(env.get("USAGE_ALERT_GROUP_DAILY_CALLS", ""),
                                                        "USAGE_ALERT_GROUP_DAILY_CALLS", 100),
            usage_alert_total_daily_calls=_positive_int(env.get("USAGE_ALERT_TOTAL_DAILY_CALLS", ""),
                                                        "USAGE_ALERT_TOTAL_DAILY_CALLS", 300),
            usage_alert_skip_owner=(env.get("USAGE_ALERT_SKIP_OWNER") or "0").strip().lower()
            in ("1", "true", "yes", "on"),
            usage_usd_twd=_positive_float(env.get("USAGE_USD_TWD", ""), "USAGE_USD_TWD", 32.0),
            app_version=(env.get("APP_VERSION") or "").strip()[:64],
            group_deletion=_choice(env.get("GROUP_DELETION", ""), "GROUP_DELETION", GROUP_DELETION_MODES),
            backup_purge_days=_backup_purge_days(env),
            liff_id=(env.get("LIFF_ID") or "").strip(),
            line_login_channel_id=(env.get("LINE_LOGIN_CHANNEL_ID") or "").strip(),
            liff_ledger_id=(env.get("LIFF_LEDGER_ID") or "").strip(),
            ledger_signing_key=_optional_secret(env, "LEDGER_SIGNING_KEY"),
            public_base_url=_base_url(env.get("PUBLIC_BASE_URL", ""), "PUBLIC_BASE_URL"),
        )
