import json
from hashlib import sha256
from typing import Any

import pytest

from danus_ai.study.connector import recorded, render, responses


def _payload(prompt: str = "solve", model: str = "stub-v1", maximum: int = 128) -> bytes:
    return json.dumps({"model": model, "input": prompt, "max_output_tokens": maximum}).encode()


def _reply(model: str) -> dict[str, Any]:
    part = {"type": "output_text", "text": "def solve(x): return x"}
    return {
        "model": model,
        "usage": {"total_tokens": 42},
        "output": [{"type": "message", "content": [part]}],
    }


def _plan() -> dict[str, Any]:
    return {
        "model": "stub-v1",
        "templates": {"baseline": "X {spec}", "candidate": "Y {spec}"},
        "units": [{"id": "t1", "spec": "字\n{spec} ", "split": "final"}],
        "per_call": 160,
        "max_output_tokens": 128,
    }


def _sources() -> dict[str, dict[str, str]]:
    return {"t1": {"baseline": "def solve(): return '字'", "candidate": "def solve(): pass"}}


def test_recorded() -> None:
    plan, replies = _plan(), _sources()
    transport = recorded(plan, replies)
    for arm, prefix in (("baseline", "X "), ("candidate", "Y ")):
        prompt = render(plan, plan["units"][0], arm)
        assert prompt == prefix + "字\n{spec} "
        source = replies["t1"][arm]
        result = transport(_payload(prompt))
        assert result == transport(_payload(prompt))
        assert result["outcome"] == "success"
        assert result["actual_tokens"] == len((prompt + source).encode())
        assert json.loads(result["response"]) == {
            "model": "stub-v1",
            "version": "model:v1:" + sha256(b"stub-v1").hexdigest(),
            "source": source,
            "total_tokens": result["actual_tokens"],
        }


def test_recording_rejects_drift() -> None:
    transport = recorded(_plan(), _sources())
    prompt = "X 字\n{spec} "
    for payload in (
        _payload(prompt.strip()),
        _payload(prompt, "other"),
        _payload(prompt, maximum=1),
    ):
        with pytest.raises(ValueError):
            transport(payload)


def test_recording_limits_and_collisions() -> None:
    plan, replies = _plan(), _sources()
    plan["per_call"] = 129
    with pytest.raises(ValueError):
        recorded(plan, replies)
    plan["per_call"] = 2000
    plan["units"][0]["spec"] = "字" * 400
    recorded(plan, replies)
    replies["t1"]["baseline"] = "字" * 43
    with pytest.raises(ValueError):
        recorded(plan, replies)
    plan["units"].append({"id": "t2", "spec": "字" * 400, "split": "final"})
    with pytest.raises(ValueError):
        recorded(plan, {"t1": _sources()["t1"], "t2": _sources()["t1"]})


def test_mismatch_preserves_usage() -> None:
    result = responses(lambda _: _reply("other"))(_payload())
    assert result["outcome"] == "failed"
    assert result["actual_tokens"] == 42
    assert json.loads(result["response"])["model"] == "other"


def test_unknown_once_and_invalid_requests() -> None:
    calls: list[bytes] = []

    def send(payload: bytes) -> dict[str, Any]:
        calls.append(payload)
        return {}

    transport = responses(send)
    for payload in (
        _payload(maximum=2**63),
        _payload()[:-1] + b',"input":"solve"}',
        _payload()[:-1] + b',"extra":0}',
        b"\xff",
        b'{"model":"m","input":"p","max_output_tokens":true}',
    ):
        with pytest.raises(ValueError):
            transport(payload)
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
    transport = responses(client)
    assert transport(_payload())["outcome"] == "success"
    client.max_retries = 1
    with pytest.raises(ValueError):
        responses(client)
    with pytest.raises(RuntimeError, match="pending"):
        transport(_payload())
    assert calls == [json.loads(_payload())]
