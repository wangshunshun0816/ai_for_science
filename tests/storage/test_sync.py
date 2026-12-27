"""Synthetic SQLite integration tests for incremental candidate recovery."""

import sqlite3
from collections.abc import Iterator
from contextlib import closing
from inspect import signature
from typing import cast

import pytest

from danus_ai.storage import online_audit
from danus_ai.storage.checkpoint import cas_checkpoint, read_checkpoint
from danus_ai.storage.epoch import ensure_epoch
from danus_ai.storage.migration import downgrade, migrate, upgrade
from tests.storage.reference_online_writer import put_candidate
from tests.storage.reference_sync import sync_page


def _seed(db: sqlite3.Connection) -> None:
    db.execute("BEGIN IMMEDIATE")
    with db:
        for tenant_id in ("t", "u", " t "):
            account_id = f"account-{tenant_id}"
            db.execute(
                "INSERT INTO account VALUES (?, 1, ?, ?, 1)",
                (account_id, f"subject-{tenant_id}", tenant_id),
            )
            db.execute(
                "INSERT INTO tenant VALUES (?, 1, ?, 1)",
                (tenant_id, account_id),
            )
            for project_id in ("p", "q", " p "):
                db.execute(
                    "INSERT INTO project VALUES (?, ?, 1, 1)",
                    (tenant_id, project_id),
                )


def _database(version: int) -> sqlite3.Connection:
    db = sqlite3.connect(":memory:")
    try:
        db.execute("PRAGMA foreign_keys = ON")
        migrate(db)
        _seed(db)
        if version == 3:
            upgrade(db)
        return db
    except BaseException:
        db.close()
        raise


@pytest.fixture
def source() -> Iterator[sqlite3.Connection]:
    with closing(_database(3)) as db:
        yield db


@pytest.fixture
def target() -> Iterator[sqlite3.Connection]:
    with closing(_database(2)) as db:
        yield db


def _put(
    db: sqlite3.Connection,
    object_id: str,
    tenant_id: str = "t",
    project_id: str = "p",
) -> None:
    digest = f"digest-{tenant_id}-{project_id}-{object_id}"
    assert put_candidate(db, tenant_id, project_id, object_id, "v1", digest)


def _candidates(db: sqlite3.Connection) -> list[tuple[str, str, str]]:
    return [
        (tenant_id, project_id, object_id)
        for tenant_id, project_id, object_id in db.execute(
            """
            SELECT tenant_id, project_id, object_id
            FROM main.candidate_version
            ORDER BY tenant_id, project_id, object_id
            """
        )
    ]


def _has_checkpoint_table(db: sqlite3.Connection) -> bool:
    return (
        db.execute(
            """
            SELECT 1 FROM main.sqlite_schema
            WHERE type = 'table' AND name = 'candidate_sync_checkpoint'
            """
        ).fetchone()
        is not None
    )


def _has_epoch_marker(db: sqlite3.Connection) -> bool:
    return (
        db.execute(
            """
            SELECT 1 FROM main.sqlite_schema
            WHERE type = 'trigger' AND tbl_name = 'candidate_journal'
              AND name GLOB 'candidate_journal_epoch_*'
            """
        ).fetchone()
        is not None
    )


def test_signature_and_keyword_call(source: sqlite3.Connection, target: sqlite3.Connection) -> None:
    assert tuple(signature(sync_page).parameters) == (
        "source",
        "target",
        "tenant_id",
        "project_id",
        "limit",
    )
    _put(source, "a")
    assert sync_page(
        source=source,
        target=target,
        tenant_id="t",
        project_id="p",
        limit=1024,
    ) == (1, 1)


