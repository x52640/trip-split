"""問 ChatGPT（Responses API，用 ChatGPT 方案的登入；openai-fallback 規格 §5.5、§5.8、§5.12、§5.18）。

- 只回模型填好的 JSON；提示詞、格式、輸入都是呼叫的人給的，跟問 Claude 的同一份。
- 沒送出去的失敗丟 NotSent，送出去之後的失敗丟 ExtractorError；都不自動重試。
- log、錯誤訊息不放權杖與使用者內容；對方給的說明可能引用使用者的話，只留錯誤代碼。
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
from collections import defaultdict
from dataclasses import dataclass

import httpx

from .. import notify, usage
from ..usage import UsageCall, UsageRecorder
from .models import ExtractorError
from .openai_auth import RESOURCE, ChatGPTLogin, Fail, safe_code

log = logging.getLogger(__name__)

EFFORT = "medium"
MAX_PATCHES = 30_000
LONG_PAUSE_SEC, SHORT_PAUSE_SEC = 30 * 60, 60
USED_UP = "subscription_sharing_usage_limit_exceeded"
LONG_PAUSE_CODES = {USED_UP, "subscription_sharing_user_not_eligible"}
SHORT_PAUSE_CODES = {"route_rate_limit_exceeded", "rate_limit_exceeded", "subscription_sharing_usage_unavailable",
                     "subscription_sharing_user_unavailable"}


class NotSent(ExtractorError):
    """沒有送出去：暫停中、登入失效、憑證讀不到、更新失敗、關機中、送出前就逾時。"""


class CallFailed(Exception):
    """這次呼叫沒成功。result＝紀錄用的分類，code／detail＝對方給的代碼與說明。"""

    def __init__(self, result: str, code: str | None = None, detail: str = ""):
        super().__init__(result)
        self.result, self.code, self.detail = result, code, detail


# ---- 組輸入、讀串流 ----

def image_detail(data: bytes) -> str:
    """超過 30,000 格（一格 32×32）的圖 OpenAI 直接退件，不會自己縮；detail=high 才會先縮小。其他照預設。"""
    from PIL import Image
    try:
        with Image.open(io.BytesIO(data)) as img:
            w, h = img.size
    except (OSError, ValueError):
        return "auto"                                      # 量不出來就照送，讓對方判斷
    return "high" if -(-w // 32) * -(-h // 32) > MAX_PATCHES else "auto"


def openai_content(line: bytes) -> list[dict]:
    """正式程式組好的 Claude 輸入（stream-json 一行）→ Responses 的 content。"""
    out = []
    for block in json.loads(line)["message"]["content"]:
        if block["type"] == "text":
            out.append({"type": "input_text", "text": block["text"]})
        elif block["type"] == "image":
            src = block["source"]
            out.append({"type": "input_image", "image_url": f"data:{src['media_type']};base64,{src['data']}",
                        "detail": image_detail(base64.b64decode(src["data"]))})
        else:
            raise ValueError(f"不會轉的內容：{block['type']}")
    return out


async def sse_events(resp: httpx.Response):
    """串流的每個事件。自己切行：httpx 的 aiter_lines 連內容裡的 U+2028 都當換行，會切斷 JSON。"""
    buf = b""
    async for chunk in resp.aiter_bytes():
        *lines, buf = (buf + chunk).split(b"\n")
        for raw in lines:
            if raw.startswith(b"data:") and (data := raw[5:].strip()) != b"[DONE]":
                yield json.loads(data)


def error_of(body) -> tuple[str | None, str]:
    """錯誤物件 →（代碼, 說明）；進串流前的錯誤可能只有 {"detail": …}。"""
    body = body if isinstance(body, dict) else {}
    err = body.get("error") if isinstance(body.get("error"), dict) else body
    detail = " ".join(str(err[k]) for k in ("param", "message", "detail") if err.get(k))
    return err.get("code") if isinstance(err.get("code"), str) else None, detail


def final_text(response: dict, deltas: dict) -> str:
    """最後一段回答；拒答 → CallFailed。"""
    messages = [m for m in response.get("output") or [] if m.get("type") == "message"]
    parts = messages[-1].get("content") or [] if messages else []
    if any(p.get("type") == "refusal" for p in parts):
        raise CallFailed("refusal")
    if text := "".join(p.get("text", "") for p in parts if p.get("type") == "output_text"):
        return text
    return deltas[max(deltas)] if deltas else ""


def usage_result(used) -> dict | None:
    """OpenAI 的 usage → 用量記錄讀得懂的樣子。OpenAI 的 input_tokens 含快取，要扣掉；沒有金額（訂閱）。"""
    try:
        cached = (used.get("input_tokens_details") or {}).get("cached_tokens") or 0
        return {"usage": {"input_tokens": used["input_tokens"] - cached, "output_tokens": used["output_tokens"],
                          "cache_read_input_tokens": cached, "cache_creation_input_tokens": 0}}
    except (KeyError, TypeError, AttributeError):
        return None


# ---- 問 ----

@dataclass
class _Sent:
    """已經送出的這一次：用量記錄要的東西。"""
    outcome: str = "cancelled"               # 沒有走到任何結果就離開＝被取消
    used: object = None


class ChatGPTClient:
    """問 ChatGPT。usage 沒給＝不記用量；transport 給測試換掉用。"""

    def __init__(self, login: ChatGPTLogin, usage: UsageRecorder | None = None,
                 transport: httpx.AsyncBaseTransport | None = None):
        self.login, self.usage, self._transport = login, usage, transport
        self._paused_until = float("-inf")                 # 只在記憶體，重啟忘掉沒關係

    def start(self) -> None:
        self.login.start()

    async def aclose(self) -> None:
        await self.login.aclose()

    @property
    def paused(self) -> bool:
        return self.login.clock() < self._paused_until

    async def ask(self, model: str, system_prompt: str, schema: dict, make_stdin, timeout: float, kind: str) -> dict:
        """→ 模型填好的 JSON。參數跟 ClaudeCliExtractor.call_json 一樣；timeout 從讀憑證算到收完。"""
        call = UsageCall(kind, "api", model, usage.CURRENT_GROUP.get())
        sent: _Sent | None = None

        def failed(code: str, detail: str) -> ExtractorError:
            return (ExtractorError if sent else NotSent)(code, detail)

        try:
            async with asyncio.timeout(max(timeout, 0)):
                self._check()
                cred = await self.login.credential()
                content = await asyncio.to_thread(lambda: openai_content(make_stdin()))
                self._check()                              # 等權杖的時候可能有別的呼叫觸發暫停；從這裡到送出不能再等別的
                sent = _Sent()
                text = await self._stream(sent, cred, {
                    "model": model, "instructions": system_prompt, "input": [{"role": "user", "content": content}],
                    "store": False, "stream": True, "reasoning": {"effort": EFFORT},
                    "text": {"format": {"type": "json_schema", "name": kind, "strict": True, "schema": schema}}})
            sent.outcome = "ok"
        except TimeoutError:
            if sent:
                sent.outcome = "timeout"
            raise failed("timeout", f"超過 {timeout:.1f} 秒") from None
        except Exception as exc:   # noqa: BLE001 — 一律換成 ExtractorError；不認得的例外只留種類
            if sent:
                sent.outcome = "error"
            if isinstance(exc, ExtractorError):            # make_stdin：圖檔不支援之類
                raise failed(exc.code, exc.detail) from None
            if isinstance(exc, Fail):
                raise failed("cli", str(exc)) from None
            if isinstance(exc, CallFailed):
                raise failed("cli", " ".join(v for v in (exc.result, exc.code, exc.detail) if v)) from None
            raise failed("cli", f"問 ChatGPT 失敗（{type(exc).__name__}）") from None
        finally:
            if sent:
                self._record(call, sent)
        try:
            output = json.loads(text)
        except ValueError:
            output = None
        if not isinstance(output, dict):
            raise ExtractorError("schema", "ChatGPT 回的不是 JSON 物件")
        return output

    def _check(self) -> None:
        if self.login.closing:
            raise NotSent("cli", "關機中")
        if self.paused:
            raise NotSent("cli", "ChatGPT 暫停使用中")

    def _pause(self, status: int, code: str | None) -> None:
        """額度用完、帳號不能用停 30 分鐘；忙線停 1 分鐘。重疊取比較晚的。"""
        if code in LONG_PAUSE_CODES:
            seconds = LONG_PAUSE_SEC
        elif status in (429, 503) or code in SHORT_PAUSE_CODES:
            seconds = SHORT_PAUSE_SEC
        else:
            return
        self._paused_until = max(self._paused_until, self.login.clock() + seconds)
        log.warning("ChatGPT 暫停使用 %d 分鐘（HTTP %d）", seconds // 60, status)

    async def _stream(self, sent: _Sent, cred: dict, body: dict) -> str:
        """送出並收完，回最後的文字。只有 response.completed 算成功。"""
        def fail(result: str, code: str | None = None) -> CallFailed:
            self._pause(resp.status_code, code)
            return CallFailed(result, safe_code(code))

        deltas: dict[int, str] = defaultdict(str)
        async with httpx.AsyncClient(transport=self._transport, timeout=None) as http, http.stream(
                "POST", f"{RESOURCE}/responses", json=body,
                headers={"Authorization": f"Bearer {cred['access_token']}"}) as resp:
            if resp.status_code != 200:
                self._pause(resp.status_code, None)        # 內文可能收不完，先記
                if resp.status_code == 401:
                    self.login.rejected = cred["access_token"]
                    self.login.notice("401", notify.msg_openai_rejected(self.login.login_command(cred)))
                try:
                    got = json.loads(await resp.aread())
                except ValueError:
                    got = None
                raise fail(f"HTTP {resp.status_code}", error_of(got)[0])
            self.login.rejected = None
            try:
                async for ev in sse_events(resp):
                    kind = ev.get("type")
                    if kind in ("response.completed", "response.incomplete", "response.failed"):
                        sent.used = ev["response"].get("usage")
                    if kind == "response.output_text.delta":
                        deltas[ev.get("output_index", 0)] += ev["delta"]
                    elif kind == "response.incomplete":
                        raise fail("incomplete", (ev["response"].get("incomplete_details") or {}).get("reason"))
                    elif kind == "response.failed":
                        raise fail("error", error_of(ev["response"])[0])
                    elif kind == "error":
                        raise fail("error", error_of(ev)[0])
                    elif kind == "response.completed":
                        return final_text(ev["response"], deltas)
            except (ValueError, KeyError, TypeError, AttributeError) as exc:
                raise CallFailed("error", detail=f"串流看不懂（{type(exc).__name__}）") from None
        raise CallFailed("disconnected", detail="串流沒有 response.completed 就結束了")

    def _record(self, call: UsageCall, sent: _Sent) -> None:
        if self.usage is None:
            return
        try:
            self.usage.submit(usage.make_row(call, sent.outcome, usage_result(sent.used)))
        except Exception:   # noqa: BLE001 — 記用量失敗不影響這次呼叫
            log.warning("用量記錄失敗", exc_info=True)
