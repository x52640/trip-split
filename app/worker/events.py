"""事件解析與回覆內容的純函式、共用常數（不碰資料庫與網路）。"""

from __future__ import annotations

import contextvars
import re
from datetime import datetime, timedelta

from .. import commands, group_conf
from ..config import Settings
from ..context import Reply
from ..db import utc_iso

_MESSAGE_ID_RE = re.compile(r"^[0-9A-Za-z_-]{1,64}$")
BUSY_TEXT = "目前處理中，請稍後再試，或改打文字記帳"
TIMEOUT_TEXT = "處理逾時，請稍後再試"
EXTRACT_FAILED_TEXT = "讀圖失敗，請稍後再試，或改打文字記帳"
# 接在上面三句後面，只有讀收據記帳用（image_flow._retry_hint）；換匯收據、文字記帳不加
RETRY_IMAGE_HINT = "\n長按那張收據照片按回覆，@我 再打一次"
RETRY_RECENT_HINT = "\n照片不用重傳，照原句 @我 再打一次"      # 記最近 N 張：引用一張只會記那一張
MIN_EXTRACT_SEC = 3       # 剩餘工作時間少於此值就不呼叫 LLM
RULES_RESERVE_SEC = 2     # 文字理解逾時後，至少留給規則備援（或引用改帳退回一般路由）的秒數
ITEMS_RESERVE_SEC = 5     # 讀不到總額再讀品項時，至少留給寫帳的秒數（逾時砍模型程序最多要 4 秒）
MIN_RETRY_SEC = 8         # 解析失敗重試需要的最少剩餘時間
DOWNLOAD_WAIT_RESERVE = 10  # 等圖片下載時，至少留給 LLM 的秒數
CLEANUP_INTERVAL_SEC = 60


from ..group_conf import STALE_BUTTON  # noqa: E402,F401 — 舊按鈕提示（上一趟的按鈕也用同一句）
_STALE_CMD = re.compile(r"cmd=([a-z_]{1,30})(&.*)?", re.S)


def stale_postback(event: dict) -> bool:
    """舊卡片上已拿掉功能的按鈕（cmd=<名字> 格式正確、但這個名字已不是任何指令；例如未來拿掉的功能）→ True：
    回一句友善提示。格式不對、參數不合格的已知指令照舊忽略（不回）。"""
    data = (event.get("postback") or {}).get("data")
    if not isinstance(data, str) or len(data) > 300 or not (m := _STALE_CMD.fullmatch(data)):
        return False
    return m[1] not in commands.POSTBACK_COMMANDS and m[1] not in ("setup", "purge")


def _tr(q: dict) -> dict:
    """旅程記號（§5.7a）：有帶 → {"tr": …}（格式怪也照樣交給伺服器比對，一定不符）；沒帶 → {}（伺服器當 None，
    只在 legacy 群組有效）。"""
    tr = q.get("tr", [None])[0]
    return {"tr": tr[:32]} if tr is not None else {}


