"""Local model gateway backed by immutable task facts and ledger entries."""

import fcntl
import json
import math
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict
from hashlib import sha256
from typing import Any
from uuid import uuid4

from danus_ai.contracts.execution_records import InvocationRecord, Usage
from danus_ai.contracts.references import RecordLocator, ScientificRef


class _Denied(Exception):
    pass


def _check(condition: object, code: str = "INVALID_ARGUMENT") -> None:
    if not condition:
        raise _Denied(code)


def _hash(body: bytes) -> str:
    return sha256(body).hexdigest()


def _wire(value: Any) -> Any:
    if isinstance(value, (RecordLocator, ScientificRef, InvocationRecord, Usage)):
        return value.model_dump(mode="json")
    if isinstance(value, bytes):
        return {"sha256": _hash(value), "length": len(value)}
    if isinstance(value, (tuple, list)):
        return [_wire(item) for item in value]
    if isinstance(value, dict):
        return {k: _wire(v) for k, v in value.items()}
    return value


def _encode(value: Any) -> bytes:
    return json.dumps(
        _wire(value), sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    ).encode()


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate field")
        result[key] = value
    return result


def _object(body: bytes, code: str) -> dict[str, Any]:
    try:
        value = json.loads(body.decode("utf-8"), object_pairs_hook=_unique)
        _check(type(value) is dict, code)
        _encode(value)
        return dict(value)
    except (ValueError, TypeError, OverflowError, RecursionError) as exc:
        raise _Denied(code) from exc


def _tokens(value: Any) -> bool:
    return type(value) is int and 0 <= value < 2**63


def _balance(ledger: Any) -> dict[str, Any]:
    state = ledger.balance()
    result = asdict(state)
    result["pending"] = list(state.pending)
    return result


def _restore(value: dict[str, Any]) -> dict[str, Any]:
    if "invocation" in value:
        value["invocation"] = RecordLocator.model_validate(value["invocation"])
    if value.get("usage") is not None:
        value["usage"] = Usage.model_validate(value["usage"])
    if value.get("response") is not None:
        value["response"]["S"] = tuple(value["response"]["S"])
    if "balance" in value:
        balance = value["balance"]
        balance["pending"] = [RecordLocator.model_validate(x) for x in balance["pending"]]
    return value


@contextmanager
def _locked(ledger: Any) -> Iterator[None]:
    with (ledger.bound.store.run / "revision.lock").open("a+b") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


class _Journal:
    def __init__(self, ledger: Any, scope: Any, operation: str, key: str, args: Any):
        self.ledger = ledger
        self.scope = scope
        self.entries = {(e.kind, e.name): e for e in ledger.evidence()}
        self.digest = _hash(_encode([scope, operation, args]))
        self.key = f"model/wal/{scope[3]}/{operation}/{_hash(key.encode())}"

    def get(self, name: str) -> dict[str, Any] | None:
        entry = self.entries.get(("raw", name))
        if entry is None:
            return None
        _check(entry.revision == self.scope[3], "INVOCATION_CONFLICT")
        return _object(entry.body, "INTEGRITY_ERROR")

    def save(self, name: str, value: Any) -> None:
        body = _encode(value)
        self.ledger.save("raw", name, body, _hash(body))

    def claim(self) -> None:
        previous = self.get(self.key)
        if previous is not None:
            _check(previous["digest"] == self.digest, "IDEMPOTENCY_CONFLICT")
        else:
            self.save(self.key, {"digest": self.digest})

    def artifact(self, ref: Any, code: str) -> bytes:
        _check(type(ref) is dict and set(ref) == {"S", "kind", "name", "digest"}, code)
        _check(ref["S"] == self.scope and ref["kind"] == "raw", code)
        _check(type(ref["name"]) is str, code)
        entry = self.entries.get(("raw", ref["name"]))
        if entry is None or entry.revision != self.scope[3]:
            raise _Denied(code)
        _check(_hash(entry.body) == ref["digest"], code)
        return bytes(entry.body)


