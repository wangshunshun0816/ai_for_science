import os
from contextlib import closing

import pytest
from pydantic import ValidationError

from danus_ai.contracts import validate_object
from danus_ai.contracts.guards import ContractBlocked
from danus_ai.contracts.references import RecordLocator, ScientificRef
from danus_ai.contracts.role_outputs import ExplorationOutput, RoleOutputEnvelope, StrategyOutput
from danus_ai.storage.candidates import CandidateStore
from danus_ai.storage.migration import upgrade
from danus_ai.storage.recovery import backup, restore
from tests.contracts.test_batch5 import NOW
from tests.storage.test_candidate_slice import DRAFT, grant
from tests.storage.test_candidate_slice import store as store

pytestmark = pytest.mark.skipif(
    os.environ.get("DANUS_P13_TEST") != "1",
    reason="Requires the signed WSL isolated test path and umask 077",
)


def envelope(output: ExplorationOutput | StrategyOutput) -> RoleOutputEnvelope:
    raw = RoleOutputEnvelope(
        contract_ref=RecordLocator(
            record_type="RoleOutputContract", record_id=output.role, revision=1
        ),
        output=output,
    )
    parsed = validate_object("RoleOutputEnvelope", raw.model_dump_json())
    assert isinstance(parsed, RoleOutputEnvelope)
    return parsed


def assert_exact_read(store: CandidateStore, ref: ScientificRef) -> None:
    result = store.query(ref, grant(store, ref), NOW)
    assert (result.object_id, result.content_version) == (ref.object_id, ref.content_version)
    mismatched = ref.model_copy(update={"content_version": "candidate:v1:" + "0" * 64})
    with pytest.raises(ContractBlocked):
        store.query(mismatched, grant(store, ref), NOW)


def test_joint_roles_backup_restore(store: CandidateStore) -> None:
    exploration = envelope(
        ExplorationOutput(
            role="A2",
            candidates=[DRAFT],
            source_refs=[],
            exploration_run_refs=[],
            limitations=[],
            no_candidate_reason=None,
        )
    )
    assert isinstance(exploration.output, ExplorationOutput)
    (draft,) = exploration.output.candidates
    assert draft == DRAFT
    ref = store.save(draft, grant(store, draft.scope_ref, write=True), NOW)
    assert_exact_read(store, ref)

    with closing(store._connect(store.database)) as db:
        upgrade(db)
    backup(store)
    restored = restore(store)
    assert_exact_read(restored, ref)

    strategy = envelope(
        StrategyOutput(
            role="A1",
            ranked_candidates=[ref],
            unselected_candidates=[],
            rationale="Rank the recovered exploration candidate.",
            plan=None,
            pending_approvals=[],
            unresolved=[],
            pcr_reason=None,
        )
    )
    assert isinstance(strategy.output, StrategyOutput)
    assert strategy.output.ranked_candidates == [ref]
    (ranked,) = strategy.output.ranked_candidates
    assert_exact_read(restored, ranked)


def test_malformed_exploration_envelope() -> None:
    with pytest.raises(ValidationError, match="EXPLORATION_RESULT_MISMATCH"):
        validate_object(
            "RoleOutputEnvelope",
            {
                "contract_ref": {
                    "record_type": "RoleOutputContract",
                    "record_id": "A2",
                    "revision": 1,
                },
                "output": {
                    "role": "A2",
                    "candidates": [DRAFT.model_dump(mode="json")],
                    "source_refs": [],
                    "exploration_run_refs": [],
                    "limitations": [],
                    "no_candidate_reason": "No candidates found.",
                },
            },
        )
