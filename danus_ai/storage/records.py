"""Internal service only. Session scope, clock and authority are host dependencies."""

import re
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from threading import RLock
from typing import Protocol

from danus_ai.contracts.audit_evidence import AuditReader, check_release_evidence
from danus_ai.contracts.evaluation import (
    EvaluationCampaign,
    ProductUseEvent,
    check_evaluation_campaign,
)
from danus_ai.contracts.guards import ContractBlocked
from danus_ai.contracts.learning import OutcomeLearningRecord, require_learning_target
from danus_ai.contracts.messages import AuthorizedDelegation
from danus_ai.contracts.references import RecordLocator
from danus_ai.contracts.signing import ReleaseManifestBody

from . import _record_rows as rows
from .adoption import ScopedAdoption, resolve_adopted_candidate
from .candidates import CandidateStore, CandidateView
from .record_codec import BusinessRecord, decode, encode, locator


@dataclass(frozen=True)
class Permit:
    tenant_id: str
    project_id: str
    ref: RecordLocator
    digest: str
    operation: str
    expires_at: datetime
    human: RecordLocator | None = None


class Authority(Protocol):
    """Independent decision bound to current principal and approved canonical bytes.
    Never construct the permit by reflecting a submitted body or its digest.
    """

    def resolve(self, operation: str, ref: RecordLocator, now: datetime, /) -> Permit | None: ...


class SessionPermits:
    """One host-authenticated session. Load only independently issued decisions.

    Permit issuance is deliberately external. Restart with an empty set and
    repopulate from the authority, never from the restored application rows.
    """

    def __init__(self, grants: tuple[Permit, ...] = ()) -> None:
        self._lock = RLock()
        self._current: dict[tuple[str, str], Permit] = {}
        self.refresh(grants)

    def refresh(self, grants: tuple[Permit, ...]) -> None:
        from copy import deepcopy

        new: dict[tuple[str, str], Permit] = {}
        for grant in deepcopy(grants):
            key = grant.operation, grant.ref.model_dump_json()
            if key in new:
                raise ValueError("Ambiguous session decision")
            new[key] = grant
        with self._lock:
            self._current = new

    def resolve(self, operation: str, ref: RecordLocator, now: datetime) -> Permit | None:
        from copy import deepcopy

        with self._lock:
            return deepcopy(self._current.get((operation, ref.model_dump_json())))


