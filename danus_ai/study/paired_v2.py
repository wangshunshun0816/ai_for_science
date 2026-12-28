"""One blind score migration for a stopped paired study. Never rewrite v1."""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .order import check, grade
from .runner import _digest, _json, _read, _save

ROOT = "runtime/order/v2/"
SEAL = ROOT + "seal"
OLD = "runtime/checkpoints/"


def fingerprint() -> str:
    base = Path(__file__).parent
    return _digest(
        _json(
            {
                f: _digest((base / f).read_bytes())
                for f in ("sandbox.py", "order.py", "paired_v2.py")
            }
        )
    )


def checked(ok: bool) -> None:
    if not ok:
        raise RuntimeError("BLIND_REPLAY_INTEGRITY")


def put(ledger: Any, existing: dict[str, bytes], name: str, data: dict[str, Any]) -> None:
    body = _json(data)
    if name not in existing:
        _save(ledger, name, body)
        existing[name] = body
    checked(body == existing[name])


def prefix(plan: dict[str, Any], existing: dict[str, bytes]) -> list[dict[str, Any]]:
    check(plan)
    lock = plan["execution"]
    checked(lock["stage"] == "paired" and "runtime/order/paired" in existing)
    previous = json.loads(existing["runtime/order/paired"])
    n = len(previous["order"])
    checked(previous["stopped"] is True and n > 0 and previous["order"] == lock["order"][:n])
    names = [OLD + u + "-" + a for u, a in previous["order"]]
    checked(set(names) == {k for k in existing if k.startswith(OLD)})
    rows = []
    for i, name in enumerate(names):
        x = json.loads(existing[name])
        checked(
            x["index"] == i
            and [x["unit"], x["arm"]] == lock["order"][i]
            and x["plan_sha256"] == _digest(_json(plan))
            and x["category"] == previous["categories"][i]
        )
        rows.append(x)
    checked(sum(x["score"] is not None for x in rows) == previous["scored"])
    return rows


def blind(
    plan: dict[str, Any], ledger: Any, hidden: dict[str, Any], old_hash: str
) -> dict[str, Any]:
    from .sandbox import score

    existing = _read(ledger)
    rows = prefix(plan, existing)
    checked(len(old_hash) == 64 and "runtime/raw/final" not in existing)
    checked(ledger.balance().confirmed_calls == len(rows))
    checked(score("def solve(): return True", [{"args": [], "expected": True}])["status"] == "ok")
    put(
        ledger,
        existing,
        SEAL,
        dict(
            previous=old_hash,
            current=fingerprint(),
            prefix=_digest(_json(rows)),
            plan=_digest(_json(plan)),
        ),
    )
    changed = 0
    for i, x in enumerate(rows):
        v = grade(x["source"], hidden[x["unit"]], x["finish"])
        changed += int(x["score"] is not None and x["score"] != v["score"])
        put(ledger, existing, ROOT + f"grade/{i}", {**x, **v})
    if changed:
        return {"changed": changed}
    result = dict(
        replayed=len(rows), unchanged=sum(x["score"] is not None for x in rows), changed=0
    )
    put(ledger, existing, ROOT + "verified", result)
    return result


def resume(
    plan: dict[str, Any],
    ledger: Any,
    generate: Callable[[dict[str, Any], str], str],
    progress: Callable[[str], None],
    hidden: dict[str, Any],
) -> dict[str, str]:
    existing = _read(ledger)
    old = prefix(plan, existing)
    seal = json.loads(existing[SEAL])
    checked(
        seal["current"] == fingerprint()
        and seal["prefix"] == _digest(_json(old))
        and seal["plan"] == _digest(_json(plan))
        and ROOT + "verified" in existing
    )
    units = {u["id"]: u for u in plan["units"]}
    lock = plan["execution"]
    results = []
    pending: Counter[str] = Counter()
    for i, (uid, arm) in enumerate(lock["order"]):
        key = ROOT + f"grade/{i}"
        if i < len(old):
            original = old[i]
            v = json.loads(existing[key])
            checked(original["score"] is None or v["score"] == original["score"])
        else:
            name = ROOT + f"answer/{i}"
            if name not in existing:
                checked(
                    key not in existing
                    and not any(
                        k.startswith(ROOT + "answer/") and int(k.split("/")[-1]) > i
                        for k in existing
                    )
                )
                raw = generate(units[uid].copy(), arm)
                put(
                    ledger,
                    existing,
                    name,
                    dict(
                        index=i,
                        unit=uid,
                        arm=arm,
                        source=raw,
                        finish=getattr(raw, "finish", "complete"),
                        plan_sha256=seal["plan"],
                    ),
                )
                progress("answer-" + str(i + 1))
            original = json.loads(existing[name])
            checked(
                original["index"] == i
                and original["unit"] == uid
                and original["arm"] == arm
                and original["plan_sha256"] == seal["plan"]
            )
            if key not in existing:
                value = grade(original["source"], hidden[uid], original["finish"])
                put(ledger, existing, key, {**original, **value})
            v = json.loads(existing[key])
        checked(
            all(
                v[k] == original[k]
                for k in ("index", "unit", "arm", "source", "finish", "plan_sha256")
            )
        )
        if v["score"] is None:
            pending[v["category"]] += 1
        results.append(v)
    audit = ROOT + "paired"
    summary = dict(
        stage="paired",
        order_verified=True,
        seed=lock["seed"],
        planned=len(results),
        stopped=bool(pending),
        pending_categories=dict(pending),
        scored=len(results) - sum(pending.values()),
    )
    put(ledger, existing, audit, summary)
    if pending:
        return {"audit": audit}
    rows: dict[str, dict[str, Any]] = {uid: {"unit": uid} for uid in units}
    for v in results:
        rows[v["unit"]][v["arm"]] = v["score"]
    final = "runtime/raw/final"
    put(
        ledger,
        existing,
        final,
        dict(split="final", direction="min", rows=list(rows.values()), observations=results),
    )
    return {"final": final, "audit": audit}
