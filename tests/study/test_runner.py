from __future__ import annotations

import hashlib
import json
from typing import Any, NamedTuple

import pytest

from danus_ai.study import runner


class Entry(NamedTuple):
    name: str
    body: bytes
    kind: str


class Ledger:
    def __init__(self) -> None:
        self.entries: dict[str, Entry] = {}

    def evidence(self) -> list[Entry]:
        return list(self.entries.values())

    def save(self, kind: str, name: str, body: bytes, digest: str) -> bool:
        assert hashlib.sha256(body).hexdigest() == digest
        assert name not in self.entries
        self.entries[name] = Entry(name, body, kind)
        return True


def _plan() -> dict[str, Any]:
    ops = ("square", "double", "negate", "absolute", "increment", "decrement")
    return {
        "text": "比较先列验收要点和直接编码的首次失败率，6个任务",
        "model": "stub-v1",
        "limit": 12000,
        "protocol": {"direction": "min"},
        "units": [
            {
                "id": f"u{i}",
                "split": "development" if i < 2 else "final",
                "op": op,
                "spec": f"solve(x): {op}",
            }
            for i, op in enumerate(ops)
        ],
    }


def test_resume_and_verify(monkeypatch: pytest.MonkeyPatch) -> None:
    ledger = Ledger()
    calls: list[str] = []
    events: list[str] = []

    def sandbox(code: list[int | str], inputs: list[int]) -> list[int | None]:
        assert code == ["x", "x", "*"]
        return [x * x for x in inputs]

    def generate(unit: dict[str, Any], arm: str) -> str:
        calls.append(f"{unit['id']}-{arm}")
        return "def solve(x): return x*x" if arm == "baseline" else "invalid"

    def progress(key: str) -> None:
        assert f"runtime/checkpoints/{key}" in ledger.entries
        events.append(key)
        if len(events) == 1:
            raise RuntimeError("interrupted")

    monkeypatch.setattr(runner, "_sandbox", sandbox)
    plan = _plan()
    with pytest.raises(RuntimeError, match="interrupted"):
        runner.run_pairs(plan, ledger, generate, progress)
    names = runner.run_pairs(plan, ledger, generate, progress)
    assert runner.run_pairs(plan, ledger, generate, progress) == names
    assert calls == events and len(set(calls)) == len(calls) == 12
    dev = json.loads(ledger.entries[names["development"]].body)
    assert dev["rows"] == [
        {"unit": "u0", "baseline": 0, "candidate": 1},
        {"unit": "u1", "baseline": 1, "candidate": 1},
    ]
    assert len(json.loads(ledger.entries[names["final"]].body)["rows"]) == 4
    key = "runtime/checkpoints/u0-baseline"
    entry = ledger.entries[key]
    ledger.entries[key] = entry._replace(body=entry.body.replace(b'"score":0', b'"score":1'))
    with pytest.raises(RuntimeError, match="verification"):
        runner.run_pairs(plan, ledger, generate, progress)
    assert len(calls) == 12


@pytest.mark.parametrize("expr", ["x**2", "x.a", "True", "abs(-x)", "open('a')", "x/2"])
def test_reject_expression(expr: str) -> None:
    assert runner._program(f"def solve(x): return {expr}") is None


def test_missing_isolation(monkeypatch: pytest.MonkeyPatch) -> None:
    def missing(*args: object, **kwargs: object) -> None:
        raise FileNotFoundError

    monkeypatch.setattr("subprocess.run", missing)
    ledger = Ledger()
    with pytest.raises(RuntimeError, match="sandbox"):
        runner.run_pairs(_plan(), ledger, lambda *_: "def solve(x): return abs(x)", print)
    assert not ledger.entries
