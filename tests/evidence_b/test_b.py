from __future__ import annotations

import json
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from danus_ai.contracts.references import RecordLocator, ScientificRef
from danus_ai.evidence.gate import Gate

type _Dict = dict[str, Any]
type _Scope = tuple[str, str, str, int]


class _Ledger:
    def __init__(self, run: Path) -> None:
        self.S = ("tenant", "project", "task", 1)
        ref = RecordLocator(record_type="ResearchTask", record_id="task", revision=1)
        self.task = SimpleNamespace(
            task_ref=ref, tenant_id="tenant", project_id="project", status="planned"
        )
        self.bound = SimpleNamespace(store=SimpleNamespace(run=run), task=ref, read=self.read)
        self.docs: _Dict = {}
        self.latest_revision = 1
        self.fail_after_save = False

    def __call__(self, S: _Scope) -> _Ledger:
        assert S == self.S
        return self

    def read(self, ref: RecordLocator) -> Any:
        assert ref == self.task.task_ref
        return self.task

    def latest(self) -> Any:
        return SimpleNamespace(task_ref=SimpleNamespace(revision=self.latest_revision))

    def evidence(self) -> list[Any]:
        return list(self.docs.values())

    def save(self, kind: str, name: str, data: bytes, digest: str) -> bool:
        assert kind == "report" and name.startswith("evidence/")
        assert digest == sha256(data).hexdigest()
        assert name not in self.docs
        self.docs[name] = SimpleNamespace(name=name, kind=kind, body=data, revision=1)
        if self.fail_after_save:
            self.fail_after_save = False
            raise OSError("interrupted")
        return True

    def put(self, name: str, value: Any) -> _Dict:
        body = json.dumps(value).encode()
        self.docs[name] = SimpleNamespace(name=name, kind="raw", body=body, revision=1)
        return {"S": self.S, "kind": "raw", "name": name, "digest": sha256(body).hexdigest()}

    def protocol(self, **changes: Any) -> ScientificRef:
        p = {
            "unit": "subject",
            "min_units": 2,
            "mid": "1",
            "uncertainty": "paired95",
            "rule": "interval",
            "direction": "min",
            "metric": "loss",
            "tolerance": "0.00000001",
            "stop": "fixed",
            "split": "fixed",
            **changes,
        }
        source = self.put("input/protocol", p)
        return ScientificRef(
            object_type="Protocol",
            object_id="task",
            content_version="protocol:v1:" + source["digest"],
        )

    def sample(self, phase: str, rows: list[tuple[str, int, int]], direction: str = "min") -> _Dict:
        return self.put(
            "input/dev" if phase == "development" else "input/final",
            {
                "split": phase,
                "direction": direction,
                "rows": [{"unit": unit, "baseline": b, "candidate": c} for unit, b, c in rows],
            },
        )


def test_restart_weighting_replay_and_explanation(tmp_path: Path) -> None:
    ledger = _Ledger(tmp_path)
    S = ledger.S
    p = ledger.protocol()
    dev = ledger.sample("development", [("a", 8, 1), ("a", 4, 3), ("b", 4, 6)])
    final = ledger.sample("final", [("c", 6, 2), ("d", 5, 1)])
    gate = Gate(ledger)
    stats = gate.recompute(S, p, [dev], None)["value"]
    assert (stats["independent_units"], stats["draws"]) == (2, 3)
    assert stats["metrics"][0]["baseline_decimal"] == "5"
    assert stats["metrics"][0]["candidate_decimal"] == "4"
    ledger.fail_after_save = True
    assert gate.evaluate(S, "development", p, [dev], None, "dev")["code"] == "STORE_UNAVAILABLE"
    first = Gate(ledger).evaluate(S, "development", p, [dev], None, "dev")
    assert first["value"]["selected"].object_id == "candidate"
    assert first["value"]["conclusion"] is None
    ref = first["value"]["decision"]
    result = Gate(ledger).evaluate(S, "final", p, [final], ref, "final")
    assert result["value"]["conclusion"] == "effective"
    assert result["value"]["selected"] == first["value"]["selected"]
    explanation = Gate(ledger).explain(S, result["value"]["decision"])["value"]
    assert explanation["sources"] == [final]
    assert explanation["metrics"] == gate.recompute(S, p, [final], ref)["value"]["metrics"]
    assert gate.evaluate(S, "final", p, [final], ref, "final") == result
    assert gate.evaluate(S, "final", p, [final], ref, "dev")["code"] == "IDEMPOTENCY_CONFLICT"
    ledger.docs["input/dev"].body += b" "
    assert gate.explain(S, result["value"]["decision"])["code"] == "INTEGRITY_ERROR"


