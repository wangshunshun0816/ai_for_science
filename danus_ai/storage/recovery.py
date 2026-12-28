"""Offline snapshot and isolated restore of the test slice."""

import json
import os
import sqlite3
from contextlib import closing
from hashlib import sha256
from pathlib import Path

from danus_ai.contracts.first_objects import CandidateRecord
from danus_ai.contracts.references import RecordLocator

from . import execution_store, task_ledger
from ._record_rows import inventory
from .candidates import CandidateStore
from .layout import audit_layout
from .local_paths import check_path, check_run, mount
from .record_codec import decode


def _digests(db: sqlite3.Connection) -> list[str]:
    return [
        str(row[0])
        for row in db.execute("SELECT DISTINCT digest FROM candidate_version ORDER BY digest")
    ]


def _check_database(db: sqlite3.Connection) -> list[str]:
    if not db.in_transaction:
        with db:
            db.execute("BEGIN")
            return _check_database(db)
    audit_layout(db)
    if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise ValueError("SQLite integrity check failed")
    if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise ValueError("SQLite foreign key check failed")
    return _digests(db)


def _manifest(db: sqlite3.Connection, digests: list[str]) -> object:
    if not db.in_transaction:
        with db:
            db.execute("BEGIN")
            return _manifest(db, digests)
    records = []
    for key, body, digest in inventory(db):
        if sha256(body).hexdigest() != digest:
            raise ValueError("Business record digest mismatch")
        decode(RecordLocator(record_type=key[2], record_id=key[3], revision=key[4]), body)
        records.append([*key, digest])
    records.extend(execution_store.inventory(db))
    records.extend(task_ledger.inventory(db))
    # Preserve the original artifact-only snapshot format for old databases.
    if not records:
        return digests
    bindings = db.execute(
        "SELECT tenant_id,project_id,object_id,content_version,digest "
        "FROM candidate_version ORDER BY tenant_id,project_id,object_id,content_version"
    ).fetchall()
    root = sha256(json.dumps([records, bindings], separators=(",", ":")).encode()).hexdigest()
    return {"artifacts": digests, "records_sha256": root, "records_count": len(records)}


def _directory(run: Path, path: Path) -> None:
    path.mkdir(mode=0o700)
    check_path(path, 0o700)
    if mount(path) != mount(run):
        raise ValueError("Backup layout spans different mounts")


def _write(path: Path, data: bytes) -> None:
    with path.open("xb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    check_path(path, 0o600, directory=False)


def backup(store: CandidateStore) -> Path:
    """Hold the SQLite writer lock while capturing one database/artifact image."""
    check_run(store.run)
    target = store.run / "backups"
    _directory(store.run, target)
    _directory(store.run, target / "artifacts")
    snapshot = target / "control.db"
    with store._transaction(write=True) as locked:
        digests = _check_database(locked)
        expected = _manifest(locked, digests)
        with (
            closing(store._connect(store.database, readonly=True)) as source,
            closing(store._connect(snapshot, create=True)) as dest,
        ):
            source.backup(dest)
            if _check_database(dest) != digests or _manifest(dest, digests) != expected:
                raise ValueError("Snapshot digest set changed")
        for digest in digests:
            _write(target / "artifacts" / digest, store._read_artifact(digest))
    _write(target / "manifest.json", json.dumps(expected).encode())
    return target


def restore(store: CandidateStore) -> CandidateStore:
    """Restore to a fresh destination; report success only after all checks pass."""
    check_run(store.run)
    source_dir = store.run / "backups"
    check_path(source_dir, 0o700)
    check_path(source_dir / "artifacts", 0o700)
    manifest = source_dir / "manifest.json"
    check_path(manifest, 0o600, directory=False)
    result = CandidateStore(store.run, store.authorities, restored=True)
    with closing(store._connect(source_dir / "control.db", readonly=True)) as source:
        digests = _check_database(source)
        expected = _manifest(source, digests)
        if json.loads(manifest.read_bytes()) != expected:
            raise ValueError("Snapshot artifact manifest mismatch")
        # Verify the complete input before creating a restorable destination.
        artifacts: dict[str, bytes] = {}
        for digest in digests:
            if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
                raise ValueError("Invalid artifact digest")
            path = source_dir / "artifacts" / digest
            check_path(path, 0o600, directory=False)
            if mount(path) != mount(store.run):
                raise ValueError("Unexpected snapshot artifact mount")
            data = path.read_bytes()
            if sha256(data).hexdigest() != digest:
                raise ValueError("Snapshot artifact digest mismatch")
            artifacts[digest] = data
        for tenant, project, oid, version, digest in source.execute(
            "SELECT tenant_id,project_id,object_id,content_version,digest FROM candidate_version"
        ):
            record = CandidateRecord.model_validate_json(artifacts[digest])
            if (record.tenant_id, record.project_id, record.object_id, record.content_version) != (
                tenant,
                project,
                oid,
                version,
            ):
                raise ValueError("Snapshot candidate binding mismatch")
        for path in (
            result.base,
            result.database.parent,
            result.artifacts,
            result.artifacts / ".staging",
        ):
            _directory(store.run, path)
        for digest, data in artifacts.items():
            result._publish(data, digest)
        with closing(result._connect(result.database, create=True)) as dest:
            source.backup(dest)
            if _check_database(dest) != digests or _manifest(dest, digests) != expected:
                raise ValueError("Restore digest set changed")
        for digest in digests:
            result._read_artifact(digest)
    return result
