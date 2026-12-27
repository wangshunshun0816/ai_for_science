"""Synthetic in-memory tests for scoped journal verification."""

import sqlite3
from collections.abc import Iterator
from typing import cast

import pytest

from danus_ai.storage.migration import migrate, upgrade
from danus_ai.storage.online_audit import verified_rows


@pytest.fixture
def db() -> Iterator[sqlite3.Connection]:
    connection = sqlite3.connect(":memory:")
    try:
        connection.execute("PRAGMA foreign_keys = ON")
        migrate(connection)
        with connection:
            for tenant in ("t1", "t2"):
                account = f"account-{tenant}"
                connection.execute(
                    "INSERT INTO account VALUES (?, 1, ?, ?, 1)",
                    (account, f"login-{tenant}", tenant),
                )
                connection.execute("INSERT INTO tenant VALUES (?, 1, ?, 1)", (tenant, account))
                for project in ("p1", "p2"):
                    connection.execute("INSERT INTO project VALUES (?, ?, 1, 1)", (tenant, project))
        upgrade(connection)
        yield connection
    finally:
        connection.close()


def _insert(
    db: sqlite3.Connection,
    tenant: str,
    project: str,
    object_id: str,
    version: str,
    digest: str,
) -> None:
    values = (tenant, project, object_id, version, digest)
    with db:
        db.execute("INSERT INTO artifact_binding VALUES (?, ?, ?, ?, ?)", values)
        db.execute("INSERT INTO candidate_version VALUES (?, ?, ?, ?, ?)", values)


def _interleave(db: sqlite3.Connection) -> None:
    _insert(db, "t1", "p1", "z", "v2", "d1")
    _insert(db, "t2", "p1", "z", "v2", "d2")
    _insert(db, "t1", "p2", "z", "v2", "d3")
    _insert(db, "t1", "p1", "a", "v1", "d4")
    _insert(db, "t1", "p1", "z", "v1", "d5")


def test_empty_journal_and_empty_scope(db: sqlite3.Connection) -> None:
    assert verified_rows(db, "t1", "p1") == []
    assert not db.in_transaction
    _insert(db, "t2", "p1", "a", "v1", "d1")
    assert verified_rows(db=db, tenant_id="t1", project_id="p1") == []
    assert not db.in_transaction


def test_sparse_scope_preserves_global_order_and_has_no_writes(
    db: sqlite3.Connection,
) -> None:
    _interleave(db)
    before = db.total_changes
    expected = [(1, "z", "v2", "d1"), (4, "a", "v1", "d4"), (5, "z", "v1", "d5")]
    assert verified_rows(db, "t1", "p1") == expected
    assert verified_rows(db, "t2", "p1") == [(2, "z", "v2", "d2")]
    assert verified_rows(db, "t1", "p2") == [(3, "z", "v2", "d3")]
    assert verified_rows(db, "t2", "p2") == []
    assert verified_rows(db, "t1", "p1") == expected
    assert db.total_changes == before
    assert not db.in_transaction


def test_backfilled_and_triggered_rows_share_sequence() -> None:
    db = sqlite3.connect(":memory:")
    try:
        db.execute("PRAGMA foreign_keys = ON")
        migrate(db)
        with db:
            db.execute("INSERT INTO account VALUES ('a', 1, 'login', 't', 1)")
            db.execute("INSERT INTO tenant VALUES ('t', 1, 'a', 1)")
            db.execute("INSERT INTO project VALUES ('t', 'p', 1, 1)")
        _insert(db, "t", "p", "z", "v1", "d1")
        _insert(db, "t", "p", "a", "v1", "d2")
        with pytest.raises(ValueError):
            verified_rows(db, "t", "p")
        assert not db.in_transaction
        upgrade(db)
        _insert(db, "t", "p", "b", "v1", "d3")
        assert verified_rows(db, "t", "p") == [
            (1, "a", "v1", "d2"),
            (2, "z", "v1", "d1"),
            (3, "b", "v1", "d3"),
        ]
    finally:
        db.close()


