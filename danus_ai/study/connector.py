from __future__ import annotations

import json
from collections.abc import Callable
from hashlib import sha256
from typing import Any, Protocol

from danus_ai.contracts.execution_records import InvocationRecord
from danus_ai.contracts.references import RecordLocator, ScientificRef


class _Result(Protocol):
    def model_dump(self) -> dict[str, Any]: ...


class _Responses(Protocol):
    def create(self, *, model: str, input: str, max_output_tokens: int) -> _Result: ...


class _Client(Protocol):
    @property
    def max_retries(self) -> int: ...

    @property
    def responses(self) -> _Responses: ...


def _encode(value: object) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()


def _digest(body: bytes) -> str:
    return sha256(body).hexdigest()


def _unique(items: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in items:
        if key in result:
            raise ValueError("duplicate field")
        result[key] = value
    return result


def _object(body: bytes) -> dict[str, Any]:
    if type(body) is not bytes:
        raise ValueError("expected bytes")
    try:
        value = json.loads(body.decode(), object_pairs_hook=_unique)
    except (ValueError, RecursionError) as exc:
        raise ValueError("invalid JSON") from exc
    if type(value) is not dict:
        raise ValueError("expected JSON object")
    return dict(value)


def _request(payload: bytes) -> dict[str, Any]:
    request = _object(payload)
    if set(request) != {"model", "input", "max_output_tokens"}:
        raise ValueError("invalid request fields")
    model, prompt, maximum = request["model"], request["input"], request["max_output_tokens"]
    if type(model) is not str or not model.strip():
        raise ValueError("invalid model")
    if type(prompt) is not str or not prompt.strip():
        raise ValueError("invalid prompt")
    # The host must guarantee the total bound, including provider framing overhead.
    if type(maximum) is not int or maximum <= 0 or len(prompt.encode()) + maximum > 1000:
        raise ValueError("request exceeds reservation")
    return request


def _version(model: str) -> str:
    return "model:v1:" + _digest(model.encode())


def _reply(model: str, source: str, total: int, success: bool) -> dict[str, Any]:
    body = _encode(
        {"model": model, "version": _version(model), "source": source, "total_tokens": total}
    )
    return {
        "outcome": "success" if success else "failed",
        "actual_tokens": total,
        "response": body,
    }


def _expressions() -> dict[str, str]:
    return {
        "square": "x*x",
        "double": "x+x",
        "negate": "-x",
        "absolute": "abs(x)",
        "increment": "x+1",
        "decrement": "x-1",
        "cube": "x*x*x",
        "triple": "x*3",
        "zero": "0",
        "identity": "x",
    }


def _instruction(arm: str) -> str:
    if arm == "baseline":
        return "直接编码。仅输出一个 def solve(x) 函数，函数体仅含一条 return 语句。"
    if arm == "candidate":
        return "先列验收要点再编码。仅输出 def solve(x)，只含一条 return。"
    raise ValueError("invalid arm")


def stub(payload: bytes) -> dict[str, Any]:
    """Local deterministic transport. One UTF-8 byte is one simulated token."""
    request = _request(payload)
    if request["model"] != "stub-v1":
        raise ValueError("unsupported local model")
    prompt: str = request["input"]
    lines = prompt.split("\n")
    if len(lines) != 3 or lines[2] not in (_instruction("baseline"), _instruction("candidate")):
        raise ValueError("invalid local prompt")
    operation = lines[0].removeprefix("任务：")
    expression = _expressions().get(operation)
    if expression is None or lines[0] != "任务：" + operation or not lines[1].strip():
        raise ValueError("unsupported task")
    source = f"def solve(x):\n    return {expression}\n"
    if len(source.encode()) > request["max_output_tokens"]:
        return _reply("stub-v1", "", len(prompt.encode()), False)
    return _reply("stub-v1", source, len(prompt.encode()) + len(source.encode()), True)


def _source(reply: dict[str, Any]) -> str | None:
    output = reply.get("output")
    if not isinstance(output, list):
        return None
    texts: list[str] = []
    for item in output:
        if not isinstance(item, dict):
            return None
        if item.get("type") == "reasoning":
            continue
        if item.get("type") != "message" or item.get("status", "completed") != "completed":
            return None
        content = item.get("content")
        if not isinstance(content, list):
            return None
        for part in content:
            if not isinstance(part, dict) or part.get("type") != "output_text":
                return None
            text = part.get("text")
            if not isinstance(text, str) or not text.strip():
                return None
            texts.append(text)
    return texts[0] if len(texts) == 1 else None


def responses(
    send: Callable[[bytes], dict[str, Any]] | _Client,
) -> Callable[[bytes], dict[str, Any]]:
    """Adapt a single-shot JSON sender or an injected SDK client with retries disabled."""
    if not callable(send) and getattr(send, "max_retries", None) != 0:
        raise ValueError("client must disable retries")

    def transport(payload: bytes) -> dict[str, Any]:
        request = _request(payload)
        try:
            if callable(send):
                reply = send(payload)
            else:
                if send.max_retries != 0:
                    raise RuntimeError("client retries enabled")
                reply = send.responses.create(
                    model=request["model"],
                    input=request["input"],
                    max_output_tokens=request["max_output_tokens"],
                ).model_dump()
        except Exception as exc:
            raise RuntimeError("pending: unknown dispatch outcome") from exc
        if not isinstance(reply, dict) or not isinstance(reply.get("usage"), dict):
            raise RuntimeError("pending: unknown usage")
        total = reply["usage"].get("total_tokens")
        if type(total) is not int or not 0 <= total < 2**63:
            raise RuntimeError("pending: unknown usage")
        model = reply.get("model")
        source = _source(reply)
        if not isinstance(model, str):
            model = ""
        success = (
            model == request["model"]
            and source is not None
            and reply.get("status", "completed") == "completed"
            and reply.get("error") is None
        )
        try:
            return _reply(model, source or "", total, success)
        except UnicodeError:
            return _reply("", "", total, False)

    return transport


def _value(receipt: Any) -> dict[str, Any]:
    if not isinstance(receipt, dict) or receipt.get("ok") is not True:
        code = receipt.get("code") if isinstance(receipt, dict) else None
        raise RuntimeError(str(code or "gateway failure"))
    value = receipt.get("value")
    if not isinstance(value, dict):
        raise RuntimeError("invalid gateway receipt")
    return dict(value)


def _read(ledger: Any, scope: tuple[str, str, str, int], ref: Any, name: str) -> dict[str, Any]:
    if (
        not isinstance(ref, dict)
        or ref.get("S") != scope
        or ref.get("kind") != "raw"
        or ref.get("name") != name
    ):
        raise RuntimeError("invalid response reference")
    matches = [e for e in ledger.evidence() if e.kind == "raw" and e.name == name]
    if len(matches) != 1 or matches[0].revision != scope[3]:
        raise RuntimeError("missing or ambiguous response")
    body = matches[0].body
    if type(body) is not bytes or _digest(body) != ref.get("digest"):
        raise RuntimeError("response digest mismatch")
    return _object(body)


def generate(
    api: Any,
    ledger: Any,
    S: tuple[str, str, str, int],
    grant: RecordLocator,
    profile: ScientificRef,
    unit: dict[str, Any],
    arm: str,
    *,
    approved_bound: Callable[[bytes], int] | None = None,
) -> str:
    """Use the gateway's durable dispatch and settlement for one unit and arm."""
    if (
        type(S) is not tuple
        or len(S) != 4
        or type(S[3]) is not int
        or S[3] != 1
        or not all(isinstance(v, str) and v.strip() for v in S[:3])
    ):
        raise ValueError("invalid scope")
    if (
        not isinstance(profile, ScientificRef)
        or profile.object_type != "ModelProfile"
        or profile.content_version != _version(profile.object_id)
    ):
        raise ValueError("invalid model profile")
    if not isinstance(unit, dict):
        raise ValueError("invalid unit")
    uid, op, spec = unit.get("id"), unit.get("op"), unit.get("spec")
    operations = tuple(_expressions())
    if not isinstance(op, str) or op not in operations or uid != f"u{operations.index(op)}":
        raise ValueError("invalid task")
    if not isinstance(spec, str) or not spec.strip() or len(spec.splitlines()) != 1:
        raise ValueError("invalid specification")
    prompt = f"任务：{op}\n{spec.strip()}\n{_instruction(arm)}"
    payload = _encode({"model": profile.object_id, "input": prompt, "max_output_tokens": 128})
    _request(payload)
    # Only trusted host policy may validate exact outbound bytes and total framing.
    if profile.object_id != "stub-v1":
        if approved_bound is None:
            raise ValueError("no approved request bound")
        bound = approved_bound(payload)
        if type(bound) is not int or not 128 <= bound <= 1000:
            raise ValueError("unbounded request")
    identity = _digest(_encode([S, uid, arm]))
    locator = RecordLocator(record_type="InvocationRecord", record_id=identity, revision=1)
    invocation = InvocationRecord(
        tenant_id=S[0],
        project_id=S[1],
        locator=locator,
        purpose="trial",
        model_profile_ref=profile,
        request_digest=_digest(payload),
        response_version=None,
        retry_refs=[],
        cost_ref=None,
        usage_ref=None,
    )
    hold = _value(api.reserve(S, invocation, 1000, grant, identity))
    if hold.get("invocation") != locator:
        raise RuntimeError("reservation mismatch")
    result = _value(api.invoke(S, locator, payload, [], grant, identity))
    if result.get("invocation") != locator:
        raise RuntimeError("invocation mismatch")
    if result.get("state") == "unknown":
        raise RuntimeError("pending: reconciliation required")
    if result.get("state") != "success":
        raise RuntimeError("model invocation failed")
    name = "model/calls/" + _digest(identity.encode()) + "/response"
    body = _read(ledger, S, result.get("response"), name)
    total = body.get("total_tokens")
    if type(total) is not int or total != result.get("actual_tokens") or not 0 <= total <= 1000:
        raise RuntimeError("invalid settled usage")
    if body.get("model") != profile.object_id or body.get("version") != profile.content_version:
        raise RuntimeError("model version mismatch")
    source = body.get("source")
    if not isinstance(source, str) or not source.strip():
        raise RuntimeError("missing model source")
    return source
