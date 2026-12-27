"""Read and verify a scoped candidate journal in one SQLite snapshot."""

import sqlite3
from collections import Counter


def _validate_field(value: object) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Expected a nonblank string")


def _read_verified_rows(
    db: sqlite3.Connection, tenant_id: str, project_id: str
) -> list[tuple[int, str, str, str]]:
    if db.execute("PRAGMA main.user_version").fetchone()[0] != 3:
        raise ValueError("Journal verification requires migration revision 3")
    if db.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
        raise ValueError("Foreign key enforcement is required")

    scope = (tenant_id, project_id)
    if (
        db.execute("SELECT 1 FROM main.project WHERE tenant_id = ? AND id = ?", scope).fetchone()
        is None
    ):
        raise ValueError("Unknown tenant or project")

    first, last, count = db.execute(
        "SELECT MIN(seq), MAX(seq), COUNT(*) FROM main.candidate_journal"
    ).fetchone()
    # The INTEGER PRIMARY KEY guarantees distinct integer sequences.
    if count and (first != 1 or last != count):
        raise ValueError("Journal sequences must be contiguous positive integers from 1")

    rows: list[tuple[int, str, str, str]] = []
    journal: Counter[tuple[str, str, str, str, str]] = Counter()
    for seq, object_id, content_version, digest in db.execute(
        """
        SELECT seq, object_id, content_version, digest
        FROM main.candidate_journal
        WHERE tenant_id = ? AND project_id = ?
        ORDER BY seq ASC
        """,
        scope,
    ):
        _validate_field(object_id)
        _validate_field(content_version)
        _validate_field(digest)
        rows.append((seq, object_id, content_version, digest))
        journal[tenant_id, project_id, object_id, content_version, digest] += 1

    candidates = Counter(
        db.execute(
            """
            SELECT tenant_id, project_id, object_id, content_version, digest
            FROM main.candidate_version
            WHERE tenant_id = ? AND project_id = ?
            """,
            scope,
        )
    )
    if journal != candidates:
        raise ValueError("Journal projection does not match scoped candidates")

    bindings = Counter(
        db.execute(
            """
            SELECT tenant_id, project_id, object_id, content_version, digest
            FROM main.artifact_binding
            WHERE tenant_id = ? AND project_id = ?
            """,
            scope,
        )
    )
    if journal != bindings:
        raise ValueError("Journal projection does not match scoped artifact bindings")
    return rows


def verified_rows(
    db: sqlite3.Connection, tenant_id: str, project_id: str
) -> list[tuple[int, str, str, str]]:
    """Return scoped rows in global sequence order after verifying journal integrity."""
    if db.in_transaction:
        raise ValueError("Verification requires a connection without an active transaction")
    _validate_field(tenant_id)
    _validate_field(project_id)

    db.execute("BEGIN")
    try:
        rows = _read_verified_rows(db, tenant_id, project_id)
        db.execute("COMMIT")
        return rows
    except BaseException:
        if db.in_transaction:
            try:
                db.execute("ROLLBACK")
            except sqlite3.Error:
                try:
                    db.close()
                except sqlite3.Error:
                    pass
        raise
