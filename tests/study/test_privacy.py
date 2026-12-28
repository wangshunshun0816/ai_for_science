import json
import subprocess
from typing import Any

import pytest

from danus_ai.study.runner import _checkpoint
from danus_ai.study.sandbox import score


def test_only_current_arguments(monkeypatch: pytest.MonkeyPatch) -> None:
    from danus_ai.study import sandbox

    original = subprocess.Popen
    exchange = sandbox._exchange
    inputs: list[Any] = []

    def inspect(*args: Any, **kwargs: Any) -> Any:

        assert "private.json" not in repr(args)
        assert kwargs["env"] == {} and kwargs["close_fds"]
        return original(*args, **kwargs)

    def capture(process: subprocess.Popen[bytes], data: bytes) -> bytes | None:
        inputs.append(json.loads(data))
        return exchange(process, data)

    monkeypatch.setattr(subprocess, "Popen", inspect)
    monkeypatch.setattr(sandbox, "_exchange", capture)
    code = "def solve(x): return len(x)"
    assert (
        score(code, [{"args": ["abc"], "expected": 3}, {"args": ["defg"], "expected": 4}])["score"]
        == 0
    )
    assert inputs == [[code, ["abc"]], [code, ["defg"]]]


def test_reject_private_and_capabilities() -> None:
    for src in [
        "open('private.json').read()",
        "globals()",
        "__import__('socket').socket()",
        "expected",
    ]:
        result = score("def solve(): return " + src, [{"args": [], "expected": "secret"}])
        assert result["score"] == 1 and not result["observed"]


def test_scoring_policy() -> None:
    cases = [{"args": [1], "expected": 1}, {"args": [2], "expected": 0}]
    for rule, loss in [("exact-json-failure-share", 0.5), ("exact-json-first-failure", 1)]:
        _, value = _checkpoint("h", {"id": "x"}, "baseline", "def solve(x): return x", cases, rule)
        assert value == loss
