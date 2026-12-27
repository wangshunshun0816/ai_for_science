"""Independent synthetic SQLite tests for durable candidate checkpoints."""

import sqlite3
from collections.abc import Iterator
from contextlib import closing
from typing import cast
from uuid import uuid4

import pytest

from danus_ai.storage.checkpoint import cas_checkpoint, read_checkpoint
from danus_ai.storage.migration import downgrade, migrate, upgrade


def _prepare(db: sqlite3.Connection) -> None:
    db.execute("PRAGMA foreign_keys = ON")
    migrate(db)


@pytest.fixture
def target() -> Iterator[sqlite3.Connection]:
    with closing(sqlite3.connect(":memory:")) as db:
        _prepare(db)
        yield db


def _table_exists(db: sqlite3.Connection) -> bool:
    return (
        db.execute(
            """
            SELECT 1 FROM main.sqlite_schema
            WHERE type = 'table' AND name = 'candidate_sync_checkpoint'
            """
        ).fetchone()
        is not None
    )


def test_absent_read_has_no_schema_or_transaction_effect(target: sqlite3.Connection) -> None:
    before = target.execute("PRAGMA main.schema_version").fetchone()
    assert read_checkpoint(target, "tenant", "project") is None
    assert not _table_exists(target)
    assert target.execute("PRAGMA main.schema_version").fetchone() == before
    assert not target.in_transaction

    cas_checkpoint(target, "tenant", "project", None, "a" * 32, 0)
    assert _table_exists(target)
    assert read_checkpoint(target, "tenant", "other") is None
    assert not target.in_transaction


def test_exact_scope_isolation_and_keyword_arguments(target: sqlite3.Connection) -> None:
    scopes = [
        ("tenant", "project"),
        ("Tenant", "project"),
        ("tenant", "Project"),
        ("tenant ", "project"),
        ("tenant", " project"),
        ("other", "project"),
        ("tenant", "other"),
        ("tenant' OR 1=1", "project"),
    ]
    for index, (tenant, project) in enumerate(scopes):
        assert read_checkpoint(target, tenant, project) is None
        cas_checkpoint(
            target=target,
            tenant_id=tenant,
            project_id=project,
            expected=None,
            epoch="1" * 32,
            after=index,
        )

    for index, (tenant, project) in enumerate(scopes):
        assert read_checkpoint(target=target, tenant_id=tenant, project_id=project) == (
            "1" * 32,
            index,
        )

    cas_checkpoint(target, "tenant", "project", ("1" * 32, 0), "2" * 32, 10)
    assert read_checkpoint(target, "tenant", "project") == ("2" * 32, 10)
    assert read_checkpoint(target, "Tenant", "project") == ("1" * 32, 1)


def test_checkpoint_survives_connection_reopen() -> None:
    uri = f"file:checkpoint-{uuid4().hex}?mode=memory&cache=shared"
    with closing(sqlite3.connect(uri, uri=True)) as keeper:
        _prepare(keeper)
        with closing(sqlite3.connect(uri, uri=True)) as first:
            first.execute("PRAGMA foreign_keys = ON")
            cas_checkpoint(first, "t", "p", None, "a" * 32, 17)
            assert not first.in_transaction

        with closing(sqlite3.connect(uri, uri=True)) as reopened:
            reopened.execute("PRAGMA foreign_keys = ON")
            original = read_checkpoint(reopened, "t", "p")
            assert original == ("a" * 32, 17)
            cas_checkpoint(reopened, "t", "p", original, "a" * 32, 18)

        assert read_checkpoint(keeper, "t", "p") == ("a" * 32, 18)


def test_checkpoint_survives_database_serialization(target: sqlite3.Connection) -> None:
    cas_checkpoint(target, "t", "p", None, "0123456789abcdef" * 2, 42)
    snapshot = target.serialize()
    with closing(sqlite3.connect(":memory:")) as restored:
        restored.deserialize(snapshot)
        restored.execute("PRAGMA foreign_keys = ON")
        assert read_checkpoint(restored, "t", "p") == ("0123456789abcdef" * 2, 42)


def test_v2_v3_transitions_preserve_checkpoint(target: sqlite3.Connection) -> None:
    cas_checkpoint(target, "t", "p", None, "a" * 32, 3)
    upgrade(target)
    original = read_checkpoint(target, "t", "p")
    assert original == ("a" * 32, 3)
    cas_checkpoint(target, "t", "p", original, "b" * 32, 0)
    downgrade(target)
    assert read_checkpoint(target, "t", "p") == ("b" * 32, 0)
    assert target.execute("PRAGMA main.user_version").fetchone() == (2,)


