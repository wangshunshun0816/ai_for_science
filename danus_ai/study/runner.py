from __future__ import annotations

import ast
import hashlib
import json
import subprocess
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


def _validate(plan: dict[str, Any]) -> list[dict[str, Any]]:
    units = plan.get("units")
    if not isinstance(units, list) or not 6 <= len(units) <= 10:
        raise ValueError("invalid units")
    if plan.get("model") != "stub-v1" or plan.get("limit") != 2000 * len(units):
        raise ValueError("invalid model or limit")
    ops = (
        "square",
        "double",
        "negate",
        "absolute",
        "increment",
        "decrement",
        "cube",
        "triple",
        "zero",
        "identity",
    )
    for i, unit in enumerate(units):
        if not isinstance(unit, dict) or set(unit) != {"id", "split", "op", "spec"}:
            raise ValueError("invalid unit")
        if unit["id"] != f"u{i}" or unit["op"] != ops[i]:
            raise ValueError("invalid unit identity")
        if unit["split"] != ("development" if i < 2 else "final"):
            raise ValueError("invalid split")
        if not isinstance(unit["spec"], str) or not unit["spec"].strip():
            raise ValueError("invalid specification")
    return units


def _expression(node: ast.expr, code: list[int | str], depth: int) -> None:
    if depth > 32:
        raise ValueError("expression too deep")
    if isinstance(node, ast.Constant) and type(node.value) is int:
        if abs(node.value) > 1_000_000:
            raise ValueError("integer out of range")
        code.append(node.value)
    elif isinstance(node, ast.Name) and node.id == "x":
        code.append("x")
    elif isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
        _expression(node.operand, code, depth + 1)
        code.append("pos" if isinstance(node.op, ast.UAdd) else "neg")
    elif isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Sub, ast.Mult)):
        _expression(node.left, code, depth + 1)
        _expression(node.right, code, depth + 1)
        if isinstance(node.op, ast.Add):
            code.append("+")
        elif isinstance(node.op, ast.Sub):
            code.append("-")
        else:
            code.append("*")
    elif (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "abs"
        and not node.keywords
        and len(node.args) == 1
        and isinstance(node.args[0], ast.Name)
        and node.args[0].id == "x"
    ):
        code.extend(("x", "abs"))
    else:
        raise ValueError("unsupported expression")


def _program(source: str) -> list[int | str] | None:
    if len(source) > 1024 or not source.isascii():
        return None
    try:
        tree = ast.parse(source, type_comments=True)
        if len(tree.body) != 1 or tree.type_ignores:
            return None
        fn = tree.body[0]
        if not isinstance(fn, ast.FunctionDef) or fn.name != "solve":
            return None
        args = fn.args
        if (
            fn.decorator_list
            or fn.returns
            or fn.type_comment
            or fn.type_params
            or args.posonlyargs
            or args.vararg
            or args.kwarg
            or args.kwonlyargs
            or args.defaults
            or args.kw_defaults
            or len(args.args) != 1
            or args.args[0].arg != "x"
            or args.args[0].annotation
            or args.args[0].type_comment
            or len(fn.body) != 1
        ):
            return None
        statement = fn.body[0]
        if not isinstance(statement, ast.Return) or statement.value is None:
            return None
        code: list[int | str] = []
        _expression(statement.value, code, 0)
        return code if len(code) <= 128 else None
    except (SyntaxError, ValueError, RecursionError, OverflowError):
        return None


def _sandbox(code: list[int | str], inputs: list[int]) -> list[int | None]:
    # Only the fixed interpreter is executable. The submitted expression is data.
    child = """
import resource
for key, bound in (
    (resource.RLIMIT_CPU, 1), (resource.RLIMIT_AS, 96 * 1024 * 1024),
    (resource.RLIMIT_FSIZE, 0), (resource.RLIMIT_CORE, 0),
    (resource.RLIMIT_NOFILE, 16), (resource.RLIMIT_NPROC, 0),
):
    resource.setrlimit(key, (bound, bound))
import json
import sys
code, inputs = json.load(sys.stdin)
def calculate(x):
    stack = []
    for op in code:
        if type(op) is int:
            value = op
        elif op == 'x':
            value = x
        elif op == 'abs':
            value = abs(stack.pop())
        elif op == 'neg':
            value = -stack.pop()
        elif op == 'pos':
            value = stack.pop()
        else:
            b, a = stack.pop(), stack.pop()
            if op == '+':
                value = a + b
            elif op == '-':
                value = a - b
            elif op == '*':
                value = a * b
            else:
                raise ValueError('bad opcode')
        if abs(value) > 2**63 - 1:
            return None
        stack.append(value)
    if len(stack) != 1:
        raise ValueError('bad stack')
    return stack[0]
print(json.dumps([calculate(x) for x in inputs]))
"""
    command = [
        "/usr/bin/bwrap",
        "--unshare-all",
        "--die-with-parent",
        "--new-session",
        "--clearenv",
        "--ro-bind",
        "/usr",
        "/usr",
        "--ro-bind",
        "/lib",
        "/lib",
        "--ro-bind",
        "/lib64",
        "/lib64",
        "--chdir",
        "/",
        "--",
        "/usr/bin/python3",
        "-I",
        "-S",
        "-c",
        child,
    ]
    try:
        result = subprocess.run(
            command,
            input=_json([code, inputs]),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env={},
            cwd="/",
            close_fds=True,
            timeout=4,
            check=True,
        )
        values = json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, ValueError, RecursionError) as exc:
        raise RuntimeError("sandbox unavailable or failed") from exc
    if not isinstance(values, list) or len(values) != len(inputs):
        raise RuntimeError("invalid sandbox response")
    for value in values:
        if value is not None and (type(value) is not int or abs(value) > 2**63 - 1):
            raise RuntimeError("invalid sandbox value")
    return values


def _expected(op: str, x: int) -> int:
    return {
        "square": x * x,
        "double": x * 2,
        "negate": -x,
        "absolute": abs(x),
        "increment": x + 1,
        "decrement": x - 1,
        "cube": x * x * x,
        "triple": x * 3,
        "zero": 0,
        "identity": x,
    }[op]


def _checkpoint(
    plan_hash: str,
    unit: dict[str, Any],
    arm: str,
    source: str,
) -> tuple[bytes, int]:
    inputs = [-103, -17, -4, -1, 0, 1, 2, 7, 29, 113]
    code = _program(source)
    observed = None if code is None else _sandbox(code, inputs)
    expected = [_expected(unit["op"], x) for x in inputs]
    score = int(observed != expected)
    record = {
        "plan_sha256": plan_hash,
        "unit_sha256": _digest(_json(unit)),
        "unit": unit["id"],
        "arm": arm,
        "source": source,
        "observed": observed,
        "inputs": inputs,
        "expected": expected,
        "score": score,
    }
    return _json(record), score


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
) -> dict[str, str]:
    snapshot = _json(plan)
    units = _validate(json.loads(snapshot))
    plan_hash = _digest(snapshot)
    arms = ("baseline", "candidate")
    names = {split: f"runtime/raw/{split}" for split in ("development", "final")}
    records = _read(ledger)
    jobs = {
        f"runtime/checkpoints/{unit['id']}-{arm}": (unit, arm) for unit in units for arm in arms
    }
    if records.keys() - jobs.keys() - set(names.values()):
        raise RuntimeError("unexpected checkpoint")
    scores: dict[str, int] = {}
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
        body, score = _checkpoint(plan_hash, unit, arm, record["source"])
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
        body, score = _checkpoint(plan_hash, unit, arm, source)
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
