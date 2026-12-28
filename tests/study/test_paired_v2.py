from types import SimpleNamespace
from typing import Any

import pytest

from danus_ai.study import paired_v2 as v
from danus_ai.study.order import schedule
from danus_ai.study.runner import _scheduled, run_pairs

from .test_runner import Ledger


class Counts(Ledger):
    def balance(self) -> SimpleNamespace:
        return SimpleNamespace(confirmed_calls=2)


@pytest.mark.parametrize("mode", ["changed", "crash", "pending", "normal"])
def test_v2(monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    from danus_ai.study import order

    ledger = Counts()
    ids = ["u", "v", "w", "x"]
    plan: dict[str, Any] = {
        "units": [{"id": u} for u in ids],
        "execution": schedule(ids, 1, "paired"),
        "protocol": {"selection_mode": "prespecified"},
        "scoring": "exact-json-first-failure",
    }
    hidden = {u: [{"args": [1], "expected": 1}] for u in ids}
    sent = []

    def send(unit: dict[str, Any], arm: str) -> str:
        sent.append((unit["id"], arm))
        return "def solve(x): return x"

    def ok(raw: str, cases: Any, finish: str) -> dict[str, Any]:
        return dict(status="ok", category="ok", observed=[1], score=0)

    def old(raw: str, cases: Any, finish: str) -> dict[str, Any]:
        if len(sent) == 2:
            return dict(status="rejected", category="unsupported", score=None, observed=[])
        return ok(raw, cases, finish)

    with monkeypatch.context() as patch:
        patch.setattr(order, "grade", old)
        _scheduled(plan, ledger, send, lambda _: None, hidden)
    before = dict(ledger.entries)

    def new(raw: str, cases: Any, finish: str) -> dict[str, Any]:
        if mode == "changed":
            return dict(status="mismatch", category="logic", observed=[0], score=1)
        if mode == "pending" and len(sent) in (3, 4):
            cat = "unsupported" if len(sent) == 3 else "execution_error"
            return dict(status=cat, category=cat, observed=[], score=None)
        if mode == "crash" and len(sent) == 3:
            raise RuntimeError("sandbox startup")
        return ok(raw, cases, finish)

    monkeypatch.setattr(v, "grade", new)
    result = v.blind(plan, ledger, hidden, "1" * 64)

    def run() -> dict[str, str]:
        return run_pairs(plan, ledger, send, lambda _: None, hidden=hidden)

    assert len(sent) == 2
    if mode == "changed":
        assert result == {"changed": 1}
        with pytest.raises(RuntimeError):
            run()
        assert len(sent) == 2
        return
    assert result["unchanged"] == 1 and result["replayed"] == 2
    if mode == "crash":
        with pytest.raises(RuntimeError, match="sandbox startup"):
            run()
        assert len(sent) == 3
        monkeypatch.setattr(v, "grade", ok)
    names = run()
    assert ("final" in names) == (mode != "pending")
    assert run() == names and len(set(sent)) == len(sent) == 8
    assert before.items() <= ledger.entries.items()
    monkeypatch.setattr(v, "fingerprint", lambda: "2" * 64)
    with pytest.raises(RuntimeError):
        run()
