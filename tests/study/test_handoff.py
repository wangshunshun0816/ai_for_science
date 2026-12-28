"""Transport through the real ledger with a fake endpoint and no credentials."""

import json
import os
import time
from typing import Any

import pytest

from danus_ai.bootstrap import build
from danus_ai.contracts.references import RecordLocator, ScientificRef
from danus_ai.storage import execution_store, task_ledger
from danus_ai.study.connector import generate, responses
from danus_ai.study.plan import digest, encode, material, ok
from tests.storage.test_candidate_slice import store as base_store  # noqa: F401

pytestmark = pytest.mark.skipif(os.getenv("DANUS_P13_TEST") != "1", reason="WSL only")


@pytest.mark.parametrize(
    "archived,mode",
    [
        (flag, case)
        for flag in (False, True)
        for case in ("match", "drift", "unknown", "over")
        if not (flag and case == "drift")
    ],
)
def test_handoff(request: pytest.FixtureRequest, mode: str, archived: bool) -> None:
    store = request.getfixturevalue("base_store")
    execution_store.upgrade(store)
    task_ledger.upgrade(store)
    scope = ("tenant", "project", "probe", 1)
    task = RecordLocator(record_type="ResearchTask", record_id="probe", revision=1)
    ledger = task_ledger.TaskLedger(execution_store.TaskFacts(store, "tenant", "project", task))
    grant = RecordLocator(record_type="AuthorizationGrant", record_id="probe", revision=1)
    profile = ScientificRef(
        object_type="ModelProfile",
        object_id="fake-snapshot",
        content_version="model:v1:" + digest(b"fake-snapshot"),
    )
    plan: dict[str, Any] = {
        "text": "local",
        "units": [
            {
                "id": "first",
                "spec": "integer product",
                "split": "final",
                "per_call": 1000,
                "max_output_tokens": 128,
                "templates": {"baseline": "A {spec}", "candidate": "B {spec}"},
            }
        ],
        "protocol": dict(
            unit="task",
            min_units=2,
            mid="0.05",
            direction="min",
            rule="interval",
            uncertainty="paired95",
            stop="fixed",
            split="fixed",
            metric="loss",
            tolerance="0.00000001",
        ),
    }
    plan["model"] = profile.object_id
    body = encode(plan)
    protocol = encode(plan["protocol"])
    sent: list[bytes] = []

    def authority(s: Any, ref: Any) -> dict[str, Any]:
        assert s == scope and ref == grant
        return dict(
            expires=time.time() + 600,
            requirement_digest=digest(plan["text"].encode()),
            model=profile,
            limit=12000,
            fields=["model", "input", "max_output_tokens"],
            data={"input/plan": digest(body), "input/protocol": digest(protocol)},
        )

    def send(payload: bytes) -> dict[str, Any]:
        sent.append(payload)
        if mode == "unknown":
            raise TimeoutError
        return {
            "model": "other" if mode == "drift" else profile.object_id,
            "usage": {"total_tokens": 1001 if mode == "over" else 61},
            "output": [
                {
                    "type": "message",
                    "content": [{"type": "output_text", "text": "def solve(x): return x*x"}],
                }
            ],
        }

    def replay(payload: bytes) -> dict[str, Any]:
        from danus_ai.study.member import ArchiveReplay
        from tests.study.test_member import receipt

        sent.append(payload)
        wire = receipt(
            profile.object_id,
            json.loads(payload)["input"],
            "def solve(x): return x*x",
            1001 if mode == "over" else 61,
            mode,
        )
        return ArchiveReplay(wire, "d", 50)(payload)

    api = build(store, authority, replay if archived else responses(send))
    ok(
        api.submit(
            scope,
            plan["text"],
            [{"name": "plan", **material(body)}],
            material(protocol),
            grant,
            "s",
        )
    )
    args = (api, ledger, scope, grant, profile, plan["units"][0], "baseline")
    with pytest.raises(ValueError):
        generate(*args)
    with pytest.raises(ValueError):
        generate(*args, approved_bound=lambda _: 1001)
    assert not sent and ledger.balance().reservations == 0
    for _ in range(2):
        if mode == "match":
            assert generate(*args, approved_bound=lambda _: 1000) == "def solve(x): return x*x"
        else:
            with pytest.raises(RuntimeError):
                generate(*args, approved_bound=lambda _: 1000)
    balance = ledger.balance()
    assert len(sent) == 1
    assert balance.held == (1000 if mode == "unknown" else 0)
    assert balance.spent == {"match": 61, "drift": 61, "unknown": 0, "over": 1001}[mode]
    assert balance.halted == (mode == "over")
    if mode == "drift":
        (response,) = [e for e in ledger.evidence() if e.name.endswith("/response")]
        assert json.loads(response.body)["model"] == "other"
