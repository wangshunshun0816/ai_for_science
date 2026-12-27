"""In-memory integration tests for incremental candidate restoration."""

import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from typing import cast

import pytest

from danus_ai.storage.migration import migrate, upgrade
from danus_ai.storage.online_audit import verified_rows
from tests.storage.reference_online_restore import restore_batch
from tests.storage.reference_online_writer import put_candidate


@contextmanager
def _database(version: int) -> Iterator[sqlite3.Connection]:
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("PRAGMA foreign_keys = ON")
        migrate(db)
        with db:
            for tenant in ("t1", "t2"):
                account = f"account-{tenant}"
                db.execute(
                    "INSERT INTO account VALUES (?, 1, ?, ?, 1)",
                    (account, f"login-{tenant}", tenant),
                )
                db.execute("INSERT INTO tenant VALUES (?, 1, ?, 1)", (tenant, account))
                for project in ("p1", "p2"):
                    db.execute("INSERT INTO project VALUES (?, ?, 1, 1)", (tenant, project))
        if version == 3:
            upgrade(db)
        yield db


def _history() -> list[tuple[str, str, str, str, str]]:
    return [
        ("t1", "p1", "a", "v1", "d1"),
        ("t2", "p1", "a", "v1", "d2"),
        ("t1", "p2", "a", "v1", "d3"),
        ("t1", "p1", "a", "v2", "d4"),
        ("t2", "p1", "b", "v1", "d5"),
        ("t1", "p1", "c", "v1", "d6"),
        ("t1", "p2", "b", "v1", "d7"),
    ]


def _populate(db: sqlite3.Connection) -> None:
    for row in _history():
        assert put_candidate(db, *row)


def _assert_pairs(db: sqlite3.Connection, expected: list[tuple[str, str, str, str, str]]) -> None:
    candidates = db.execute(
        "SELECT tenant_id, project_id, object_id, content_version, digest FROM candidate_version"
    ).fetchall()
    bindings = db.execute(
        "SELECT tenant_id, project_id, object_id, content_version, digest FROM artifact_binding"
    ).fetchall()
    assert sorted(candidates) == sorted(expected)
    assert sorted(bindings) == sorted(expected)
    assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    assert not db.in_transaction


@pytest.mark.parametrize("version", [2, 3])
@pytest.mark.parametrize("scope", [("t1", "p1"), ("t1", "p2"), ("t2", "p1"), ("t2", "p2")])
@pytest.mark.parametrize(
    ("after", "limit", "stop_at"),
    [
        (0, 1, None),
        (0, 32, 4),
        (1, 2, 6),
        (2, 1, 5),
        (3, 32, 3),
        (4, 32, 5),
        (5, 32, None),
        (7, 1, 9),
        (2**63 - 1, 32, 2**63 - 1),
    ],
)
@pytest.mark.parametrize("duplicate", [False, True])
def test_restore_matrix(
    version: int,
    scope: tuple[str, str],
    after: int,
    limit: int,
    stop_at: int | None,
    duplicate: bool,
) -> None:
    history = _history()
    page = [
        (seq, row)
        for seq, row in enumerate(history, start=1)
        if row[:2] == scope and seq > after and (stop_at is None or seq <= stop_at)
    ][:limit]
    expected_cursor = page[-1][0] if page else after
    expected_rows = [row for _, row in page]

    with _database(3) as source, _database(version) as target:
        _populate(source)
        seeded = 0
        if duplicate and page:
            assert put_candidate(target, *page[0][1])
            seeded = 1

        result = restore_batch(
            source=source,
            target=target,
            tenant_id=scope[0],
            project_id=scope[1],
            after=after,
            limit=limit,
            stop_at=stop_at,
        )
        assert result == (expected_cursor, len(page) - seeded)
        _assert_pairs(target, expected_rows)
        assert restore_batch(source, target, *scope, after, limit, stop_at=stop_at) == (
            expected_cursor,
            0,
        )
        _assert_pairs(target, expected_rows)
        _assert_pairs(source, history)

        if version == 3:
            assert verified_rows(target, *scope) == [
                (seq, row[2], row[3], row[4]) for seq, row in enumerate(expected_rows, start=1)
            ]


