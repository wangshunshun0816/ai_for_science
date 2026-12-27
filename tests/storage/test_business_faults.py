import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace

import pytest

from danus_ai.contracts.evaluation import EvaluationCampaign, ProductUseEvent
from danus_ai.contracts.guards import ContractBlocked
from danus_ai.contracts.learning import OutcomeLearningRecord
from danus_ai.storage.candidates import CandidateStore
from danus_ai.storage.record_codec import digest_of, encode
from danus_ai.storage.recovery import backup, restore
from tests.contracts.test_batch5 import NOW
from tests.contracts.test_q04_q05 import manifest
from tests.storage.test_business_acceptance import DATA
from tests.storage.test_business_flow import Ledger, audit_source, service
from tests.storage.test_candidate_slice import grant, save
from tests.storage.test_candidate_slice import store as store

pytestmark = pytest.mark.skipif(os.environ.get("DANUS_P13_TEST") != "1", reason="WSL")
LEARN = OutcomeLearningRecord.model_validate(DATA["OutcomeLearningRecord"])
CAMP = EvaluationCampaign.model_validate(DATA["EvaluationCampaign"])


@pytest.mark.parametrize("kind", ["learning", "campaign", "use", "manifest"])
def test_trigger(store: CandidateStore, kind: str) -> None:
    ref = save(store)
    read = grant(store, ref)
    use = ProductUseEvent.model_validate(
        DATA["ProductUseEvent"] | {"human_ref": read.ownership.account, "product_ref": ref}
    )
    old = LEARN.model_copy(
        update={"locator": LEARN.locator.model_copy(update={"record_id": "old"})}
    )
    db = service(store, Ledger(old, LEARN, CAMP, use, manifest()))
    db.register(old, NOW)
    with store._transaction(write=True) as sql:
        sql.execute(
            "CREATE TRIGGER unexpected AFTER INSERT ON business_record BEGIN "
            "DELETE FROM business_record WHERE object_id='old'; END"
        )
    with pytest.raises(ValueError):
        if kind == "use":
            db.register_use(use, read, NOW)
        elif kind == "manifest":
            port = audit_source()
            db.register_manifest(manifest(), port.auth, port, NOW)
        else:
            db.register(LEARN if kind == "learning" else CAMP, NOW)
    with store._transaction(write=True) as sql:
        sql.execute("DROP TRIGGER unexpected")
    assert db.read(old.locator, NOW) == old


def test_snapshot_rebind(store: CandidateStore) -> None:
    save(store)
    service(store, Ledger(LEARN)).register(LEARN, NOW)
    path = backup(store)
    with closing(store._connect(path / "control.db")) as db:
        db.execute("BEGIN IMMEDIATE")
        with db:
            db.execute("PRAGMA defer_foreign_keys=ON")
            for table in ("candidate_version", "artifact_binding"):
                db.execute(f"UPDATE {table} SET object_id='replaced'")
    with pytest.raises(ValueError):
        restore(store)


def test_snapshot_remove(store: CandidateStore) -> None:
    db = service(store, Ledger(LEARN, CAMP))
    db.register(LEARN, NOW)
    db.register(CAMP, NOW)
    path = backup(store)
    with closing(store._connect(path / "control.db")) as sql:
        sql.execute("DELETE FROM business_record WHERE kind='EvaluationCampaign'")
    with pytest.raises(ValueError, match="manifest mismatch"):
        restore(store)


def test_concurrent_retry_conflict(store: CandidateStore) -> None:
    db = service(store, Ledger(LEARN))
    with ThreadPoolExecutor(2) as pool:
        fs = [pool.submit(db.register, LEARN, NOW) for _ in range(2)]
        assert sorted(f.result(timeout=30) for f in fs) == [False, True]
    altered = LEARN.model_copy(update={"facts": ["changed"]})
    other = service(store, Ledger(altered))
    with pytest.raises(ContractBlocked, match="CONFLICT"):
        other.register(altered, NOW)
    assert db.read(LEARN.locator, NOW) == LEARN
    with store._transaction(write=True) as sql:
        sql.execute(
            "UPDATE business_record SET body=?,digest=?", (encode(altered), digest_of(altered))
        )
    with pytest.raises(ContractBlocked, match="UNAVAILABLE"):
        db.read(LEARN.locator, NOW)


def test_reject_false_adoption(store: CandidateStore) -> None:
    ref = save(store)
    read = grant(store, ref)
    negative = ProductUseEvent.model_validate(
        DATA["ProductUseEvent"]
        | {"human_ref": read.ownership.account, "product_ref": ref, "adopted": False}
    )
    ledger = Ledger(negative)
    db = service(store, ledger)
    key = ("register", negative.locator.model_dump_json())
    permit = ledger.allowed[key]
    ledger.allowed[key] = replace(permit, human=None)
    with pytest.raises(ContractBlocked, match="ATTESTATION"):
        db.register_use(negative, read, NOW)
    ledger.allowed[key] = permit
    assert db.register_use(negative, read, NOW)
    assert not db.use_event(negative.locator, read, NOW).adopted
    with pytest.raises(ContractBlocked):
        db.adopted(negative, read, NOW)
