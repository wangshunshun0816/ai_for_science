"""Deterministic plans and orchestration for the local paired study."""

import hashlib
import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any


def make_plan(text: str, /) -> dict[str, Any]:
    if not isinstance(text, str) or not text.strip():
        raise ValueError("需要中文比较需求")
    request = re.sub(r"\s+", "", text).rstrip("。！？!?")
    count_pattern = r"(?:共|使用|用)?([0-9]+)(?:个|道)?(?:任务|题目|题)?"
    first = (
        r"(?:(?:在)?(?:写代码|编码|编程)前)?先?(?:列出|列|写出|写|明确)"
        r"验收(?:要点|标准|条件)(?:再(?:写代码|编码|编程))?"
    )
    direct = r"直接(?:编码|写代码|编程)"
    join = r"(?:和|与|跟|或|、|对比|相比|vs|VS)"
    comparison = rf"(?:{first}{join}{direct}|{direct}{join}{first})"
    metric = r"(?:的|两种方式的|两者的)?(?:首次|第一次|首轮)(?:运行|提交|尝试)?失败率"
    pattern = (
        rf"(?:请)?(?:比较|对比){comparison}{metric}"
        rf"(?:[，,、；;：:]?{count_pattern})?"
    )
    if request in (
        "写代码前先列出验收要点，能否减少首次验收失败",
        "写代码前先列出验收要点能否减少首次验收失败",
    ):
        request = "比较先列验收要点和直接编码的首次失败率"
    match = re.fullmatch(pattern, request)
    if match is None:
        raise ValueError("仅支持比较先列验收要点和直接编码的首次失败率")
    number = match.group(1)
    if number is not None and number not in {"6", "7", "8", "9", "10"}:
        raise ValueError("任务数必须为 6 到 10")
    count = int(number) if number is not None else 6
    operations = (
        ("square", "x 的平方"),
        ("double", "x 的两倍"),
        ("negate", "x 的相反数"),
        ("absolute", "x 的绝对值"),
        ("increment", "x 加一的结果"),
        ("decrement", "x 减一的结果"),
        ("cube", "x 的立方"),
        ("triple", "x 的三倍"),
        ("zero", "整数零"),
        ("identity", "x 本身"),
    )
    units = [
        {
            "id": f"u{i}",
            "split": "development" if i < 2 else "final",
            "op": op,
            "spec": f"实现 Python 函数 solve(x)，对任意整数 x，返回{description}。",
        }
        for i, (op, description) in enumerate(operations[:count])
    ]
    protocol = {
        "uncertainty": "paired95",
        "rule": "interval",
        "metric": "loss",
        "tolerance": "0.00000001",
        "stop": "fixed",
        "split": "fixed",
        "direction": "min",
        "unit": "题",
        "mid": "0.05",
        "min_units": 4,
        "repetitions": 1,
        "interval": "paired-t",
    }
    return {
        "text": text,
        "units": units,
        "model": "stub-v1",
        "limit": 2000 * count,
        "protocol": protocol,
    }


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
            plan["text"],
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
    expected = {phase: f"runtime/raw/{phase}" for phase in ("development", "final")}
    if state.get("report") is None:
        names = run_pairs(plan, ledger, generate, progress)
        if names != expected:
            raise RuntimeError("UNEXPECTED_RAW_NAMES")
    else:
        names = expected
    _checked_balance(ledger)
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
    selected = development["selected"].object_id
    if not isinstance(selected, str) or not selected:
        raise RuntimeError("MISSING_FROZEN_SELECTION")
    final = ok(
        api.evaluate(
            scope,
            "final",
            protocol,
            [_source(ledger, scope, names["final"])],
            development["decision"],
            f"final-{key}",
        )
    )
    ok(api.explain(scope, final["decision"]))
    result = ok(api.report(scope, final["decision"], f"report-{key}"))
    report_hash = _report_digest(result["report"])
    if state.get("report") is not None and _report_digest(state["report"]) != report_hash:
        raise RuntimeError("REPORT_CHANGED")
    return {
        "status": "reported",
        "run": str(run),
        "conclusion": result["conclusion"],
        "selected": selected,
        "budget": _checked_balance(ledger),
        "rows": len(plan["units"]),
        "report": report_hash,
        "model": plan["model"],
    }
