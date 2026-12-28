from pathlib import Path

import pytest

from danus_ai.evidence.gate import Gate
from tests.evidence_b.test_b import _Ledger


@pytest.mark.parametrize(
    ("missed", "expected"), [(0, "insufficient"), (1, "insufficient"), (12, "ineffective")]
)
def test_prespecified(tmp_path: Path, missed: int, expected: str) -> None:
    ledger = _Ledger(tmp_path)
    g = Gate(ledger)
    p = ledger.protocol(selection_mode="prespecified", candidate_id="candidate", mid="0.05")
    raw = ledger.sample("final", [(str(i), int(i < missed), int(i < missed)) for i in range(20)])
    args = (ledger.S, "final", p, [raw], None, "final")
    result = g.evaluate(*args)
    assert result["ok"], result
    value = result["value"]
    assert value["conclusion"] == expected
    assert ("insufficient_headroom" in value["reasons"]) == (missed <= 1)
    assert "prespecified_candidate" in value["reasons"]
    assert value["selected"].object_id == "candidate"
    assert g.recompute(ledger.S, p, [raw], None)["ok"]
    assert g.explain(ledger.S, value["decision"])["value"]["conclusion"] == expected
    assert g.evaluate(*args) == result
    assert not g.evaluate(ledger.S, "development", p, [raw], None, "other")["ok"]
    assert not g.evaluate(ledger.S, "final", p, [raw], value["decision"], "switch")["ok"]
    assert "evidence/1/development" not in ledger.docs


def test_regular_headroom(tmp_path: Path) -> None:
    ledger = _Ledger(tmp_path)
    g = Gate(ledger)
    p = ledger.protocol(mid="0.05")
    d = ledger.sample("development", [("d", 1, 0)])
    choice = g.evaluate(ledger.S, "development", p, [d], None, "choose")["value"]["decision"]
    raw = ledger.sample("final", [(str(i), 0, 0) for i in range(10)])
    x = g.evaluate(ledger.S, "final", p, [raw], choice, "end")["value"]
    assert x["conclusion"] == "insufficient"
    assert "insufficient_headroom" in x["reasons"]


def test_illegal_lock(tmp_path: Path) -> None:
    ledger = _Ledger(tmp_path)
    g = Gate(ledger)
    f = ledger.sample("final", [("u", 1, 0)])
    for kw in (
        dict(selection_mode="invalid"),
        dict(selection_mode="prespecified"),
        dict(candidate_id="candidate"),
        dict(selection_mode="prespecified", candidate_id="flip"),
    ):
        assert (
            g.evaluate(ledger.S, "final", ledger.protocol(**kw), [f], None, "end")["code"]
            == "PROTOCOL_UNLOCKED"
        )