def test_absent_row_race_and_stale_update_across_connections() -> None:
    uri = f"file:checkpoint-{uuid4().hex}?mode=memory&cache=shared"
    with (
        closing(sqlite3.connect(uri, uri=True)) as first,
        closing(sqlite3.connect(uri, uri=True)) as second,
    ):
        _prepare(first)
        second.execute("PRAGMA foreign_keys = ON")
        missing = read_checkpoint(first, "t", "p")
        assert missing is None
        assert read_checkpoint(second, "t", "p") is None

        cas_checkpoint(second, "t", "p", None, "a" * 32, 5)
        with pytest.raises(ValueError):
            cas_checkpoint(first, "t", "p", missing, "b" * 32, 0)
        assert not first.in_transaction
        original = read_checkpoint(first, "t", "p")
        assert original == ("a" * 32, 5)

        cas_checkpoint(second, "t", "p", original, "a" * 32, 8)
        with pytest.raises(ValueError):
            cas_checkpoint(first, "t", "p", original, "a" * 32, 9)
        assert not first.in_transaction
        assert read_checkpoint(first, "t", "p") == ("a" * 32, 8)

        missing_other = read_checkpoint(first, "t", "other")
        assert missing_other is None
        cas_checkpoint(second, "t", "other", None, "c" * 32, 2)
        with pytest.raises(ValueError):
            cas_checkpoint(first, "t", "other", missing_other, "c" * 32, 3)
        assert read_checkpoint(first, "t", "other") == ("c" * 32, 2)


def test_stale_expected_on_missing_table_rolls_back_ddl(target: sqlite3.Connection) -> None:
    with pytest.raises(ValueError):
        cas_checkpoint(target, "t", "p", ("a" * 32, 1), "a" * 32, 2)
    assert not _table_exists(target)
    assert not target.in_transaction
    cas_checkpoint(target, "t", "p", None, "a" * 32, 2)
    assert read_checkpoint(target, "t", "p") == ("a" * 32, 2)


def test_monotonicity_equal_progress_and_epoch_replacement(target: sqlite3.Connection) -> None:
    maximum = 2**63 - 1
    epoch = "0123456789abcdef" * 2
    cas_checkpoint(target, "t", "p", None, epoch, 0)
    cas_checkpoint(target, "t", "p", (epoch, 0), epoch, maximum)
    cas_checkpoint(target, "t", "p", (epoch, maximum), epoch, maximum)
    with pytest.raises(ValueError):
        cas_checkpoint(target, "t", "p", (epoch, maximum), epoch, maximum - 1)
    assert read_checkpoint(target, "t", "p") == (epoch, maximum)
    assert not target.in_transaction

    replacement = "f" * 32
    cas_checkpoint(target, "t", "p", (epoch, maximum), replacement, 0)
    assert read_checkpoint(target, "t", "p") == (replacement, 0)
    with pytest.raises(ValueError):
        cas_checkpoint(target, "t", "p", (epoch, 0), replacement, 1)
    assert read_checkpoint(target, "t", "p") == (replacement, 0)


@pytest.mark.parametrize("invalid", [None, "", " ", "\t\n", 0, True, b"tenant", ["tenant"]])
def test_invalid_scopes_rejected_before_ddl(target: sqlite3.Connection, invalid: object) -> None:
    bad = cast(str, invalid)
    for tenant, project in ((bad, "p"), ("t", bad)):
        with pytest.raises(ValueError):
            read_checkpoint(target, tenant, project)
        with pytest.raises(ValueError):
            cas_checkpoint(target, tenant, project, None, "a" * 32, 0)
    assert not _table_exists(target)
    assert not target.in_transaction


@pytest.mark.parametrize(
    "invalid",
    [
        None,
        1,
        b"a" * 32,
        "",
        "a" * 31,
        "a" * 33,
        "A" * 32,
        "g" * 32,
        "a" * 31 + "\n",
        "a" * 32 + "\x00",
        "０" * 32,
    ],
)
def test_invalid_proposed_and_expected_epochs(target: sqlite3.Connection, invalid: object) -> None:
    bad = cast(str, invalid)
    with pytest.raises(ValueError):
        cas_checkpoint(target, "t", "p", None, bad, 0)
    with pytest.raises(ValueError):
        cas_checkpoint(target, "t", "p", (bad, 0), "a" * 32, 0)
    assert not _table_exists(target)
    assert not target.in_transaction


