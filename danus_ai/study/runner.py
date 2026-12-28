from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from typing import Any


def _json(value: object) -> bytes:
    try:
        return json.dumps(
            value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode("ascii")
    except (TypeError, ValueError, RecursionError) as exc:
        raise ValueError("invalid JSON data") from exc


def _digest(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


def _checkpoint(
    plan_hash: str,
    unit: dict[str, Any],
    arm: str,
    source: str,
    cases: list[dict[str, Any]],
    scoring: str,
) -> tuple[bytes, int | float]:
    from .sandbox import score

    if scoring == "exact-json-first-failure":
        result = score(source, cases)
    elif scoring == "exact-json-failure-share":
        parts = [score(source, [case]) for case in cases]
        failed = sum(part["score"] for part in parts)
        result = {
            "status": "mismatch" if failed else "ok",
            "cases": parts,
            "score": failed / len(parts),
        }
    else:
        raise ValueError("unknown scoring")
    return _json(
        {
            "plan_sha256": plan_hash,
            "unit_sha256": _digest(_json(unit)),
            "unit": unit["id"],
            "arm": arm,
            "source": source,
            **result,
        }
    ), result["score"]


def _read(ledger: Any) -> dict[str, bytes]:
    records: dict[str, bytes] = {}
    for entry in ledger.evidence():
        name = entry.name
        if not isinstance(name, str):
            raise RuntimeError("invalid evidence name")
        if not name.startswith("runtime/checkpoints/") and name not in (
            "runtime/raw/development",
            "runtime/raw/final",
        ):
            continue
        if entry.kind != "raw" or not isinstance(entry.body, bytes) or name in records:
            raise RuntimeError("invalid or duplicate evidence")
        records[name] = entry.body
    return records


def _save(ledger: Any, name: str, body: bytes) -> None:
    ledger.save("raw", name, body, _digest(body))
    if _read(ledger).get(name) != body:
        raise RuntimeError("evidence readback failed")


def run_pairs(
    plan: dict[str, Any],
    ledger: Any,
    generate: Callable[[dict[str, Any], str], str],
    progress: Callable[[str], None],
    *,
    hidden: dict[str, list[dict[str, Any]]],
) -> dict[str, str]:
    snapshot = _json(plan)
    units = json.loads(snapshot)["units"]
    plan_hash = _digest(snapshot)
    arms = ("baseline", "candidate")
    names = {split: f"runtime/raw/{split}" for split in {u["split"] for u in units}}
    records = _read(ledger)
    jobs = {
        f"runtime/checkpoints/{unit['id']}-{arm}": (unit, arm) for unit in units for arm in arms
    }
    if records.keys() - jobs.keys() - set(names.values()):
        raise RuntimeError("unexpected checkpoint")
    scores: dict[str, int | float] = {}
    for name, (unit, arm) in jobs.items():
        if name not in records:
            continue
        try:
            record = json.loads(records[name])
        except (ValueError, RecursionError) as exc:
            raise RuntimeError("invalid checkpoint") from exc
        if not isinstance(record, dict) or not isinstance(record.get("source"), str):
            raise RuntimeError("invalid checkpoint source")
        if record.get("plan_sha256") != plan_hash:
            raise RuntimeError("checkpoint plan mismatch")
        body, score = _checkpoint(
            plan_hash, unit, arm, record["source"], hidden[unit["id"]], plan["scoring"]
        )
        if body != records[name]:
            raise RuntimeError("checkpoint verification failed")
        scores[name] = score
    if any(name in records for name in names.values()) and len(scores) != len(jobs):
        raise RuntimeError("summary without complete checkpoints")
    for name, (unit, arm) in jobs.items():
        if name in scores:
            continue
        source = generate(unit.copy(), arm)
        if type(source) is not str:
            raise RuntimeError("invalid model response")
        body, score = _checkpoint(plan_hash, unit, arm, source, hidden[unit["id"]], plan["scoring"])
        _save(ledger, name, body)
        scores[name] = score
        progress(f"{unit['id']}-{arm}")
    snapshots = _read(ledger)
    for split, name in names.items():
        rows = [
            {
                "unit": unit["id"],
                **{arm: scores[f"runtime/checkpoints/{unit['id']}-{arm}"] for arm in arms},
            }
            for unit in units
            if unit["split"] == split
        ]
        measurements = [
            json.loads(snapshots[path])
            for path, (unit, _) in jobs.items()
            if unit["split"] == split
        ]
        body = _json(
            {"split": split, "direction": "min", "rows": rows, "observations": measurements}
        )
        if name in records:
            if records[name] != body:
                raise RuntimeError("summary verification failed")
        else:
            _save(ledger, name, body)
    return names
