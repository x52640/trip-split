"""ClaudeCliExtractor 的子程序處理：以假的 claude 腳本測試，不呼叫真的 CLI、不連網。"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path

import pytest

from app.extractor import CommandConstraints, ExtractorError, MemberRef
from app.extractor.claude_cli import REQUIRED_FLAGS, ClaudeCliExtractor

from .conftest import JPEG, receipt, result

TOKEN = "sk-ant-oat01-testtoken"

FAKE = r'''#!{python}
import json, os, sys, time
REC = {rec!r}
if "--help" in sys.argv:
    print({help!r})
    sys.exit(0)
data = sys.stdin.read()
with open(REC, "w") as f:
    json.dump({{"env": dict(os.environ), "argv": sys.argv[1:], "stdin": json.loads(data),
               "cwd": os.getcwd(), "pid": os.getpid()}}, f)
mode = {mode!r}
if mode == "sleep":
    time.sleep(30)
if mode == "error":
    print(json.dumps({{"type": "result", "is_error": True, "result": "auth failed " + os.environ["CLAUDE_CODE_OAUTH_TOKEN"]}}))
    sys.exit(1)
print(json.dumps({{"type": "system"}}))
if mode.startswith("tool:"):
    print(json.dumps({{"type": "assistant", "message": {{"content": [
        {{"type": "tool_use", "name": mode[5:], "input": {{}}}}]}}}}))
print(json.dumps({{"type": "result", "is_error": False, "structured_output": json.loads({output!r})}}))
'''


def make_cli(tmp_path: Path, mode="ok", output=None, help_text=None) -> tuple[Path, Path]:
    rec = tmp_path / "record.json"
    script = tmp_path / "claude"
    py = tmp_path / "py"          # shebang 不能含空白：用符號連結指到目前的 python
    if not py.exists():
        py.symlink_to(sys.executable)
    script.write_text(FAKE.format(
        python=str(py), rec=str(rec), mode=mode,
        help=help_text if help_text is not None else " ".join(REQUIRED_FLAGS),
        output=json.dumps(output if output is not None else result(receipt()))))
    script.chmod(0o755)
    return script, rec


def make_extractor(tmp_path: Path, script: Path, token=TOKEN) -> ClaudeCliExtractor:
    token_file = tmp_path / "token"
    token_file.write_text(token + "\n")
    return ClaudeCliExtractor(str(script), str(token_file), "sonnet", tmp_path / "sandbox")


def run(ex, images, timeout=10):
    return asyncio.run(ex.extract(images, "全部分", [MemberRef("m1", "Remus")], "m1",
                                  CommandConstraints(amount="50.00"), timeout=timeout))


def test_success_env_whitelist_and_cleanup(tmp_path, monkeypatch):
    monkeypatch.setenv("LINE_CHANNEL_ACCESS_TOKEN", "should-not-leak")
    script, rec = make_cli(tmp_path)
    img = tmp_path / "a.jpg"
    img.write_bytes(JPEG)
    out = run(make_extractor(tmp_path, script), [img])
    assert out.receipts[0].total == "86.40"
    r = json.loads(rec.read_text())
    assert set(r["env"]) - {"__CF_USER_TEXT_ENCODING", "PWD", "SHLVL", "_"} == \
        {"PATH", "HOME", "CLAUDE_CONFIG_DIR", "LANG", "CLAUDE_CODE_OAUTH_TOKEN"}
    assert r["env"]["CLAUDE_CODE_OAUTH_TOKEN"] == TOKEN
    argv = r["argv"]
    for flag in ("--tools", "--safe-mode", "--strict-mcp-config", "--json-schema", "--input-format"):
        assert flag in argv
    assert argv[argv.index("--tools") + 1] == ""
    content = r["stdin"]["message"]["content"]
    assert content[0] == {"type": "text", "text": "Image 0:"}
    assert content[1]["source"]["media_type"] == "image/jpeg"
    assert '"amount": "50.00"' in content[-1]["text"]
    assert list((tmp_path / "sandbox").iterdir()) == []    # 每次呼叫的暫存目錄已清除


def test_timeout_kills_process(tmp_path):
    script, rec = make_cli(tmp_path, mode="sleep")
    t0 = time.monotonic()
    with pytest.raises(ExtractorError) as exc:
        run(make_extractor(tmp_path, script), [], timeout=1.5)
    assert exc.value.code == "timeout"
    assert time.monotonic() - t0 < 8
    pid = json.loads(rec.read_text())["pid"]
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
    assert list((tmp_path / "sandbox").iterdir()) == []


def test_cli_error_masks_token(tmp_path):
    script, _ = make_cli(tmp_path, mode="error")
    with pytest.raises(ExtractorError) as exc:
        run(make_extractor(tmp_path, script), [])
    assert exc.value.code == "cli" and TOKEN not in str(exc.value)


def test_schema_mismatch(tmp_path):
    script, _ = make_cli(tmp_path, output={"receipts": []})
    with pytest.raises(ExtractorError) as exc:
        run(make_extractor(tmp_path, script), [])
    assert exc.value.code == "schema"


def test_bad_token_and_missing_flags(tmp_path):
    script, _ = make_cli(tmp_path)
    with pytest.raises(ExtractorError) as exc:
        run(make_extractor(tmp_path, script, token="not-a-token"), [])
    assert exc.value.code == "token"
    script, _ = make_cli(tmp_path, help_text="--print --model")
    with pytest.raises(ExtractorError) as exc:
        run(make_extractor(tmp_path, script), [])
    assert exc.value.code == "cli" and "--safe-mode" in exc.value.detail


def test_relative_bin_rejected(tmp_path):
    with pytest.raises(ValueError):
        ClaudeCliExtractor("claude", str(tmp_path / "t"), "sonnet", tmp_path)


def test_extract_text_uses_text_model_and_prompt(tmp_path):
    from app.extractor.claude_cli import TEXT_PROMPT

    from .conftest import intent
    script, rec = make_cli(tmp_path, output=intent(amount="120", payer="m2"))
    token_file = tmp_path / "token"
    token_file.write_text(TOKEN)
    ex = ClaudeCliExtractor(str(script), str(token_file), "sonnet", tmp_path / "sandbox", text_model="haiku")
    ti = asyncio.run(ex.extract_text("晚餐 120 阿明付", [MemberRef("m2", "阿明")], "m1", "2027-01-10", 10))
    assert (ti.intent, ti.amount, ti.payer_key) == ("expense", "120", "m2")
    r = json.loads(rec.read_text())
    argv = r["argv"]
    assert argv[argv.index("--model") + 1] == "haiku"
    assert argv[argv.index("--system-prompt") + 1] == TEXT_PROMPT
    content = r["stdin"]["message"]["content"]
    assert [c["type"] for c in content] == ["text"] and "晚餐 120 阿明付" in content[0]["text"]
    assert list((tmp_path / "sandbox").iterdir()) == []


def test_text_message_followup_is_delimited():
    """回答提問：原句、問題、回答分開放（不黏成一句），LLM 才知道哪個是誰說的。"""
    from app.extractor.claude_cli import build_text_message
    line = json.loads(build_text_message("晚餐 跟阿明分", [MemberRef("m2", "阿明")], "m1", "2027-01-10",
                                         followup=[{"q": "這筆的金額是多少？", "a": "450"}]))
    text = line["message"]["content"][0]["text"]
    ctx = json.loads(text.split("\n", 1)[1])
    assert ctx["message"] == "晚餐 跟阿明分"
    assert ctx["clarifications"] == [{"bot_question": "這筆的金額是多少？", "sender_answer": "450"}]
    plain = json.loads(build_text_message("hi", [], "m1", "2027-01-10"))["message"]["content"][0]["text"]
    assert "clarifications" not in plain


def test_expense_clarify_options_parsed():
    """記帳提問的答案按鈕：只收完整的記帳意圖；不需要提問時不收選項。"""
    from app.extractor.base import parse_text_intent

    from .conftest import intent
    r = intent(clarify="金額是 299 還是 29.9？")
    r["options"] = [{"label": "299", "resolved": {"intent": "expense", "amount": "299"}},
                    {"label": "看結算", "resolved": {"intent": "settle"}},
                    {"label": "29.9", "resolved": {"intent": "expense", "amount": "29.9"}}]
    ti = parse_text_intent(r)
    assert [(label, o["amount"]) for label, o in ti.options] == [("299", "299"), ("29.9", "29.9")]
    r2 = {**intent(amount="299"), "options": r["options"]}
    assert parse_text_intent(r2).options == []


TOOLS_HELP = " ".join(REQUIRED_FLAGS) + " --restricted --allowedTools --disallowedTools"


def test_normal_calls_keep_no_tools(tmp_path):
    from .conftest import intent
    script, rec = make_cli(tmp_path, help_text=TOOLS_HELP, output=intent("chat"),
                           mode="tool:WebSearch")
    token_file = tmp_path / "token"
    token_file.write_text(TOKEN)
    ex = ClaudeCliExtractor(str(script), str(token_file), "sonnet", tmp_path / "sandbox")
    with pytest.raises(ExtractorError):                               # 一般呼叫出現任何工具都拒絕
        asyncio.run(ex.extract_text("hi", [], "m1", "2027-01-15", 10))
    argv = json.loads(rec.read_text())["argv"]
    assert argv[argv.index("--tools") + 1] == "" and "--allowedTools" not in argv


# 真實 CLI 的 stream-json 片段：--json-schema 會出現 StructuredOutput tool_use
def transcript(*tool_names: str, output: dict) -> bytes:
    lines = [{"type": "system", "subtype": "init", "tools": list(tool_names)}]
    for i, name in enumerate(tool_names):
        lines.append({"type": "assistant", "message": {"role": "assistant", "content": [
            {"type": "tool_use", "id": f"toolu_{i}", "name": name, "input": output if name == "StructuredOutput"
             else {"query": "Petronas Twin Towers ticket price"}}]}})
        lines.append({"type": "user", "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": f"toolu_{i}", "content": "ok"}]}})
    lines.append({"type": "result", "subtype": "success", "is_error": False, "result": "",
                  "structured_output": output})
    return ("\n".join(json.dumps(x) for x in lines) + "\n").encode()


def test_structured_output_tool_always_allowed(tmp_path, monkeypatch):
    from app.extractor import claude_cli
    from .conftest import intent

    ex = ClaudeCliExtractor(str(tmp_path / "claude"), str(tmp_path / "t"), "sonnet", tmp_path / "sb")
    (tmp_path / "t").write_text(TOKEN)
    ex._optional = ["--restricted", "--permission-prompts"]
    outputs = []

    async def fake_run(args, env, cwd, stdin, timeout, token, *, call=None):
        return 0, outputs.pop(0), b""
    monkeypatch.setattr(ex, "_run", fake_run)

    outputs.append(transcript("StructuredOutput", output=intent("chat")))
    assert asyncio.run(ex.extract_text("你好", [], "m1", "2027-01-15", 10)).intent == "chat"
    outputs.append(transcript("StructuredOutput", output=result(receipt(idx=None))))
    assert asyncio.run(ex.extract([], "全部分", [MemberRef("m1", "Remus")], "m1",
                                  CommandConstraints(amount="50.00"), 10)).receipts
    # 其他工具一律拒絕（WebSearch、WebFetch…）
    outputs.append(transcript("WebSearch", "StructuredOutput", output=intent("chat")))
    with pytest.raises(ExtractorError, match="WebSearch"):
        asyncio.run(ex.extract_text("你好", [], "m1", "2027-01-15", 10))
    outputs.append(transcript("WebFetch", "StructuredOutput", output=intent("chat")))
    with pytest.raises(ExtractorError, match="WebFetch"):
        asyncio.run(ex.extract_text("你好", [], "m1", "2027-01-15", 10))
    assert claude_cli.ALWAYS_ALLOWED_TOOLS == {"StructuredOutput"}


def test_extract_fx_uses_image_model_no_tools(tmp_path):
    from app.extractor.claude_cli import FX_PROMPT

    from .test_fx_receipt import fxr
    script, rec = make_cli(tmp_path, output=fxr())
    token_file = tmp_path / "token"
    token_file.write_text(TOKEN)
    ex = ClaudeCliExtractor(str(script), str(token_file), "opus", tmp_path / "sandbox", text_model="haiku")
    img = tmp_path / "r.jpg"
    img.write_bytes(JPEG)
    r = asyncio.run(ex.extract_fx(img, 10))
    assert r.is_exchange_receipt and str(r.to_amount) == "1180.00"
    argv = json.loads(rec.read_text())["argv"]
    assert argv[argv.index("--model") + 1] == "opus" and argv[argv.index("--tools") + 1] == ""
    assert argv[argv.index("--system-prompt") + 1] == FX_PROMPT


def test_text_prompt_has_no_trip_or_search():
    """行程摘要、旅遊搜尋已拿掉（2026-12-17）：提示就是 prompt_text.md 本身，不帶行程、不假設去哪個國家。"""
    from app.extractor.claude_cli import TEXT_PROMPT, text_prompt
    assert text_prompt() == TEXT_PROMPT
    assert "itinerary" not in TEXT_PROMPT.lower() and "Malaysia" not in TEXT_PROMPT
    assert "needs_search" not in TEXT_PROMPT and "location_en" not in TEXT_PROMPT


def test_extract_text_drops_program_only_also_field(tmp_path):
    """模型輸出裡寫了只給程式用的「這筆也算她」（_also，頂層與每一筆）→ 一律丟掉（virtual-members §5.4-B）。"""
    from .conftest import intent
    out = intent(amount="120", payer="m2")
    out["_also"] = ["m3"]
    script, _ = make_cli(tmp_path, output=out)
    token_file = tmp_path / "token"
    token_file.write_text(TOKEN)
    ex = ClaudeCliExtractor(str(script), str(token_file), "sonnet", tmp_path / "sandbox", text_model="haiku")
    ti = asyncio.run(ex.extract_text("晚餐 120 阿明付", [MemberRef("m2", "阿明"), MemberRef("m3", "小王")], "m1",
                                     "2027-01-10", 10))
    assert ti.include_keys == []
