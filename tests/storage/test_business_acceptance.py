from __future__ import annotations

import json
import os
from dataclasses import FrozenInstanceError, replace
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from danus_ai.contracts.evaluation import EvaluationCampaign
from danus_ai.contracts.guards import ContractBlocked
from danus_ai.contracts.learning import OutcomeLearningRecord
from danus_ai.contracts.references import RecordLocator
from danus_ai.storage.candidates import CandidateStore
from danus_ai.storage.record_codec import BusinessRecord, digest_of, locator
from danus_ai.storage.records import Permit, RecordService
from danus_ai.storage.recovery import backup, restore
from tests.contracts.test_batch5 import NOW
from tests.storage.test_candidate_slice import store as store

pytestmark = pytest.mark.skipif(os.environ.get("DANUS_P13_TEST") != "1", reason="WSL")
DATA = json.loads((Path(__file__).parents[1] / "fixtures/r02_records.json").read_bytes())


@pytest.fixture(params=["OutcomeLearningRecord", "EvaluationCampaign"])
def record(request: pytest.FixtureRequest) -> BusinessRecord:
    if request.param == "OutcomeLearningRecord":
        return OutcomeLearningRecord.model_validate(DATA["OutcomeLearningRecord"])
    return EvaluationCampaign.model_validate(DATA["EvaluationCampaign"])


class FakeAuthority:
    def __init__(self, record: BusinessRecord) -> None:
        self.permit: Permit | None = Permit(
            "tenant",
            "project",
            locator(record),
            digest_of(record),
            "register",
            NOW + timedelta(hours=1),
        )
        self.calls: list[tuple[str, RecordLocator, datetime]] = []

    def resolve(self, operation: str, ref: RecordLocator, now: datetime) -> Permit | None:
        self.calls.append((operation, ref, now))
        return self.permit


def test_roundtrip(store: CandidateStore, record: BusinessRecord) -> None:
    auth = FakeAuthority(record)
    service = RecordService(store, auth, "tenant", "project")
    ref = locator(record)
    assert service.register(record, NOW) is True
    assert service.register(record, NOW) is False
    assert auth.calls == [("register", ref, NOW)] * 4
    assert auth.permit is not None
    with pytest.raises(FrozenInstanceError):
        setattr(auth.permit, "operation", "read")
    auth.permit = replace(auth.permit, operation="read")
    assert RecordService(store, auth, "tenant", "project").read(ref, NOW) == record
    assert auth.calls[-1] == ("read", ref, NOW)
    backup(store)
    clone = restore(store)
    reopened = RecordService(clone, auth, "tenant", "project")
    assert reopened.read(ref, NOW) == record
    auth.permit = None
    for reader in (service, reopened):
        with pytest.raises(ContractBlocked):
            reader.read(ref, NOW)
        with pytest.raises(ContractBlocked):
            reader.register(record, NOW)


@pytest.mark.parametrize("operation", ["register", "read"])
@pytest.mark.parametrize(
    "fault", ["absent", "operation", "expiry", "tenant", "project", "digest", "ref"]
)
def test_denied(store: CandidateStore, record: BusinessRecord, operation: str, fault: str) -> None:
    auth = FakeAuthority(record)
    service = RecordService(store, auth, "tenant", "project")
    ref = locator(record)
    if operation == "read":
        assert service.register(record, NOW) is True
    assert auth.permit is not None
    valid = replace(auth.permit, operation=operation)
    wrong_ref = ref.model_copy(update={"revision": ref.revision + 1})
    auth.permit = {
        "absent": None,
        "operation": replace(valid, operation="read" if operation == "register" else "register"),
        "expiry": replace(valid, expires_at=NOW),
        "tenant": replace(valid, tenant_id="other"),
        "project": replace(valid, project_id="side"),
        "digest": replace(valid, digest="0" * 64),
        "ref": replace(valid, ref=wrong_ref),
    }[fault]
    with pytest.raises(ContractBlocked):
        service.read(ref, NOW) if operation == "read" else service.register(record, NOW)
    assert auth.calls[-1] == (operation, ref, NOW)
