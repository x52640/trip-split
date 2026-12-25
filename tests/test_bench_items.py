"""scripts/bench_items.py：注入假的 extractor 跑完整流程（不呼叫模型）。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import bench_items as bi  # noqa: E402

from app.extractor import ExtractorError  # noqa: E402
from app.extractor.items import parse_items_result  # noqa: E402
from tests.items_util import items_read  # noqa: E402


class FakeEx:
    def __init__(self, outs: dict):
        self.outs = outs
        self.calls: list[str] = []

    async def extract_items(self, image, timeout):
        self.calls.append(image.name)
        out = self.outs[image.name]
        if isinstance(out, Exception):
            raise out
        return parse_items_result(out)


@pytest.fixture
def ex():
    return FakeEx({"a.jpg": items_read(), "b.jpg": items_read(total="99.00"), "c.jpg": ExtractorError("timeout"),
                   "d.jpg": ExtractorError("cli", "壞了")})


@pytest.fixture
def manifest(tmp_path):
    p = tmp_path / "other.json"
    p.write_text(json.dumps([{"file": f"{k}.jpg", "expect_total": "110", "expect_currency": ["MYR"]} for k in "abcd"]))
    return p


def test_records_every_image(ex, manifest, tmp_path, capsys):
    out = tmp_path / "out" / "r.jsonl"
    assert bi.main(["--fixtures", str(tmp_path), "--manifest", str(manifest), "--out", str(out), "--rounds", "2"],
                   extractor=ex) == 0
    recs = [json.loads(x) for x in out.read_text().splitlines()]
    assert {(r["file"], r["status"]) for r in recs} == {("a.jpg", "ok"), ("b.jpg", "mismatch"), ("c.jpg", "timeout"),
                                                        ("d.jpg", "error")}
    assert len(recs) == 8 and {r["round"] for r in recs} == {1, 2} and all("seconds" in r for r in recs)
    a = next(r for r in recs if r["file"] == "a.jpg")
    assert a["output"]["items"][0] == {"name": "叻沙", "amount": "36.00"}
    assert "ok 2、mismatch 2、timeout 2、error 2" in capsys.readouterr().out


def test_currency_from_manifest(tmp_path):
    """日圓沒有小數，差 0.05 也不算對：幣別要真的從 manifest 傳進驗算。"""
    p = tmp_path / "manifest.json"
    p.write_text(json.dumps([{"file": "a.jpg", "expect_total": "110.05", "expect_currency": ["JPY", "TWD"]}]))
    out = tmp_path / "r.jsonl"
    bi.main(["--fixtures", str(tmp_path), "--out", str(out)], extractor=FakeEx({"a.jpg": items_read(total="110.05")}))
    assert json.loads(out.read_text())["status"] == "mismatch"


def test_slice(ex, manifest, tmp_path):
    args = ["--fixtures", str(tmp_path), "--manifest", str(manifest), "--out", str(tmp_path / "r.jsonl")]
    bi.main([*args, "--slice", "1:2"], extractor=ex)
    assert ex.calls == ["b.jpg"]
    with pytest.raises(bi.Abort):
        bi.main([*args, "--slice", "9:"], extractor=ex)
