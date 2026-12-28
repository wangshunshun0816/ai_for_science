from __future__ import annotations

import fcntl
import json
import math
import re
from decimal import Decimal, localcontext
from fractions import Fraction
from functools import lru_cache
from hashlib import sha256
from typing import Any, NoReturn
from uuid import uuid4

from danus_ai.contracts.references import RecordLocator, ScientificRef

type _Scope = tuple[str, str, str, int]
type _Dict = dict[str, Any]


class _Rejected(Exception):
    pass


def _require(condition: object, code: str = "INVALID_ARGUMENT") -> None:
    if not condition:
        raise _Rejected(code)


def _hash(body: bytes) -> str:
    return sha256(body).hexdigest()


def _encode(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _dump(ref: RecordLocator | ScientificRef | None) -> _Dict | None:
    return None if ref is None else ref.model_dump(mode="json")


def _unique(pairs: list[tuple[str, Any]]) -> _Dict:
    result: _Dict = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def _invalid_number(value: str) -> NoReturn:
    raise ValueError(value)


def _parse(body: bytes, code: str) -> _Dict:
    try:
        value = json.loads(
            body.decode("utf-8"),
            parse_float=Decimal,
            parse_constant=_invalid_number,
            object_pairs_hook=_unique,
        )
        _require(isinstance(value, dict), code)
        return dict(value)
    except (ValueError, ArithmeticError, RecursionError) as exc:
        raise _Rejected(code) from exc


def _scope(S: _Scope) -> None:
    _require(
        type(S) is tuple
        and len(S) == 4
        and all(type(x) is str and x.strip() for x in S[:3])
        and type(S[3]) is int
        and 0 <= S[3] < 2**63
    )


def _number(value: Any) -> Fraction:
    _require(type(value) in (int, Decimal), "RECOMPUTE_FAILED")
    if isinstance(value, Decimal):
        _require(value.is_finite() and abs(value.adjusted()) <= 10000, "RECOMPUTE_FAILED")
    return Fraction(value)


def _decimal(value: Fraction) -> str:
    with localcontext() as ctx:
        ctx.prec = max(50, len(str(abs(value.numerator))) + 10)
        result = format(Decimal(value.numerator) / Decimal(value.denominator), "f")
    return result.rstrip("0").rstrip(".") if "." in result else result


def _mean(values: list[Fraction]) -> Fraction:
    return sum(values, Fraction(0)) / len(values)


def _protocol(S: _Scope, docs: _Dict, protocol: ScientificRef) -> _Dict:
    code = "PROTOCOL_UNLOCKED"
    entry = docs.get("input/protocol")
    if entry is None or entry.kind != "raw" or entry.revision > S[3]:
        raise _Rejected(code)
    _require(
        protocol.object_type == "Protocol"
        and protocol.object_id == S[2]
        and protocol.content_version == "protocol:v1:" + _hash(entry.body),
        "INTEGRITY_ERROR",
    )
    p = _parse(entry.body, code)
    _require(
        isinstance(p.get("unit"), str)
        and p["unit"].strip()
        and type(p.get("min_units")) is int
        and p["min_units"] > 0
        and isinstance(p.get("mid"), str)
        and re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", p["mid"])
        and p.get("uncertainty") == "paired95"
        and p.get("rule") == "interval"
        and (
            (p.get("selection_mode", "development") == "development" and "candidate_id" not in p)
            or (p.get("selection_mode") == "prespecified" and p.get("candidate_id") == "candidate")
        )
        and p.get("direction") in ("min", "max")
        and p.get("tolerance") == "0.00000001"
        and p.get("stop") == "fixed"
        and p.get("split") == "fixed"
        and "metric" in p,
        code,
    )
    _require(p["metric"] == "loss", "UNSUPPORTED_METRIC")
    return p


def _source(S: _Scope, source: _Dict, docs: _Dict) -> bytes:
    _require(isinstance(source, dict) and set(source) == {"S", "kind", "name", "digest"})
    scope = source["S"]
    _scope(scope)
    _require(scope[:3] == S[:3] and scope[3] <= S[3], "SCOPE_DENIED")
    name = source["name"]
    _require(
        source["kind"] == "raw"
        and isinstance(name, str)
        and re.fullmatch(r"(?:input|runtime/raw)/[A-Za-z0-9_-][A-Za-z0-9_.-]*", name)
        and name != "input/protocol",
        "EVIDENCE_MISSING",
    )
    entry = docs.get(name)
    if entry is None or entry.kind != "raw":
        raise _Rejected("EVIDENCE_MISSING")
    _require(
        entry.revision == scope[3] and _hash(entry.body) == source["digest"],
        "INTEGRITY_ERROR",
    )
    return bytes(entry.body)


def _measure(
    S: _Scope,
    docs: _Dict,
    p: _Dict,
    phase: str,
    sources: list[_Dict],
    frozen_dev: dict[str, _Dict],
) -> tuple[_Dict, dict[str, Fraction], Fraction]:
    _require(isinstance(sources, list) and sources, "EVIDENCE_MISSING")
    groups: dict[str, list[tuple[Fraction, Fraction]]] = {}
    seen: set[str] = set()
    draws = 0
    for source in sources:
        body = _source(S, source, docs)
        name = source["name"]
        _require(name not in seen, "RECOMPUTE_FAILED")
        seen.add(name)
        if phase == "final" and name in frozen_dev:
            _require(source == frozen_dev[name], "SELECTION_MISMATCH")
            continue
        if name in ("input/dev", "input/final"):
            _require(
                name == ("input/dev" if phase == "development" else "input/final"), "SPLIT_LEAK"
            )
        data = _parse(body, "RECOMPUTE_FAILED")
        _require(data.get("split") in ("development", "final"), "EVIDENCE_MISSING")
        _require(data["split"] == phase, "SPLIT_LEAK")
        _require(data.get("direction") == p["direction"], "RECOMPUTE_FAILED")
        rows = data.get("rows")
        if not isinstance(rows, list) or not rows:
            raise _Rejected("EVIDENCE_MISSING")
        for row in rows:
            _require(isinstance(row, dict), "RECOMPUTE_FAILED")
            unit = row.get("unit")
            _require(isinstance(unit, str) and unit.strip(), "RECOMPUTE_FAILED")
            groups.setdefault(unit, []).append(
                (_number(row.get("baseline")), _number(row.get("candidate")))
            )
            draws += 1
    _require(groups, "EVIDENCE_MISSING")
    baseline: list[Fraction] = []
    candidate: list[Fraction] = []
    improvements: dict[str, Fraction] = {}
    for unit, pairs in groups.items():
        b = _mean([pair[0] for pair in pairs])
        c = _mean([pair[1] for pair in pairs])
        baseline.append(b)
        candidate.append(c)
        improvements[unit] = b - c if p["direction"] == "min" else c - b
    metric = {
        "metric_id": p["metric"],
        "split": phase,
        "baseline_decimal": _decimal(_mean(baseline)),
        "candidate_decimal": _decimal(_mean(candidate)),
        "direction": p["direction"],
        "tolerance_decimal": p["tolerance"],
    }
    return (
        {"metrics": [metric], "independent_units": len(groups), "draws": draws},
        improvements,
        _mean(baseline),
    )


@lru_cache(maxsize=256)
def _critical(df: int) -> Fraction:
    """Two-sided 95% Student quantile, for independent paired differences."""
    if df < 1:
        raise ValueError("nonpositive degrees of freedom")
    if df >= 256:
        # Cornish-Fisher expansion for the Student quantile through df**-4.
        z = 1.959963984540054
        t = (
            z
            + (z**3 + z) / (4 * df)
            + (5 * z**5 + 16 * z**3 + 3 * z) / (96 * df**2)
            + (3 * z**7 + 19 * z**5 + 17 * z**3 - 15 * z) / (384 * df**3)
            + (79 * z**9 + 776 * z**7 + 1482 * z**5 - 1920 * z**3 - 945 * z) / (92160 * df**4)
        )
        return Fraction(str(t))

    # x = sqrt(df) tan(theta) gives density proportional to cos(theta)**(df-1).
    # Integrate by reduction, then invert central mass on [0, pi/2].
    def integral(angle: float) -> float:
        sine, cosine = math.sin(angle), math.cos(angle)
        power = df - 1
        value = sine if power % 2 else angle
        for k in range(2 + power % 2, power + 1, 2):
            value = (sine * cosine ** (k - 1) + (k - 1) * value) / k
        return value

    lo, hi = 0.0, math.pi / 2
    target = 0.95 * integral(hi)
    for _ in range(60):
        mid = (lo + hi) / 2
        if integral(mid) < target:
            lo = mid
        else:
            hi = mid
    return Fraction(str(math.sqrt(df) * math.tan(hi)))


def _conclude(p: _Dict, values: list[Fraction], selected: str) -> tuple[str, str]:
    if selected == "baseline":
        return "insufficient", "baseline_retained"
    n = len(values)
    if n < max(2, p["min_units"]):
        return "insufficient", "too_few_independent_units"
    mean = _mean(values)
    variance = sum(((x - mean) ** 2 for x in values), Fraction(0)) / (n - 1)
    # Keep endpoint comparisons rational after evaluating the critical value.
    radius_squared = _critical(n - 1) ** 2 * variance / n
    delta = mean - Fraction(p["mid"])
    if delta > 0 and delta * delta > radius_squared:
        return "effective", "lower_above_mid"
    if delta <= 0 and delta * delta >= radius_squared:
        return "ineffective", "upper_at_or_below_mid"
    return "insufficient", "interval_overlaps_mid"


def _path(S: _Scope, phase: str) -> str:
    return f"evidence/{S[3]}/{phase}"


def _locator(S: _Scope, record: _Dict) -> RecordLocator:
    return RecordLocator(
        record_type="EvidenceDecision",
        record_id=_hash(_encode([S, record])),
        revision=S[3],
    )


def _restore_sources(values: Any) -> list[_Dict]:
    _require(isinstance(values, list), "INTEGRITY_ERROR")
    result: list[_Dict] = []
    for value in values:
        _require(isinstance(value, dict) and isinstance(value.get("S"), list), "INTEGRITY_ERROR")
        result.append({**value, "S": tuple(value["S"])})
    return result


def _compute(
    S: _Scope,
    docs: _Dict,
    phase: str,
    protocol: ScientificRef,
    sources: list[_Dict],
    selection: RecordLocator | None,
) -> tuple[_Dict, set[str]]:
    p = _protocol(S, docs, protocol)
    previous: _Dict | None = None
    dev_units: set[str] = set()
    frozen_dev: dict[str, _Dict] = {}
    fixed = p.get("selection_mode") == "prespecified"
    if fixed:
        _require(phase == "final" and selection is None, "SELECTION_MISMATCH")
        _require(_path(S, "development") not in docs, "SELECTION_MISMATCH")
    elif phase == "development":
        _require(selection is None, "SELECTION_MISMATCH")
    else:
        _require(isinstance(selection, RecordLocator), "SELECTION_MISMATCH")
        previous, dev_units = _verified(S, docs, "development", selection, "SELECTION_MISMATCH")
        _require(previous["protocol"] == _dump(protocol), "SELECTION_MISMATCH")
        frozen_dev = {source["name"]: source for source in previous["sources"]}
    stats, improvements, baseline_mean = _measure(S, docs, p, phase, sources, frozen_dev)
    _require(dev_units.isdisjoint(improvements), "SPLIT_LEAK")
    values = list(improvements.values())
    conclusion: str | None = None
    if fixed:
        selected = ScientificRef(
            object_type="Candidate",
            object_id=p["candidate_id"],
            content_version="selection:v1:"
            + _hash(_encode([S, _dump(protocol), p["candidate_id"]])),
        )
        conclusion, reason = _conclude(p, values, selected.object_id)
    elif previous is None:
        winner = "candidate" if _mean(values) > 0 else "baseline"
        selected = ScientificRef(
            object_type="Candidate",
            object_id=winner,
            content_version="selection:v1:" + _hash(_encode([S, _dump(protocol), sources, winner])),
        )
        reason = "strict_improvement" if winner == "candidate" else "baseline_retained"
    else:
        selected = ScientificRef.model_validate(previous["selected"])
        conclusion, reason = _conclude(p, values, selected.object_id)
    if phase == "final" and p["direction"] == "min" and baseline_mean <= Fraction(p["mid"]):
        conclusion, reason = "insufficient", "insufficient_headroom"
    record = {
        "phase": phase,
        "protocol": _dump(protocol),
        "sources": sources,
        "selection": _dump(selection),
        "selected": _dump(selected),
        "conclusion": conclusion,
        "reasons": [reason, "prespecified_candidate"] if fixed else [reason],
        **stats,
    }
    record["digest"] = _hash(_encode([S, record]))
    return record, set(improvements)


def _verified(
    S: _Scope, docs: _Dict, phase: str, decision: RecordLocator | None, code: str
) -> tuple[_Dict, set[str]]:
    entry = docs.get(_path(S, phase))
    if entry is None or entry.kind != "report" or entry.revision != S[3]:
        raise _Rejected(code)
    saved = _parse(entry.body, "INTEGRITY_ERROR")
    record = saved.get("record")
    if not isinstance(record, dict) or record.get("phase") != phase:
        raise _Rejected("INTEGRITY_ERROR")
    _require(_locator(S, record) == decision, code)
    protocol = ScientificRef.model_validate(record["protocol"])
    selection = (
        None if record["selection"] is None else RecordLocator.model_validate(record["selection"])
    )
    rebuilt, units = _compute(
        S, docs, phase, protocol, _restore_sources(record["sources"]), selection
    )
    _require(_encode(rebuilt) == _encode(record), "INTEGRITY_ERROR")
    return rebuilt, units


def _reply(record: _Dict, S: _Scope, body: bytes) -> _Dict:
    return {
        "decision": _locator(S, record),
        "selected": ScientificRef.model_validate(record["selected"]),
        "conclusion": record["conclusion"],
        "reasons": record["reasons"],
        "evidence": {
            "S": S,
            "kind": "report",
            "name": _path(S, record["phase"]),
            "digest": _hash(body),
        },
    }


def _result(operation: Any, *args: Any) -> _Dict:
    try:
        return {"ok": True, "value": operation(*args)}
    except _Rejected as exc:
        code = str(exc)
    except KeyError:
        code = "NOT_FOUND"
    except (ValueError, ArithmeticError, RecursionError):
        code = "INTEGRITY_ERROR"
    except (TypeError, AttributeError, IndexError):
        code = "INVALID_ARGUMENT"
    except Exception:
        code = "STORE_UNAVAILABLE"
    return {"ok": False, "code": code, "trace_id": uuid4().hex, "detail": code}


class Gate:
    def __init__(self, store: Any) -> None:
        self._ledger = store

    def _documents(self, S: _Scope, ledger: Any) -> _Dict:
        task = ledger.bound.read(ledger.bound.task)
        _require(
            (task.tenant_id, task.project_id, task.task_ref.record_id, task.task_ref.revision) == S,
            "SCOPE_DENIED",
        )
        docs: _Dict = {}
        for entry in ledger.evidence():
            if entry.revision <= S[3]:
                _require(entry.name not in docs, "INTEGRITY_ERROR")
                docs[entry.name] = entry
        if task.status == "draft":
            plan_entry = docs.get(f"runtime/{S[3]}/plan")
            if plan_entry is None or plan_entry.kind != "raw" or plan_entry.revision != S[3]:
                raise _Rejected("PROTOCOL_UNLOCKED")
            plan = _parse(plan_entry.body, "PROTOCOL_UNLOCKED")
            _require(plan.get("task") == _dump(task.task_ref), "INTEGRITY_ERROR")
            inputs = plan.get("inputs")
            if not isinstance(inputs, dict) or "input/protocol" not in inputs:
                raise _Rejected("PROTOCOL_UNLOCKED")
            stored_inputs = {name: item for name, item in docs.items() if name.startswith("input/")}
            _require(set(inputs) == set(stored_inputs), "INTEGRITY_ERROR")
            for name, digest in inputs.items():
                item = stored_inputs[name]
                _require(
                    item.kind == "raw"
                    and item.revision == S[3]
                    and isinstance(digest, str)
                    and _hash(item.body) == digest,
                    "INTEGRITY_ERROR",
                )
        return docs

    def evaluate(
        self,
        S: _Scope,
        phase: str,
        protocol: ScientificRef,
        sources: list[_Dict],
        selection: RecordLocator | None,
        key: str,
    ) -> _Dict:
        return _result(self._evaluate, S, phase, protocol, sources, selection, key)

    def _evaluate(
        self,
        S: _Scope,
        phase: str,
        protocol: ScientificRef,
        sources: list[_Dict],
        selection: RecordLocator | None,
        key: str,
    ) -> _Dict:
        _scope(S)
        _require(phase in ("development", "final") and isinstance(key, str) and key.strip())
        _require(isinstance(protocol, ScientificRef) and isinstance(sources, list))
        _require(selection is None or isinstance(selection, RecordLocator), "SELECTION_MISMATCH")
        request = _hash(_encode([S, phase, _dump(protocol), sources, _dump(selection)]))
        key_hash = _hash(key.encode())
        marker = _path(S, "keys/" + key_hash)
        ledger = self._ledger(S)
        with (ledger.bound.store.run / "revision.lock").open("a+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            docs = self._documents(S, ledger)
            replay = False
            if marker in docs:
                receipt = docs[marker]
                _require(receipt.kind == "report" and receipt.revision == S[3], "INTEGRITY_ERROR")
                _require(receipt.body == _encode(request), "IDEMPOTENCY_CONFLICT")
                replay = True
            for stage in ("development", "final"):
                existing = docs.get(_path(S, stage))
                if existing is not None:
                    saved = _parse(existing.body, "INTEGRITY_ERROR")
                    if saved.get("key_hash") == key_hash:
                        _require(saved.get("input_digest") == request, "IDEMPOTENCY_CONFLICT")
                        replay = True
            if not replay:
                _require(ledger.latest().task_ref.revision == S[3], "STALE_REVISION")
            record, _ = _compute(S, docs, phase, protocol, sources, selection)
            name = _path(S, phase)
            if name in docs:
                entry = docs[name]
                _require(entry.kind == "report" and entry.revision == S[3], "INTEGRITY_ERROR")
                body = bytes(entry.body)
                saved = _parse(body, "INTEGRITY_ERROR")
                _require(saved.get("input_digest") == request, "SELECTION_MISMATCH")
                _require(_encode(saved.get("record")) == _encode(record), "INTEGRITY_ERROR")
                if not replay:
                    token = _encode(request)
                    ledger.save("report", marker, token, _hash(token))
            else:
                _require(not replay, "INTEGRITY_ERROR")
                body = _encode({"key_hash": key_hash, "input_digest": request, "record": record})
                ledger.save("report", name, body, _hash(body))
            return _reply(record, S, body)

    def recompute(
        self,
        S: _Scope,
        protocol: ScientificRef,
        sources: list[_Dict],
        selection: RecordLocator | None,
    ) -> _Dict:
        return _result(self._recompute, S, protocol, sources, selection)

    def _recompute(
        self,
        S: _Scope,
        protocol: ScientificRef,
        sources: list[_Dict],
        selection: RecordLocator | None,
    ) -> _Dict:
        _scope(S)
        _require(isinstance(protocol, ScientificRef))
        docs = self._documents(S, self._ledger(S))
        fixed = _protocol(S, docs, protocol).get("selection_mode") == "prespecified"
        phase = "development" if selection is None and not fixed else "final"
        record, _ = _compute(S, docs, phase, protocol, sources, selection)
        return {k: record[k] for k in ("metrics", "independent_units", "draws", "digest")}

    def explain(self, S: _Scope, decision: RecordLocator) -> _Dict:
        return _result(self._explain, S, decision)

    def _explain(self, S: _Scope, decision: RecordLocator) -> _Dict:
        _scope(S)
        _require(isinstance(decision, RecordLocator), "DECISION_MISMATCH")
        docs = self._documents(S, self._ledger(S))
        for phase in ("development", "final"):
            entry = docs.get(_path(S, phase))
            if entry is None:
                continue
            saved = _parse(entry.body, "INTEGRITY_ERROR")
            _require(isinstance(saved.get("record"), dict), "INTEGRITY_ERROR")
            if _locator(S, saved["record"]) != decision:
                continue
            record, _ = _verified(S, docs, phase, decision, "DECISION_MISMATCH")
            return {
                "phase": phase,
                "protocol": ScientificRef.model_validate(record["protocol"]),
                "selected": ScientificRef.model_validate(record["selected"]),
                "conclusion": record["conclusion"],
                "metrics": record["metrics"],
                "reasons": record["reasons"],
                "sources": record["sources"],
            }
        raise _Rejected("DECISION_MISMATCH")