def postback_command(event: dict) -> tuple[str, int | None, dict] | None:
    """postback.data＝"cmd=settle"、"cmd=confirm&seq=12"、"cmd=choice&id=…&opt=merge"、
    "cmd=details&arg=today&page=2"、"cmd=fx_set&c=MYR&b=TWD&n=500&d=59"（舊卡 rate=8.4270）。不認得或參數不合格式 → None（忽略）。"""
    from urllib.parse import parse_qs
    data = (event.get("postback") or {}).get("data")
    if not isinstance(data, str) or len(data) > 300:
        return None
    q = parse_qs(data)

    def one(key: str) -> str:
        return q.get(key, [""])[0]
    cmd = one("cmd")
    if cmd not in commands.POSTBACK_COMMANDS:
        return None
    if cmd in commands.SEQ_POSTBACKS:
        if not re.fullmatch(r"[1-9]\d{0,6}", one("seq")):
            return None
        # 旅程記號（§5.7a）：上線前的舊卡沒帶 → None（只在 legacy 群組有效）；格式怪 → 照樣交給伺服器比對（一定不符）
        tr = q.get("tr", [None])[0]
        return cmd, int(one("seq")), {"tr": tr[:32] if tr is not None else None}
    if cmd == "choice":
        from ..choices import OPT_RE, TOKEN_RE
        if not (TOKEN_RE.fullmatch(one("id")) and OPT_RE.fullmatch(one("opt"))):
            return None
        return cmd, None, {"id": one("id"), "opt": one("opt")}
    if cmd == "details":
        arg, page = one("arg"), one("page") or "1"
        if not (arg in commands.DETAIL_ARGS or re.fullmatch(r"\d{4}-\d{2}-\d{2}", arg)) \
                or not re.fullmatch(r"[1-9]\d?", page):
            return None
        return cmd, None, {"arg": arg, "page": int(page)}
    if cmd == "forget":
        if not re.fullmatch(r"[1-9]\d{0,8}", one("id")):
            return None
        return cmd, None, {"id": int(one("id"))}
    if cmd == "roster_fix":
        if not (re.fullmatch(r"[1-9]\d?", one("n"))
                and group_conf.MIN_MEMBERS <= int(one("n")) <= group_conf.MAX_MEMBERS):
            return None
        return cmd, None, {"n": int(one("n")), **_tr(q)}
    if cmd == "vm_alias":                        # 帶回別名：m＝新列、o＝作廢的舊列（成員編號）
        if not (re.fullmatch(r"[1-9]\d{0,8}", one("m")) and re.fullmatch(r"[1-9]\d{0,8}", one("o"))):
            return None
        return cmd, None, {"m": int(one("m")), "o": int(one("o")), **_tr(q)}
    if cmd in ("vm_card", "vm_take", "vm_drop", "vm_default", "vm_void", "vm_rename", "vm_entries"):
        # 成員卡與負責人的按鈕（virtual-members §5.7、§5.10）：m＝成員編號；v＝切成 0/1；ok=1＝確認；c＝出卡時的負責人
        if not re.fullmatch(r"[1-9]\d{0,8}", one("m")):
            return None
        out: dict = {"m": int(one("m")), **_tr(q)}
        if cmd == "vm_default":
            if one("v") not in ("0", "1"):
                return None
            out["v"] = int(one("v"))
        if cmd in ("vm_drop", "vm_void") and one("ok"):
            if one("ok") != "1" or (cmd == "vm_drop" and not re.fullmatch(r"[1-9]\d{0,8}", one("c"))):
                return None
            out["ok"] = True
            if cmd == "vm_drop":
                out["c"] = int(one("c"))
        return cmd, None, out
    if cmd in ("joint_ask", "joint_on", "joint_off"):   # 一起結算：m＝成員編號
        if not re.fullmatch(r"[1-9]\d{0,8}", one("m")):
            return None
        return cmd, None, {"m": int(one("m")), **_tr(q)}
    if cmd in ("joint_yes", "joint_no"):         # 邀請：a＝邀請的人、b＝被邀的人、ra／rb＝出卡時兩人的 settle_rev
        if not (all(re.fullmatch(r"[1-9]\d{0,8}", one(k)) for k in ("a", "b"))
                and all(re.fullmatch(r"\d{1,9}", one(k)) for k in ("ra", "rb"))):
            return None
        return cmd, None, {**{k: int(one(k)) for k in ("a", "b", "ra", "rb")}, **_tr(q)}
    if cmd == "joint_leave":
        return cmd, None, _tr(q)
    if cmd == "vm_readd":                        # 〔加回上次的 N 位家人朋友〕；b＝翻到編號比它小的（〔更早的 N 位〕）
        if not one("b"):
            return cmd, None, {}
        if not re.fullmatch(r"[1-9]\d{0,8}", one("b")):
            return None
        return cmd, None, {"b": int(one("b"))}
    if cmd in ("vm_back", "vm_readd_go", "vm_readd_no"):
        # 把○○算回去／加回上次的家人朋友／這次都不同行：ms＝成員編號（逗號隔開，最多 12 個）
        ids = one("ms").split(",")
        if not (1 <= len(ids) <= 12 and all(re.fullmatch(r"[1-9]\d{0,8}", x) for x in ids)):
            return None
        return cmd, None, {"ms": list(dict.fromkeys(int(x) for x in ids)), **_tr(q)}
    if cmd == "welcome":
        if not re.fullmatch(r"U[0-9A-Za-z_-]{1,48}", one("u")):
            return None
        return cmd, None, {"u": one("u")}
    if cmd == "fx_ok":                           # 〔確認這張〕：e＝讀那張換匯收據的事件編號（webhookEventId，ULID）
        if not _MESSAGE_ID_RE.fullmatch(one("e")):
            return None
        return cmd, None, {"e": one("e"), **_tr(q)}
    if cmd == "fx_set":
        if one("rate"):                          # 舊卡：cmd=fx_set&rate=8.4270＝(MYR, TWD)（§5.9）
            if not re.fullmatch(r"\d{1,2}(\.\d{1,4})?", one("rate")):
                return None
            return cmd, None, {"rate": one("rate"), **_tr(q)}
        from .. import currency
        c, b, n, d, f = one("c"), one("b"), one("n"), one("d"), one("f")
        if not (currency.is_supported(c) and currency.is_supported(b) and c != b
                and re.fullmatch(r"[1-9]\d{0,29}", n) and re.fullmatch(r"[1-9]\d{0,29}", d) and f in ("", "1")):
            return None
        return cmd, None, {"c": c, "b": b, "n": n, "d": d, **({"f": "1"} if f else {}), **_tr(q)}
    if cmd in ("settle", "settle_detail") and one("cur"):     # 結算目標（§5.4）；沒帶＝照群組設定
        from .. import currency
        if not (one("cur") == "original" or currency.can_settle(one("cur"))):
            return None
        return cmd, None, {"cur": one("cur")}
    return cmd, None, {}


