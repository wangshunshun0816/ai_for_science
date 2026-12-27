"""Synthetic in-memory coverage for atomic online candidate writes."""

import sqlite3
from collections.abc import Iterator
from typing import cast

import pytest

from danus_ai.storage.migration import migrate, upgrade
from tests.storage.reference_online_writer import put_candidate


@pytest.fixture(params=[2, 3], ids=["v2", "v3"])
def db(request: pytest.FixtureRequest) -> Iterator[sqlite3.Connection]:
    connection = sqlite3.connect(":memory:")
    try:
        connection.execute("PRAGMA foreign_keys = ON")
        migrate(connection)
        with connection:
            for tenant in ("alpha", "beta"):
                account = f"account-{tenant}"
                connection.execute(
                    "INSERT INTO account VALUES (?, 1, ?, ?, 1)",
                    (account, f"subject-{tenant}", tenant),
                )
                connection.execute(
                    "INSERT INTO tenant VALUES (?, 1, ?, 1)",
                    (tenant, account),
                )
                for project in ("one", "two"):
                    connection.execute(
                        "INSERT INTO project VALUES (?, ?, 1, 1)",
                        (tenant, project),
                    )
        if request.param == 3:
            upgrade(connection)
        yield connection
    finally:
        connection.close()


def _snapshot(db: sqlite3.Connection) -> list[tuple[object, ...]]:
    rows: list[tuple[object, ...]] = []
    rows.extend(
        db.execute(
            "SELECT 'binding', * FROM artifact_binding ORDER BY tenant_id, project_id, "
            "object_id, content_version"
        )
    )
    rows.extend(
        db.execute(
            "SELECT 'candidate', * FROM candidate_version ORDER BY tenant_id, project_id, "
            "object_id, content_version"
        )
    )
    if db.execute("PRAGMA user_version").fetchone() == (3,):
        rows.extend(db.execute("SELECT 'journal', * FROM candidate_journal ORDER BY seq"))
    return rows


def test_insert_and_exact_repeat(db: sqlite3.Connection) -> None:
    row = ("alpha", "one", "object", "v1", "digest")
    assert put_candidate(db, *row) is True
    assert not db.in_transaction
    expected: list[tuple[object, ...]] = [("binding", *row), ("candidate", *row)]
    if db.execute("PRAGMA user_version").fetchone() == (3,):
        expected.append(("journal", 1, *row))
    assert _snapshot(db) == expected

    changes = db.total_changes
    assert (
        put_candidate(
            db=db,
            tenant_id="alpha",
            project_id="one",
            object_id="object",
            content_version="v1",
            digest="digest",
        )
        is False
    )
    assert not db.in_transaction
    assert db.total_changes == changes
    assert _snapshot(db) == expected


def test_distinct_keys_and_scopes(db: sqlite3.Connection) -> None:
    rows = [
        ("alpha", "one", "object", "v1", "d1"),
        ("beta", "one", "object", "v1", "d2"),
        ("alpha", "two", "object", "v1", "d3"),
        ("alpha", "one", "object", "v2", "d4"),
        ("alpha", "one", "other", "v1", "d5"),
    ]
    for row in rows:
        assert put_candidate(db, *row) is True
    for row in reversed(rows):
        assert put_candidate(db, *row) is False
    assert sorted(db.execute("SELECT * FROM artifact_binding")) == sorted(rows)
    assert sorted(db.execute("SELECT * FROM candidate_version")) == sorted(rows)
    if db.execute("PRAGMA user_version").fetchone() == (3,):
        assert db.execute("SELECT * FROM candidate_journal ORDER BY seq").fetchall() == [
            (seq, *row) for seq, row in enumerate(rows, start=1)
        ]
    assert not db.in_transaction


@pytest.mark.parametrize(
    "conflict",
    [
        ("alpha", "one", "object", "v1", "different"),
        ("alpha", "one", "other", "v1", "digest"),
        ("alpha", "one", "object", "v2", "digest"),
        ("alpha", "two", "object", "v1", "digest"),
        ("beta", "one", "object", "v1", "digest"),
    ],
)
def test_conflicting_key_or_reused_digest(
    db: sqlite3.Connection, conflict: tuple[str, str, str, str, str]
) -> None:
    assert put_candidate(db, "alpha", "one", "object", "v1", "digest")
    before = _snapshot(db)
    with pytest.raises(ValueError):
        put_candidate(db, *conflict)
    assert not db.in_transaction
    assert _snapshot(db) == before


@pytest.mark.parametrize("missing", ["candidate", "binding"])
def test_partial_pair_is_never_repaired(db: sqlite3.Connection, missing: str) -> None:
    row = ("alpha", "one", "object", "v1", "digest")
    if missing == "candidate":
        with db:
            db.execute("INSERT INTO artifact_binding VALUES (?, ?, ?, ?, ?)", row)
    else:
        db.execute("PRAGMA foreign_keys = OFF")
        with db:
            db.execute("INSERT INTO candidate_version VALUES (?, ?, ?, ?, ?)", row)
        db.execute("PRAGMA foreign_keys = ON")

    before = _snapshot(db)
    with pytest.raises(ValueError):
        put_candidate(db, *row)
    assert not db.in_transaction
    assert _snapshot(db) == before