@pytest.mark.parametrize(
    "statement",
    [
        "DELETE FROM candidate_journal WHERE seq = 2",
        "UPDATE candidate_journal SET seq = 0 WHERE seq = 1",
        "UPDATE candidate_journal SET seq = -1 WHERE seq = 1",
        "UPDATE candidate_journal SET seq = 8 WHERE seq = 5",
        "UPDATE candidate_journal SET seq = seq + 10",
    ],
)
def test_global_sequence_drift_rejected_even_for_empty_scope(
    db: sqlite3.Connection, statement: str
) -> None:
    _interleave(db)
    with db:
        db.execute(statement)
    before = db.total_changes
    with pytest.raises(ValueError):
        verified_rows(db, "t2", "p2")
    assert db.total_changes == before
    assert not db.in_transaction


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE candidate_journal SET object_id = 'changed' WHERE seq = 1",
        "UPDATE candidate_journal SET content_version = 'changed' WHERE seq = 1",
        "UPDATE candidate_journal SET digest = 'changed' WHERE seq = 1",
        "UPDATE candidate_journal SET tenant_id = 't2' WHERE seq = 1",
        "UPDATE candidate_journal SET project_id = 'p2' WHERE seq = 1",
        "DELETE FROM candidate_journal WHERE seq = 5",
        "DELETE FROM candidate_version WHERE digest = 'd1'",
        "INSERT INTO artifact_binding VALUES ('t1', 'p1', 'extra', 'v1', 'extra')",
        """
        INSERT INTO candidate_journal
            (tenant_id, project_id, object_id, content_version, digest)
        SELECT tenant_id, project_id, object_id, content_version, digest
        FROM candidate_journal WHERE seq = 1
        """,
    ],
)
def test_scoped_projection_drift_is_rejected_without_repairs(
    db: sqlite3.Connection, statement: str
) -> None:
    _interleave(db)
    with db:
        db.execute(statement)
    before = db.total_changes
    with pytest.raises(ValueError):
        verified_rows(db, "t1", "p1")
    assert not db.in_transaction
    assert db.total_changes == before
    with pytest.raises(ValueError):
        verified_rows(db, "t1", "p1")


def test_equal_counts_do_not_hide_duplicate_journal_projection(
    db: sqlite3.Connection,
) -> None:
    _interleave(db)
    with db:
        db.execute(
            """
            UPDATE candidate_journal
            SET object_id = 'z', content_version = 'v2', digest = 'd1'
            WHERE seq = 4
            """
        )
    with pytest.raises(ValueError):
        verified_rows(db, "t1", "p1")
    assert not db.in_transaction


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE artifact_binding SET digest = 'wrong' WHERE digest = 'd1'",
        "DELETE FROM artifact_binding WHERE digest = 'd1'",
        "UPDATE candidate_version SET digest = 'wrong' WHERE digest = 'd1'",
    ],
)
def test_preexisting_foreign_key_drift_is_detected_in_affected_scope_only(
    db: sqlite3.Connection, statement: str
) -> None:
    _interleave(db)
    db.execute("PRAGMA foreign_keys = OFF")
    with db:
        db.execute(statement)
    db.execute("PRAGMA foreign_keys = ON")
    assert verified_rows(db, "t2", "p1") == [(2, "z", "v2", "d2")]
    with pytest.raises(ValueError):
        verified_rows(db, "t1", "p1")
    assert not db.in_transaction


def test_unrelated_projection_drift_does_not_invalidate_scope(
    db: sqlite3.Connection,
) -> None:
    _interleave(db)
    with db:
        db.execute("UPDATE candidate_journal SET digest = 'wrong' WHERE seq = 2")
        db.execute("DELETE FROM candidate_version WHERE digest = 'd3'")
    assert verified_rows(db, "t1", "p1") == [
        (1, "z", "v2", "d1"),
        (4, "a", "v1", "d4"),
        (5, "z", "v1", "d5"),
    ]
    with pytest.raises(ValueError):
        verified_rows(db, "t2", "p1")
    with pytest.raises(ValueError):
        verified_rows(db, "t1", "p2")


@pytest.mark.parametrize("invalid", ["", " \t\n", None, 1, False, b"t1"])
@pytest.mark.parametrize("field", ["tenant_id", "project_id"])
def test_invalid_scope_fields(db: sqlite3.Connection, invalid: object, field: str) -> None:
    tenant = cast(str, invalid) if field == "tenant_id" else "t1"
    project = cast(str, invalid) if field == "project_id" else "p1"
    with pytest.raises(ValueError):
        verified_rows(db, tenant, project)
    assert not db.in_transaction


@pytest.mark.parametrize("tenant, project", [("absent", "p1"), ("t1", "absent")])
def test_missing_ownership(db: sqlite3.Connection, tenant: str, project: str) -> None:
    with pytest.raises(ValueError):
        verified_rows(db, tenant, project)
    assert not db.in_transaction


