"""Deterministic plans and orchestration for the local paired study."""

import hashlib
import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any


def encode(value: object, /) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")


def digest(body: bytes, /) -> str:
    return hashlib.sha256(body).hexdigest()


def material(body: bytes, /) -> dict[str, Any]:
    return {"content": body, "digest": digest(body)}


def ok(result: Any, /) -> Any:
    if not isinstance(result, dict) or result.get("ok") is not True:
        if isinstance(result, dict):
            error = result.get("error", result)
            if isinstance(error, dict):
                raise RuntimeError(str(error.get("code", "PORT_FAILURE")))
            raise RuntimeError(str(error))
        raise RuntimeError("INVALID_PORT_RESPONSE")
    if "value" not in result:
        raise RuntimeError("MISSING_PORT_VALUE")
    return result["value"]


def _checked_balance(ledger: Any, /) -> dict[str, Any]:
    balance = ledger.balance()
    if balance.pending:
        raise RuntimeError("pending")
    if balance.halted:
        raise RuntimeError("BUDGET_HALTED")
    return {
        "limit": balance.limit,
        "spent": balance.spent,
        "held": balance.held,
        "available": balance.available,
        "confirmed_calls": balance.confirmed_calls,
        "halted": balance.halted,
        "pending": [],
    }


def _source(ledger: Any, scope: tuple[str, str, str, int], name: str, /) -> dict[str, Any]:
    entries = [e for e in ledger.evidence() if e.kind == "raw" and e.name == name]
    if len(entries) != 1 or entries[0].revision != scope[3]:
        raise RuntimeError("RAW_SOURCE_MISSING_OR_AMBIGUOUS")
    return {"S": scope, "kind": "raw", "name": name, "digest": digest(entries[0].body)}


def _report_digest(report: Any, /) -> str:
    value = report.get("digest") if isinstance(report, dict) else getattr(report, "digest", None)
    if not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{64}", value) is None:
        raise RuntimeError("INVALID_REPORT_DIGEST")
    return value


def execute(
    plan: dict[str, Any],
    run: Path,
    api: Any,
    ledger: Any,
    scope: tuple[str, str, str, int],
    grant: Any,
    protocol: Any,
    run_pairs: Callable[..., dict[str, str]],
    generate: Callable[[dict[str, Any], str], str],
    progress: Callable[[str], None],
    /,
) -> dict[str, Any]:
    plan_body = encode(plan)
    protocol_body = encode(plan["protocol"])
    key = scope[2]
    submitted = ok(
        api.submit(
            scope,
            plan["id"],
            [{"name": "plan", **material(plan_body)}],
            material(protocol_body),
            grant,
            f"submit-{key}",
        )
    )
    if submitted["status"] != "planned":
        raise RuntimeError("PLAN_NOT_LOCKED")
    for name, body in (("input/plan", plan_body), ("input/protocol", protocol_body)):
        if _source(ledger, scope, name)["digest"] != digest(body):
            raise RuntimeError("INPUT_DIGEST_MISMATCH")
    balance = _checked_balance(ledger)
    if balance["limit"] not in (0, plan["limit"]):
        raise RuntimeError("LIMIT_MISMATCH")
    state = ok(api.status(scope))
    if state["status"] in ("reconciling", "blocked", "failed"):
        raise RuntimeError(str(state["status"]))
    expected = {
        phase: f"runtime/raw/{phase}" for phase in {unit["split"] for unit in plan["units"]}
    }
    audit: dict[str, Any] = {}
    if state.get("report") is None or "execution" in plan:
        names = run_pairs(plan, ledger, generate, progress)
        if "execution" in plan:
            path = names.get("audit", "runtime/order/" + plan["execution"]["stage"])
            audit = json.loads(
                next(e.body for e in ledger.evidence() if e.name == path and e.kind == "raw")
            )
            if audit["stopped"] or audit["stage"] == "calibration":
                return {
                    "status": "paused" if audit["stopped"] else "calibration_only",
                    "run": str(run),
                    "audit": audit,
                    "budget": _checked_balance(ledger),
                }
        if {k: v for k, v in names.items() if k != "audit"} != expected:
            raise RuntimeError("UNEXPECTED_RAW_NAMES")
    else:
        names = expected
    _checked_balance(ledger)
    selection = None
    mode = plan["protocol"]["selection_mode"]
    if mode == "development":
        development = ok(
            api.evaluate(
                scope,
                "development",
                protocol,
                [_source(ledger, scope, names["development"])],
                None,
                f"development-{key}",
            )
        )
        selection = development["decision"]
    final = ok(
        api.evaluate(
            scope,
            "final",
            protocol,
            [_source(ledger, scope, names["final"])],
            selection,
            f"final-{key}",
        )
    )
    info = ok(api.explain(scope, final["decision"]))
    result = ok(api.report(scope, final["decision"], f"report-{key}"))
    report_hash = _report_digest(result["report"])
    if state.get("report") is not None and _report_digest(state["report"]) != report_hash:
        raise RuntimeError("REPORT_CHANGED")
    return {
        **({"audit": audit} if audit else {}),
        "status": "reported",
        "run": str(run),
        "conclusion": result["conclusion"],
        "selected": final["selected"].object_id,
        "selection_mode": mode,
        "reasons": info["reasons"],
        "budget": _checked_balance(ledger),
        "rows": len(plan["units"]),
        "report": report_hash,
        "model": plan["model"],
    }
