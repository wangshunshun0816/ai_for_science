import json
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from danus_ai.contracts.references import RecordLocator, ScientificRef
from danus_ai.runtime.entry import Runtime, _materials, _protocol


def _body(data: bytes) -> dict[str, Any]:
    return {"content": data, "digest": sha256(data).hexdigest()}


def _spec() -> dict[str, Any]:
    return {
        "unit": "sample",
        "min_units": 2,
        "mid": "0.1",
        "uncertainty": "paired95",
        "rule": "interval",
        "direction": "min",
        "metric": "loss",
        "tolerance": "0.00000001",
        "stop": "fixed",
        "split": "fixed",
    }


@pytest.mark.parametrize("name", ["../x", "/x", "a/b", "a\\b", ".", "protocol", "x."])
def test_unsafe_name(name: str) -> None:
    with pytest.raises(Exception, match="INVALID_ARGUMENT"):
        _materials([{"name": name, **_body(b"x")}], _body(json.dumps(_spec()).encode()))


@pytest.mark.parametrize("field", list(_spec()))
def test_protocol_requires_every_field(field: str) -> None:
    spec = _spec()
    del spec[field]
    with pytest.raises(Exception, match="PROTOCOL_UNLOCKED"):
        _protocol(json.dumps(spec).encode())


def test_digest_and_duplicate() -> None:
    protocol = _body(json.dumps(_spec()).encode())
    item = {"name": "dev", **_body(b"original")}
    assert _materials([item], protocol)["input/dev"] == b"original"
    with pytest.raises(Exception, match="INVALID_ARGUMENT"):
        _materials([item, item], protocol)
    with pytest.raises(Exception, match="INTEGRITY_ERROR"):
        _materials([{**item, "content": b"altered"}], protocol)


class _Ledger:
    def __init__(self, directory: Path) -> None:
        self.task = RecordLocator(record_type="ResearchTask", record_id="t", revision=1)
        self.bound = self
        self.store = SimpleNamespace(run=directory)
        self.record: Any = None
        self.entries: dict[str, Any] = {}
        self.cap: int | None = None
        self.crash = True

    def latest(self) -> Any:
        if self.record is None:
            raise KeyError
        return self.record

    def read(self, ref: RecordLocator) -> Any:
        assert ref == self.task
        return self.latest()

    def append(self, record: Any) -> None:
        assert self.record is None
        self.record = record

    def limit(self, cap: int) -> None:
        assert self.cap in (None, cap)
        self.cap = cap

    def balance(self) -> Any:
        return SimpleNamespace(limit=self.cap)

    def evidence(self) -> list[Any]:
        return list(self.entries.values())

    def save(self, kind: str, name: str, data: bytes, digest: str) -> None:
        assert name.startswith(("input/", "runtime/"))
        assert name not in self.entries
        assert sha256(data).hexdigest() == digest
        self.entries[name] = SimpleNamespace(
            name=name, kind=kind, revision=1, body=data, content_sha256=digest
        )
        if self.crash:
            self.crash = False
            raise OSError("interrupted")


def test_partial_submit_recovery(tmp_path: Path) -> None:
    ledger = _Ledger(tmp_path)
    scope = ("tenant", "project", "t", 1)
    grant = RecordLocator(record_type="Grant", record_id="g", revision=1)
    protocol = _body(json.dumps(_spec()).encode())
    item = {"name": "dev", **_body(b'{"rows":[]}')}
    auth = {
        "model": ScientificRef(
            object_type="ModelProfile", object_id="local", content_version="model:v1:" + "a" * 64
        ),
        "limit": 50,
        "expires": 4102444800.0,
        "requirement_digest": sha256(b"compare").hexdigest(),
        "data": {"input/dev": item["digest"], "input/protocol": protocol["digest"]},
        "fields": [],
    }
    runtime = Runtime(lambda s: ledger, lambda s, g: auth, None, None)
    args = (scope, "compare", [item], protocol, grant, "k")
    assert runtime.submit(*args)["code"] == "STORE_UNAVAILABLE"
    assert ledger.record.status == "draft"
    assert set(ledger.entries) == {"input/dev"}
    changed = runtime.submit(scope, "different", [item], protocol, grant, "k")
    assert changed["code"] == "IDEMPOTENCY_CONFLICT"
    recovered = runtime.submit(*args)
    assert recovered["ok"]
    assert recovered["value"]["status"] == "planned"
    assert runtime.submit(*args) == recovered
    assert ledger.entries["input/protocol"].body == protocol["content"]
    assert ledger.cap == 50
    assert (
        runtime.submit(scope, "compare", [item], protocol, grant, "other")["code"] == "TASK_EXISTS"
    )
