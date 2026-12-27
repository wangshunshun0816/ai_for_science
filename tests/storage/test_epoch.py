"""Synthetic tests for persistent candidate journal generation identity."""

import re
import sqlite3
from collections.abc import Iterator
from contextlib import closing

import pytest

from danus_ai.storage.epoch import ensure_epoch
from danus_ai.storage.migration import downgrade, migrate, upgrade
from tests.storage.reference_online_writer import put_candidate


@pytest.fixture
def db() -> Iterator[sqlite3.Connection]:
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.execute("PRAGMA foreign_keys = ON")
        migrate(connection)
        with connection:
            connection.execute(
                "INSERT INTO account VALUES (?, ?, ?, ?, ?)",
                ("account-a", 1, "subject-a", "tenant-a", 1),
            )
            connection.execute(
                "INSERT INTO tenant VALUES (?, ?, ?, ?)",
                ("tenant-a", 1, "account-a", 1),
            )
            connection.execute(
                "INSERT INTO project VALUES (?, ?, ?, ?)",
                ("tenant-a", "project-a", 1, 1),
            )
        upgrade(connection)
        yield connection


def _schema(db: sqlite3.Connection) -> set[tuple[str, str, str]]:
    return {
        (kind, name, table)
        for kind, name, table in db.execute("SELECT type, name, tbl_name FROM main.sqlite_schema")
    }


def _insert(db: sqlite3.Connection, object_id: str, digest: str) -> None:
    put_candidate(
        db,
        tenant_id="tenant-a",
        project_id="project-a",
        object_id=object_id,
        content_version="v1",
        digest=digest,
    )


def test_first_access_creates_only_one_persistent_trigger(db: sqlite3.Connection) -> None:
    before = _schema(db)
    token = ensure_epoch(db)
    assert re.fullmatch(r"[0-9a-f]{32}", token)
    assert not db.in_transaction
    assert _schema(db) == before | {
        ("trigger", f"candidate_journal_epoch_{token}", "candidate_journal")
    }
    assert db.execute("SELECT * FROM main.candidate_journal").fetchall() == []
    assert ensure_epoch(db) == token
    assert not db.in_transaction


def test_epoch_survives_inserts_and_database_reopen(db: sqlite3.Connection) -> None:
    token = ensure_epoch(db)
    _insert(db, "object-z", "a" * 64)
    _insert(db, "object-a", "b" * 64)
    assert ensure_epoch(db) == token
    assert db.execute(
        "SELECT seq, object_id FROM main.candidate_journal ORDER BY seq"
    ).fetchall() == [(1, "object-z"), (2, "object-a")]

    with closing(sqlite3.connect(":memory:")) as reopened:
        reopened.deserialize(db.serialize())
        reopened.execute("PRAGMA foreign_keys = ON")
        assert ensure_epoch(reopened) == token
        assert _schema(reopened) == _schema(db)
        assert not reopened.in_transaction


def test_rebuilt_journal_gets_a_new_epoch(db: sqlite3.Connection) -> None:
    downgrade(db)
    original_v2 = _schema(db)
    upgrade(db)
    first = ensure_epoch(db)
    _insert(db, "object-z", "a" * 64)
    _insert(db, "object-a", "b" * 64)

    downgrade(db)
    assert _schema(db) == original_v2
    with pytest.raises(ValueError):
        ensure_epoch(db)
    assert not db.in_transaction
    assert _schema(db) == original_v2

    upgrade(db)
    assert db.execute(
        "SELECT seq, object_id FROM main.candidate_journal ORDER BY seq"
    ).fetchall() == [(1, "object-a"), (2, "object-z")]
    second = ensure_epoch(db)
    assert second != first
    assert ensure_epoch(db) == second


def test_caller_transaction_is_untouched(db: sqlite3.Connection) -> None:
    before = _schema(db)
    db.execute("BEGIN")
    db.execute("UPDATE project SET revision = 2 WHERE id = 'project-a'")
    with pytest.raises(ValueError):
        ensure_epoch(db)
    assert db.in_transaction
    assert db.execute("SELECT revision FROM project").fetchone() == (2,)
    assert _schema(db) == before
    db.rollback()
    assert db.execute("SELECT revision FROM project").fetchone() == (1,)


