"""scripts/bench_extract.py：走正式讀圖路徑（ClaudeCliExtractor.extract＋parse_result＋arithmetic_check）的評分。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from app.extractor import ExtractorError, parse_result

from .conftest import receipt, result

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import bench_extract as be  # noqa: E402


def rc(**kw):
    return [parse_result(result(receipt(**kw)), 1).receipts[0]]


def test_any_iso_currency_in_manifest_passes():
    """舊版把幣別寫死成 MYR：日圓、台幣讀對也 FAIL。現在照 manifest 的 expect_currency（字串或清單）。"""
    jpy = {"expect": "readable", "expect_total": "1200", "expect_currency": "JPY"}
    assert be.score(jpy, rc(total="1200", currency="JPY"), "ok")["pass"]
    assert not be.score(jpy, rc(total="1200", currency="MYR"), "ok")["pass"]
    both = {**jpy, "expect_currency": ["TWD", "JPY"]}
    assert be.score(both, rc(total="1200.00", currency="TWD"), "ok")["pass"]
    assert not be.score(jpy, rc(total="1300", currency="JPY"), "ok")["pass"]


def test_unreadable_guess_and_arith():
    blur = {"expect": "unreadable"}
    assert be.score(blur, rc(total=None), "ok")["pass"]
    got = be.score(blur, rc(total="9.90"), "ok")
    assert not got["pass"] and got["guessed"]
    ok = be.score({"expect": "readable", "expect_total": "10.60", "expect_currency": "MYR"},
                  rc(total="10.60", subtotal="10.00", tax="0.60"), "ok")
    assert ok["pass"] and ok["arith"] == "ok"
    bad = be.score({"expect": "readable", "expect_total": "10.60", "expect_currency": "MYR"},
                   rc(total="10.60", subtotal="9.00"), "ok")
    assert bad["arith"] == "mismatch" and bad["needs_review"]
    assert be.score({"expect": "unreadable"}, [], "timeout")["pass"] is False


def test_unreadable_line_items_count_as_guess():
    """正式 schema 有 line_items：讀不到的圖 total 是 null、卻編出清單金額 → 也算猜。"""
    items = [{"date": "2026-12-01", "merchant": "x", "amount": "12.00"}]
    got = be.score({"expect": "unreadable"}, rc(total=None, line_items=items), "ok")
    assert got["guessed"] and not got["pass"]
    two = rc(total=None) + rc(total="5.00")                          # 第二張收據有數字也算
    assert be.score({"expect": "no_total"}, two, "ok")["guessed"]


def test_version_check_path_includes_claude_dir(tmp_path):
    """npm 裝的 claude 是 #!/usr/bin/env node：PATH 要含執行檔目錄（同正式）。
    假直譯器用系統不會有的名字：/usr/bin 排在前面，機器上若裝了真的 node 會被它搶走（CI 的 Ubuntu）。"""
    node = tmp_path / "fake-node-bench"
    node.write_text("#!/bin/sh\necho 9.9.9\n")
    node.chmod(0o755)
    claude = tmp_path / "claude"
    claude.write_text("#!/usr/bin/env fake-node-bench\n")
    claude.chmod(0o755)
    assert be.cli_version(str(claude)) == "9.9.9"


class FakeEx:
    def __init__(self, outs):
        self.outs = list(outs)
        self.calls = []

    async def extract(self, images, user_text, members, sender_key, constraints, timeout):
        self.calls.append((images, user_text, sender_key, constraints, timeout))
        out = self.outs.pop(0)
        if isinstance(out, Exception):
            raise out
        return parse_result(out, len(images))


def test_main_with_injected_extractor(tmp_path, capsys):
    fx = tmp_path / "fx"
    fx.mkdir()
    (fx / "a.jpg").write_bytes(b"\xff\xd8\xff")
    (fx / "b.jpg").write_bytes(b"\xff\xd8\xff")
    (fx / "c.jpg").write_bytes(b"\xff\xd8\xff")
    (fx / "manifest.json").write_text(json.dumps([
        {"file": "a.jpg", "expect": "readable", "expect_total": "3000", "expect_currency": "JPY"},
        {"file": "b.jpg", "expect": "unreadable"},
        {"file": "c.jpg", "expect": "readable", "expect_total": "1", "expect_currency": "MYR"}]))
    ex = FakeEx([result(receipt(total="3000", currency="JPY")), result(receipt(total="5.00")),
                 ExtractorError("timeout")])
    out = tmp_path / "out"
    assert be.main(["--fixtures", str(fx), "--out", str(out), "--timeout", "7"], extractor=ex) == 0
    text = capsys.readouterr().out
    assert "pass 1/3 | guessed on unreadable 1" in text and "timeouts 1" in text
    assert ex.calls[0][1:] == ("", "m1", be.CommandConstraints(), 7.0)
    data = json.loads(next(out.iterdir()).read_text())
    assert [r["status"] for r in data["results"]] == ["ok", "ok", "timeout"]
    assert data["results"][0]["output"]["currency"] == "JPY"


def test_build_extractor_choice(tmp_path):
    claude = tmp_path / "claude"
    claude.write_text("#!/bin/sh\n")
    claude.chmod(0o755)
    token, key = tmp_path / "token", tmp_path / "key"
    token.write_text("sk-ant-oat01-fake\n")
    key.write_text("sk-ant-api03-fake\n")
    ex, mode = be.build_extractor(str(claude), str(token), str(key), "sonnet", tmp_path)
    assert mode == "subscription" and not ex._api_only
    ex, mode = be.build_extractor(str(claude), "", str(key), "sonnet", tmp_path)
    assert mode == "api" and ex._api_only
    with pytest.raises(be.Abort):
        be.build_extractor(str(claude), "", "", "sonnet", tmp_path)
    with pytest.raises(be.Abort):
        be.build_extractor(str(tmp_path / "nope"), str(token), "", "sonnet", tmp_path)


def test_bad_credentials_abort_before_fixtures(tmp_path, capsys, monkeypatch):
    """權杖／金鑰檔讀不到或內容不對 → 跑任何圖之前就停（結束碼 2），訊息不含檔案內容。"""
    claude = tmp_path / "claude"
    claude.write_text("#!/bin/sh\n")
    claude.chmod(0o755)
    bad = tmp_path / "bad"
    bad.write_text("not-a-secret-XYZ")
    fx = tmp_path / "fx"
    fx.mkdir()
    (fx / "manifest.json").write_text(json.dumps([{"file": "a.jpg", "expect": "unreadable"}]))
    for args in (["--token-file", str(bad)], ["--token-file", str(tmp_path / "missing")],
                 ["--api-key-file", str(bad)], ["--api-key-file", str(tmp_path / "missing")]):
        monkeypatch.setattr(sys, "argv", ["bench_extract.py", "--claude", str(claude), "--fixtures", str(fx),
                                          "--out", str(tmp_path / "out"), *args])
        with pytest.raises(be.Abort) as exc:
            be.main(sys.argv[1:])
        assert "XYZ" not in str(exc.value)
    assert not (tmp_path / "out").exists()
    import subprocess
    p = subprocess.run([sys.executable, str(Path(be.__file__)), "--claude", str(claude), "--fixtures", str(fx),
                        "--out", str(tmp_path / "out"), "--token-file", str(bad)], capture_output=True, text=True,
                       env={k: v for k, v in __import__("os").environ.items()
                            if k not in ("CLAUDE_CODE_OAUTH_TOKEN_FILE", "ANTHROPIC_API_KEY_FILE")})
    assert p.returncode == 2 and "XYZ" not in p.stderr + p.stdout
