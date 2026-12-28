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


def test_resume_and_tamper() -> None:
    ledger = Ledger()
    plan = {
        "scoring": "exact-json-first-failure",
        "units": [{"id": "q", "split": "final", "spec": "return argument"}],
    }
    hidden = {"q": [{"args": [1], "expected": 1}]}
    calls: list[str] = []

    def generate(unit: dict[str, Any], arm: str) -> str:
        calls.append(arm)
        return "def solve(x): return x"

    def stop(_: str) -> None:
        raise RuntimeError("interrupt")

    with pytest.raises(RuntimeError, match="interrupt"):
        runner.run_pairs(plan, ledger, generate, stop, hidden=hidden)
    names = runner.run_pairs(plan, ledger, generate, print, hidden=hidden)
    assert calls == ["baseline", "candidate"]
    assert json.loads(ledger.entries[names["final"]].body)["rows"] == [
        {"unit": "q", "baseline": 0, "candidate": 0}
    ]
    key = "runtime/checkpoints/q-baseline"
    entry = ledger.entries[key]
    ledger.entries[key] = entry._replace(body=entry.body.replace(b'"score":0', b'"score":1'))
    with pytest.raises(RuntimeError, match="verification"):
        runner.run_pairs(plan, ledger, generate, print, hidden=hidden)
    assert len(calls) == 2