@pytest.mark.parametrize("version", [0, 1, 2, 4])
def test_wrong_version_preserves_schema(db: sqlite3.Connection, version: int) -> None:
    db.execute(f"PRAGMA main.user_version = {version}")
    before = _schema(db)
    with pytest.raises(ValueError):
        ensure_epoch(db)
    assert not db.in_transaction
    assert _schema(db) == before
    assert db.execute("PRAGMA main.user_version").fetchone() == (version,)


def test_foreign_keys_required_even_with_existing_marker(db: sqlite3.Connection) -> None:
    token = ensure_epoch(db)
    before = _schema(db)
    db.execute("PRAGMA foreign_keys = OFF")
    with pytest.raises(ValueError):
        ensure_epoch(db)
    assert not db.in_transaction
    assert db.execute("PRAGMA foreign_keys").fetchone() == (0,)
    assert _schema(db) == before
    db.execute("PRAGMA foreign_keys = ON")
    assert ensure_epoch(db) == token


def test_multiple_markers_are_rejected_without_removal(db: sqlite3.Connection) -> None:
    token = ensure_epoch(db)
    other = "0" * 32 if token != "0" * 32 else "1" * 32
    db.execute(
        f"""
        CREATE TRIGGER main.candidate_journal_epoch_{other}
        AFTER INSERT ON main.candidate_journal
        WHEN 0 BEGIN SELECT 1; END
        """
    )
    before = _schema(db)
    with pytest.raises(ValueError):
        ensure_epoch(db)
    assert not db.in_transaction
    assert _schema(db) == before


@pytest.mark.parametrize("suffix", ["short", "A" * 32, "g" * 32, "a" * 33])
def test_malformed_marker_is_rejected(db: sqlite3.Connection, suffix: str) -> None:
    db.execute(
        f"""
        CREATE TRIGGER main.candidate_journal_epoch_{suffix}
        AFTER INSERT ON main.candidate_journal
        WHEN 0 BEGIN SELECT 1; END
        """
    )
    before = _schema(db)
    with pytest.raises(ValueError):
        ensure_epoch(db)
    assert not db.in_transaction
    assert _schema(db) == before


def test_temp_journal_and_marker_do_not_shadow_main(db: sqlite3.Connection) -> None:
    db.execute("CREATE TEMP TABLE candidate_journal (seq INTEGER PRIMARY KEY)")
    db.execute(
        """
        CREATE TEMP TRIGGER candidate_journal_epoch_invalid
        AFTER INSERT ON temp.candidate_journal
        WHEN 0 BEGIN SELECT 1; END
        """
    )
    token = ensure_epoch(db)
    assert ("trigger", f"candidate_journal_epoch_{token}", "candidate_journal") in _schema(db)
    db.execute("DROP TABLE temp.candidate_journal")
    assert ensure_epoch(db) == token


def test_missing_main_journal_is_rejected(db: sqlite3.Connection) -> None:
    db.execute("DROP TABLE main.candidate_journal")
    db.execute("CREATE TEMP TABLE candidate_journal (seq INTEGER PRIMARY KEY)")
    before = _schema(db)
    with pytest.raises(ValueError):
        ensure_epoch(db)
    assert not db.in_transaction
    assert _schema(db) == before


def test_commit_failure_rolls_back_marker_and_allows_retry(db: sqlite3.Connection) -> None:
    before = _schema(db)

    def deny_commit(
        action: int,
        argument: str | None,
        unused_argument: str | None,
        database: str | None,
        trigger: str | None,
    ) -> int:
        if action == sqlite3.SQLITE_TRANSACTION and argument == "COMMIT":
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    db.set_authorizer(deny_commit)
    try:
        with pytest.raises(sqlite3.DatabaseError):
            ensure_epoch(db)
        assert not db.in_transaction
    finally:
        db.set_authorizer(None)
    assert _schema(db) == before
    token = ensure_epoch(db)
    assert ensure_epoch(db) == token
