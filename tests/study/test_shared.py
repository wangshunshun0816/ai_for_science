from typing import Any

import pytest

from danus_ai.study.runner import run_pairs


def test_stop_on_model_error() -> None:
    class Empty:
        def evidence(self) -> list[Any]:
            return []

    def unavailable(unit: dict[str, Any], arm: str) -> str:
        raise RuntimeError("pending")

    with pytest.raises(RuntimeError, match="pending"):
        run_pairs(
            {"units": [{"id": "a", "split": "final"}]},
            Empty(),
            unavailable,
            lambda _: None,
            hidden={},
        )
