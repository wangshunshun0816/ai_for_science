"""Atomic candidate writes during the v2 to v3 journal migration."""

import sqlite3


def put_candidate(
    db: sqlite3.Connection,
    tenant_id: str,
    project_id: str,
    object_id: str,
    content_version: str,
    digest: str,
) -> bool:
    """Insert a binding and candidate, returning False for an exact existing pair."""
    if db.in_transaction:
        raise ValueError("Candidate writes require an idle connection")

    row = (tenant_id, project_id, object_id, content_version, digest)
    if any(not isinstance(field, str) or not field.strip() for field in row):
        raise ValueError("Candidate fields must be nonblank strings")

    db.execute("BEGIN IMMEDIATE")
    try:
        version = db.execute("PRAGMA main.user_version").fetchone()[0]
        if version not in (2, 3):
            raise ValueError("Unsupported migration revision")
        if db.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
            raise ValueError("Foreign key enforcement is required")

        bindings = db.execute(
            """
            SELECT tenant_id, project_id, object_id, content_version, digest
            FROM main.artifact_binding
            WHERE (tenant_id = ? AND project_id = ? AND object_id = ? AND content_version = ?)
               OR digest = ?
            """,
            row,
        ).fetchall()
        candidates = db.execute(
            """
            SELECT tenant_id, project_id, object_id, content_version, digest
            FROM main.candidate_version
            WHERE (tenant_id = ? AND project_id = ? AND object_id = ? AND content_version = ?)
               OR digest = ?
            """,
            row,
        ).fetchall()

        if bindings or candidates:
            if bindings != [row] or candidates != [row]:
                raise ValueError("Conflicting or incomplete candidate pair")
            inserted = False
        else:
            db.execute(
                """
                INSERT INTO main.artifact_binding (
                    tenant_id, project_id, object_id, content_version, digest
                ) VALUES (?, ?, ?, ?, ?)
                """,
                row,
            )
            db.execute(
                """
                INSERT INTO main.candidate_version (
                    tenant_id, project_id, object_id, content_version, digest
                ) VALUES (?, ?, ?, ?, ?)
                """,
                row,
            )
            inserted = True

        db.execute("COMMIT")
        return inserted
    except BaseException as error:
        try:
            if db.in_transaction:
                db.execute("ROLLBACK")
        except BaseException as rollback_error:
            try:
                db.close()
            except BaseException as close_error:
                raise error from close_error
            raise error from rollback_error
        raise
