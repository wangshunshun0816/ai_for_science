import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from danus_ai.contracts.execution_records import InvocationRecord
from danus_ai.contracts.references import RecordLocator, ScientificRef
from danus_ai.model.gateway import Gateway, _encode, _hash


@dataclass(frozen=True)
class _Balance:
    limit: int
    held: int
    spent: int
    available: int
    halted: bool
    reservations: int
    confirmed_calls: int
    pending: tuple[RecordLocator, ...]


class _Ledger:
    def __init__(self, root: Path, scope: Any, call: InvocationRecord):
        self.scope = scope[:3]
        self.call = call
        self.task = RecordLocator(record_type="ResearchTask", record_id=scope[2], revision=scope[3])
        self.bound = self
        self.store = SimpleNamespace(run=root)
        self.current = self.task
        self.docs: dict[str, Any] = {}
        self.end: tuple[str, int] | None = None
        self.maximum = 10
        self.finishes = 0

    def read(self, ref: RecordLocator) -> Any:
        if ref == self.task:
            return SimpleNamespace(draft=SimpleNamespace(original_input="local"))
        if ref == self.call.locator:
            return self.call
        raise KeyError(ref)

    def latest(self) -> Any:
        return SimpleNamespace(task_ref=self.current)

    def evidence(self) -> list[Any]:
        return list(self.docs.values())

    def save(self, kind: str, name: str, body: bytes, digest: str) -> bool:
        assert kind == "raw" and name.startswith("model/")
        assert sha256(body).hexdigest() == digest
        if name in self.docs:
            assert self.docs[name].body == body
            return False
        self.docs[name] = SimpleNamespace(
            name=name, kind=kind, body=body, revision=self.task.revision
        )
        return True

    def balance(self) -> _Balance:
        held = self.maximum if self.end is None else 0
        spent = 0 if self.end is None else self.end[1]
        return _Balance(
            20,
            held,
            spent,
            20 - held - spent,
            spent > self.maximum,
            1,
            int(self.end is not None and self.end[0] != "not_sent"),
            (self.call.locator,) if self.end is None else (),
        )

    def finish(self, ref: RecordLocator, outcome: str, actual: int) -> bool:
        assert ref == self.call.locator
        if self.end is not None:
            assert self.end == (outcome, actual)
            return False
        self.end = (outcome, actual)
        self.finishes += 1
        return True


@pytest.fixture
def local(tmp_path: Path) -> Any:
    scope = ("tenant", "project", "task", 1)
    ref = RecordLocator(record_type="InvocationRecord", record_id="call", revision=1)
    grant = RecordLocator(record_type="Grant", record_id="approval", revision=1)
    model = ScientificRef(
        object_type="ModelProfile", object_id="local", content_version="model:v1:" + "a" * 64
    )
    payload = b'{"prompt":"local"}'
    call = InvocationRecord.model_construct(
        locator=ref,
        purpose="local",
        request_digest=_hash(payload),
        model_profile_ref=model,
        response_version=None,
        retry_refs=[],
        usage_ref=None,
        cost_ref=None,
    )
    ledger = _Ledger(tmp_path, scope, call)
    base = "model/calls/" + _hash(ref.record_id.encode())
    hold = _encode(
        {
            "ref": ref,
            "maximum": 10,
            "call": _hash(_encode(call)),
            "grant": _hash(_encode(grant)),
        }
    )
    ledger.save("raw", base + "/hold", hold, _hash(hold))
    auth = {
        "model": model,
        "limit": 20,
        "expires": 4102444800.0,
        "requirement_digest": _hash(b"local"),
        "data": {},
        "fields": ["prompt"],
    }
    sends: list[bytes] = []

    def transport(body: bytes) -> dict[str, Any]:
        sends.append(body)
        return {"outcome": "success", "actual_tokens": 6, "response": b"ok"}

    gateway = Gateway(lambda _: ledger, lambda s, g: auth if g == grant else None, transport)
    return SimpleNamespace(
        gateway=gateway,
        ledger=ledger,
        S=scope,
        ref=ref,
        grant=grant,
        payload=payload,
        sends=sends,
        auth=auth,
    )