@pytest.mark.parametrize("version", [2, 3])
def test_omitted_bound_and_maximum_page_size(version: int) -> None:
    with _database(3) as source, _database(version) as target:
        rows = [("t1", "p1", f"object-{i}", "v1", f"digest-{i}") for i in range(34)]
        for row in rows:
            assert put_candidate(source, *row)
        assert put_candidate(target, *rows[0])
        assert restore_batch(source, target, "t1", "p1", 0, 32) == (32, 31)
        _assert_pairs(target, rows[:32])
        assert restore_batch(source, target, "t1", "p1", 32, 32, stop_at=None) == (34, 2)
        assert restore_batch(source, target, "t1", "p1", 34, 32) == (34, 0)
        _assert_pairs(target, rows)


def test_bounded_replay_excludes_later_source_writes() -> None:
    with _database(3) as source, _database(3) as target:
        _populate(source)
        assert restore_batch(source, target, "t1", "p1", 0, 1, stop_at=6) == (1, 1)
        assert put_candidate(source, "t1", "p1", "later", "v1", "d8")
        assert restore_batch(source, target, "t1", "p1", 1, 32, stop_at=6) == (6, 2)
        assert restore_batch(source, target, "t1", "p1", 6, 32, stop_at=6) == (6, 0)
        assert restore_batch(source, target, "t1", "p1", 6, 32) == (8, 1)
        assert verified_rows(target, "t1", "p1") == [
            (1, "a", "v1", "d1"),
            (2, "a", "v2", "d4"),
            (3, "c", "v1", "d6"),
            (4, "later", "v1", "d8"),
        ]


class _IntSubclass(int):
    pass


@pytest.mark.parametrize(
    ("after", "limit", "stop_at"),
    [
        (-1, 1, None),
        (2**63, 1, None),
        (True, 1, None),
        (False, 1, None),
        (0.0, 1, None),
        ("0", 1, None),
        (None, 1, None),
        (_IntSubclass(0), 1, None),
        (0, 0, None),
        (0, -1, None),
        (0, 33, None),
        (0, 100, None),
        (0, True, None),
        (0, 1.0, None),
        (0, "1", None),
        (0, None, None),
        (0, _IntSubclass(1), None),
        (0, 1, -1),
        (4, 1, 3),
        (0, 1, 2**63),
        (0, 1, True),
        (0, 1, False),
        (0, 1, 1.0),
        (0, 1, "1"),
        (0, 1, _IntSubclass(1)),
    ],
)
@pytest.mark.parametrize("populated", [False, True])
def test_invalid_page_arguments(
    after: object, limit: object, stop_at: object, populated: bool
) -> None:
    with _database(3) as source, _database(3) as target:
        if populated:
            _populate(source)
        with pytest.raises(ValueError):
            restore_batch(
                source,
                target,
                "t1",
                "p1",
                cast(int, after),
                cast(int, limit),
                stop_at=cast(int | None, stop_at),
            )
        _assert_pairs(target, [])
        assert not source.in_transaction


def test_stop_at_is_keyword_only() -> None:
    with _database(3) as source, _database(2) as target:
        _populate(source)
        call = cast(Callable[..., tuple[int, int]], restore_batch)
        with pytest.raises(TypeError):
            call(source, target, "t1", "p1", 0, 1, 1)
        _assert_pairs(target, [])


@pytest.mark.parametrize(
    ("tenant_id", "project_id"),
    [
        ("", "p1"),
        (" \t", "p1"),
        ("t1", "\n"),
        (None, "p1"),
        ("t1", 1),
        ("missing", "p1"),
        ("t1", "missing"),
    ],
)
def test_invalid_scope_on_empty_page(tenant_id: object, project_id: object) -> None:
    with _database(3) as source, _database(2) as target:
        with pytest.raises(ValueError):
            restore_batch(
                source, target, cast(str, tenant_id), cast(str, project_id), 0, 1, stop_at=0
            )
        _assert_pairs(target, [])
        assert not source.in_transaction


@pytest.mark.parametrize("side", ["source", "target"])
@pytest.mark.parametrize("fault", ["version", "foreign_keys", "ownership"])
def test_empty_page_validates_both_connections(side: str, fault: str) -> None:
    with _database(3) as source, _database(3) as target:
        db = source if side == "source" else target
        if fault == "version":
            if side == "source":
                db.execute("PRAGMA user_version = 2")
            else:
                db.execute("PRAGMA user_version = 4")
        elif fault == "foreign_keys":
            db.execute("PRAGMA foreign_keys = OFF")
        else:
            with db:
                db.execute("DELETE FROM project WHERE tenant_id = 't1' AND id = 'p1'")

        with pytest.raises(ValueError):
            restore_batch(source, target, "t1", "p1", 0, 32, stop_at=0)
        assert not source.in_transaction
        _assert_pairs(target, [])


