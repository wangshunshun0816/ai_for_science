import hashlib
import json
import math
import os
import re
import stat
from collections.abc import Iterable
from pathlib import Path
from typing import Any

_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
_SHA = re.compile(r"[0-9a-f]{64}")
_DECIMAL = re.compile(r"[0-9]+(?:\.[0-9]+)?")
_ARMS = {"baseline", "candidate"}
_MAX_BYTES = 16 * 1024 * 1024
_MAX_DEPTH = 64
_PLAN = {
    "id",
    "units",
    "templates",
    "scoring",
    "model",
    "limit",
    "per_call",
    "max_output_tokens",
    "protocol",
    "private_sha256",
    "replies_sha256",
}
_FIXED = {
    "uncertainty": "paired95",
    "rule": "interval",
    "metric": "loss",
    "direction": "min",
    "stop": "fixed",
    "split": "fixed",
}


def _check(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _object(value: Any, keys: Iterable[str]) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != set(keys):
        raise ValueError("invalid object fields")
    return value


def _pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        _check(key not in result, "duplicate JSON key")
        result[key] = value
    return result


def _constant(value: str) -> None:
    raise ValueError(f"invalid JSON number {value}")


def _validate_json(value: Any, depth: int = 0) -> None:
    _check(depth <= _MAX_DEPTH, "JSON nesting too deep")
    if isinstance(value, str):
        value.encode("utf-8")
    elif isinstance(value, float):
        _check(math.isfinite(value), "nonfinite JSON number")
    elif isinstance(value, dict):
        for key, item in value.items():
            key.encode("utf-8")
            _validate_json(item, depth + 1)
    elif isinstance(value, list):
        for item in value:
            _validate_json(item, depth + 1)


def _directory(path: Path) -> int:
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(path.anchor or ".", flags)
    try:
        for part in path.parts[1 if path.anchor else 0 :]:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


def _read(directory: int, name: str, digest: Any) -> dict[str, Any]:
    _check(isinstance(digest, str) and bool(_SHA.fullmatch(digest)), "invalid SHA256")
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    fd = os.open(name, flags, dir_fd=directory)
    try:
        info = os.fstat(fd)
        _check(stat.S_ISREG(info.st_mode), "regular file required")
        _check(info.st_size <= _MAX_BYTES, "file too large")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            raw = stream.read(_MAX_BYTES + 1)
    finally:
        os.close(fd)
    _check(len(raw) <= _MAX_BYTES, "file too large")
    _check(hashlib.sha256(raw).hexdigest() == digest, "SHA256 mismatch")
    value = json.loads(raw.decode("utf-8"), object_pairs_hook=_pairs, parse_constant=_constant)
    if not isinstance(value, dict):
        raise ValueError("JSON object required")
    _validate_json(value)
    return value


def _identifier(value: Any) -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise ValueError("invalid id")
    return value


def _text(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("nonempty text required")
    return value


def _positive(value: Any) -> int:
    if type(value) is not int or value <= 0:
        raise ValueError("positive integer required")
    return value


def _protocol(value: Any, splits: set[str]) -> None:
    if not isinstance(value, dict):
        raise ValueError("invalid protocol")
    keys = set(_FIXED) | {"selection_mode", "unit", "mid", "min_units", "tolerance"}
    mode = value.get("selection_mode")
    if mode == "prespecified":
        keys.add("candidate_id")
        _check(value.get("candidate_id") == "candidate", "invalid candidate")
        _check(splits == {"final"}, "invalid prespecified splits")
    else:
        _check(mode == "development", "invalid selection mode")
        _check(splits == {"development", "final"}, "invalid development splits")
    protocol = _object(value, keys)
    for key, expected in _FIXED.items():
        _check(protocol[key] == expected, "invalid protocol setting")
    _text(protocol["unit"])
    _positive(protocol["min_units"])
    _check(protocol["tolerance"] == "0.00000001", "invalid tolerance")
    for key in ("mid", "tolerance"):
        number = _text(protocol[key])
        _check(bool(_DECIMAL.fullmatch(number)), "invalid decimal string")


def _validate_plan(plan: dict[str, Any]) -> set[str]:
    if "online" in plan:
        _object(plan, (_PLAN - {"replies_sha256"}) | {"execution", "online"})
        settings = _object(plan["online"], {"effort", "cli", "catalog", "instruction"})
        _check(settings["effort"] in ("low", "medium"), "unsupported effort")
        for k in ("cli", "catalog", "instruction"):
            _check(bool(_SHA.fullmatch(_text(settings[k]))), "invalid configuration digest")
    else:
        _object(plan, _PLAN | ({"execution"} if "execution" in plan else set()))
    _identifier(plan["id"])
    _text(plan["model"])
    _check(
        plan["scoring"] in ("exact-json-first-failure", "exact-json-failure-share"),
        "invalid scoring",
    )
    limit = _positive(plan["limit"])
    per_call = _positive(plan["per_call"])
    output = _positive(plan["max_output_tokens"])
    _check(output < per_call <= limit <= 2**63 - 1, "invalid budget")
    templates = _object(plan["templates"], _ARMS)
    for template in templates.values():
        text = _text(template)
        _check(text.count("{spec}") == 1, "invalid placeholder")
        _check(text.count("{") == text.count("}") == 1, "unexpected braces")
    _check(templates["baseline"] != templates["candidate"], "duplicate template")
    units = plan["units"]
    _check(isinstance(units, list) and 1 <= len(units) <= 200, "invalid units")
    ids: set[str] = set()
    specs: set[str] = set()
    prompts: set[str] = set()
    splits: set[str] = set()
    for item in units:
        unit = _object(item, {"id", "split", "spec"})
        uid = _identifier(unit["id"])
        spec = _text(unit["spec"])
        _check(uid not in ids and spec not in specs, "duplicate unit")
        ids.add(uid)
        specs.add(spec)
        splits.add(_text(unit["split"]))
        for template in templates.values():
            prompt = template.replace("{spec}", spec)
            encoded = prompt.encode("utf-8")
            _check(len(encoded) + output <= per_call, "prompt exceeds budget")
            fingerprint = hashlib.sha256(encoded).hexdigest()
            _check(fingerprint not in prompts, "duplicate prompt")
            prompts.add(fingerprint)
    _protocol(plan["protocol"], splits)
    if "execution" in plan:
        from .order import check

        check(plan)
    return ids


def load(
    path: Path,
    digest: str,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    try:
        _check(isinstance(path, Path), "Path required")
        _check(path.name not in {"", "private.json", "replies.json"}, "invalid plan name")
        directory = _directory(path.parent)
        try:
            plan = _read(directory, path.name, digest)
            ids = _validate_plan(plan)
            hidden = _object(_read(directory, "private.json", plan["private_sha256"]), ids)
            replies = (
                {}
                if "online" in plan
                else _object(_read(directory, "replies.json", plan["replies_sha256"]), ids)
            )
        finally:
            os.close(directory)
        for uid in ids:
            cases = hidden[uid]
            _check(isinstance(cases, list) and bool(cases), "invalid cases")
            for item in cases:
                case = _object(item, {"args", "expected"})
                _check(isinstance(case["args"], list), "invalid args")
            if "online" in plan:
                continue
            arms = (
                {"baseline"} if plan.get("execution", {}).get("stage") == "calibration" else _ARMS
            )
            for source in _object(replies[uid], arms).values():
                if isinstance(source, dict) and "execution" in plan:
                    _object(source, {"raw", "finish"})
                    _check(
                        source["finish"] in ("complete", "truncated", "provider_error"),
                        "invalid finish",
                    )
                    source = source["raw"]
                _check(isinstance(source, str), "invalid reply")
                _check(len(source.encode("utf-8")) <= plan["max_output_tokens"], "reply too long")
        return plan, hidden, replies
    except (OSError, RecursionError, OverflowError) as exc:
        raise ValueError("cannot load manifest") from exc
