import os
from contextlib import closing
from dataclasses import replace

import pytest

from danus_ai.contracts import validate_object
from danus_ai.contracts.evaluation import ProductUseEvent
from danus_ai.contracts.guards import ContractBlocked
from danus_ai.contracts.references import ScientificRef
from danus_ai.storage.adoption import ScopedAdoption, resolve_adopted_candidate
from danus_ai.storage.candidates import CandidateStore
from danus_ai.storage.migration import upgrade
from danus_ai.storage.online_restore import restore_next
from tests.contracts.test_batch5 import NOW
from tests.storage.test_candidate_slice import DRAFT, grant, save
from tests.storage.test_candidate_slice import store as store
from tests.storage.test_verified_restore import target as target

pytestmark = pytest.mark.skipif(
    os.environ.get("DANUS_P13_TEST") != "1",
    reason="Requires the signed WSL isolated test path and umask 077",
)


@pytest.fixture
def restored(store: CandidateStore, target: CandidateStore) -> tuple[ScientificRef, ScientificRef]:
    with closing(store._connect(store.database)) as db:
        upgrade(db)
    first = save(store)
    changed = DRAFT.model_copy(update={"prediction": "A different scientific prediction"})
    second = store.save(changed, grant(store, first, write=True), NOW, existing_id=first.object_id)
    assert first.object_id == second.object_id and first.content_version != second.content_version

    for ref in (first, second):
        read = grant(store, ref)
        write = grant(target, ref, write=True)
        restore_next(store, target, read, write, NOW)
    return first, second


def test_adoption(
    target: CandidateStore,
    restored: tuple[ScientificRef, ScientificRef],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first, second = restored
    read = grant(target, second)
    locator = {"record_id": "use", "revision": 1}
    payload = {
        "locator": {**locator, "record_type": "ProductUseEvent"},
        "product_ref": second.model_dump(),
        "adopted": True,
        "human_ref": {**locator, "record_type": "PersonalAccount", "record_id": "owner"},
        "reason": "Selected after scientific review",
        "follow_up": "Validate experimentally",
    }
    event = validate_object("ProductUseEvent", payload, trusted=True)
    assert isinstance(event, ProductUseEvent)
    trusted = ScopedAdoption("tenant", "project", ProductUseEvent.model_validate(payload))
    assert event is not trusted.event
    view = resolve_adopted_candidate(target, event, trusted, read, NOW)
    assert view.prediction == "A different scientific prediction"

    with pytest.raises(ContractBlocked):
        resolve_adopted_candidate(target, event, None, read, NOW)

    rejected = ProductUseEvent.model_validate({**payload, "adopted": False})
    with pytest.raises(ContractBlocked):
        resolve_adopted_candidate(target, event, replace(trusted, event=rejected), read, NOW)
    with pytest.raises(ContractBlocked):
        resolve_adopted_candidate(target, rejected, replace(trusted, event=rejected), read, NOW)

    spoof = ProductUseEvent.model_validate({**payload, "product_ref": first.model_dump()})
    with pytest.raises(ContractBlocked):
        resolve_adopted_candidate(target, spoof, trusted, grant(target, first), NOW)

    stale = grant(target, second)
    wrong = grant(target, first)
    with pytest.raises(ContractBlocked):
        resolve_adopted_candidate(target, event, trusted, stale, NOW)
    with pytest.raises(ContractBlocked):
        resolve_adopted_candidate(target, event, trusted, wrong, NOW)

    cross = grant(target, second, project="side")
    with pytest.raises(ContractBlocked):
        resolve_adopted_candidate(target, event, trusted, cross, NOW)

    read = grant(target, second)
    tampered = view.model_copy(update={"prediction": DRAFT.prediction})
    monkeypatch.setattr(CandidateStore, "query", lambda *args, **kwargs: tampered)
    with pytest.raises(ContractBlocked):
        resolve_adopted_candidate(target, event, trusted, read, NOW)


@pytest.mark.parametrize("change", ["human_ref", "reason"])
def test_same_reference_forgery(
    store: CandidateStore, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    ref = save(store)
    read = grant(store, ref)
    event = ProductUseEvent.model_validate(
        {
            "locator": {"record_type": "ProductUseEvent", "record_id": "use", "revision": 1},
            "product_ref": ref,
            "adopted": True,
            "human_ref": {"record_type": "PersonalAccount", "record_id": "owner", "revision": 1},
            "reason": "reviewed",
            "follow_up": "replicate",
        }
    )
    anchor = ScopedAdoption("tenant", "project", event.model_copy(deep=True))
    forged = event.model_copy(
        update={
            change: "inferred"
            if change == "reason"
            else event.human_ref.model_copy(update={"record_id": "other"})
        }
    )

    def forbidden(*args: object) -> None:
        pytest.fail("forged adoption reached query")

    monkeypatch.setattr(store, "query", forbidden)
    with pytest.raises(ContractBlocked, match="Record differs from trusted record"):
        resolve_adopted_candidate(store, forged, anchor, read, NOW)
