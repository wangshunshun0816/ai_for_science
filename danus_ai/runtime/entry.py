import fcntl
import json
import math
import re
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict
from decimal import Decimal, InvalidOperation
from functools import wraps
from hashlib import sha256
from typing import Any
from uuid import uuid4

from danus_ai.contracts.planning import ResearchTask, ResearchTaskDraft
from danus_ai.contracts.references import RecordLocator, ScientificRef

type _Scope = tuple[str, str, str, int]
type _Dict = dict[str, Any]


class _Failure(Exception):
    pass


def _check(condition: object, code: str = "INVALID_ARGUMENT") -> None:
    if not condition:
        raise _Failure(code)


def _hash(data: bytes) -> str:
    return sha256(data).hexdigest()


def _encode(value: Any) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode()


def _dump(ref: Any) -> _Dict:
    return dict(ref.model_dump(mode="json"))


def _scope(S: _Scope) -> None:
    _check(
        type(S) is tuple
        and len(S) == 4
        and all(type(x) is str and x.strip() for x in S[:3])
        and type(S[3]) is int
        and 0 <= S[3] <= 2**63 - 1
    )


def _port(fn: Callable[..., _Dict]) -> Callable[..., _Dict]:
    @wraps(fn)
    def wrapped(self: Any, S: _Scope, *args: Any, **kwargs: Any) -> _Dict:
        try:
            _scope(S)
            value = fn(self, S, *args, **kwargs)
            return {"ok": True, "value": value}
        except _Failure as exc:
            code = str(exc)
        except KeyError:
            code = "NOT_FOUND"
        except (TypeError, UnicodeError, OverflowError):
            code = "INVALID_ARGUMENT"
        except ValueError:
            code = "INTEGRITY_ERROR"
        except Exception:
            code = "STORE_UNAVAILABLE"
        return {"ok": False, "code": code, "trace_id": uuid4().hex, "detail": code}

    return wrapped


@contextmanager
def _lock(ledger: Any, name: str) -> Iterator[None]:
    with (ledger.bound.store.run / name).open("a+b") as stream:
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def _unique(pairs: list[tuple[str, Any]]) -> _Dict:
    result: _Dict = {}
    for key, value in pairs:
        _check(key not in result, "PROTOCOL_UNLOCKED")
        result[key] = value
    return result


def _protocol(body: bytes) -> None:
    try:
        obj = json.loads(body.decode("utf-8"), object_pairs_hook=_unique, parse_float=Decimal)
        _check(isinstance(obj, dict), "PROTOCOL_UNLOCKED")
        fixed = {
            "uncertainty": "paired95",
            "rule": "interval",
            "metric": "loss",
            "tolerance": "0.00000001",
            "stop": "fixed",
            "split": "fixed",
        }
        _check(
            all(obj.get(k) == v for k, v in fixed.items())
            and (
                (
                    obj.get("selection_mode", "development") == "development"
                    and "candidate_id" not in obj
                )
                or (
                    obj.get("selection_mode") == "prespecified"
                    and obj.get("candidate_id") == "candidate"
                )
            )
            and obj.get("direction") in ("min", "max")
            and isinstance(obj.get("unit"), str)
            and obj["unit"].strip()
            and type(obj.get("min_units")) is int
            and obj["min_units"] > 0
            and isinstance(obj.get("mid"), str)
            and re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", obj["mid"])
            and Decimal(obj["mid"]).is_finite()
            and Decimal(obj["mid"]) >= 0,
            "PROTOCOL_UNLOCKED",
        )
    except (ValueError, InvalidOperation, RecursionError) as exc:
        raise _Failure("PROTOCOL_UNLOCKED") from exc