CARD_COMMANDS = {"alias", "commands", "confirm", "forget", "delete", "fx", "fx_average", "fx_delete", "fx_image", "fx_list", "fx_quote",
                 "member", "members", "register", "roster", "settle", "details"}


def card_messages(reply: Reply) -> list | None:
    """帳務相關的文字結果 → 卡片（標題＋兩欄）。錯誤訊息、閒聊維持純文字。
    任何一則超過限制就回 None（照送純文字）。"""
    from .. import flex
    result = reply.result or {}
    if "error" in result or not reply.texts:
        return None
    text = "\n".join(reply.texts)
    msg = None
    if result.get("command") in CARD_COMMANDS:
        buttons = None
        if (fx := result.get("fx_button")) and isinstance(fx, dict):    # §5.3.3：一律帶幣別對 c／b／n／d
            buttons = [flex.fx_set_button(fx)]
        accent = flex.RED if text.startswith("🗑") else flex.GREEN if text.startswith("✅") else flex.DARK
        msg = flex.text_card(text, buttons, accent)
    return [msg] if msg else None


def entry_seqs(result: dict | None) -> list[int]:
    """這則回覆是哪些帳目的結果（新增、修改、還款）；其他回覆不記。"""
    result = result or {}
    if result.get("seq_nos"):
        return [int(s) for s in result["seq_nos"]]
    if result.get("command") in ("edit", "repay", "liff_edit", "liff_items", "edit_open") and result.get("seq_no") and "error" not in result:
        return [int(result["seq_no"])]
    return []


def event_type_of(event: dict) -> str:
    etype = str(event.get("type", "unknown"))
    if etype == "message":
        return f"message.{event.get('message', {}).get('type', 'unknown')}"
    return etype


def strip_self_mentions(text: str, mention: dict | None) -> tuple[bool, str]:
    """回傳 (是否 @ 到機器人, 去掉機器人 mention 後的文字)。

    LINE 的 index/length 單位文件未明說；先以字元切，對不到 '@' 再試 UTF-16 單位。
    """
    spans = [
        (m.get("index", -1), m.get("length", 0))
        for m in (mention or {}).get("mentionees", [])
        if m.get("isSelf") is True
    ]
    if not spans:
        return False, text.strip()
    utf16 = text.encode("utf-16-le")
    for index, length in sorted(spans, reverse=True):
        if not (isinstance(index, int) and isinstance(length, int) and index >= 0):
            continue
        if text[index : index + 1] == "@":
            text = text[:index] + text[index + length :]
        elif utf16[index * 2 : index * 2 + 2] == "@".encode("utf-16-le"):
            utf16 = utf16[: index * 2] + utf16[(index + length) * 2 :]
            text = utf16.decode("utf-16-le", errors="replace")
        utf16 = text.encode("utf-16-le")
    return True, " ".join(text.split())


def replace_mentions(text: str, mention: dict | None) -> tuple[bool, str, list[str | None]]:
    """去掉 @機器人，其他 mention 換成 ⟦k⟧（k 依出現順序）。回傳 (是否 @ 機器人, 文字, userId 清單)。

    索引單位同 strip_self_mentions：先以字元切，對不到 '@' 再試 UTF-16 單位。
    """
    spans = []
    for m in (mention or {}).get("mentionees", []):
        index, length = m.get("index"), m.get("length")
        if isinstance(index, int) and isinstance(length, int) and index >= 0 and length > 0:
            spans.append((index, length, m.get("isSelf") is True, m.get("userId")))
    spans.sort(key=lambda s: s[0])
    user_ids: list[str | None] = []
    labelled = []
    for index, length, is_self, uid in spans:
        if is_self:
            labelled.append((index, length, ""))
        else:
            labelled.append((index, length, f" ⟦{len(user_ids)}⟧ "))
            user_ids.append(uid)
    for index, length, repl in reversed(labelled):
        if text[index : index + 1] == "@":
            text = text[:index] + repl + text[index + length :]
            continue
        utf16 = text.encode("utf-16-le")
        if utf16[index * 2 : index * 2 + 2] == "@".encode("utf-16-le"):
            text = (utf16[: index * 2] + repl.encode("utf-16-le")
                    + utf16[(index + length) * 2 :]).decode("utf-16-le", errors="replace")
    return any(s[2] for s in spans), " ".join(text.split()), user_ids


# 目前這個事件所屬群組的有效設定（group_conf.apply）；asyncio task 與 to_thread 會帶著這個 context，
# 所以同一事件衍生的背景工作（LLM、連網）都讀到同一個群組的設定，不同群組的事件互不影響。
_GROUP_SETTINGS: contextvars.ContextVar[Settings | None] = contextvars.ContextVar("group_settings", default=None)


def deadline_for(first_received: datetime, budget_sec: float) -> str:
    return utc_iso(first_received + timedelta(seconds=budget_sec))