@pytest.mark.parametrize("invalid", [None, False, True, -1, 2**63, 1.0, "1", b"1"])
def test_invalid_proposed_and_expected_sequences(
    target: sqlite3.Connection, invalid: object
) -> None:
    bad = cast(int, invalid)
    with pytest.raises(ValueError):
        cas_checkpoint(target, "t", "p", None, "a" * 32, bad)
    assert not _table_exists(target)

    cas_checkpoint(target, "t", "p", None, "a" * 32, 1)
    with pytest.raises(ValueError):
        cas_checkpoint(target, "t", "p", ("a" * 32, bad), "a" * 32, 2)
    assert read_checkpoint(target, "t", "p") == ("a" * 32, 1)
    assert not target.in_transaction


@pytest.mark.parametrize(
    "invalid",
    [(), ("a" * 32,), ("a" * 32, 1, 2), ["a" * 32, 1], "a" * 32, 1, False],
)
def test_malformed_expected_state(target: sqlite3.Connection, invalid: object) -> None:
    expected = cast(tuple[str, int], invalid)
    with pytest.raises(ValueError):
        cas_checkpoint(target, "t", "p", expected, "a" * 32, 1)
    assert not _table_exists(target)
    assert not target.in_transaction


@pytest.mark.parametrize(
    ("epoch", "after"),
    [
        ("A" * 32, 0),
        ("g" * 32, 0),
        ("a" * 31, 0),
        ("a" * 33, 0),
        ("a" * 32 + "\x00suffix", 0),
        (b"a" * 32, 0),
        ("a" * 32, -1),
        ("a" * 32, 1.5),
        ("a" * 32, "invalid"),
        ("a" * 32, b"1"),
        ("a" * 32, float(2**63)),
    ],
)
def test_schema_checks_and_corrupt_stored_state(
    target: sqlite3.Connection, epoch: object, after: object
) -> None:
    cas_checkpoint(target, "t", "p", None, "a" * 32, 1)
    update = """
        UPDATE main.candidate_sync_checkpoint
        SET epoch = ?, after_seq = ?
        WHERE tenant_id = 't' AND project_id = 'p'
    """
    with pytest.raises(sqlite3.IntegrityError), target:
        target.execute(update, (epoch, after))
    assert read_checkpoint(target, "t", "p") == ("a" * 32, 1)

    target.execute("PRAGMA ignore_check_constraints = ON")
    try:
        with target:
            target.execute(update, (epoch, after))
    finally:
        target.execute("PRAGMA ignore_check_constraints = OFF")

    with pytest.raises(ValueError):
        read_checkpoint(target, "t", "p")
    with pytest.raises(ValueError):
        cas_checkpoint(target, "t", "p", None, "b" * 32, 0)
    with pytest.raises(ValueError):
        cas_checkpoint(target, "t", "p", ("a" * 32, 1), "b" * 32, 0)
    assert not target.in_transaction
    assert target.execute(
        "SELECT epoch, after_seq FROM main.candidate_sync_checkpoint"
    ).fetchone() == (epoch, after)


def test_corrupt_null_and_duplicate_rows_rejected(target: sqlite3.Connection) -> None:
    target.execute(
        """
        CREATE TABLE main.candidate_sync_checkpoint (
            tenant_id TEXT, project_id TEXT, epoch TEXT, after_seq INTEGER
        )
        """
    )
    insert = "INSERT INTO main.candidate_sync_checkpoint VALUES ('t', 'p', ?, ?)"
    with target:
        target.execute(insert, (None, 0))
    with pytest.raises(ValueError):
        read_checkpoint(target, "t", "p")
    with pytest.raises(ValueError):
        cas_checkpoint(target, "t", "p", None, "a" * 32, 1)

    with target:
        target.execute("DELETE FROM main.candidate_sync_checkpoint")
        target.execute(insert, ("a" * 32, 1))
        target.execute(insert, ("a" * 32, 1))
    with pytest.raises(ValueError):
        read_checkpoint(target, "t", "p")
    with pytest.raises(ValueError):
        cas_checkpoint(target, "t", "p", ("a" * 32, 1), "a" * 32, 2)
    assert not target.in_transaction


@pytest.mark.parametrize("version", [0, 1, 4, 99])
def test_wrong_version_rejected(target: sqlite3.Connection, version: int) -> None:
    target.execute(f"PRAGMA main.user_version = {version}")
    with pytest.raises(ValueError):
        read_checkpoint(target, "t", "p")
    with pytest.raises(ValueError):
        cas_checkpoint(target, "t", "p", None, "a" * 32, 0)
    assert not _table_exists(target)
    assert not target.in_transaction


