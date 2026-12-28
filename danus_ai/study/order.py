"""Protocol extension for sealed recordings. No network or credentials."""

import hashlib
import re
from typing import Any

from .sandbox import score


def schedule(ids: list[str], seed: int, stage: str) -> dict[str, Any]:
    if type(seed) is not int or not 0 <= seed < 2**64 or stage not in ("paired", "calibration"):
        raise ValueError("invalid seed or stage")
    if not ids or len(set(ids)) != len(ids) or stage == "paired" and len(ids) % 2:
        raise ValueError("invalid cohort")
    ordered = sorted(ids, key=lambda u: hashlib.sha256(f"{seed}:{u}".encode()).digest())
    jobs = []
    for i, uid in enumerate(ordered):
        arms = ["baseline"]
        if stage == "paired":
            arms.append("candidate")
            if i % 2:
                arms.reverse()
        jobs.extend([[uid, a] for a in arms])
    return {"stage": stage, "seed": seed, "multiple_blocks": "reject", "order": jobs}


def check(plan: dict[str, Any]) -> None:
    lock = plan["execution"]
    if (
        not isinstance(lock, dict)
        or lock
        != schedule([u["id"] for u in plan["units"]], lock.get("seed", -1), lock.get("stage", ""))
        or plan["protocol"]["selection_mode"] != "prespecified"
        or plan["scoring"] != "exact-json-first-failure"
    ):
        raise ValueError("execution lock mismatch")


def extract(raw: str) -> str | None:
    fences = list(re.finditer(r"(?m)^[ \t]*(`{3,}|~{3,})([^\n]*)$", raw))
    if not fences:
        return raw
    if len(fences) != 2:
        return None
    a, b = fences
    if (
        a[1][0] != b[1][0]
        or len(b[1]) < len(a[1])
        or a[2].strip().lower() not in {"", "python", "py", "python3"}
        or b[2].strip()
    ):
        return None
    return raw[a.end() + 1 : b.start()]


def grade(raw: str, cases: list[dict[str, Any]], finish: str = "complete") -> dict[str, Any]:
    if finish not in ("complete", "truncated", "provider_error"):
        raise ValueError("unknown finish")
    source = extract(raw)
    if finish != "complete":
        return {
            "status": finish,
            "score": 1 if finish == "truncated" else None,
            "observed": [],
            "category": finish,
        }
    result = (
        score(source, cases)
        if source is not None and source.strip()
        else {"status": "format", "score": 1, "observed": []}
    )
    status = str(result["status"])
    category = {
        "ok": "ok",
        "unsupported": "unsupported",
        "syntax-error": "syntax",
        "format": "format",
        "timeout": "resource",
        "memory-limit": "resource",
        "output-limit": "resource",
        "terminated": "execution_error",
    }.get(status, "logic")
    if category in {"unsupported", "execution_error"}:
        result["score"] = None
    return {**result, "category": category}