def _invoke(f: Any, key: str = "send") -> dict[str, Any]:
    result: dict[str, Any] = f.gateway.invoke(f.S, f.ref, f.payload, [], f.grant, key)
    return result


def _receipt(f: Any, actual: int, identity: str = "call") -> dict[str, Any]:
    body = json.dumps({"id": identity, "outcome": "failed", "actual_tokens": actual}).encode()
    name = "model/provider/" + _hash(body)
    f.ledger.save("raw", name, body, _hash(body))
    return {"S": f.S, "kind": "raw", "name": name, "digest": _hash(body)}


def test_concurrent_replay(local: Any) -> None:
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: _invoke(local), range(16)))
    assert all(result == results[0] for result in results)
    assert results[0]["value"]["actual_tokens"] == 6
    assert results[0]["value"]["usage"] is None
    assert local.sends == [local.payload]
    assert local.ledger.finishes == 1
    assert _invoke(local, "another")["code"] == "ALREADY_DISPATCHED"
    changed = local.gateway.invoke(local.S, local.ref, b"{}", [], local.grant, "send")
    assert changed["code"] == "IDEMPOTENCY_CONFLICT"


def test_stale_release(local: Any) -> None:
    local.ledger.current = local.ledger.task.model_copy(update={"revision": 2})
    assert _invoke(local)["code"] == "STALE_REVISION"
    assert _invoke(local, "retry")["code"] == "STALE_REVISION"
    assert local.ledger.end == ("not_sent", 0)
    assert local.ledger.finishes == 1
    assert not local.sends


def test_timeout_reconciliation_and_overrun(local: Any) -> None:
    def timeout(body: bytes) -> Any:
        local.sends.append(body)
        raise TimeoutError

    local.gateway = Gateway(lambda _: local.ledger, lambda s, g: local.auth, timeout)
    assert _invoke(local)["value"]["state"] == "unknown"
    assert _invoke(local, "retry")["code"] == "ALREADY_DISPATCHED"
    local.ledger.current = local.ledger.task.model_copy(update={"revision": 2})
    local.auth["expires"] = 0
    check = local.gateway.reconcile
    assert check(local.S, local.ref, None, "pending")["value"]["held"] == 10
    bad = _receipt(local, 25, "other")
    assert check(local.S, local.ref, bad, "bad")["code"] == "RECEIPT_MISMATCH"
    proof = _receipt(local, 25)
    result = check(local.S, local.ref, proof, "finish")
    assert result == check(local.S, local.ref, proof, "finish")
    balance = result["value"]["balance"]
    assert balance["available"] == -5
    assert balance["halted"] and balance["confirmed_calls"] == 1
    assert local.ledger.finishes == 1 and len(local.sends) == 1


def test_proof_and_settlement_conflict(local: Any) -> None:
    settle = local.gateway.settle
    proof = _receipt(local, 4)
    forged = {**proof, "digest": "0" * 64}
    assert (
        settle(local.S, local.ref, "failed", 4, None, forged, "bad")["code"] == "UNVERIFIED_USAGE"
    )
    result = settle(local.S, local.ref, "failed", 4, None, proof, "good")
    assert result["value"]["released"] == 6
    assert result["value"]["charged"] == 4
    other = _receipt(local, 5)
    assert (
        settle(local.S, local.ref, "failed", 5, None, other, "other")["code"]
        == "SETTLEMENT_CONFLICT"
    )
    assert local.ledger.finishes == 1


def test_field_and_expiry_checks(local: Any) -> None:
    local.auth["fields"] = []
    assert _invoke(local)["code"] == "DATA_DENIED"
    local.auth["expires"] = 0
    assert _invoke(local, "expired")["code"] == "AUTH_EXPIRED"
    assert not local.sends
    assert local.ledger.balance().held == 10


@pytest.mark.parametrize("maximum", [None, -1, 0, True, 2**63])
def test_invalid_reservation_never_sends(local: Any, maximum: Any) -> None:
    result = local.gateway.reserve(local.S, local.ledger.call, maximum, local.grant, "reserve")
    assert not result["ok"]
    assert result["code"] in {"INVALID_ARGUMENT", "MAXIMUM_UNBOUNDED"}
    assert not local.sends