@pytest.mark.parametrize(
    ("scores", "expected"),
    [
        ([1, 1], "ineffective"),
        ([2, 2], "effective"),
        ([0, 3], "insufficient"),
        ([9], "insufficient"),
        ([-1, -2], "insufficient"),
    ],
)
def test_interval(tmp_path: Path, scores: list[int], expected: str) -> None:
    ledger = _Ledger(tmp_path)
    gate = Gate(ledger)
    p = ledger.protocol(direction="max")
    dev = ledger.sample("development", [("a", 1, 2)], "max")
    selected = gate.evaluate(ledger.S, "development", p, [dev], None, "a")["value"]["decision"]
    final = ledger.sample("final", [(str(i), 0, x) for i, x in enumerate(scores)], "max")
    result = gate.evaluate(ledger.S, "final", p, [final], selected, "b")
    assert result["value"]["conclusion"] == expected


@pytest.mark.parametrize("candidate", [2, 4])
def test_baseline_frozen(tmp_path: Path, candidate: int) -> None:
    ledger = _Ledger(tmp_path)
    gate = Gate(ledger)
    p = ledger.protocol()
    dev = ledger.sample("development", [("a", 2, candidate)])
    choice = gate.evaluate(ledger.S, "development", p, [dev], None, "a")["value"]
    assert choice["selected"].object_id == "baseline"
    final = ledger.sample("final", [("b", 100, 1), ("c", 100, 1)])
    result = gate.evaluate(ledger.S, "final", p, [final], choice["decision"], "b")["value"]
    assert result["selected"] == choice["selected"]
    assert result["conclusion"] == "insufficient"
    metric = gate.explain(ledger.S, choice["decision"])["value"]["metrics"][0]
    assert metric["candidate_decimal"] == str(candidate)


def test_reject_leak_forgery_and_stale_write(tmp_path: Path) -> None:
    ledger = _Ledger(tmp_path)
    S = ledger.S
    gate = Gate(ledger)
    p = ledger.protocol()
    dev = ledger.sample("development", [("shared", 2, 0)])
    final = ledger.sample("final", [("shared", 4, 0)])
    assert gate.recompute(S, p, [final], None)["code"] == "SPLIT_LEAK"
    assert gate.recompute(S, p, [], None)["code"] == "EVIDENCE_MISSING"
    bad = {**dev, "digest": "0" * 64}
    assert gate.recompute(S, p, [bad], None)["code"] == "INTEGRITY_ERROR"
    other = ledger.put("model/receipt", json.loads(ledger.docs["input/dev"].body))
    assert gate.recompute(S, p, [other], None)["code"] == "EVIDENCE_MISSING"
    choice = gate.evaluate(S, "development", p, [dev], None, "a")["value"]["decision"]
    fake = choice.model_copy(update={"record_id": "wrong"})
    assert gate.evaluate(S, "final", p, [final], fake, "b")["code"] == "SELECTION_MISMATCH"
    assert gate.evaluate(S, "final", p, [final], choice, "b")["code"] == "SPLIT_LEAK"
    assert gate.explain(S, fake)["code"] == "DECISION_MISMATCH"
    ledger.latest_revision = 2
    assert gate.evaluate(S, "development", p, [dev], None, "c")["code"] == "STALE_REVISION"
    assert gate.evaluate(S, "development", p, [dev], None, "a")["ok"]


def test_protocol_and_invalid_rows(tmp_path: Path) -> None:
    ledger = _Ledger(tmp_path)
    gate = Gate(ledger)
    dev = ledger.sample("development", [("a", 1, 0)])
    p = ledger.protocol(min_units=True)
    assert gate.recompute(ledger.S, p, [dev], None)["code"] == "PROTOCOL_UNLOCKED"
    p = ledger.protocol(metric="other")
    assert gate.recompute(ledger.S, p, [dev], None)["code"] == "UNSUPPORTED_METRIC"
    p = ledger.protocol()
    invalid = ledger.put(
        "input/dev",
        {
            "split": "development",
            "direction": "min",
            "rows": [{"unit": "a", "baseline": False, "candidate": 0}],
        },
    )
    assert gate.recompute(ledger.S, p, [invalid], None)["code"] == "RECOMPUTE_FAILED"