@pytest.mark.parametrize("target_version", [2, 3])
def test_scoped_pages_use_global_sequences_and_count_duplicates(
    source: sqlite3.Connection, target: sqlite3.Connection, target_version: int
) -> None:
    if target_version == 3:
        upgrade(target)
    _put(source, "z")
    _put(source, "other-project", project_id="q")
    _put(source, "b")
    _put(source, "other-tenant", tenant_id="u")
    _put(source, "a")
    _put(target, "z")

    assert sync_page(source, target, "t", "p", 1) == (1, 0)
    epoch = ensure_epoch(source)
    assert read_checkpoint(target, "t", "p") == (epoch, 1)
    assert _candidates(target) == [("t", "p", "z")]

    assert sync_page(source, target, "t", "p", 1) == (3, 1)
    assert read_checkpoint(target, "t", "p") == (epoch, 3)
    assert sync_page(source, target, "t", "p", 2) == (5, 1)
    assert _candidates(target) == [
        ("t", "p", "a"),
        ("t", "p", "b"),
        ("t", "p", "z"),
    ]
    assert read_checkpoint(target, "t", "q") is None
    assert read_checkpoint(target, "u", "p") is None
    assert sync_page(source, target, "t", "q", 2) == (2, 1)
    assert sync_page(source, target, "u", "p", 2) == (4, 1)
    assert read_checkpoint(target, "t", "p") == (epoch, 5)
    if target_version == 3:
        assert [row[1] for row in online_audit.verified_rows(target, "t", "p")] == [
            "z",
            "b",
            "a",
        ]


def test_scope_whitespace_is_preserved(
    source: sqlite3.Connection, target: sqlite3.Connection
) -> None:
    _put(source, "plain")
    _put(source, "padded", " t ", " p ")
    assert sync_page(source, target, " t ", " p ", 1) == (2, 1)
    assert _candidates(target) == [(" t ", " p ", "padded")]
    assert read_checkpoint(target, " t ", " p ") == (ensure_epoch(source), 2)
    assert read_checkpoint(target, "t", "p") is None


def test_empty_pages_persist_progress_and_resume_after_append(
    source: sqlite3.Connection, target: sqlite3.Connection
) -> None:
    _put(source, "unrelated", project_id="q")
    assert not _has_checkpoint_table(target)
    assert sync_page(source, target, "t", "p", 2) == (0, 0)
    epoch = ensure_epoch(source)
    assert read_checkpoint(target, "t", "p") == (epoch, 0)
    _put(source, "a")
    assert sync_page(source, target, "t", "p", 2) == (2, 1)
    _put(source, "another", tenant_id="u")
    assert sync_page(source, target, "t", "p", 2) == (2, 0)
    assert read_checkpoint(target, "t", "p") == (epoch, 2)
    _put(source, "b")
    assert sync_page(source, target, "t", "p", 2) == (4, 1)


def test_resume_from_database_images_on_new_connections(
    source: sqlite3.Connection, target: sqlite3.Connection
) -> None:
    _put(source, "a")
    _put(source, "b")
    assert sync_page(source, target, "t", "p", 1) == (1, 1)
    epoch = ensure_epoch(source)

    with (
        closing(sqlite3.connect(":memory:")) as reopened_source,
        closing(sqlite3.connect(":memory:")) as reopened_target,
    ):
        source.backup(reopened_source)
        target.backup(reopened_target)
        reopened_source.execute("PRAGMA foreign_keys = ON")
        reopened_target.execute("PRAGMA foreign_keys = ON")
        assert ensure_epoch(reopened_source) == epoch
        assert read_checkpoint(reopened_target, "t", "p") == (epoch, 1)
        assert sync_page(reopened_source, reopened_target, "t", "p", 1) == (2, 1)
        assert read_checkpoint(reopened_target, "t", "p") == (epoch, 2)
        assert _candidates(reopened_target) == [("t", "p", "a"), ("t", "p", "b")]