def test_foreign_keys_required(target: sqlite3.Connection) -> None:
    target.execute("PRAGMA foreign_keys = OFF")
    with pytest.raises(ValueError):
        read_checkpoint(target, "t", "p")
    with pytest.raises(ValueError):
        cas_checkpoint(target, "t", "p", None, "a" * 32, 0)
    assert target.execute("PRAGMA foreign_keys").fetchone() == (0,)
    assert not _table_exists(target)
    assert not target.in_transaction


def test_caller_transaction_remains_untouched(target: sqlite3.Connection) -> None:
    cas_checkpoint(target, "t", "p", None, "a" * 32, 1)
    target.execute("CREATE TABLE caller_work (value INTEGER NOT NULL)")
    target.execute("INSERT INTO caller_work VALUES (7)")
    assert target.in_transaction

    with pytest.raises(ValueError):
        read_checkpoint(target, "t", "p")
    assert target.in_transaction
    with pytest.raises(ValueError):
        cas_checkpoint(target, "t", "p", ("a" * 32, 1), "a" * 32, 2)
    assert target.in_transaction
    assert target.execute("SELECT value FROM caller_work").fetchall() == [(7,)]

    target.rollback()
    assert target.execute("SELECT value FROM caller_work").fetchall() == []
    assert read_checkpoint(target, "t", "p") == ("a" * 32, 1)


@pytest.mark.parametrize("operation", ["INSERT", "UPDATE"])
def test_commit_failure_rolls_back_owned_transaction(
    target: sqlite3.Connection, operation: str
) -> None:
    cas_checkpoint(target, "other", "p", None, "a" * 32, 1)
    if operation == "UPDATE":
        cas_checkpoint(target, "t", "p", None, "a" * 32, 4)
    original = read_checkpoint(target, "t", "p")

    target.execute("CREATE TABLE synthetic_parent (id INTEGER PRIMARY KEY)")
    target.execute(
        """
        CREATE TABLE synthetic_child (
            parent_id INTEGER NOT NULL REFERENCES synthetic_parent(id)
                DEFERRABLE INITIALLY DEFERRED
        )
        """
    )
    target.execute(
        f"""
        CREATE TRIGGER fail_checkpoint_commit
        AFTER {operation} ON main.candidate_sync_checkpoint
        BEGIN
            INSERT INTO synthetic_child VALUES (999);
        END
        """
    )
    with pytest.raises(sqlite3.IntegrityError):
        cas_checkpoint(target, "t", "p", original, "a" * 32, 5)

    assert not target.in_transaction
    assert target.execute("SELECT * FROM synthetic_child").fetchall() == []
    assert read_checkpoint(target, "t", "p") == original
    assert read_checkpoint(target, "other", "p") == ("a" * 32, 1)

    target.execute("DROP TRIGGER fail_checkpoint_commit")
    cas_checkpoint(target, "t", "p", original, "a" * 32, 5)
    assert read_checkpoint(target, "t", "p") == ("a" * 32, 5)


def test_statement_failure_propagates_and_allows_retry(target: sqlite3.Connection) -> None:
    cas_checkpoint(target, "t", "p", None, "a" * 32, 1)
    target.execute(
        """
        CREATE TRIGGER reject_checkpoint_update
        BEFORE UPDATE ON main.candidate_sync_checkpoint
        BEGIN
            SELECT RAISE(ABORT, 'synthetic write failure');
        END
        """
    )
    with pytest.raises(sqlite3.IntegrityError, match="synthetic write failure"):
        cas_checkpoint(target, "t", "p", ("a" * 32, 1), "a" * 32, 2)
    assert not target.in_transaction
    assert read_checkpoint(target, "t", "p") == ("a" * 32, 1)
    target.execute("DROP TRIGGER reject_checkpoint_update")
    cas_checkpoint(target, "t", "p", ("a" * 32, 1), "a" * 32, 2)
    assert read_checkpoint(target, "t", "p") == ("a" * 32, 2)


def test_temp_table_cannot_shadow_main_checkpoint(target: sqlite3.Connection) -> None:
    target.execute(
        """
        CREATE TEMP TABLE candidate_sync_checkpoint (
            tenant_id TEXT, project_id TEXT, epoch TEXT, after_seq INTEGER
        )
        """
    )
    with target:
        target.execute(
            "INSERT INTO temp.candidate_sync_checkpoint VALUES (?, ?, ?, ?)",
            ("t", "p", "b" * 32, 99),
        )
    assert read_checkpoint(target, "t", "p") is None
    cas_checkpoint(target, "t", "p", None, "a" * 32, 1)
    assert read_checkpoint(target, "t", "p") == ("a" * 32, 1)
    assert target.execute(
        "SELECT epoch, after_seq FROM temp.candidate_sync_checkpoint"
    ).fetchone() == ("b" * 32, 99)
