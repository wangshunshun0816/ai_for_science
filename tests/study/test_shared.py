from typing import Any

import pytest

from danus_ai.study.connector import responses, stub
from danus_ai.study.plan import make_plan
from danus_ai.study.runner import run_pairs

TEXT = "比较先列验收要点和直接编码的首次失败率，6个任务"


def test_chain_contract() -> None:
    p = make_plan(TEXT)
    assert make_plan(TEXT) == p
    assert p["limit"] == 12000 and p["model"] == "stub-v1"
    assert p["protocol"]["mid"] == "0.05" and p["protocol"]["min_units"] == 4
    assert [x["id"] for x in p["units"]] == [f"u{i}" for i in range(6)]
    assert [x["split"] for x in p["units"]] == ["development"] * 2 + ["final"] * 4
    assert callable(stub) and callable(responses(lambda _: {}))

    class Empty:
        def evidence(self) -> list[Any]:
            return []

    def unavailable(unit: dict[str, Any], arm: str) -> str:
        assert unit == p["units"][0] and arm in ("baseline", "candidate")
        raise RuntimeError("pending")

    with pytest.raises(RuntimeError, match="pending"):
        run_pairs(p, Empty(), unavailable, lambda _: None)
    for s in ["", "天气预报", TEXT.replace("6", "11")]:
        with pytest.raises(ValueError):
            make_plan(s)