@dataclass(frozen=True)
class RecordService:
    store: CandidateStore
    authority: Authority
    tenant_id: str
    project_id: str

    def _permit(self, op: str, ref: RecordLocator, now: datetime) -> Permit:
        if now.utcoffset() is None:
            raise ContractBlocked("UTC_REQUIRED")
        ref = RecordLocator.model_validate(ref)
        p = self.authority.resolve(op, ref, now)
        if (
            type(p) is not Permit
            or RecordLocator.model_validate(p.ref) != ref
            or p.operation != op
            or (p.tenant_id, p.project_id) != (self.tenant_id, self.project_id)
            or not isinstance(p.expires_at, datetime)
            or p.expires_at.utcoffset() is None
            or now >= p.expires_at
            or not isinstance(p.digest, str)
            or not re.fullmatch("[0-9a-f]{64}", p.digest)
        ):
            raise ContractBlocked("RECORD_NOT_AUTHORIZED")
        return p

    def _key(self, r: RecordLocator) -> rows.Key:
        return self.tenant_id, self.project_id, r.record_type, r.record_id, r.revision

    def _write(
        self,
        record: BusinessRecord,
        now: datetime,
        *,
        read: AuthorizedDelegation | None = None,
        audit: AuditReader | None = None,
    ) -> bool:
        body = encode(record)
        ref = locator(record)
        record = decode(ref, body)
        approved = self._permit("register", ref, now)
        if sha256(body).hexdigest() != approved.digest:
            raise ContractBlocked("UNAPPROVED_BODY")
        if isinstance(record, ProductUseEvent):
            if (
                read is None
                or approved.human != record.human_ref
                or read.grant.context.on_behalf_of_account != record.human_ref.record_id
                or read.ownership.account != record.human_ref
            ):
                raise ContractBlocked("HUMAN_ATTESTATION_REQUIRED")
            self._scope(read)
            self.store.query(record.product_ref, read, now)
        elif isinstance(record, ReleaseManifestBody):
            if audit is None or read is None:
                raise ContractBlocked("AUDIT_REQUIRED")
            self._scope(read)
            check_release_evidence(record, read, now, audit)
        with self.store._transaction(write=True) as db:
            if self._permit("register", ref, now) != approved:
                raise ContractBlocked("RECORD_AUTHORITY_CHANGED")
            rows.initialize(db)
            try:
                return rows.append(db, self._key(ref), body, approved.digest)
            except ValueError as exc:
                raise ContractBlocked("RECORD_CONFLICT") from exc

    def _scope(self, read: AuthorizedDelegation) -> None:
        ctx = read.request_context
        if (ctx.tenant_id, ctx.project_id) != (self.tenant_id, self.project_id):
            raise ContractBlocked("PROJECT_MISMATCH")

    def register(self, record: BusinessRecord, now: datetime) -> bool:
        if not isinstance(record, (OutcomeLearningRecord, EvaluationCampaign)):
            raise ContractBlocked("SPECIALIZED_REGISTRATION_REQUIRED")
        return self._write(record, now)

    def register_use(
        self, event: ProductUseEvent, read: AuthorizedDelegation, now: datetime
    ) -> bool:
        if type(event) is not ProductUseEvent:
            raise ContractBlocked("USE_EVENT_REQUIRED")
        return self._write(event, now, read=read)

    def register_manifest(
        self, m: ReleaseManifestBody, auth: AuthorizedDelegation, audit: AuditReader, now: datetime
    ) -> bool:
        if type(m) is not ReleaseManifestBody:
            raise ContractBlocked("MANIFEST_REQUIRED")
        return self._write(m, now, read=auth, audit=audit)

    def _load(self, ref: RecordLocator, now: datetime) -> BusinessRecord:
        with self.store._transaction() as db:
            permit = self._permit("read", ref, now)
            try:
                item = rows.fetch(db, self._key(ref))
                if (
                    item is None
                    or item[1] != permit.digest
                    or sha256(item[0]).hexdigest() != permit.digest
                ):
                    raise ValueError("invalid anchor")
                return decode(ref, item[0])
            except ValueError as exc:
                raise ContractBlocked("RECORD_UNAVAILABLE") from exc

    def read(self, ref: RecordLocator, now: datetime) -> BusinessRecord:
        if ref.record_type not in {"OutcomeLearningRecord", "EvaluationCampaign"}:
            raise ContractBlocked("SPECIALIZED_READ_REQUIRED")
        return self._load(ref, now)

    def learning_for(
        self, submitted: OutcomeLearningRecord, campaign: EvaluationCampaign, now: datetime
    ) -> OutcomeLearningRecord:
        stored = self.read(campaign.locator, now)
        learning = self.read(submitted.locator, now)
        if not isinstance(stored, EvaluationCampaign) or not isinstance(
            learning, OutcomeLearningRecord
        ):
            raise ContractBlocked("LEARNING_TARGET_REQUIRED")
        check_evaluation_campaign(campaign, stored)
        require_learning_target(submitted, learning, stored.locator)
        if learning.scope_ref != stored.frozen_scope_ref:
            raise ContractBlocked("SCOPE_MISMATCH")
        return learning

    def use_event(
        self, ref: RecordLocator, read: AuthorizedDelegation, now: datetime
    ) -> ProductUseEvent:
        self._scope(read)
        event = self._load(ref, now)
        if not isinstance(event, ProductUseEvent):
            raise ContractBlocked("USE_EVENT_REQUIRED")
        self.store.query(event.product_ref, read, now)
        return event

    def adopted(
        self, event: ProductUseEvent, read: AuthorizedDelegation, now: datetime
    ) -> CandidateView:
        self._scope(read)
        saved = self._load(event.locator, now)
        if not isinstance(saved, ProductUseEvent):
            raise ContractBlocked("USE_EVENT_REQUIRED")
        trusted = ScopedAdoption(self.tenant_id, self.project_id, saved)
        return resolve_adopted_candidate(self.store, event, trusted, read, now)

    def manifest(
        self, ref: RecordLocator, auth: AuthorizedDelegation, audit: AuditReader, now: datetime
    ) -> ReleaseManifestBody:
        self._scope(auth)
        value = self._load(ref, now)
        if not isinstance(value, ReleaseManifestBody):
            raise ContractBlocked("MANIFEST_REQUIRED")
        check_release_evidence(value, auth, now, audit)
        return value
