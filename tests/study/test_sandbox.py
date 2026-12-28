from __future__ import annotations

import subprocess
from typing import Any

import pytest

from danus_ai.study import sandbox
from danus_ai.study.sandbox import score


def test_contract() -> None:
    result = score("def solve(x):\n    return len(x)", [{"args": [["a"]], "expected": 1}])
    assert result == {"status": "ok", "score": 0, "observed": [1]}


def test_collections_and_control_flow() -> None:
    source = """def solve(words):
    counts = {}
    for word in words:
        key = word.strip().lower()
        if key:
            counts[key] = counts.get(key, 0) + 1
    return [counts, sorted(counts.keys())]
"""
    expected = [{"a": 2, "b": 1}, ["a", "b"]]
    cases = [{"args": [[" A ", "b", "", "a"]], "expected": expected}]
    assert score(source, cases) == {"status": "ok", "score": 0, "observed": [expected]}


@pytest.mark.parametrize("actual,expected", [(True, 1), (False, 0), (1, 1.0), ([True], [1])])
def test_json_types(actual: Any, expected: Any) -> None:
    result = score("def solve(x): return x", [{"args": [actual], "expected": expected}])
    assert result == {"status": "mismatch", "score": 1, "observed": [actual]}


def test_first_failure_and_current_input_only(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[Any]] = []

    def invoke(source: str, args: list[Any]) -> tuple[str, Any]:
        assert source == "def solve(x): return x"
        calls.append(args)
        return "ok", args[0]

    monkeypatch.setattr(sandbox, "_invoke", invoke)
    result = score(
        "def solve(x): return x",
        [
            {"args": [3], "expected": 3},
            {"args": [4], "expected": 5},
            {"args": [6], "expected": 6},
        ],
    )
    assert calls == [[3], [4]]
    assert result == {"status": "mismatch", "score": 1, "observed": [3, 4]}


def test_fresh_arguments() -> None:
    original = [1]
    case = {"args": [original], "expected": [1, 2]}
    result = score("def solve(x):\n    x.append(2)\n    return x", [case, case])
    assert result == {"status": "ok", "score": 0, "observed": [[1, 2], [1, 2]]}
    assert original == [1]


@pytest.mark.parametrize(
    "source",
    [
        'def solve(): return open("unavailable.txt")',
        "def solve(): return globals()",
        "def solve(): return (1).__class__",
    ],
)
def test_rejected_source(source: str) -> None:
    result = score(source, [{"args": [], "expected": None}])
    assert result == {"status": "rejected", "score": 1, "observed": []}


def test_memory_limit() -> None:
    result = score("def solve(): return [0] * 30000000", [{"args": [], "expected": []}])
    assert result["score"] == 1
    assert result["status"] in {"memory-limit", "terminated"}
    assert result["observed"] == []


def test_endless_loop() -> None:
    from danus_ai.study.order import grade

    result = grade("def solve():\n    while True:\n        pass", [{"args": [], "expected": 0}])
    assert result["category"] == "resource"
    assert result["status"] == "timeout"
    assert result["score"] == 1
    assert result["observed"] == []


def test_guest_exception() -> None:
    result = score("def solve(): return 1 // 0", [{"args": [], "expected": 0}])
    assert result == {"status": "guest-error", "score": 1, "observed": []}


def test_infrastructure_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    def failed(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(["bwrap"], 1, stdout=b"")

    monkeypatch.setattr(sandbox, "_command", lambda: ["bwrap"])
    monkeypatch.setattr(subprocess, "run", failed)
    with pytest.raises(RuntimeError, match="before isolation"):
        score("def solve(): return 1", [{"args": [], "expected": 1}])


def test_extended_compatibility() -> None:
    for source, expected in zip(
        [
            "import math\ndef solve(): return 1",
            "def solve():\n    f = len\n    return f([])",
            "def other(): return 0\ndef solve(): return 1",
        ],
        [1, 0, 1],
        strict=True,
    ):
        assert score(source, [{"args": [], "expected": expected}])["status"] == "ok"
    assert score("def solve(:", [{"args": [], "expected": None}])["status"] == "syntax-error"
