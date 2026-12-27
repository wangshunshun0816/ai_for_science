"""Incrementally restore verified candidates into a separate SQLite database."""

import sqlite3

from danus_ai.storage.online_audit import verified_rows
from tests.storage.reference_online_writer import put_candidate


def _validate_target(db: sqlite3.Connection, tenant_id: str, project_id: str) -> None:
    if db.execute("PRAGMA main.user_version").fetchone()[0] not in (2, 3):
        raise ValueError("Unsupported target migration revision")
    if db.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
        raise ValueError("Target foreign key enforcement is required")
    if (
        db.execute(
            "SELECT 1 FROM main.project WHERE tenant_id = ? AND id = ?",
            (tenant_id, project_id),
        ).fetchone()
        is None
    ):
        raise ValueError("Unknown target tenant or project")


def restore_batch(
    source: sqlite3.Connection,
    target: sqlite3.Connection,
    tenant_id: str,
    project_id: str,
    after: int,
    limit: int,
    *,
    stop_at: int | None = None,
) -> tuple[int, int]:
    """Replay a verified page, committing each candidate independently.

    The cursor belongs to the source journal epoch. The lower bound is exclusive
    and the optional upper bound is inclusive. Retry a failed page with the same
    cursor to consume previously committed pairs without inserting them again.
    """
    if source is target:
        raise ValueError("Restore requires distinct source and target connections")
    if source.in_transaction or target.in_transaction:
        raise ValueError("Restore requires idle connections")

    max_seq = 2**63 - 1
    if type(after) is not int or not 0 <= after <= max_seq:
        raise ValueError("Invalid restore cursor")
    if type(limit) is not int or not 1 <= limit <= 32:
        raise ValueError("Restore limit must be an integer from 1 through 32")
    if stop_at is not None and (type(stop_at) is not int or not after <= stop_at <= max_seq):
        raise ValueError("Invalid restore upper bound")

    rows = verified_rows(source, tenant_id, project_id)
    _validate_target(target, tenant_id, project_id)

    cursor = after
    inserted = 0
    consumed = 0
    for seq, object_id, content_version, digest in rows:
        if seq <= after:
            continue
        if stop_at is not None and seq > stop_at:
            break
        if put_candidate(target, tenant_id, project_id, object_id, content_version, digest):
            inserted += 1
        cursor = seq
        consumed += 1
        if consumed == limit:
            break

    return cursor, inserted