def _materials(inputs: list[_Dict], protocol: _Dict) -> dict[str, bytes]:
    _check(type(inputs) is list and inputs, "INPUT_MISSING")
    _check(type(protocol) is dict, "PROTOCOL_UNLOCKED")
    result: dict[str, bytes] = {}
    for item in inputs:
        _check(type(item) is dict and set(item) == {"name", "content", "digest"})
        name = item["name"]
        _check(
            type(name) is str
            and re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", name)
            and not name.endswith(".")
            and name.casefold() != "protocol"
            and name.casefold() not in {x[6:].casefold() for x in result}
        )
        content = item["content"]
        _check(type(content) is bytes and content, "INPUT_MISSING")
        _check(_hash(content) == item["digest"], "INTEGRITY_ERROR")
        result["input/" + name] = content
    _check(set(protocol) == {"content", "digest"}, "PROTOCOL_UNLOCKED")
    body = protocol["content"]
    _check(type(body) is bytes and body, "PROTOCOL_UNLOCKED")
    _check(_hash(body) == protocol["digest"], "INTEGRITY_ERROR")
    _protocol(body)
    result["input/protocol"] = body
    return result


def _key(key: str) -> str:
    _check(type(key) is str and key.strip())
    return _hash(key.encode())


def _root(S: _Scope) -> str:
    return f"runtime/{S[3]}/"


def _documents(ledger: Any) -> dict[tuple[str, str], Any]:
    return {(e.kind, e.name): e for e in ledger.evidence()}


def _save(ledger: Any, kind: str, name: str, body: bytes) -> None:
    ledger.save(kind, name, body, _hash(body))
    entry = _documents(ledger).get((kind, name))
    _check(
        entry is not None
        and entry.revision == ledger.bound.task.revision
        and entry.body == body
        and entry.content_sha256 == _hash(body),
        "INTEGRITY_ERROR",
    )


def _read(ledger: Any, name: str, kind: str = "raw") -> _Dict | None:
    entry = _documents(ledger).get((kind, name))
    if entry is None:
        return None
    _check(entry.revision == ledger.bound.task.revision, "INTEGRITY_ERROR")
    value = json.loads(entry.body)
    _check(type(value) is dict, "INTEGRITY_ERROR")
    return dict(value)


def _verify_inputs(ledger: Any, manifest: dict[str, str]) -> None:
    entries = [e for e in ledger.evidence() if e.name.startswith("input/")]
    _check(len(entries) == len(manifest), "INTEGRITY_ERROR")
    for e in entries:
        _check(
            e.kind == "raw"
            and e.revision == ledger.bound.task.revision
            and manifest.get(e.name) == _hash(e.body),
            "INTEGRITY_ERROR",
        )
        if e.name == "input/protocol":
            _protocol(e.body)


def _balance(ledger: Any) -> _Dict:
    state = ledger.balance()
    result = asdict(state)
    result["pending"] = list(state.pending)
    return result


def _plan_ref(S: _Scope, digest: str) -> RecordLocator:
    return RecordLocator(record_type="Plan", record_id=digest, revision=S[3])


def _plan(ledger: Any, S: _Scope) -> _Dict | None:
    plan = _read(ledger, _root(S) + "plan")
    if plan is not None:
        task = ledger.bound.read(ledger.bound.task)
        _check(
            task.draft.constraints == [plan["key"], plan["digest"]]
            and plan["task"] == _dump(ledger.bound.task)
            and plan["limit"] == ledger.balance().limit,
            "INTEGRITY_ERROR",
        )
        _verify_inputs(ledger, plan["inputs"])
        protocol = ScientificRef.model_validate(plan["protocol"])
        _check(
            protocol.object_type == "Protocol"
            and protocol.object_id == S[2]
            and protocol.content_version == "protocol:v1:" + plan["inputs"]["input/protocol"],
            "INTEGRITY_ERROR",
        )
    return plan


def _artifact(S: _Scope, entry: Any) -> _Dict:
    return {"S": S, "kind": entry.kind, "name": entry.name, "digest": _hash(entry.body)}