@pytest.mark.parametrize("invalid", ["", " \t", b"binary"])
@pytest.mark.parametrize("index", [2, 3, 4])
def test_invalid_stored_fields_rejected_even_when_projections_match(
    db: sqlite3.Connection, invalid: object, index: int
) -> None:
    values: list[object] = ["t1", "p1", "obj", "v1", "digest"]
    values[index] = invalid
    with db:
        db.execute("INSERT INTO artifact_binding VALUES (?, ?, ?, ?, ?)", values)
        db.execute("INSERT INTO candidate_version VALUES (?, ?, ?, ?, ?)", values)
    with pytest.raises(ValueError):
        verified_rows(db, "t1", "p1")
    assert not db.in_transaction


@pytest.mark.parametrize(
    "pragma",
    [
        "PRAGMA user_version = 0",
        "PRAGMA user_version = 1",
        "PRAGMA user_version = 2",
        "PRAGMA user_version = 4",
        "PRAGMA foreign_keys = OFF",
    ],
)
def test_invalid_connection_settings_on_empty_journal(db: sqlite3.Connection, pragma: str) -> None:
    db.execute(pragma)
    with pytest.raises(ValueError):
        verified_rows(db, "t1", "p1")
    assert not db.in_transaction
    if pragma == "PRAGMA foreign_keys = OFF":
        assert db.execute("PRAGMA foreign_keys").fetchone() == (0,)


def test_caller_transaction_is_untouched(db: sqlite3.Connection) -> None:
    db.execute("BEGIN")
    db.execute("INSERT INTO project VALUES ('t1', 'pending', 1, 1)")
    with pytest.raises(ValueError):
        verified_rows(db, "t1", "pending")
    assert db.in_transaction
    assert db.execute("SELECT id FROM project WHERE id = 'pending'").fetchone() == ("pending",)
    db.rollback()
    assert db.execute("SELECT id FROM project WHERE id = 'pending'").fetchone() is None


def test_all_reads_share_one_deferred_transaction(db: sqlite3.Connection) -> None:
    _interleave(db)
    statements: list[str] = []
    db.set_trace_callback(statements.append)
    try:
        verified_rows(db, "t1", "p1")
    finally:
        db.set_trace_callback(None)
    commands = [statement.strip().upper() for statement in statements]
    assert commands[0] == "BEGIN"
    assert commands[-1] == "COMMIT"
    assert all(command.startswith(("PRAGMA", "SELECT")) for command in commands[1:-1])
    assert not db.in_transaction


def test_sqlite_read_error_propagates_and_releases_transaction(
    db: sqlite3.Connection,
) -> None:
    def deny_read(
        action: int,
        table: str | None,
        column: str | None,
        database: str | None,
        trigger: str | None,
    ) -> int:
        if action == sqlite3.SQLITE_READ and table == "artifact_binding":
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    db.set_authorizer(deny_read)
    try:
        with pytest.raises(sqlite3.DatabaseError):
            verified_rows(db, "t1", "p1")
    finally:
        db.set_authorizer(None)
    assert not db.in_transaction
    assert verified_rows(db, "t1", "p1") == []


@pytest.mark.parametrize("denied", ["BEGIN", "COMMIT"])
def test_transaction_errors_propagate_without_leaving_owned_transaction(
    db: sqlite3.Connection, denied: str
) -> None:
    operations: list[str] = []

    def authorize(
        action: int,
        operation: str | None,
        second: str | None,
        database: str | None,
        trigger: str | None,
    ) -> int:
        if action == sqlite3.SQLITE_TRANSACTION and operation is not None:
            operations.append(operation)
            if operation == denied:
                return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    db.set_authorizer(authorize)
    try:
        with pytest.raises(sqlite3.DatabaseError):
            verified_rows(db, "t1", "p1")
    finally:
        db.set_authorizer(None)
    assert operations == (["BEGIN"] if denied == "BEGIN" else ["BEGIN", "COMMIT", "ROLLBACK"])
    assert not db.in_transaction
    assert verified_rows(db, "t1", "p1") == []


def test_failed_rollback_preserves_original_error_and_discards_connection(
    db: sqlite3.Connection,
) -> None:
    _insert(db, "t1", "p1", "obj", "v1", "digest")
    with db:
        db.execute("UPDATE candidate_journal SET digest = 'wrong'")

    def deny_rollback(
        action: int,
        operation: str | None,
        second: str | None,
        database: str | None,
        trigger: str | None,
    ) -> int:
        if action == sqlite3.SQLITE_TRANSACTION and operation == "ROLLBACK":
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    db.set_authorizer(deny_rollback)
    with pytest.raises(ValueError, match="projection"):
        verified_rows(db, "t1", "p1")
    with pytest.raises(sqlite3.ProgrammingError):
        db.execute("SELECT 1")
