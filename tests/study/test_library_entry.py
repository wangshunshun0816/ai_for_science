from typing import Any

import pytest

from danus_ai.study.order import grade, schedule
from danus_ai.study.runner import _scheduled

from .test_runner import Ledger

CODE = """import sys
import json
def solve(x): return x
if __name__ == "__main__":
    print(json.dumps(solve(json.load(sys.stdin))))
"""
CASE = [{"args": [5], "expected": 5}]


def test_driver() -> None:
    assert grade(CODE, CASE)["score"] == 0
    assert grade(CODE.replace("return x", "return 6"), CASE)["score"] == 1
    for expr, value in [("json.loads('0')", 0), ("__name__", "solution")]:
        assert (
            grade(CODE.replace("return x", "return " + expr), [{"args": [5], "expected": value}])[
                "score"
            ]
            == 0
        )
    for expr in ["sys.stdin.read()", "open('/usr/bin/python3')"]:
        assert grade(CODE.replace("return x", "return " + expr), CASE)["status"] in {
            "guest-error",
            "terminated",
        }
    assert grade(CODE.replace("==", "!="), CASE)["status"] in {"guest-error", "terminated"}


def test_reprocess(monkeypatch: pytest.MonkeyPatch) -> None:
    from danus_ai.study import order

    ledger = Ledger()
    ids = ["p", "q", "r"]
    plan: dict[str, Any] = {
        "protocol": {"selection_mode": "prespecified"},
        "scoring": "exact-json-first-failure",
        "units": [{"id": i} for i in ids],
        "execution": schedule(ids, 1, "calibration"),
    }
    calls = []

    def send(u: dict[str, Any], arm: str) -> str:
        calls.append(u["id"])
        return CODE

    def run() -> dict[str, str]:
        return _scheduled(plan, ledger, send, lambda _: None, {i: CASE for i in ids}, True)

    with monkeypatch.context() as m:
        m.setattr(
            order,
            "grade",
            lambda *_: dict(status="rejected", score=None, observed=[], category="unsupported"),
        )
        assert run()["audit"] == "runtime/order/second"
        assert len(calls) == 1
    original = dict(ledger.entries)
    assert run()["audit"] == "runtime/order/second-regraded"
    assert len(calls) == 3 and set(calls) == set(ids)
    run()
    assert len(calls) == 3 and original.items() <= ledger.entries.items()