def _report_value(S: _Scope, entry: Any) -> _Dict:
    _check(entry.revision == S[3], "INTEGRITY_ERROR")
    obj = json.loads(entry.body)
    sources = [{**e, "S": tuple(e["S"])} for e in obj["sources"]]
    usage = obj["usage"]
    usage["pending"] = [RecordLocator.model_validate(x) for x in usage["pending"]]
    return {
        "report": _artifact(S, entry),
        "conclusion": obj["conclusion"],
        "sources": sources,
        "usage": usage,
    }


class Runtime:
    def __init__(self, L: Any, authority: Any, gate: Any, gateway: Any) -> None:
        self._ledger = L
        self._authority = authority
        self._gate = gate
        self._gateway = gateway

    def _authorize(
        self, S: _Scope, grant: RecordLocator, requirement: str, manifest: dict[str, str]
    ) -> _Dict:
        _check(isinstance(grant, RecordLocator), "AUTH_REQUIRED")
        auth = self._authority(S, grant)
        _check(type(auth) is dict, "AUTH_REQUIRED")
        expires = auth.get("expires")
        _check(
            type(expires) in (int, float) and math.isfinite(expires) and expires > time.time(),
            "AUTH_EXPIRED",
        )
        _check(auth.get("requirement_digest") == _hash(requirement.encode()), "SCOPE_DENIED")
        _check(isinstance(auth.get("model"), ScientificRef), "MODEL_DENIED")
        _check(
            type(auth.get("limit")) is int and 0 <= auth["limit"] <= 2**63 - 1,
            "AUTH_REQUIRED",
        )
        _check(
            type(auth.get("data")) is dict
            and all(auth["data"].get(name) == digest for name, digest in manifest.items())
            and type(auth.get("fields")) is list
            and all(type(field) is str for field in auth["fields"]),
            "DATA_DENIED",
        )
        return dict(auth)

    @_port
    def submit(
        self,
        S: _Scope,
        requirement: str,
        inputs: list[_Dict],
        protocol: _Dict,
        grant: RecordLocator,
        key: str,
    ) -> _Dict:
        _check(type(requirement) is str and requirement.strip())
        key_hash = _key(key)
        materials = _materials(inputs, protocol)
        manifest = {name: _hash(body) for name, body in materials.items()}
        _check(isinstance(grant, RecordLocator), "AUTH_REQUIRED")
        digest = _hash(_encode([S, requirement, list(manifest.items()), _dump(grant)]))
        version = ScientificRef(
            object_type="Protocol",
            object_id=S[2],
            content_version="protocol:v1:" + manifest["input/protocol"],
        )
        ledger = self._ledger(S)
        with _lock(ledger, "runtime.lock"):
            with _lock(ledger, "revision.lock"):
                try:
                    latest = ledger.latest()
                except KeyError:
                    latest = None
                try:
                    existing = ledger.bound.read(ledger.bound.task)
                except KeyError:
                    existing = None
                if existing is not None:
                    constraints = existing.draft.constraints
                    _check(constraints and constraints[0] == key_hash, "TASK_EXISTS")
                    _check(constraints == [key_hash, digest], "IDEMPOTENCY_CONFLICT")
                else:
                    _check(latest is None and S[3] == 1, "STALE_REVISION")
                auth = self._authorize(S, grant, requirement, manifest)
                if existing is None:
                    draft = ResearchTaskDraft(
                        question=requirement,
                        constraints=[key_hash, digest],
                        mode="local",
                        original_input=requirement,
                    )
                    task = ResearchTask(
                        draft=draft,
                        task_ref=ledger.bound.task,
                        tenant_id=S[0],
                        project_id=S[1],
                        budget_ref=RecordLocator(record_type="Budget", record_id=S[2], revision=1),
                        status="draft",
                        active_snapshot=None,
                    )
                    ledger.bound.append(task)
                    _check(ledger.bound.read(ledger.bound.task) == task, "INTEGRITY_ERROR")
            plan = _plan(ledger, S)
            if plan is None:
                try:
                    ledger.limit(auth["limit"])
                except ValueError as exc:
                    raise _Failure("LIMIT_CHANGE_REQUIRES_APPROVAL") from exc
                docs = _documents(ledger)
                for name, body in materials.items():
                    prior = docs.get(("raw", name))
                    if prior is None:
                        _save(ledger, "raw", name, body)
                    else:
                        _check(prior.revision == S[3] and prior.body == body, "INTEGRITY_ERROR")
                _verify_inputs(ledger, manifest)
                plan = {
                    "task": _dump(ledger.bound.task),
                    "key": key_hash,
                    "digest": digest,
                    "inputs": manifest,
                    "protocol": _dump(version),
                    "model": _dump(auth["model"]),
                    "limit": auth["limit"],
                    "grant": _dump(grant),
                }
                _save(ledger, "raw", _root(S) + "plan", _encode(plan))
            _check(plan["limit"] == auth["limit"], "LIMIT_CHANGE_REQUIRES_APPROVAL")
            _check(plan["model"] == _dump(auth["model"]), "MODEL_DENIED")
            return {"task": ledger.bound.task, "plan": _plan_ref(S, digest), "status": "planned"}

    def _projection(self, ledger: Any, S: _Scope) -> _Dict:
        task = ledger.bound.read(ledger.bound.task)
        plan = _plan(ledger, S)
        balance = _balance(ledger)
        attempts = [item.attempt_ref for item in ledger.unfinished()]
        reports = [
            e
            for e in ledger.evidence()
            if e.kind == "report" and e.name.startswith(_root(S) + "report/")
        ]
        report = _artifact(S, reports[0]) if reports else None
        state = "planned" if plan else "draft"
        if task.status in ("failed", "cancelled"):
            state = "failed"
        elif balance["pending"]:
            state = "reconciling"
        elif balance["halted"]:
            state = "blocked"
        elif report is not None or task.status == "completed":
            state = "completed"
        elif attempts:
            state = "running"
        elif plan and any(e.name.startswith(_root(S) + "resume/") for e in ledger.evidence()):
            state = "reviewing"
        return {
            "task": task.task_ref,
            "status": state,
            "plan": _plan_ref(S, plan["digest"]) if plan else None,
            "open_attempts": attempts,
            "pending": balance["pending"],
            "budget": balance,
            "report": report,
        }

    @_port
    def status(self, S: _Scope) -> _Dict:
        ledger = self._ledger(S)
        with _lock(ledger, "runtime.lock"):
            latest = ledger.latest().task_ref
            current = (*S[:3], latest.revision)
            return self._projection(self._ledger(current), current)

    @_port
    def resume(self, S: _Scope, checkpoint: RecordLocator, grant: RecordLocator, key: str) -> _Dict:
        _check(isinstance(checkpoint, RecordLocator), "CHECKPOINT_MISMATCH")
        _check(isinstance(grant, RecordLocator), "AUTH_REQUIRED")
        name = _root(S) + "resume/" + _key(key)
        digest = _hash(_encode([S, _dump(checkpoint), _dump(grant)]))
        ledger = self._ledger(S)
        with _lock(ledger, "runtime.lock"):
            prior = _read(ledger, name)
            if prior is not None:
                _check(prior["digest"] == digest, "IDEMPOTENCY_CONFLICT")
                return {
                    "task": ledger.bound.task,
                    "attempt": None,
                    "status": prior["status"],
                    "pending": [],
                }
            _check(ledger.latest().task_ref == ledger.bound.task, "STALE_REVISION")
            projection = self._projection(ledger, S)
            plan = _plan(ledger, S)
            if plan is None or checkpoint not in (projection["task"], projection["plan"]):
                raise _Failure("CHECKPOINT_MISMATCH")
            task = ledger.bound.read(ledger.bound.task)
            auth = self._authorize(S, grant, task.draft.question, plan["inputs"])
            _check(_dump(grant) == plan["grant"], "AUTH_REQUIRED")
            _check(auth["limit"] == plan["limit"], "LIMIT_CHANGE_REQUIRES_APPROVAL")
            _check(_dump(auth["model"]) == plan["model"], "MODEL_DENIED")
            for ref in projection["pending"]:
                result = self._gateway.reconcile(S, ref, None, _hash(_encode([name, _dump(ref)])))
                _check(result.get("ok") is True, "RECONCILIATION_REQUIRED")
            _check(not ledger.balance().pending, "RECONCILIATION_REQUIRED")
            state = self._projection(ledger, S)
            _check(state["status"] not in ("completed", "failed"), "TASK_TERMINAL")
            _check(not state["open_attempts"], "LEASE_ACTIVE")
            status = "blocked" if state["budget"]["halted"] else "reviewing"
            with _lock(ledger, "revision.lock"):
                _check(ledger.latest().task_ref == ledger.bound.task, "STALE_REVISION")
                _save(ledger, "raw", name, _encode({"digest": digest, "status": status}))
            return {"task": ledger.bound.task, "attempt": None, "status": status, "pending": []}

    @_port
    def report(self, S: _Scope, decision: RecordLocator, key: str) -> _Dict:
        _check(isinstance(decision, RecordLocator), "DECISION_MISMATCH")
        name = _root(S) + "report/" + _key(key)
        digest = _hash(_encode([S, _dump(decision)]))
        ledger = self._ledger(S)
        with _lock(ledger, "runtime.lock"):
            prior = _documents(ledger).get(("report", name))
            if prior is not None:
                _check(json.loads(prior.body)["digest"] == digest, "IDEMPOTENCY_CONFLICT")
                return _report_value(S, prior)
            _check(ledger.latest().task_ref == ledger.bound.task, "STALE_REVISION")
            plan = _plan(ledger, S)
            if plan is None:
                raise _Failure("GATE_INCOMPLETE")
            _check(not ledger.balance().pending, "RECONCILIATION_REQUIRED")
            _check(not ledger.unfinished(), "GATE_INCOMPLETE")
            result = self._gate.explain(S, decision)
            if result.get("ok") is not True:
                code = result.get("code")
                if code in ("INTEGRITY_ERROR", "STORE_UNAVAILABLE", "SCOPE_DENIED"):
                    raise _Failure(code)
                raise _Failure("DECISION_MISMATCH")
            info = result["value"]
            _check(
                info["phase"] == "final"
                and info["conclusion"] in ("effective", "ineffective", "insufficient")
                and info["sources"],
                "GATE_INCOMPLETE",
            )
            _check(_dump(info["protocol"]) == plan["protocol"], "DECISION_MISMATCH")
            docs = _documents(ledger)
            for source in info["sources"]:
                entry = docs.get(("raw", source["name"]))
                _check(
                    entry is not None
                    and entry.revision == S[3]
                    and source["name"].startswith(("input/", "runtime/raw/"))
                    and source["name"] != "input/protocol"
                    and _artifact(S, entry) == source,
                    "INTEGRITY_ERROR",
                )
            with _lock(ledger, "revision.lock"):
                _check(ledger.latest().task_ref == ledger.bound.task, "STALE_REVISION")
                usage = _balance(ledger)
                _check(not usage["pending"], "RECONCILIATION_REQUIRED")
                body = _encode(
                    {
                        "digest": digest,
                        "decision": _dump(decision),
                        "protocol": plan["protocol"],
                        "selected": _dump(info["selected"]),
                        "conclusion": info["conclusion"],
                        "metrics": info["metrics"],
                        "reasons": info["reasons"],
                        "selection_mode": "prespecified"
                        if "prespecified_candidate" in info["reasons"]
                        else "development",
                        "sources": info["sources"],
                        "usage": usage,
                    }
                )
                _save(ledger, "report", name, body)
            return _report_value(S, _documents(ledger)[("report", name)])
