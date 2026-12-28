from danus_ai.study.connector import render
from danus_ai.study.manifest import load
from danus_ai.study.sandbox import score


def test_v2_contract() -> None:
    assert callable(load)
    plan = {"templates": {"baseline": "X {spec}", "candidate": "Y {spec}"}}
    unit = {"spec": "hello", "id": "hidden-label", "split": "final"}
    assert render(plan, unit, "candidate") == "Y hello"
    result = score("def solve(x):\n    return len(x)", [{"args": [["a"]], "expected": 1}])
    assert result == {"status": "ok", "score": 0, "observed": [1]}
