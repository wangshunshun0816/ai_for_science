"""Trusted ports simulated at the edge, storage and contract checks run unchanged."""

import os
from contextlib import closing
from datetime import datetime, timedelta

import pytest

from danus_ai.contracts.audit_evidence import ReleaseEvidenceBinding
from danus_ai.contracts.evaluation import EvaluationCampaign, ProductUseEvent
from danus_ai.contracts.guards import ContractBlocked
from danus_ai.contracts.learning import OutcomeLearningRecord
from danus_ai.contracts.references import RecordLocator
from danus_ai.storage.candidates import CandidateStore
from danus_ai.storage.migration import downgrade, upgrade
from danus_ai.storage.record_codec import BusinessRecord, digest_of, locator
from danus_ai.storage.records import Permit, RecordService
from danus_ai.storage.recovery import backup, restore
from tests.contracts.test_audit_evidence import AuditSource
from tests.contracts.test_batch5 import NOW
from tests.contracts.test_q04_q05 import manifest
from tests.storage.test_business_acceptance import DATA
from tests.storage.test_candidate_slice import grant, save
from tests.storage.test_candidate_slice import store as store

pytestmark = pytest.mark.skipif(os.environ.get("DANUS_P13_TEST") != "1", reason="WSL isolated")


class Ledger:
    def __init__(self, *values: BusinessRecord) -> None:
        self.allowed: dict[tuple[str, str], Permit] = {}
        for value in values:
            for op in ("register", "read"):
                ref = locator(value)
                self.allowed[op, ref.model_dump_json()] = Permit(
                    "tenant",
                    "project",
                    ref,
                    digest_of(value),
                    op,
                    NOW + timedelta(minutes=5),
                    value.human_ref if isinstance(value, ProductUseEvent) else None,
                )

    def resolve(self, op: str, ref: RecordLocator, at: datetime) -> Permit | None:
        return self.allowed.get((op, ref.model_dump_json()))


def service(store: CandidateStore, ledger: Ledger) -> RecordService:
    return RecordService(store, ledger, "tenant", "project")


def audit_source() -> AuditSource:
    m = manifest()
    source = AuditSource()
    source.put(m.release_ref, m.model_dump())
    for ref in (m.evidence_snapshot_ref, *m.check_report_refs):
        source.put(
            ref, {"locator": ref.model_dump(), "scope": m.scope.model_dump(), "result": "checked"}
        )
    source.release_binding = ReleaseEvidenceBinding(
        m.release_ref, source.owner, m.evidence_snapshot_ref, m.scope, tuple(m.check_report_refs)
    )
    return source


def test_four_records(store: CandidateStore) -> None:
    a = audit_source()
    candidate = save(store)
    read = grant(store, candidate)
    event = ProductUseEvent.model_validate(
        DATA["ProductUseEvent"] | {"product_ref": candidate, "human_ref": read.ownership.account}
    )
    learning = OutcomeLearningRecord.model_validate(DATA["OutcomeLearningRecord"])
    campaign = EvaluationCampaign.model_validate(DATA["EvaluationCampaign"])
    m = manifest()
    ledger = Ledger(event, learning, campaign, m)
    db = service(store, ledger)
    for expected in (True, False):
        assert db.register(campaign, NOW) is expected
        assert db.register(learning, NOW) is expected
        assert db.register_use(event, read, NOW) is expected
        assert db.register_manifest(m, a.auth, a, NOW) is expected
    with closing(store._connect(store.database)) as sql:
        upgrade(sql)
    backup(store)
    clone = restore(store)
    for instance in (store, clone):
        reader = service(instance, ledger)
        read = grant(instance, candidate)
        assert reader.learning_for(learning, campaign, NOW) == learning
        assert reader.use_event(event.locator, read, NOW) == event
        assert reader.adopted(event, read, NOW).content_version == candidate.content_version
        saved = reader.manifest(m.release_ref, a.auth, a, NOW)
        assert saved.release_manifest_hash == m.release_manifest_hash
    with closing(clone._connect(clone.database)) as sql:
        downgrade(sql)
    assert reader.read(campaign.locator, NOW) == campaign
    a.bodies[a.key(m.check_report_refs[0])]["result"] = "tamper"
    with pytest.raises(ContractBlocked, match="BODY_MISMATCH"):
        reader.manifest(m.release_ref, a.auth, a, NOW)
    with pytest.raises(ContractBlocked):
        reader.read(m.release_ref, NOW)
    del ledger.allowed["read", event.locator.model_dump_json()]
    with pytest.raises(ContractBlocked):
        reader.adopted(event, read, NOW)


def test_session_and_revision(store: CandidateStore) -> None:
    from danus_ai.storage.records import SessionPermits

    learning = OutcomeLearningRecord.model_validate(DATA["OutcomeLearningRecord"])
    campaign = EvaluationCampaign.model_validate(DATA["EvaluationCampaign"])
    next_campaign = campaign.model_copy(
        update={"locator": campaign.locator.model_copy(update={"revision": 2})}
    )
    ledger = Ledger(learning, campaign, next_campaign)
    trusted = SessionPermits(tuple(ledger.allowed.values()))
    db = RecordService(store, trusted, "tenant", "project")
    for row in (learning, campaign, next_campaign):
        db.register(row, NOW)
    assert db.learning_for(learning, campaign, NOW) == learning
    assert db.read(next_campaign.locator, NOW) == next_campaign
    with pytest.raises(ContractBlocked):
        db.learning_for(learning, next_campaign, NOW)
    with pytest.raises(ContractBlocked):
        db.learning_for(learning.model_copy(update={"facts": ["invented"]}), campaign, NOW)
    trusted.refresh(())
    with pytest.raises(ContractBlocked):
        db.read(learning.locator, NOW)


def test_revoke_while_waiting(store: CandidateStore) -> None:
    campaign = EvaluationCampaign.model_validate(DATA["EvaluationCampaign"])

    class Revoked(Ledger):
        def resolve(self, op: str, ref: RecordLocator, at: datetime) -> Permit | None:
            return self.allowed.pop((op, ref.model_dump_json()), None)

    db = service(store, Revoked(campaign))
    with pytest.raises(ContractBlocked):
        db.register(campaign, NOW)
    with pytest.raises(ContractBlocked, match="UNAVAILABLE"):
        db.read(campaign.locator, NOW)