def test_rebuilt_journal_resets_even_when_new_sequence_is_below_old_cursor(
    source: sqlite3.Connection, target: sqlite3.Connection
) -> None:
    _put(source, "z")
    _put(source, "m")
    assert sync_page(source, target, "t", "p", 2) == (2, 2)
    old_epoch = ensure_epoch(source)
    assert read_checkpoint(target, "t", "p") == (old_epoch, 2)

    downgrade(source)
    _put(source, "a")
    upgrade(source)
    new_epoch = ensure_epoch(source)
    assert new_epoch != old_epoch
    assert [(row[0], row[1]) for row in online_audit.verified_rows(source, "t", "p")] == [
        (1, "a"),
        (2, "m"),
        (3, "z"),
    ]

    assert sync_page(source, target, "t", "p", 1) == (1, 1)
    assert read_checkpoint(target, "t", "p") == (new_epoch, 1)
    assert _candidates(target) == [
        ("t", "p", "a"),
        ("t", "p", "m"),
        ("t", "p", "z"),
    ]
    assert sync_page(source, target, "t", "p", 2) == (3, 0)
    assert read_checkpoint(target, "t", "p") == (new_epoch, 3)


def test_empty_rebuilt_scope_replaces_stale_checkpoint(
    source: sqlite3.Connection, target: sqlite3.Connection
) -> None:
    old_epoch = ensure_epoch(source)
    cas_checkpoint(target, "t", "p", None, old_epoch, 9)
    downgrade(source)
    upgrade(source)
    assert sync_page(source, target, "t", "p", 1) == (0, 0)
    new_epoch = ensure_epoch(source)
    assert new_epoch != old_epoch
    assert read_checkpoint(target, "t", "p") == (new_epoch, 0)