def test_same_connection_is_rejected() -> None:
    with _database(3) as db:
        _populate(db)
        with pytest.raises(ValueError):
            restore_batch(db, db, "t1", "p1", 0, 1)
        _assert_pairs(db, _history())


@pytest.mark.parametrize("side", ["source", "target"])
def test_caller_transaction_is_preserved(side: str) -> None:
    with _database(3) as source, _database(3) as target:
        _populate(source)
        db = source if side == "source" else target
        db.execute("INSERT INTO project VALUES ('t1', 'pending', 1, 1)")
        with pytest.raises(ValueError):
            restore_batch(source, target, "t1", "p1", 0, 32)
        assert db.in_transaction
        assert db.execute("SELECT id FROM project WHERE id = 'pending'").fetchone() == ("pending",)
        db.rollback()
        assert db.execute("SELECT id FROM project WHERE id = 'pending'").fetchone() is None
        _assert_pairs(target, [])
        _assert_pairs(source, _history())


@pytest.mark.parametrize(
    "damage",
    [
        "UPDATE candidate_journal SET digest = 'changed' WHERE seq = 6",
        "DELETE FROM candidate_journal WHERE seq = 2",
        "DELETE FROM candidate_version WHERE digest = 'd6'",
        "INSERT INTO artifact_binding VALUES ('t1', 'p1', 'orphan', 'v1', 'orphan-digest')",
    ],
)
@pytest.mark.parametrize("bound", [0, 1])
def test_full_source_verification_precedes_bounded_writes(damage: str, bound: int) -> None:
    with _database(3) as source, _database(3) as target:
        _populate(source)
        with source:
            source.execute(damage)
        with pytest.raises(ValueError):
            restore_batch(source, target, "t1", "p1", 0, 1, stop_at=bound)
        _assert_pairs(target, [])
        assert verified_rows(target, "t1", "p1") == []
        assert not source.in_transaction


@pytest.mark.parametrize("version", [2, 3])
def test_later_conflict_preserves_prefix_and_retry_is_idempotent(version: int) -> None:
    with _database(3) as source, _database(version) as target:
        _populate(source)
        history = _history()
        conflict = ("t1", "p1", "a", "v2", "different")
        assert put_candidate(target, *conflict)
        for _ in range(2):
            with pytest.raises(ValueError):
                restore_batch(source, target, "t1", "p1", 0, 32, stop_at=6)
            _assert_pairs(target, [conflict, history[0]])
            assert not source.in_transaction

        with target:
            target.execute("DELETE FROM candidate_version WHERE digest = 'different'")
            target.execute("DELETE FROM artifact_binding WHERE digest = 'different'")
            if version == 3:
                target.execute("DELETE FROM candidate_journal WHERE digest = 'different'")
                target.execute("UPDATE candidate_journal SET seq = 1 WHERE seq = 2")

        assert restore_batch(source, target, "t1", "p1", 0, 32, stop_at=6) == (6, 2)
        assert restore_batch(source, target, "t1", "p1", 0, 32, stop_at=6) == (6, 0)
        _assert_pairs(target, [history[0], history[3], history[5]])
        if version == 3:
            assert verified_rows(target, "t1", "p1") == [
                (1, "a", "v1", "d1"),
                (2, "a", "v2", "d4"),
                (3, "c", "v1", "d6"),
            ]


def test_sqlite_failure_propagates_and_retry_resumes_committed_prefix() -> None:
    with _database(3) as source, _database(3) as target:
        _populate(source)
        target.execute(
            """
            CREATE TEMP TRIGGER reject_second
            BEFORE INSERT ON main.candidate_version
            WHEN NEW.digest = 'd4'
            BEGIN
                SELECT RAISE(ABORT, 'synthetic failure');
            END
            """
        )
        with pytest.raises(sqlite3.IntegrityError, match="synthetic failure"):
            restore_batch(source, target, "t1", "p1", 0, 32, stop_at=6)
        _assert_pairs(target, [_history()[0]])
        assert verified_rows(target, "t1", "p1") == [(1, "a", "v1", "d1")]
        assert not source.in_transaction

        target.execute("DROP TRIGGER temp.reject_second")
        assert restore_batch(source, target, "t1", "p1", 0, 32, stop_at=6) == (6, 2)
        assert restore_batch(source, target, "t1", "p1", 0, 32, stop_at=6) == (6, 0)
        assert verified_rows(target, "t1", "p1") == [
            (1, "a", "v1", "d1"),
            (2, "a", "v2", "d4"),
            (3, "c", "v1", "d6"),
        ]
