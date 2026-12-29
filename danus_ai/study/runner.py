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
        if not name.startswith(
            ("runtime/checkpoints/", "runtime/calibration/", "runtime/second/", "runtime/order/")
        ) and name not in (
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
    if "execution" in plan:
        from .paired_v2 import SEAL, resume

        if SEAL in _read(ledger):
            return resume(plan, ledger, generate, progress, hidden)
        return _scheduled(plan, ledger, generate, progress, hidden)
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


class Recording(str):
    finish: str

    def __new__(cls, raw: str, finish: str) -> "Recording":
        obj = super().__new__(cls, raw)
        obj.finish = finish
        return obj


def _scheduled(
    plan: dict[str, Any],
    ledger: Any,
    generate: Callable[[dict[str, Any], str], str],
    progress: Callable[[str], None],
    hidden: dict[str, list[dict[str, Any]]],
    second: bool = False,
) -> dict[str, str]:
    from .order import check, grade

    check(plan)
    lock = plan["execution"]
    calibration = lock["stage"] == "calibration"
    root = (
        ("runtime/second/" if second else "runtime/calibration/")
        if calibration
        else "runtime/checkpoints/"
    )
    units = {u["id"]: u for u in plan["units"]}
    plan_hash = _digest(_json(plan))
    order = lock["order"]
    existing = _read(ledger)
    paths = [root + uid + "-" + arm for uid, arm in order]
    saved = {k for k in existing if k.startswith(root)}
    if saved != set(paths[: len(saved)]) or (
        "runtime/raw/final" in existing and len(saved) != len(paths)
    ):
        raise RuntimeError("checkpoint order mismatch")
    results = []
    stopped = False
    unsupported = 0
    revised = False
    prior = "runtime/order/" + ("second" if second else lock["stage"])

    for i, (uid, arm) in enumerate(order):
        path = paths[i]
        if path in saved:
            old = json.loads(existing[path])
            text: str = Recording(old["source"], old["finish"])
        else:
            text = generate(units[uid].copy(), arm)
        finish = getattr(text, "finish", "complete")
        value = grade(text, hidden[uid], finish)
        row = {
            **value,
            "index": i,
            "unit": uid,
            "arm": arm,
            "source": text,
            "finish": finish,
            "plan_sha256": plan_hash,
        }
        body = _json(row)
        if path in saved:
            if body != existing[path]:
                rejected = {
                    **row,
                    "status": "rejected",
                    "category": "unsupported",
                    "score": None,
                    "observed": [],
                }
                if not calibration or existing[path] != _json(rejected) or value["score"] is None:
                    raise RuntimeError("checkpoint verification failed")
                key = "runtime/order/regraded/" + path.removeprefix("runtime/")
                if key in existing:
                    if existing[key] != body:
                        raise RuntimeError("regrade mismatch")
                else:
                    _save(ledger, key, body)
                revised = True
        else:
            _save(ledger, path, body)
            progress(uid + "-" + arm)
        results.append(row)
        unsupported += int(value["category"] == "unsupported")
        if value["score"] is None and (
            not calibration or value["category"] != "unsupported" or unsupported * 20 > len(order)
        ):
            stopped = True
            break
    observed = [[r["unit"], r["arm"]] for r in results]
    summary = {
        "stage": lock["stage"],
        "order": observed,
        "order_verified": observed == order,
        "seed": lock["seed"],
        "unsupported": unsupported,
        "stopped": stopped,
        "scored": sum(r["score"] is not None for r in results),
        "failed": sum(r["score"] == 1 for r in results),
        "categories": [r["category"] for r in results],
        "unsupported_share_of_planned": unsupported / len(order),
        "planned": len(order),
    }
    audit = prior
    if revised:
        audit += "-regraded"
    if audit in existing:
        if existing[audit] != _json(summary):
            raise RuntimeError("audit mismatch")
    else:
        _save(ledger, audit, _json(summary))
    if calibration or stopped:
        return {"audit": audit}
    rows = {uid: {"unit": uid} for uid in units}
    for r in results:
        rows[r["unit"]][r["arm"]] = r["score"]
    raw = _json(
        {"split": "final", "direction": "min", "rows": list(rows.values()), "observations": results}
    )
    name = "runtime/raw/final"
    if name in existing:
        if raw != existing[name]:
            raise RuntimeError("summary mismatch")
    else:
        _save(ledger, name, raw)
    return {"final": name}
