"""Durable checkpoints for incremental candidate recovery.

The target owns the following table, created lazily by the first successful CAS:

    CREATE TABLE main.candidate_sync_checkpoint (
        tenant_id TEXT NOT NULL COLLATE BINARY,
        project_id TEXT NOT NULL COLLATE BINARY,
        epoch TEXT NOT NULL,
        after_seq INTEGER NOT NULL,
        PRIMARY KEY (tenant_id, project_id)
    )

Additional CHECK constraints require a lowercase 32-hex epoch and an integer
sequence in the inclusive range 0 through 2**63 - 1. Scope strings retain
their original whitespace and case.

Read the current (epoch, after_seq) pair before applying a page. Pass that
exact pair, or None for absence, as the expected state when committing progress.
A different epoch permits replay from zero. Progress within one epoch cannot
decrease. Candidate writes committed separately survive a failed checkpoint CAS.
"""

import re
import sqlite3


def _validate_target(target: sqlite3.Connection) -> None:
    if not isinstance(target, sqlite3.Connection):
        raise ValueError("A SQLite target connection is required")
    if target.in_transaction:
        raise ValueError("Checkpoint access requires an idle target")
    if target.execute("PRAGMA foreign_keys").fetchone() != (1,):
        raise ValueError("Foreign key enforcement is required")
    if target.execute("PRAGMA main.user_version").fetchone() not in ((2,), (3,)):
        raise ValueError("Checkpoint access requires a v2 or v3 target")


def _validate_scope(tenant_id: str, project_id: str) -> None:
    for value in (tenant_id, project_id):
        if type(value) is not str or not value.strip():
            raise ValueError("Checkpoint scope requires nonblank strings")


def _validate_state(state: object) -> tuple[str, int]:
    if type(state) is not tuple or len(state) != 2:
        raise ValueError("A checkpoint must be an (epoch, after_seq) tuple")
    epoch, after = state
    if type(epoch) is not str or re.fullmatch(r"[0-9a-f]{32}", epoch) is None:
        raise ValueError("Checkpoint epoch must contain 32 lowercase hexadecimal digits")
    if type(after) is not int or not 0 <= after <= 2**63 - 1:
        raise ValueError("Checkpoint sequence must be a nonnegative SQLite integer")
    return epoch, after


def _read_state(
    target: sqlite3.Connection,
    tenant_id: str,
    project_id: str,
) -> tuple[str, int] | None:
    rows = target.execute(
        """
        SELECT epoch, after_seq
        FROM main.candidate_sync_checkpoint
        WHERE tenant_id COLLATE BINARY = ?
          AND project_id COLLATE BINARY = ?
        LIMIT 2
        """,
        (tenant_id, project_id),
    ).fetchall()
    if not rows:
        return None
    if len(rows) != 1:
        raise ValueError("Multiple checkpoints exist for the same scope")
    return _validate_state(rows[0])


def read_checkpoint(
    target: sqlite3.Connection,
    tenant_id: str,
    project_id: str,
) -> tuple[str, int] | None:
    """Return validated progress for an exact scope without creating a table.

    An absent table or row returns None. The target must be idle, have foreign
    keys enabled and use schema version 2 or 3.
    """
    _validate_target(target)
    _validate_scope(tenant_id, project_id)
    table = target.execute(
        """
        SELECT 1 FROM main.sqlite_schema
        WHERE type = 'table' AND name = 'candidate_sync_checkpoint' COLLATE NOCASE
        """
    ).fetchone()
    if table is None:
        return None
    return _read_state(target, tenant_id, project_id)


def cas_checkpoint(
    target: sqlite3.Connection,
    tenant_id: str,
    project_id: str,
    expected: tuple[str, int] | None,
    epoch: str,
    after: int,
) -> None:
    """Atomically compare and replace the checkpoint for an exact scope.

    None expects an absent row. A stale expectation, invalid state or regression
    within an epoch raises ValueError. Equal progress and epoch replacement are
    allowed. The immediate transaction covers table creation, comparison and
    persistence. SQLite failures propagate after rollback of owned work.
    """
    _validate_target(target)
    _validate_scope(tenant_id, project_id)
    if expected is not None:
        expected = _validate_state(expected)
    proposed = _validate_state((epoch, after))

    target.execute("BEGIN IMMEDIATE")
    try:
        target.execute(
            """
            CREATE TABLE IF NOT EXISTS main.candidate_sync_checkpoint (
                tenant_id TEXT NOT NULL COLLATE BINARY,
                project_id TEXT NOT NULL COLLATE BINARY,
                epoch TEXT NOT NULL CHECK (
                    typeof(epoch) = 'text'
                    AND length(epoch) = 32
                    AND instr(epoch, char(0)) = 0
                    AND epoch NOT GLOB '*[^0-9a-f]*'
                ),
                after_seq INTEGER NOT NULL CHECK (
                    typeof(after_seq) = 'integer'
                    AND after_seq BETWEEN 0 AND 9223372036854775807
                ),
                PRIMARY KEY (tenant_id, project_id)
            )
            """
        )
        current = _read_state(target, tenant_id, project_id)
        if current != expected:
            raise ValueError("Checkpoint changed since it was read")
        if current is not None and current[0] == epoch and after < current[1]:
            raise ValueError("Checkpoint cannot regress within an epoch")

        if current is None:
            target.execute(
                """
                INSERT INTO main.candidate_sync_checkpoint (
                    tenant_id, project_id, epoch, after_seq
                ) VALUES (?, ?, ?, ?)
                """,
                (tenant_id, project_id, *proposed),
            )
        else:
            target.execute(
                """
                UPDATE main.candidate_sync_checkpoint
                SET epoch = ?, after_seq = ?
                WHERE tenant_id COLLATE BINARY = ?
                  AND project_id COLLATE BINARY = ?
                """,
                (*proposed, tenant_id, project_id),
            )
        target.execute("COMMIT")
    except BaseException:
        if target.in_transaction:
            target.execute("ROLLBACK")
        raise