def test_mismatched_pair_is_rejected(db: sqlite3.Connection) -> None:
    row = ("alpha", "one", "object", "v1", "digest")
    assert put_candidate(db, *row)
    db.execute("PRAGMA foreign_keys = OFF")
    with db:
        db.execute("UPDATE candidate_version SET digest = 'changed'")
    db.execute("PRAGMA foreign_keys = ON")
    before = _snapshot(db)
    for digest in ("digest", "changed", "third"):
        with pytest.raises(ValueError):
            put_candidate(db, "alpha", "one", "object", "v1", digest)
        assert not db.in_transaction
        assert _snapshot(db) == before


@pytest.mark.parametrize("index", range(5))
@pytest.mark.parametrize("invalid", ["", " \t\n", None, 0, False, b"bytes"])
def test_invalid_fields(db: sqlite3.Connection, index: int, invalid: object) -> None:
    fields = ["alpha", "one", "object", "v1", "digest"]
    fields[index] = cast(str, invalid)
    with pytest.raises(ValueError):
        put_candidate(db, *fields)
    assert not db.in_transaction
    assert _snapshot(db) == []


def test_nonblank_fields_are_preserved(db: sqlite3.Connection) -> None:
    row = ("alpha", "one", " object ' ", " v1 ", " digest ")
    assert put_candidate(db, *row) is True
    assert db.execute("SELECT * FROM candidate_version").fetchall() == [row]
    assert db.execute("SELECT * FROM artifact_binding").fetchall() == [row]


@pytest.mark.parametrize("version", [0, 1, 4])
def test_unsupported_revision(db: sqlite3.Connection, version: int) -> None:
    db.execute(f"PRAGMA user_version = {version}")
    with pytest.raises(ValueError):
        put_candidate(db, "alpha", "one", "object", "v1", "digest")
    assert not db.in_transaction
    assert _snapshot(db) == []
    assert db.execute("PRAGMA user_version").fetchone() == (version,)


def test_foreign_keys_required_even_for_repeat(db: sqlite3.Connection) -> None:
    row = ("alpha", "one", "object", "v1", "digest")
    assert put_candidate(db, *row)
    before = _snapshot(db)
    db.execute("PRAGMA foreign_keys = OFF")
    with pytest.raises(ValueError):
        put_candidate(db, *row)
    assert not db.in_transaction
    assert db.execute("PRAGMA foreign_keys").fetchone() == (0,)
    assert _snapshot(db) == before


def test_caller_transaction_is_untouched(db: sqlite3.Connection) -> None:
    db.execute("BEGIN")
    db.execute("INSERT INTO project VALUES ('alpha', 'pending', 1, 1)")
    with pytest.raises(ValueError):
        put_candidate(db, "alpha", "pending", "object", "v1", "digest")
    assert db.in_transaction
    query = "SELECT id FROM project WHERE id = 'pending'"
    assert db.execute(query).fetchone() == ("pending",)
    assert _snapshot(db) == []
    db.rollback()
    assert db.execute(query).fetchone() is None


def test_version_checked_after_immediate_lock(db: sqlite3.Connection) -> None:
    statements: list[str] = []
    db.set_trace_callback(statements.append)
    try:
        assert put_candidate(db, "alpha", "one", "object", "v1", "digest")
    finally:
        db.set_trace_callback(None)
    normalized = [" ".join(statement.upper().split()) for statement in statements]
    begin = normalized.index("BEGIN IMMEDIATE")
    version = next(i for i, sql in enumerate(normalized) if "USER_VERSION" in sql)
    binding = next(
        i for i, sql in enumerate(normalized) if "INSERT INTO MAIN.ARTIFACT_BINDING" in sql
    )
    candidate = next(
        i for i, sql in enumerate(normalized) if "INSERT INTO MAIN.CANDIDATE_VERSION" in sql
    )
    assert begin < version < binding < candidate < normalized.index("COMMIT")


def test_candidate_failure_rolls_back_binding(db: sqlite3.Connection) -> None:
    db.execute(
        """
        CREATE TEMP TRIGGER reject_candidate
        BEFORE INSERT ON main.candidate_version
        BEGIN
            SELECT RAISE(ABORT, 'synthetic candidate failure');
        END
        """
    )
    row = ("alpha", "one", "object", "v1", "digest")
    with pytest.raises(sqlite3.IntegrityError, match="synthetic candidate failure"):
        put_candidate(db, *row)
    assert not db.in_transaction
    assert _snapshot(db) == []
    db.execute("DROP TRIGGER reject_candidate")
    assert put_candidate(db, *row) is True


def test_deferred_commit_failure_rolls_back_pair(db: sqlite3.Connection) -> None:
    db.execute(
        """
        CREATE TEMP TRIGGER fail_at_commit
        AFTER INSERT ON main.candidate_version
        BEGIN
            INSERT INTO account VALUES ('extra', 1, 'extra-subject', 'missing', 1);
        END
        """
    )
    row = ("alpha", "one", "object", "v1", "digest")
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        put_candidate(db, *row)
    assert not db.in_transaction
    assert _snapshot(db) == []
    assert db.execute("SELECT 1 FROM account WHERE id = 'extra'").fetchone() is None
    db.execute("DROP TRIGGER fail_at_commit")
    assert put_candidate(db, *row) is True


def test_missing_project_propagates_sqlite_error(db: sqlite3.Connection) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        put_candidate(db, "alpha", "absent", "object", "v1", "digest")
    assert not db.in_transaction
    assert _snapshot(db) == []