class Gateway:
    def __init__(self, L: Any, authority: Any, transport: Any):
        self._ledger = L
        self._authority = authority
        self._transport = transport

    def _run(
        self,
        S: Any,
        op: str,
        key: Any,
        args: Any,
        action: Callable[[_Journal], dict[str, Any]],
    ) -> dict[str, Any]:
        try:
            _check(
                type(S) is tuple
                and len(S) == 4
                and all(type(x) is str and x.strip() for x in S[:3])
                and _tokens(S[3])
            )
            _check(type(key) is str and key.strip())
            ledger = self._ledger(S)
            with _locked(ledger):
                _check(ledger.scope == S[:3] and ledger.bound.task.revision == S[3], "SCOPE_DENIED")
                journal = _Journal(ledger, S, op, key, args)
                old = journal.get(journal.key)
                if old is not None:
                    _check(old["digest"] == journal.digest, "IDEMPOTENCY_CONFLICT")
                    receipt = journal.get(journal.key + "/result")
                    if receipt is not None:
                        if receipt["ok"]:
                            receipt["value"] = _restore(receipt["value"])
                        return receipt
                ledger.bound.read(ledger.bound.task)
                journal.claim()
                try:
                    result = {"ok": True, "value": action(journal)}
                except _Denied as exc:
                    result = self._error(str(exc))
                journal.save(journal.key + "/result", result)
                return result
        except _Denied as exc:
            return self._error(str(exc))
        except KeyError:
            return self._error("NOT_FOUND")
        except (ValueError, TypeError, AttributeError, OverflowError) as exc:
            code = "INTEGRITY_ERROR" if "digest" in str(exc) else "INVALID_ARGUMENT"
            return self._error(code)
        except Exception:
            return self._error("STORE_UNAVAILABLE")

    @staticmethod
    def _error(code: str) -> dict[str, Any]:
        return {"ok": False, "code": code, "trace_id": uuid4().hex, "detail": code}

    def _authorize(self, j: _Journal, grant: Any, call: InvocationRecord) -> dict[str, Any]:
        _check(isinstance(grant, RecordLocator), "AUTH_REQUIRED")
        auth = self._authority(j.scope, grant)
        _check(isinstance(auth, dict), "AUTH_REQUIRED")
        _check(not auth.get("revoked"), "AUTH_REVOKED")
        expiry = auth.get("expires")
        _check(
            type(expiry) in (int, float) and math.isfinite(expiry) and expiry > time.time(),
            "AUTH_EXPIRED",
        )
        _check(auth.get("model") == call.model_profile_ref, "MODEL_DENIED")
        _check(_tokens(auth.get("limit")), "AUTH_REQUIRED")
        task = j.ledger.bound.read(j.ledger.bound.task)
        _check(
            auth.get("requirement_digest") == _hash(task.draft.original_input.encode()),
            "SCOPE_DENIED",
        )
        _check(isinstance(auth.get("data"), dict), "DATA_DENIED")
        _check(
            type(auth.get("fields")) is list and all(type(x) is str for x in auth["fields"]),
            "DATA_DENIED",
        )
        return dict(auth)

    @staticmethod
    def _base(ref: Any) -> str:
        _check(isinstance(ref, RecordLocator) and ref.record_type == "InvocationRecord")
        return "model/calls/" + _hash(ref.record_id.encode())

    def _reservation(self, j: _Journal, ref: Any) -> tuple[str, dict[str, Any], InvocationRecord]:
        base = self._base(ref)
        entry = j.entries.get(("raw", base + "/hold"))
        if entry is None:
            raise _Denied("RESERVATION_REQUIRED")
        _check(entry.revision == j.scope[3], "SCOPE_DENIED")
        hold = _object(entry.body, "INTEGRITY_ERROR")
        _check(hold["ref"] == _wire(ref), "RESERVATION_REQUIRED")
        call = j.ledger.bound.read(ref)
        _check(isinstance(call, InvocationRecord), "INTEGRITY_ERROR")
        _check(_hash(_encode(call)) == hold["call"], "INTEGRITY_ERROR")
        return base, hold, call

    def reserve(
        self, S: Any, invocation: Any, maximum_tokens: Any, grant: Any, key: Any
    ) -> dict[str, Any]:
        def run(j: _Journal) -> dict[str, Any]:
            _check(isinstance(invocation, InvocationRecord))
            call = InvocationRecord.model_validate(invocation.model_dump(mode="json"))
            ref = call.locator
            base = self._base(ref)
            _check(_tokens(maximum_tokens) and maximum_tokens > 0, "MAXIMUM_UNBOUNDED")
            ledger = j.ledger
            _check(ledger.latest().task_ref == ledger.bound.task, "STALE_REVISION")
            auth = self._authorize(j, grant, call)
            state = ledger.balance()
            _check(not state.halted, "HALTED")
            cap = j.entries.get(("raw", "model/limit"))
            if cap is not None:
                prior = _object(cap.body, "INTEGRITY_ERROR")
                _check(prior["limit"] == auth["limit"], "LIMIT_CHANGE_REQUIRES_APPROVAL")
                _check(state.limit == auth["limit"], "INTEGRITY_ERROR")
            elif state.limit or state.reservations:
                _check(state.limit == auth["limit"], "LIMIT_CHANGE_REQUIRES_APPROVAL")
                j.save("model/limit", {"limit": state.limit, "digest": j.digest})
            else:
                ledger.limit(auth["limit"])
                j.save("model/limit", {"limit": auth["limit"], "digest": j.digest})
            record = {
                "ref": ref,
                "maximum": maximum_tokens,
                "call": _hash(_encode(call)),
                "grant": _hash(_encode(grant)),
            }
            intent = j.get(base + "/intent")
            if intent is not None:
                _check(intent["record"] == _wire(record), "INVOCATION_CONFLICT")
            old = j.get(base + "/hold")
            if old is not None:
                _check(old["record_digest"] == _hash(_encode(record)), "INVOCATION_CONFLICT")
                return {
                    "invocation": ref,
                    "held": maximum_tokens if ref in state.pending else 0,
                    "balance": _balance(ledger),
                    "fresh": old["key"] == j.key,
                }
            if ref not in state.pending:
                _check(ledger.balance().available >= maximum_tokens, "TOKEN_LIMIT")
            if intent is None:
                j.save(base + "/intent", {"record": record, "digest": j.digest, "key": j.key})
            try:
                ledger.bound.append(call)
            except ValueError as exc:
                raise _Denied("INVOCATION_CONFLICT") from exc
            try:
                ledger.reserve(ref, maximum_tokens)
            except ValueError as exc:
                if "token limit" in str(exc):
                    raise _Denied("TOKEN_LIMIT") from exc
                raise _Denied("INVOCATION_CONFLICT") from exc
            owner = j.key if intent is None else intent["key"]
            j.save(
                base + "/hold",
                {**record, "key": owner, "record_digest": _hash(_encode(record))},
            )
            return {
                "invocation": ref,
                "held": maximum_tokens,
                "balance": _balance(ledger),
                "fresh": owner == j.key,
            }

        return self._run(S, "reserve", key, [invocation, maximum_tokens, grant], run)

    @staticmethod
    def _finish(
        j: _Journal, base: str, ref: RecordLocator, outcome: str, actual: int, usage: Any
    ) -> dict[str, Any]:
        end = j.get(base + "/end")
        fact = {"outcome": outcome, "actual_tokens": actual, "usage": _wire(usage)}
        if end is not None:
            _check(end["fact"] == fact, "SETTLEMENT_CONFLICT")
        else:
            j.save(base + "/end", {"fact": fact, "digest": j.digest})
        try:
            j.ledger.finish(ref, outcome, actual)
        except ValueError as exc:
            raise _Denied("SETTLEMENT_CONFLICT") from exc
        return fact

    @staticmethod
    def _known(j: _Journal, base: str, ref: RecordLocator) -> dict[str, Any] | None:
        end = j.get(base + "/end")
        if end is not None:
            fact = dict(end["fact"])
            if fact["usage"] is not None:
                fact["usage"] = Usage.model_validate(fact["usage"])
            return Gateway._finish(
                j, base, ref, fact["outcome"], fact["actual_tokens"], fact["usage"]
            )
        receipt = j.get(base + "/receipt")
        if receipt is not None:
            _check(receipt["id"] == ref.record_id, "INTEGRITY_ERROR")
            return Gateway._finish(j, base, ref, receipt["outcome"], receipt["actual_tokens"], None)
        return None

    def invoke(
        self, S: Any, invocation: Any, payload: Any, data: Any, grant: Any, key: Any
    ) -> dict[str, Any]:
        def run(j: _Journal) -> dict[str, Any]:
            base, hold, call = self._reservation(j, invocation)
            dispatch = j.get(base + "/dispatch")
            known = self._known(j, base, invocation)
            response = None
            if dispatch is not None:
                _check(dispatch["key"] == j.key, "ALREADY_DISPATCHED")
                saved = j.entries.get(("raw", base + "/response"))
                if saved is not None:
                    response = {
                        "S": S,
                        "kind": "raw",
                        "name": saved.name,
                        "digest": _hash(saved.body),
                    }
            else:
                if known is not None:
                    if known["outcome"] == "not_sent" and j.get(base + "/stale") is not None:
                        raise _Denied("STALE_REVISION")
                    raise _Denied("ALREADY_DISPATCHED")
                if j.ledger.latest().task_ref != j.ledger.bound.task:
                    if j.get(base + "/stale") is None:
                        j.save(base + "/stale", {"digest": j.digest})
                    self._finish(j, base, invocation, "not_sent", 0, None)
                    raise _Denied("STALE_REVISION")
                _check(type(payload) is bytes and type(data) is list)
                _check(_hash(payload) == call.request_digest, "REQUEST_DIGEST_MISMATCH")
                auth = self._authorize(j, grant, call)
                _check(_hash(_encode(grant)) == hold["grant"], "SCOPE_DENIED")
                state = j.ledger.balance()
                _check(state.limit == auth["limit"], "LIMIT_CHANGE_REQUIRES_APPROVAL")
                _check(not state.halted, "HALTED")
                _check(invocation in state.pending, "RESERVATION_REQUIRED")
                fields = _object(payload, "DATA_DENIED")
                _check(set(fields) <= set(auth["fields"]), "DATA_DENIED")
                seen: set[str] = set()
                for item in data:
                    j.artifact(item, "DATA_DENIED")
                    name = item["name"]
                    _check(
                        name not in seen and auth["data"].get(name) == item["digest"], "DATA_DENIED"
                    )
                    seen.add(name)
                _check(j.ledger.latest().task_ref == j.ledger.bound.task, "STALE_REVISION")
                j.save(base + "/dispatch", {"key": j.key, "digest": j.digest})
                try:
                    reply = self._transport(payload)
                except Exception:
                    reply = None
                if isinstance(reply, dict):
                    outcome = reply.get("outcome")
                    actual = reply.get("actual_tokens")
                    body = reply.get("response")
                    if (
                        outcome in ("success", "failed", "not_sent")
                        and type(actual) is int
                        and _tokens(actual)
                        and (outcome != "not_sent" or actual == 0)
                        and type(body) is bytes
                    ):
                        if body:
                            name = base + "/response"
                            j.ledger.save("raw", name, body, _hash(body))
                            response = {"S": S, "kind": "raw", "name": name, "digest": _hash(body)}
                        j.save(
                            base + "/receipt",
                            {
                                "id": invocation.record_id,
                                "outcome": outcome,
                                "actual_tokens": actual,
                            },
                        )
                        known = self._finish(j, base, invocation, outcome, actual, None)
            return {
                "invocation": invocation,
                "state": known["outcome"] if known else "unknown",
                "response": response,
                "actual_tokens": known["actual_tokens"] if known else None,
                "usage": None
                if not known or known["usage"] is None
                else Usage.model_validate(known["usage"]),
            }

        return self._run(S, "invoke", key, [invocation, payload, data, grant], run)

    @staticmethod
    def _proof(j: _Journal, base: str, ref: RecordLocator, proof: Any, code: str) -> dict[str, Any]:
        body = j.artifact(proof, code)
        name = proof["name"]
        _check(
            name.startswith("model/")
            and all(part not in ("", ".", "..") for part in name.split("/"))
            and "\\" not in name
            and not name.startswith("model/wal/")
            and (not name.startswith("model/calls/") or name == base + "/receipt"),
            code,
        )
        value = _object(body, code)
        _check(set(value) == {"id", "outcome", "actual_tokens"}, code)
        _check(value["id"] == ref.record_id, code)
        _check(value["outcome"] in ("success", "failed", "not_sent"), code)
        _check(_tokens(value["actual_tokens"]), code)
        _check(value["outcome"] != "not_sent" or value["actual_tokens"] == 0, code)
        return value

    def settle(
        self,
        S: Any,
        invocation: Any,
        outcome: Any,
        actual_tokens: Any,
        usage: Any,
        proof: Any,
        key: Any,
    ) -> dict[str, Any]:
        def run(j: _Journal) -> dict[str, Any]:
            base, hold, call = self._reservation(j, invocation)
            _check(outcome in ("success", "failed", "not_sent") and _tokens(actual_tokens))
            _check(outcome != "not_sent" or actual_tokens == 0, "UNVERIFIED_USAGE")
            receipt = self._proof(j, base, invocation, proof, "UNVERIFIED_USAGE")
            _check(
                receipt["outcome"] == outcome and receipt["actual_tokens"] == actual_tokens,
                "UNVERIFIED_USAGE",
            )
            if usage is not None:
                _check(
                    isinstance(usage, Usage)
                    and usage.subject == invocation
                    and usage.kind == "actual"
                    and usage.purpose == call.purpose
                    and outcome != "not_sent",
                    "UNVERIFIED_USAGE",
                )
                try:
                    stored = j.ledger.bound.read(usage.locator)
                except KeyError as exc:
                    raise _Denied("UNVERIFIED_USAGE") from exc
                _check(stored == usage, "UNVERIFIED_USAGE")
            self._finish(j, base, invocation, outcome, actual_tokens, usage)
            return {
                "charged": actual_tokens,
                "released": max(0, hold["maximum"] - actual_tokens),
                "balance": _balance(j.ledger),
                "state": outcome,
            }

        return self._run(S, "settle", key, [invocation, outcome, actual_tokens, usage, proof], run)

    def reconcile(self, S: Any, invocation: Any, provider_receipt: Any, key: Any) -> dict[str, Any]:
        def run(j: _Journal) -> dict[str, Any]:
            base, hold, _ = self._reservation(j, invocation)
            known = self._known(j, base, invocation)
            if provider_receipt is not None:
                receipt = self._proof(j, base, invocation, provider_receipt, "RECEIPT_MISMATCH")
                usage = known["usage"] if known else None
                known = self._finish(
                    j, base, invocation, receipt["outcome"], receipt["actual_tokens"], usage
                )
            state = "unknown" if j.get(base + "/dispatch") is not None else "reserved"
            return {
                "state": known["outcome"] if known else state,
                "held": 0 if known else hold["maximum"],
                "actual_tokens": known["actual_tokens"] if known else None,
                "usage": None
                if not known or known["usage"] is None
                else Usage.model_validate(known["usage"]),
                "balance": _balance(j.ledger),
            }

        return self._run(S, "reconcile", key, [invocation, provider_receipt], run)