def test_epoch_drift_during_materialization_prevents_all_target_writes(
    source: sqlite3.Connection,
    target: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _put(source, "a")
    _put(source, "b")
    old_epoch = ensure_epoch(source)
    original = online_audit.verified_rows

    def drifting_rows(
        db: sqlite3.Connection, tenant_id: str, project_id: str
    ) -> Iterator[tuple[int, str, str, str]]:
        yield from original(db, tenant_id, project_id)
        downgrade(db)
        upgrade(db)

    monkeypatch.setattr(online_audit, "verified_rows", drifting_rows)
    changes = target.total_changes
    with pytest.raises(ValueError):
        sync_page(source, target, "t", "p", 1)
    assert ensure_epoch(source) != old_epoch
    assert target.total_changes == changes
    assert not _has_checkpoint_table(target)
    assert _candidates(target) == []
    assert not source.in_transaction
    assert not target.in_transaction


def test_corruption_beyond_page_is_detected_before_writes(
    source: sqlite3.Connection, target: sqlite3.Connection
) -> None:
    _put(source, "a")
    _put(source, "b")
    with source:
        source.execute("UPDATE candidate_journal SET digest = 'invalid' WHERE seq = 2")
    with pytest.raises(ValueError):
        sync_page(source, target, "t", "p", 1)
    assert _candidates(target) == []
    assert not _has_checkpoint_table(target)
    assert not source.in_transaction
    assert not target.in_transaction


@pytest.mark.parametrize(
    ("epoch", "after"),
    [
        ("A" * 32, 0),
        ("f" * 31, 0),
        ("f" * 32, -1),
        ("f" * 32, 1.5),
        ("f" * 32, "broken"),
    ],
)
def test_corrupt_checkpoint_rejected_before_replay(
    source: sqlite3.Connection,
    target: sqlite3.Connection,
    epoch: str,
    after: object,
) -> None:
    _put(source, "a")
    cas_checkpoint(target, "t", "p", None, "a" * 32, 0)
    target.execute("PRAGMA ignore_check_constraints = ON")
    with target:
        target.execute(
            "UPDATE candidate_sync_checkpoint SET epoch = ?, after_seq = ?",
            (epoch, after),
        )
    target.execute("PRAGMA ignore_check_constraints = OFF")
    changes = target.total_changes
    with pytest.raises(ValueError):
        sync_page(source, target, "t", "p", 1)
    assert target.total_changes == changes
    assert _candidates(target) == []
    assert not target.in_transaction


def test_checkpoint_race_preserves_competing_progress_and_committed_puts(
    source: sqlite3.Connection, target: sqlite3.Connection
) -> None:
    _put(source, "a")
    _put(source, "b")
    epoch = ensure_epoch(source)
    cas_checkpoint(target, "t", "p", None, epoch, 0)
    target.execute(
        """
        CREATE TRIGGER competing_progress
        AFTER INSERT ON candidate_version
        WHEN NEW.object_id = 'a'
        BEGIN
            UPDATE candidate_sync_checkpoint SET after_seq = 1
            WHERE tenant_id = 't' AND project_id = 'p';
        END
        """
    )

    with pytest.raises(ValueError):
        sync_page(source, target, "t", "p", 2)
    assert read_checkpoint(target, "t", "p") == (epoch, 1)
    assert _candidates(target) == [("t", "p", "a"), ("t", "p", "b")]
    assert not target.in_transaction
    target.execute("DROP TRIGGER competing_progress")
    assert sync_page(source, target, "t", "p", 2) == (2, 0)
    assert read_checkpoint(target, "t", "p") == (epoch, 2)


def test_absent_checkpoint_race_on_empty_page(
    source: sqlite3.Connection,
    target: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = online_audit.verified_rows
    epoch = ensure_epoch(source)

    def competing_read(
        db: sqlite3.Connection, tenant_id: str, project_id: str
    ) -> list[tuple[int, str, str, str]]:
        rows = original(db, tenant_id, project_id)
        cas_checkpoint(target, tenant_id, project_id, None, epoch, 0)
        return rows

    monkeypatch.setattr(online_audit, "verified_rows", competing_read)
    with pytest.raises(ValueError):
        sync_page(source, target, "t", "p", 1)
    assert read_checkpoint(target, "t", "p") == (epoch, 0)
    assert not target.in_transaction


def test_partial_failure_replays_committed_duplicates_without_advancing_checkpoint(
    source: sqlite3.Connection, target: sqlite3.Connection
) -> None:
    for object_id in ("a", "b", "c", "d"):
        _put(source, object_id)
    assert sync_page(source, target, "t", "p", 1) == (1, 1)
    epoch = ensure_epoch(source)
    target.execute(
        """
        CREATE TRIGGER fail_candidate
        BEFORE INSERT ON candidate_version
        WHEN NEW.object_id = 'c'
        BEGIN
            SELECT RAISE(ABORT, 'synthetic candidate failure');
        END
        """
    )
    with pytest.raises(sqlite3.IntegrityError, match="synthetic candidate failure"):
        sync_page(source, target, "t", "p", 3)
    assert not target.in_transaction
    assert read_checkpoint(target, "t", "p") == (epoch, 1)
    assert _candidates(target) == [("t", "p", "a"), ("t", "p", "b")]
    assert target.execute("SELECT COUNT(*) FROM artifact_binding").fetchone() == (2,)

    target.execute("DROP TRIGGER fail_candidate")
    assert sync_page(source, target, "t", "p", 2) == (3, 1)
    assert read_checkpoint(target, "t", "p") == (epoch, 3)
    assert sync_page(source, target, "t", "p", 2) == (4, 1)


def test_checkpoint_commit_failure_rolls_back_only_checkpoint(
    source: sqlite3.Connection, target: sqlite3.Connection
) -> None:
    _put(source, "a")
    epoch = ensure_epoch(source)
    cas_checkpoint(target, "t", "p", None, epoch, 0)
    target.execute(
        """
        CREATE TABLE deferred_failure (
            account_id TEXT REFERENCES account(id) DEFERRABLE INITIALLY DEFERRED
        )
        """
    )
    target.execute(
        """
        CREATE TRIGGER fail_checkpoint_commit
        AFTER UPDATE ON candidate_sync_checkpoint
        BEGIN
            INSERT INTO deferred_failure VALUES ('missing-account');
        END
        """
    )
    with pytest.raises(sqlite3.IntegrityError):
        sync_page(source, target, "t", "p", 1)
    assert not target.in_transaction
    assert read_checkpoint(target, "t", "p") == (epoch, 0)
    assert target.execute("SELECT COUNT(*) FROM deferred_failure").fetchone() == (0,)
    assert _candidates(target) == [("t", "p", "a")]

    target.execute("DROP TRIGGER fail_checkpoint_commit")
    assert sync_page(source, target, "t", "p", 1) == (1, 0)
    assert read_checkpoint(target, "t", "p") == (epoch, 1)


@pytest.mark.parametrize("limit", [True, False, 0, -1, 1025, 1.0, "1", None])
def test_invalid_limit_has_no_effects(
    source: sqlite3.Connection, target: sqlite3.Connection, limit: object
) -> None:
    with pytest.raises(ValueError):
        sync_page(source, target, "t", "p", cast(int, limit))
    assert not _has_epoch_marker(source)
    assert not _has_checkpoint_table(target)


@pytest.mark.parametrize(
    ("tenant_id", "project_id"),
    [("", "p"), (" \t", "p"), ("t", "\n"), (None, "p"), ("t", 1)],
)
def test_invalid_scope_has_no_effects(
    source: sqlite3.Connection,
    target: sqlite3.Connection,
    tenant_id: object,
    project_id: object,
) -> None:
    with pytest.raises(ValueError):
        sync_page(source, target, cast(str, tenant_id), cast(str, project_id), 1)
    assert not _has_epoch_marker(source)
    assert not _has_checkpoint_table(target)


def test_rejects_unknown_source_scope(
    source: sqlite3.Connection, target: sqlite3.Connection
) -> None:
    with pytest.raises(ValueError):
        sync_page(source, target, "t", "missing", 1)
    assert not _has_checkpoint_table(target)
    assert not source.in_transaction
    assert not target.in_transaction


def test_rejects_identical_or_invalid_connections(
    source: sqlite3.Connection, target: sqlite3.Connection
) -> None:
    with pytest.raises(ValueError):
        sync_page(source, source, "t", "p", 1)
    invalid = cast(sqlite3.Connection, object())
    with pytest.raises(ValueError):
        sync_page(invalid, target, "t", "p", 1)
    with pytest.raises(ValueError):
        sync_page(source, invalid, "t", "p", 1)
    assert not _has_epoch_marker(source)
    assert not _has_checkpoint_table(target)


@pytest.mark.parametrize("side", ["source", "target"])
@pytest.mark.parametrize("problem", ["version", "foreign_keys"])
def test_rejects_invalid_database_configuration_before_writes(
    source: sqlite3.Connection,
    target: sqlite3.Connection,
    side: str,
    problem: str,
) -> None:
    db = source if side == "source" else target
    if problem == "foreign_keys":
        db.execute("PRAGMA foreign_keys = OFF")
    elif side == "source":
        downgrade(source)
    else:
        target.execute("PRAGMA user_version = 4")
    with pytest.raises(ValueError):
        sync_page(source, target, "t", "p", 1)
    assert not _has_epoch_marker(source)
    assert not _has_checkpoint_table(target)
    assert not source.in_transaction
    assert not target.in_transaction


@pytest.mark.parametrize("side", ["source", "target"])
def test_caller_transaction_remains_untouched(
    source: sqlite3.Connection, target: sqlite3.Connection, side: str
) -> None:
    db = source if side == "source" else target
    db.execute("BEGIN")
    db.execute("INSERT INTO project VALUES ('t', 'pending', 1, 1)")
    with pytest.raises(ValueError):
        sync_page(source, target, "t", "p", 1)
    assert db.in_transaction
    assert db.execute("SELECT 1 FROM project WHERE id = 'pending'").fetchone() == (1,)
    assert not _has_epoch_marker(source)
    assert not _has_checkpoint_table(target)
    db.rollback()
    assert db.execute("SELECT 1 FROM project WHERE id = 'pending'").fetchone() is None
