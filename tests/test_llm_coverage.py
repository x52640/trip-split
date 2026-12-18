"""每個使用者打得出來的指令，LLM 都要能產生對應（app/commands/llm_coverage.py 的表）。

- 表裡每個對應都是 schema 真的允許的（COMMAND_NAMES／INTENTS），每個 COMMAND_NAMES 都寫進了 prompt。
- 表裡每個打字範例，router.run() 真的會當指令處理（不落到交給 LLM 的 free_text）。
- 反過來：router.run() 原始碼（語法樹）裡比對的每個固定字、字組、指令樣式，都要有登記 → 新增指令忘了登記就失敗。
"""

from __future__ import annotations

import ast
import inspect
import re
import textwrap
from pathlib import Path

import pytest

from app import learn, liff
from app.commands import common, llm_coverage as cov, router
from app.context import Ctx
from app.extractor.schemas import COMMAND_NAMES, INTENTS

PROMPT = (Path(__file__).parent.parent / "app" / "extractor" / "prompt_text.md").read_text(encoding="utf-8")


def _all_samples() -> list[str]:
    words = [w for ws, _ in cov.WORD_SETS for w in ws]
    return [*cov.TYPED, *words, *cov.HIDDEN]


def _valid(target: str | None) -> bool:
    if target is None:
        return False
    kind, _, name = target.partition(":")
    return (kind == "command" and name in COMMAND_NAMES) or (kind == "intent" and name in INTENTS)


def test_targets_exist_in_schema():
    targets = [*cov.TYPED.values(), *(t for _, t in cov.WORD_SETS)]
    bad = [t for t in targets if not _valid(t)]
    assert bad == []
    assert [t for t in cov.POSTBACKS.values() if t is not None and not _valid(t)] == []


def test_every_command_name_is_in_prompt():
    missing = [n for n in COMMAND_NAMES if n not in PROMPT]
    assert missing == []


def test_every_command_name_reachable_from_typed_table():
    """反方向：schema 裡的指令都對應得到某個打字指令（不會有 LLM 能說、使用者卻打不出來的指令）。"""
    used = {t.partition(":")[2] for t in [*cov.TYPED.values(), *(t for _, t in cov.WORD_SETS)]
            if t.startswith("command:")}
    assert set(COMMAND_NAMES) - used == set()


def test_postbacks_all_declared():
    assert set(cov.POSTBACKS) == set(router.POSTBACK_COMMANDS)


@pytest.fixture
def routed(monkeypatch, settings):
    """把 router.run() 的副作用換成記號：只看「認不認得這個指令」，不碰資料庫。"""
    sentinel_free = object()
    monkeypatch.setattr(router, "free_text", lambda *a, **k: sentinel_free)
    monkeypatch.setattr(router, "write", lambda *a, **k: "handled")
    monkeypatch.setattr(router, "respond", lambda *a, **k: "handled")
    monkeypatch.setattr(router, "typed_choice", lambda *a, **k: None)
    monkeypatch.setattr(router, "defers", lambda *a, **k: False)
    monkeypatch.setattr(router, "reject_learned", lambda *a, **k: "handled")
    monkeypatch.setattr(router, "_is_admin", lambda *a, **k: True)
    monkeypatch.setattr(router, "_is_global_owner", lambda *a, **k: True)
    monkeypatch.setattr(liff, "form_url", lambda *a, **k: "https://liff.line.me/x?t=y")

    def run(text: str):
        ctx = Ctx(group_id="G", event_id="E", user_id="U1", text=text)
        return router.run(None, settings, ctx)
    return run, sentinel_free


@pytest.mark.parametrize("sample", _all_samples())
def test_samples_are_routed_as_commands(routed, sample):
    run, free = routed
    assert run(sample) is not free, f"router 不認得「{sample}」，表裡的範例要改"


def _run_tree() -> ast.AST:
    return ast.parse(textwrap.dedent(inspect.getsource(router.run)))


def _is_text(node: ast.AST) -> bool:
    """`text` 或 `text.lower()`。"""
    if isinstance(node, ast.Name) and node.id == "text":
        return True
    return (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            and node.func.attr == "lower" and _is_text(node.func.value))


def _resolve(node: ast.AST):
    """語法樹裡的名稱（HELP_WORDS、liff.OPEN_WORDS、common.SETTLE_RE…）→ 實際物件。"""
    if isinstance(node, ast.Name):
        return getattr(router, node.id)
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
        return getattr(getattr(router, node.value.id), node.attr)
    return None


def _router_literals() -> tuple[set[str], list, list]:
    """(比對的固定字, 比對的字組物件, 比對 text 的正規式物件)。"""
    words: set[str] = set()
    sets: list = []
    patterns: list = []
    for node in ast.walk(_run_tree()):
        if isinstance(node, ast.Compare) and _is_text(node.left):
            for comp in node.comparators:
                if isinstance(comp, ast.Constant) and isinstance(comp.value, str):
                    words.add(comp.value)
                elif isinstance(comp, (ast.Tuple, ast.Set, ast.List)):
                    words |= {e.value for e in comp.elts if isinstance(e, ast.Constant)}
                elif isinstance(obj := _resolve(comp), str):
                    words.add(obj)                                    # liff.SPLIT_WORD
                elif obj is not None:
                    sets.append(obj)                                  # HELP_WORDS、liff.OPEN_WORDS…
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            args = node.args
            if node.func.attr == "startswith" and _is_text(node.func.value) and args \
                    and isinstance(args[0], ast.Constant):
                words.add(args[0].value)
            elif node.func.attr in ("match", "fullmatch", "search") and args and _is_text(args[-1]):
                if isinstance(node.func.value, ast.Name) and node.func.value.id == "re":
                    patterns.append(re.compile(args[0].value))        # re.fullmatch(r"…", text)
                elif (obj := _resolve(node.func.value)) is not None:
                    patterns.append(obj)                              # SETTLE_RE.match(text)
    return {w.strip() for w in words if w.strip()}, sets, patterns


def test_router_words_are_declared():
    words, sets, patterns = _router_literals()
    samples = _all_samples()
    assert words, "語法樹沒抓到任何固定字（router.run 的寫法變了？）"
    undeclared = [w for w in words if not any(s == w or s.startswith(w) for s in samples)]
    assert undeclared == [], f"router 認得這些字，但 llm_coverage 沒登記：{undeclared}"
    declared_sets = [ws for ws, _ in cov.WORD_SETS]
    assert [s for s in sets if not any(s is d for d in declared_sets)] == [], "router 用了沒登記的字組"
    assert len(patterns) >= 6
    unmatched = [p.pattern for p in patterns if not any(p.match(s) or p.search(s) for s in samples)]
    assert unmatched == [], f"router 的指令樣式沒有登記的範例：{unmatched}"


def test_known_patterns_are_seen():
    """語法樹真的有看到 router 的指令樣式（防止上面的檢查因為抓不到而空轉）。"""
    _, sets, patterns = _router_literals()
    seen = {id(p) for p in patterns}
    for p in (common.SETTLE_RE, common.REPAY_RE, common.FX_CMD_RE, common.EDIT_RE, learn.REJECT_RE):
        assert id(p) in seen
    assert any(s is liff.OPEN_WORDS for s in sets) and any(s is router.HELP_WORDS for s in sets)
