"""One exact authorized candidate per transaction. Never accept a caller cursor."""

from datetime import datetime
from hashlib import sha256

from danus_ai.contracts.canonicalization import canonicalize
from danus_ai.contracts.first_objects import CandidateRecord
from danus_ai.contracts.guards import ContractBlocked
from danus_ai.contracts.messages import AuthorizedDelegation
from danus_ai.contracts.projections import validate_candidate_version
from danus_ai.contracts.references import ScientificRef

from .candidates import CandidateStore, _authorize, _digest, _insert_verified, _ScopedPort
from .online_audit import _read_verified_rows
from .progress import advance, read_position, rewind, source_epoch


def restore_next(
    source: CandidateStore,
    target: CandidateStore,
    read: AuthorizedDelegation,
    write: AuthorizedDelegation,
    now: datetime,
) -> tuple[int, int]:
    """Return scoped sequence and number inserted. Replay is idempotent.

    The source writer lock pins the journal until the target commits. A crash
    before the first epoch marker commits can cause replay, never a skipped row.
    Files precede SQL commit. A rolled-back unindexed artifact is not a record.
    """
    if source.database.samefile(target.database):
        raise ValueError("Restore requires distinct databases")
    with source._transaction(write=True) as src, target._transaction(write=True) as dst:
        origin = _ScopedPort(src, source.authorities, read.request_context)
        receiver = _ScopedPort(dst, target.authorities, write.request_context)
        left = _authorize(read, origin, "references.resolve", "read", now)
        right = _authorize(write, receiver, "candidate.write", "write", now)
        tenant, project = left.tenant_id, left.project_id
        if (tenant, project) != (right.tenant_id, right.project_id):
            raise ContractBlocked("RESTORE_SCOPE_MISMATCH")
        shared = [
            r
            for r in read.grant.target_refs
            if isinstance(r, ScientificRef)
            and r.object_type == "CandidateHypothesis"
            and r in write.grant.target_refs
        ]
        if not shared:
            raise ContractBlocked("RESTORE_REFERENCE_REQUIRED")
        epoch = source_epoch(src)
        # A physical clone may share a marker with the original. Bind both.
        stat = source.database.stat()
        identity = sha256(f"{stat.st_dev}:{stat.st_ino}:{epoch}".encode()).hexdigest()[:32]
        rows = _read_verified_rows(src, tenant, project)
        start = read_position(dst, tenant, project, identity)
        # A journal can also be rebuilt in place without dropping its marker.
        # Only skip a prefix if every exact pair is still present at destination.
        if start and (
            not any(row[0] == start for row in rows)
            or any(
                _digest(
                    dst,
                    right,
                    ScientificRef(
                        object_type="CandidateHypothesis", object_id=oid, content_version=version
                    ),
                )
                != digest
                for seq, oid, version, digest in rows
                if seq <= start
            )
        ):
            rewind(dst, tenant, project, identity, start)
            start = 0
        for seq, oid, version, digest in rows:
            ref = ScientificRef(
                object_type="CandidateHypothesis", object_id=oid, content_version=version
            )
            if seq <= start:
                if ref in shared:
                    target._read_artifact(digest)
                continue
            if ref not in shared:
                raise ContractBlocked("RESTORE_REFERENCE_REQUIRED")
            data = source._read_artifact(digest)
            record = CandidateRecord.model_validate_json(data)
            if (record.tenant_id, record.project_id, record.object_id, record.content_version) != (
                tenant,
                project,
                oid,
                version,
            ) or canonicalize(record.model_dump(exclude_unset=True)) != data:
                raise ContractBlocked("RESTORE_BODY_MISMATCH")
            if (
                record.status != "draft"
                or record.approval_bindings
                or record.ownership_scope != "project"
            ):
                raise ContractBlocked("RESTORE_AUTHORITY_UNSUPPORTED")
            validate_candidate_version(record, left, origin)
            validate_candidate_version(record, right, receiver)
            existing = _digest(dst, right, ref)
            if existing is not None and existing != digest:
                raise ContractBlocked("CANDIDATE_VERSION_CONFLICT")
            target._publish(data, digest)
            if target._read_artifact(digest) != data:
                raise ValueError("Restore artifact readback mismatch")
            if existing is None:
                _insert_verified(dst, right, ref, digest)
            if _digest(dst, right, ref) != digest:
                raise ValueError("Restore index readback mismatch")
            advance(dst, tenant, project, identity, start, seq)
            return seq, int(existing is None)
        return start, 0
