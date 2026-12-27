"""Synthetic audit assignment and grants over real, restored WAL material."""

import json
import os
from contextlib import closing
from copy import deepcopy
from dataclasses import replace
from uuid import UUID

import pytest

from danus_ai.contracts import check_audit_report, require_audit_result
from danus_ai.contracts.audit_evidence import AuditMaterialVersion
from danus_ai.contracts.evaluation import ProductUseEvent
from danus_ai.contracts.guards import ContractBlocked, RequestContext
from danus_ai.contracts.messages import authorize_delegated_request
from danus_ai.contracts.references import ScientificRef
from danus_ai.storage import candidates
from danus_ai.storage.adoption import ScopedAdoption, resolve_adopted_candidate
from danus_ai.storage.candidates import CandidateStore, _authorize, _digest, _ScopedPort
from danus_ai.storage.migration import upgrade
from danus_ai.storage.online_restore import restore_next
from tests.contracts.test_audit_evidence import DATA, AuditSource
from tests.contracts.test_batch5 import NOW
from tests.storage.test_candidate_slice import grant, save
from tests.storage.test_candidate_slice import store as store
from tests.storage.test_verified_restore import target as target

pytestmark = pytest.mark.skipif(os.environ.get("DANUS_P13_TEST") != "1", reason="WSL isolated only")


class StoredAudit(AuditSource):
    """No full-record API exposed to ordinary query callers."""

    def __init__(self, db: CandidateStore, ref: ScientificRef) -> None:
        super().__init__()
        self.db = db
        self.read = grant(db, ref)
        self.audit_query = self.audit_query.model_copy(update={"target_ref": ref})
        assert self.assignment and self.grant
        self.assignment = replace(self.assignment, query=self.audit_query, material_refs=(ref,))
        current = self.grant.model_copy(update={"target_refs": [ref, self.scope_ref]})
        self.grant = current
        self.auth = authorize_delegated_request(
            current.context, current, current.locator, current.context.lease_ref, "read", NOW, self
        )
        profile = deepcopy(DATA["AuditProfile"])
        profile["required_materials"] = [ref.model_dump()]
        self.put(self.profile, profile)
        report = deepcopy(DATA["AuditReportRecord"])
        report["target_ref"] = ref.model_dump()
        report["draft"]["reviewed_refs"] = [ref.model_dump()]
        self.put(self.report_ref, report)

    def _checked_digest(self, ctx: RequestContext, ref: ScientificRef) -> str:
        with self.db._transaction() as db:
            port = _ScopedPort(db, self.db.authorities, self.read.request_context)
            current = _authorize(self.read, port, "references.resolve", "read", NOW)
            if (ctx.tenant_id, ctx.project_id) != (
                current.tenant_id,
                current.project_id,
            ) or ref not in self.read.grant.target_refs:
                raise ContractBlocked("JOINT_SCOPE")
            digest = _digest(db, current, ref)
            if digest is None:
                raise ContractBlocked("JOINT_MISSING")
            return digest

    def audit_material_version(
        self, ctx: RequestContext, ref: ScientificRef, /
    ) -> AuditMaterialVersion:
        self.material_reads.append("snapshot")
        return AuditMaterialVersion(ref, self.owner, self._checked_digest(ctx, ref))

    def audit_material_body(self, ctx: RequestContext, ref: ScientificRef, /) -> object:
        self.material_reads.append("body")
        return json.loads(self.db._read_artifact(self._checked_digest(ctx, ref)))


def test_audit_after_replay(store: CandidateStore, target: CandidateStore) -> None:
    ref = save(store)
    with closing(store._connect(store.database)) as db:
        upgrade(db)
    assert restore_next(store, target, grant(store, ref), grant(target, ref, write=True), NOW) == (
        1,
        1,
    )
    port = StoredAudit(target, ref)
    checked = check_audit_report(port.audit_query, port.auth, NOW, port)
    assert checked.qualification == "evidence_checked_only"
    require_audit_result(port.audit_query, checked, port.auth, NOW, port)
    assert port.material_reads == ["snapshot", "body"] * 2
    port.material_reads.clear()
    port.unavailable = ref
    with pytest.raises(ContractBlocked):
        check_audit_report(port.audit_query, port.auth, NOW, port)
    assert not port.material_reads
    port.unavailable = None
    path = target.artifacts / port._checked_digest(port.auth.request_context, ref)
    path.write_bytes(path.read_bytes() + b" ")
    with pytest.raises(ValueError, match="digest mismatch"):
        require_audit_result(port.audit_query, checked, port.auth, NOW, port)


def test_same_ref_other_project(store: CandidateStore, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(candidates, "uuid4", lambda: UUID(int=12))
    ref = save(store)
    assert save(store, project="side") == ref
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
    trusted = ScopedAdoption("tenant", "project", event.model_copy(deep=True))
    wrong = grant(store, ref, project="side")
    assert store.query(ref, wrong, NOW).object_id == ref.object_id

    def forbidden(*args: object) -> None:
        pytest.fail("cross-project read")

    monkeypatch.setattr(store, "_read_artifact", forbidden)
    with pytest.raises(ContractBlocked, match="ADOPTION_SCOPE_MISMATCH"):
        resolve_adopted_candidate(store, event, trusted, wrong, NOW)


def test_recheck_lost_read_authority(
    store: CandidateStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    ref = save(store)
    port = StoredAudit(store, ref)
    result = check_audit_report(port.audit_query, port.auth, NOW, port)
    port.material_reads.clear()

    def forbidden(*args: object) -> None:
        pytest.fail("Revoked grant opened audit material")

    monkeypatch.setattr(store, "_read_artifact", forbidden)
    monkeypatch.setattr(store.authorities, "grant", None)
    with pytest.raises(ContractBlocked, match="DELEGATION_INVALID"):
        require_audit_result(port.audit_query, result, port.auth, NOW, port)
    assert port.material_reads == ["snapshot"]
