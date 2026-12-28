import json
from typing import Any

import pytest

from danus_ai.study.connector import responses, stub


def _payload(prompt: str = "solve") -> bytes:
    return json.dumps({"model": "stub-v1", "input": prompt, "max_output_tokens": 128}).encode()


def _reply(model: str) -> dict[str, Any]:
    part = {"type": "output_text", "text": "def solve(x): return x*x"}
    return {
        "model": model,
        "usage": {"total_tokens": 42},
        "output": [{"type": "message", "content": [part]}],
    }


def test_local_source() -> None:
    prompt = "任务：square\n实现整数平方 solve(x)。\n直接编码。"
    prompt += "仅输出一个 def solve(x) 函数，函数体仅含一条 return 语句。"
    reply = stub(_payload(prompt))
    assert reply["outcome"] == "success"
    assert json.loads(reply["response"])["source"] == "def solve(x):\n    return x*x\n"


def test_mismatch_preserves_usage() -> None:
    result = responses(lambda _: _reply("other"))(_payload())
    assert result["outcome"] == "failed"
    assert result["actual_tokens"] == 42
    assert json.loads(result["response"])["model"] == "other"


def test_unknown_once_and_oversize() -> None:
    calls: list[bytes] = []

    def send(payload: bytes) -> dict[str, Any]:
        calls.append(payload)
        return {}

    transport = responses(send)
    with pytest.raises(ValueError):
        transport(_payload("字" * 400))
    with pytest.raises(RuntimeError, match="pending"):
        transport(_payload())
    assert calls == [_payload()]


def test_injected_sdk() -> None:
    calls: list[dict[str, Any]] = []

    class Result:
        def model_dump(self) -> dict[str, Any]:
            return _reply("stub-v1")

    class Endpoint:
        def create(self, **kwargs: Any) -> Result:
            calls.append(kwargs)
            return Result()

    class Client:
        max_retries = 0
        responses = Endpoint()

    client = Client()
    assert responses(client)(_payload())["outcome"] == "success"
    assert calls == [json.loads(_payload())]
    client.max_retries = 1
    with pytest.raises(ValueError):
        responses(client)
