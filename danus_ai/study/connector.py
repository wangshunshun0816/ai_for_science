from __future__ import annotations

import json
import re
from collections.abc import Callable
from hashlib import sha256
from typing import Any, Protocol

from danus_ai.contracts.execution_records import InvocationRecord
from danus_ai.contracts.references import RecordLocator, ScientificRef

_ARMS = ("baseline", "candidate")
_MAX = 2**63 - 1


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
        _encode(value)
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
    if type(maximum) is not int or maximum <= 0 or len(prompt.encode()) + maximum > _MAX:
        raise ValueError("invalid output bound")
    return request


def _budget(config: dict[str, Any]) -> tuple[int, int]:
    per_call, maximum = config.get("per_call"), config.get("max_output_tokens")
    if type(per_call) is not int or type(maximum) is not int or not 0 < maximum < per_call <= _MAX:
        raise ValueError("invalid call budget")
    return per_call, maximum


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


def render(plan: dict[str, Any], unit: dict[str, Any], arm: str) -> str:
    templates, spec = plan.get("templates"), unit.get("spec")
    if arm not in _ARMS or type(templates) is not dict or set(templates) != set(_ARMS):
        raise ValueError("invalid templates or arm")
    if type(spec) is not str or not spec.strip():
        raise ValueError("invalid specification")
    for template in templates.values():
        if type(template) is not str or re.fullmatch(r"[^{}]*\{spec\}[^{}]*", template) is None:
            raise ValueError("invalid template")
    if templates["baseline"] == templates["candidate"]:
        raise ValueError("identical templates")
    selected: str = templates[arm]
    return selected.replace("{spec}", spec)


def recorded(plan: dict[str, Any], replies: dict[str, Any]) -> Callable[[bytes], dict[str, Any]]:
    per_call, maximum = _budget(plan)
    model, units = plan.get("model"), plan.get("units")
    if type(model) is not str or not model.strip() or type(units) is not list or not units:
        raise ValueError("invalid recording plan")
    if type(replies) is not dict:
        raise ValueError("invalid recordings")
    arms = ("baseline",) if plan.get("execution", {}).get("stage") == "calibration" else _ARMS
    sources: dict[str, str] = {}
    seen: set[str] = set()
    for unit in units:
        if type(unit) is not dict:
            raise ValueError("invalid unit")
        uid = unit.get("id")
        if type(uid) is not str or uid in seen:
            raise ValueError("invalid unit id")
        seen.add(uid)
        pair = replies.get(uid)
        if type(pair) is not dict or set(pair) != set(arms):
            raise ValueError("invalid recorded arms")
        for arm in arms:
            prompt = render(plan, unit, arm)
            source = pair[arm]
            if "execution" in plan and isinstance(source, dict):
                source = source["raw"]
            if prompt in sources or len(prompt.encode()) + maximum > per_call:
                raise ValueError("ambiguous or oversized prompt")
            if type(source) is not str or len(source.encode()) > maximum:
                raise ValueError("invalid recorded source")
            sources[prompt] = source
    if set(replies) != seen:
        raise ValueError("recording coverage mismatch")

    def transport(payload: bytes) -> dict[str, Any]:
        request = _request(payload)
        prompt: str = request["input"]
        if (
            request["model"] != model
            or request["max_output_tokens"] != maximum
            or prompt not in sources
        ):
            raise ValueError("unrecorded request")
        source = sources[prompt]
        return _reply(model, source, len(prompt.encode()) + len(source.encode()), True)

    return transport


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
    """Adapt a single-shot sender or an injected SDK client with retries disabled."""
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
        if type(total) is not int or not 0 <= total <= _MAX:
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
    try:
        value = _object(body)
    except ValueError as exc:
        raise RuntimeError("invalid response JSON") from exc
    if set(value) != {"model", "version", "source", "total_tokens"}:
        raise RuntimeError("invalid response fields")
    return value


def generate(
    api: Any,
    ledger: Any,
    S: tuple[str, str, str, int],
    grant: RecordLocator,
    profile: ScientificRef,
    unit: dict[str, Any],
    arm: str,
    *,
    allow_empty: bool = False,
    approved_bound: Callable[[bytes], int] | None = None,
) -> str:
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
    if type(unit) is not dict or set(unit) != {
        "id",
        "split",
        "spec",
        "templates",
        "per_call",
        "max_output_tokens",
    }:
        raise ValueError("invalid unit")
    uid = unit["id"]
    if type(uid) is not str or re.fullmatch(r"[A-Za-z0-9_-]{1,64}", uid) is None:
        raise ValueError("invalid unit id")
    if unit["split"] not in ("development", "final"):
        raise ValueError("invalid split")
    per_call, maximum = _budget(unit)
    prompt = render(unit, unit, arm)
    if len(prompt.encode()) + maximum > per_call:
        raise ValueError("request exceeds reservation")
    payload = _encode({"model": profile.object_id, "input": prompt, "max_output_tokens": maximum})
    _request(payload)
    if profile.object_id != "stub-v1":
        if approved_bound is None:
            raise ValueError("no approved request bound")
        bound = approved_bound(payload)
        if type(bound) is not int or not maximum <= bound <= per_call:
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
    hold = _value(api.reserve(S, invocation, per_call, grant, identity))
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
    total = body["total_tokens"]
    actual = result.get("actual_tokens")
    if (
        type(total) is not int
        or type(actual) is not int
        or total != actual
        or not 0 <= total <= per_call
    ):
        raise RuntimeError("invalid settled usage")
    if body["model"] != profile.object_id or body["version"] != profile.content_version:
        raise RuntimeError("model version mismatch")
    source = body["source"]
    if not isinstance(source, str) or (not allow_empty and not source.strip()):
        raise RuntimeError("missing model source")
    if profile.object_id == "stub-v1":
        size = len(source.encode())
        if size > maximum or total != len(prompt.encode()) + size:
            raise RuntimeError("invalid recorded usage")
    return source
