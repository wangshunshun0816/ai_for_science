"""Incremental recovery of a scoped candidate index with durable checkpoints."""

import sqlite3

from danus_ai.storage import online_audit
from danus_ai.storage.checkpoint import cas_checkpoint, read_checkpoint
from danus_ai.storage.epoch import ensure_epoch
from tests.storage import reference_online_writer as online_writer


def _validate_connections(source: sqlite3.Connection, target: sqlite3.Connection) -> None:
    if not isinstance(source, sqlite3.Connection) or not isinstance(target, sqlite3.Connection):
        raise ValueError("SQLite connections are required")
    if source is target:
        raise ValueError("Source and target must be distinct connections")
    if source.in_transaction or target.in_transaction:
        raise ValueError("Sync requires idle connections")
    for db in (source, target):
        if db.execute("PRAGMA foreign_keys").fetchone() != (1,):
            raise ValueError("Foreign key enforcement is required")
    if source.execute("PRAGMA main.user_version").fetchone() != (3,):
        raise ValueError("Sync requires a v3 source")
    if target.execute("PRAGMA main.user_version").fetchone() not in ((2,), (3,)):
        raise ValueError("Sync requires a v2 or v3 target")


def sync_page(
    source: sqlite3.Connection,
    target: sqlite3.Connection,
    tenant_id: str,
    project_id: str,
    limit: int,
) -> tuple[int, int]:
    """Apply one verified page and return its final sequence and new insert count.

    A fresh scope or changed journal epoch starts at zero. Exact duplicates
    consume page slots. Each candidate commits independently, so a failed page
    or checkpoint comparison can be retried without duplicating candidates.
    """
    _validate_connections(source, target)
    for field in (tenant_id, project_id):
        if type(field) is not str or not field.strip():
            raise ValueError("Sync scope requires nonblank strings")
    if type(limit) is not int or not 1 <= limit <= 1024:
        raise ValueError("Page limit must be an integer from 1 through 1024")

    expected = read_checkpoint(target, tenant_id, project_id)
    epoch = ensure_epoch(source)
    rows = list(online_audit.verified_rows(source, tenant_id, project_id))
    if ensure_epoch(source) != epoch:
        raise ValueError("Source journal epoch changed during verification")

    start = expected[1] if expected is not None and expected[0] == epoch else 0
    after = start
    inserted = 0
    consumed = 0
    for seq, object_id, content_version, digest in rows:
        if seq <= start:
            continue
        if online_writer.put_candidate(
            target, tenant_id, project_id, object_id, content_version, digest
        ):
            inserted += 1
        after = seq
        consumed += 1
        if consumed == limit:
            break

    cas_checkpoint(target, tenant_id, project_id, expected, epoch, after)
    return after, inserted
