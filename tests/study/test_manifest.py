import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from danus_ai.study.manifest import load


def _write(path: Path, value: Any) -> str:
    raw = value if isinstance(value, bytes) else json.dumps(value).encode()
    path.write_bytes(raw)
    return hashlib.sha256(raw).hexdigest()


def _plan(root: Path) -> dict[str, Any]:
    private = {"a": [{"args": [True], "expected": {"result": None}}]}
    replies = {"a": {"baseline": "def solve(x): return x", "candidate": ""}}
    return {
        "id": "run",
        "units": [{"id": "a", "split": "final", "spec": "题"}],
        "templates": {"baseline": "X{spec}", "candidate": "Y{spec}"},
        "scoring": "exact-json-first-failure",
        "model": "stub-v1",
        "limit": 100,
        "per_call": 40,
        "max_output_tokens": 36,
        "protocol": {
            "selection_mode": "prespecified",
            "candidate_id": "candidate",
            "unit": "arbitrary unit",
            "mid": "0",
            "min_units": 9,
            "uncertainty": "paired95",
            "rule": "interval",
            "metric": "loss",
            "direction": "min",
            "tolerance": "0.00000001",
            "stop": "fixed",
            "split": "fixed",
        },
        "private_sha256": _write(root / "private.json", private),
        "replies_sha256": _write(root / "replies.json", replies),
    }


def test_load(tmp_path: Path) -> None:
    plan = _plan(tmp_path)
    path = tmp_path / "plan.json"
    digest = _write(path, plan)
    assert load(path, digest) == (
        plan,
        json.loads((tmp_path / "private.json").read_bytes()),
        json.loads((tmp_path / "replies.json").read_bytes()),
    )
    path.write_bytes(path.read_bytes() + b" ")
    with pytest.raises(ValueError):
        load(path, digest)


@pytest.mark.parametrize(
    "key,value",
    [
        ("mid", -1),
        ("mid", "-0.1"),
        ("mid", "NaN"),
        ("mid", "1e3"),
        ("unit", ""),
        ("min_units", True),
        ("selection_mode", "development"),
        ("extra", None),
    ],
)
def test_protocol(tmp_path: Path, key: str, value: Any) -> None:
    plan = _plan(tmp_path)
    plan["protocol"][key] = value
    path = tmp_path / "plan.json"
    with pytest.raises(ValueError):
        load(path, _write(path, plan))


@pytest.mark.parametrize(
    "raw",
    [
        b'{"a":[{"args":[],"expected":1,"expected":2}]}',
        b'{"a":[{"args":[],"expected":NaN}]}',
        b'{"a":[{"args":[],"expected":1e999}]}',
        b'{"a":[{"args":[],"expected":0,"extra":0}]}',
        b'{"a":[]}',
        b"{}",
        b"\xff",
        b'{"a":[{"args":[],"expected":"\\ud800"}]}',
    ],
)
def test_private(tmp_path: Path, raw: bytes) -> None:
    plan = _plan(tmp_path)
    plan["private_sha256"] = _write(tmp_path / "private.json", raw)
    path = tmp_path / "plan.json"
    with pytest.raises(ValueError):
        load(path, _write(path, plan))


@pytest.mark.parametrize("name", ["private.json", "replies.json", "plan.json"])
def test_symlink(tmp_path: Path, name: str) -> None:
    path = tmp_path / "plan.json"
    digest = _write(path, _plan(tmp_path))
    target = tmp_path / name
    target.rename(tmp_path / "original")
    target.symlink_to("original")
    with pytest.raises(ValueError):
        load(path, digest)


def test_prompt_collision(tmp_path: Path) -> None:
    plan = _plan(tmp_path)
    plan["templates"] = {"baseline": "{spec}", "candidate": "X{spec}"}
    plan["units"].append({"id": "b", "split": "final", "spec": "X题"})
    plan["per_call"] = 50
    path = tmp_path / "plan.json"
    with pytest.raises(ValueError, match="duplicate prompt"):
        load(path, _write(path, plan))
