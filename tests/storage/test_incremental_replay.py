"""Offline migration and incremental replay rehearsals using synthetic SQLite data."""

import sqlite3
from collections.abc import Callable, Iterator
from typing import cast

import pytest

from danus_ai.storage.migration import VERSION, downgrade, migrate, upgrade
from danus_ai.storage.replay import read_page

Candidate = tuple[str, str, str, str, str]
JournalRow = tuple[int, str, str, str, str, str]
PageRow = tuple[int, str, str, str]
Migration = Callable[[sqlite3.Connection], None]


@pytest.fixture
def db() -> Iterator[sqlite3.Connection]:
    connection = sqlite3.connect(":memory:")
    try:
        connection.execute("PRAGMA foreign_keys = ON")
        migrate(connection)
        yield connection
    finally:
        connection.close()


def _version(db: sqlite3.Connection) -> int:
    value = db.execute("PRAGMA main.user_version").fetchone()[0]
    assert type(value) is int
    return value


def _snapshot(db: sqlite3.Connection) -> tuple[int, tuple[str, ...]]:
    return _version(db), tuple(db.iterdump())


def _schema(db: sqlite3.Connection) -> list[tuple[str, str, str, str | None]]:
    return [
        (kind, name, table, sql)
        for kind, name, table, sql in db.execute(
            "SELECT type, name, tbl_name, sql FROM main.sqlite_schema ORDER BY type, name"
        )
    ]


def _scope(db: sqlite3.Connection, tenant: str, project: str) -> None:
    if db.execute("SELECT 1 FROM tenant WHERE id = ?", (tenant,)).fetchone() is None:
        account = f"account:{tenant}"
        db.execute(
            "INSERT INTO account VALUES (?, 1, ?, ?, 1)",
            (account, f"subject:{tenant}", tenant),
        )
        db.execute("INSERT INTO tenant VALUES (?, 1, ?, 1)", (tenant, account))
    db.execute(
        "INSERT INTO project VALUES (?, ?, 1, 1) ON CONFLICT(tenant_id, id) DO NOTHING",
        (tenant, project),
    )


def _bind(db: sqlite3.Connection, row: Candidate) -> None:
    db.execute("INSERT INTO artifact_binding VALUES (?, ?, ?, ?, ?)", row)


def _insert(db: sqlite3.Connection, row: Candidate) -> None:
    _bind(db, row)
    db.execute("INSERT INTO candidate_version VALUES (?, ?, ?, ?, ?)", row)


def _seed(db: sqlite3.Connection, rows: list[Candidate]) -> None:
    with db:
        for row in rows:
            _scope(db, row[0], row[1])
            _insert(db, row)
    assert not db.in_transaction


def _journal(db: sqlite3.Connection) -> list[JournalRow]:
    return [
        (seq, tenant, project, obj, version, digest)
        for seq, tenant, project, obj, version, digest in db.execute(
            """
            SELECT seq, tenant_id, project_id, object_id, content_version, digest
            FROM main.candidate_journal ORDER BY seq
            """
        )
    ]


def _expected(rows: list[Candidate]) -> list[JournalRow]:
    return [
        (seq, tenant, project, obj, version, digest)
        for seq, (tenant, project, obj, version, digest) in enumerate(rows, start=1)
    ]


def _assert_healthy(db: sqlite3.Connection, version: int) -> None:
    assert not db.in_transaction
    assert _version(db) == version
    assert db.execute("PRAGMA foreign_keys").fetchone() == (1,)
    assert db.execute("PRAGMA main.foreign_key_check").fetchall() == []


def test_opt_in_empty_round_trip_preserves_default_schema(db: sqlite3.Connection) -> None:
    assert VERSION == 2
    _assert_healthy(db, 2)
    original = _snapshot(db)
    schema = _schema(db)
    migrate(db)
    downgrade(db=db)
    assert _snapshot(db) == original
    assert all(name not in {"candidate_journal", "journal_insert"} for _, name, _, _ in schema)

    upgrade(db=db)
    _assert_healthy(db, 3)
    assert _journal(db) == []
    assert read_page(db, "t", "p", 0, 100) == []
    added = set(_schema(db)) - set(schema)
    assert set(schema) <= set(_schema(db))
    assert {(kind, name, table) for kind, name, table, _ in added} == {
        ("table", "candidate_journal", "candidate_journal"),
        ("trigger", "journal_insert", "candidate_version"),
    }
    assert db.execute("PRAGMA table_info(candidate_journal)").fetchall() == [
        (0, "seq", "INTEGER", 0, None, 1),
        (1, "tenant_id", "TEXT", 1, None, 0),
        (2, "project_id", "TEXT", 1, None, 0),
        (3, "object_id", "TEXT", 1, None, 0),
        (4, "content_version", "TEXT", 1, None, 0),
        (5, "digest", "TEXT", 1, None, 0),
    ]
    upgraded = _snapshot(db)
    upgrade(db)
    assert _snapshot(db) == upgraded
    downgrade(db)
    _assert_healthy(db, 2)
    assert _schema(db) == schema
    assert _snapshot(db) == original


def test_binary_backfill_and_trigger_order_across_epochs(db: sqlite3.Connection) -> None:
    ordered: list[Candidate] = [
        ("A", "P", "O", "10", "z"),
        ("A", "P", "O", "2", "y"),
        ("A", "P", "O", "Z", "x"),
        ("A", "P", "O", "a", "w"),
        ("A", "P", "o", "1", "v"),
        ("A", "p", "O", "1", "u"),
        ("a", "P", "O", "1", "t"),
        ("é", "P", "O", "1", "s"),
    ]
    _seed(db, list(reversed(ordered)))
    original = _snapshot(db)
    upgrade(db)
    assert _journal(db) == _expected(ordered)
    downgrade(db)
    assert _snapshot(db) == original

    upgrade(db)
    appended: list[Candidate] = [
        ("a", "P", "Z", "1", "new-1"),
        ("A", "P", "A", "1", "new-2"),
    ]
    _seed(db, appended)
    assert _journal(db) == _expected(ordered + appended)
    before = _snapshot(db)
    upgrade(db)
    assert _snapshot(db) == before
    downgrade(db=db)
    _assert_healthy(db, 2)
    assert db.execute("SELECT COUNT(*) FROM candidate_version").fetchone() == (10,)
    with pytest.raises(ValueError):
        read_page(db, "A", "P", 0, 1)
    upgrade(db)
    assert _journal(db) == _expected(sorted(ordered + appended, key=lambda row: row[:4]))
    _assert_healthy(db, 3)


@pytest.mark.parametrize("version", [2, 3])
@pytest.mark.parametrize("operation", [upgrade, downgrade])
def test_active_caller_transaction_is_untouched(
    db: sqlite3.Connection, version: int, operation: Migration
) -> None:
    if version == 3:
        upgrade(db)
    _scope(db, "t", "p")
    _insert(db, ("t", "p", "pending", "1", "digest"))
    assert db.in_transaction
    statements: list[str] = []
    db.set_trace_callback(statements.append)
    try:
        with pytest.raises(ValueError):
            operation(db)
    finally:
        db.set_trace_callback(None)
    assert statements == []
    assert db.in_transaction
    assert _version(db) == version
    assert db.execute("SELECT object_id FROM candidate_version").fetchall() == [("pending",)]
    db.rollback()
    assert db.execute("SELECT * FROM account").fetchall() == []
    assert db.execute("SELECT * FROM candidate_version").fetchall() == []
    if version == 3:
        assert _journal(db) == []


@pytest.mark.parametrize("operation", [upgrade, downgrade])
@pytest.mark.parametrize("version", [0, 1, 4, 99])
def test_unsupported_revisions_are_atomic(
    db: sqlite3.Connection, operation: Migration, version: int
) -> None:
    db.execute(f"PRAGMA user_version = {version}")
    before = _snapshot(db)
    with pytest.raises(ValueError):
        operation(db)
    assert not db.in_transaction
    assert _snapshot(db) == before


@pytest.mark.parametrize("operation", [upgrade, downgrade])
@pytest.mark.parametrize("version", [2, 3])
@pytest.mark.parametrize("violation", [False, True])
def test_enforcement_and_existing_fk_errors_rejected_even_on_noop(
    db: sqlite3.Connection, operation: Migration, version: int, violation: bool
) -> None:
    if version == 3:
        upgrade(db)
    db.execute("PRAGMA foreign_keys = OFF")
    if violation:
        with db:
            db.execute("INSERT INTO project VALUES ('missing', 'p', 1, 1)")
        db.execute("PRAGMA foreign_keys = ON")
        assert db.execute("PRAGMA foreign_key_check").fetchone() is not None
    before = _snapshot(db)
    with pytest.raises(ValueError):
        operation(db)
    assert not db.in_transaction
    assert _snapshot(db) == before
    assert db.execute("PRAGMA foreign_keys").fetchone() == (int(violation),)


@pytest.mark.parametrize(
    ("operation", "version"),
    [(upgrade, 2), (upgrade, 3), (downgrade, 2), (downgrade, 3)],
)
def test_migrations_own_immediate_transaction(
    db: sqlite3.Connection, operation: Migration, version: int
) -> None:
    if version == 3:
        upgrade(db)
    statements: list[str] = []
    db.set_trace_callback(statements.append)
    try:
        operation(db)
    finally:
        db.set_trace_callback(None)
    normalized = [statement.strip().upper() for statement in statements]
    assert normalized[0] == "BEGIN IMMEDIATE"
    assert normalized[-1] == "COMMIT"
    assert normalized.count("COMMIT") == 1
    assert not db.in_transaction


@pytest.mark.parametrize(
    "orphan",
    [
        ("other", "p", "o", "1", "extra"),
        ("t", "other", "o", "1", "extra"),
        ("t", "p", "other", "1", "extra"),
        ("t", "p", "o", "2", "extra"),
    ],
)
def test_orphan_binding_blocks_only_v2_upgrade(db: sqlite3.Connection, orphan: Candidate) -> None:
    _seed(db, [("t", "p", "o", "1", "original")])
    with db:
        _scope(db, orphan[0], orphan[1])
        _bind(db, orphan)
    _assert_healthy(db, 2)
    before = _snapshot(db)
    downgrade(db)
    assert _snapshot(db) == before
    with pytest.raises(ValueError):
        upgrade(db)
    _assert_healthy(db, 2)
    assert _snapshot(db) == before
    with db:
        db.execute("INSERT INTO candidate_version VALUES (?, ?, ?, ?, ?)", orphan)
    upgrade(db)
    assert len(_journal(db)) == 2


def test_binding_without_any_candidate_is_rejected(db: sqlite3.Connection) -> None:
    with db:
        _scope(db, "t", "p")
        _bind(db, ("t", "p", "only", "1", "digest"))
    before = _snapshot(db)
    with pytest.raises(ValueError):
        upgrade(db)
    assert _snapshot(db) == before
    _assert_healthy(db, 2)


def test_v3_noop_and_downgrade_allow_unreferenced_binding(db: sqlite3.Connection) -> None:
    _seed(db, [("t", "p", "o", "1", "digest")])
    upgrade(db)
    with db:
        _bind(db, ("t", "p", "unused", "1", "extra"))
    before = _snapshot(db)
    upgrade(db)
    assert _snapshot(db) == before
    downgrade(db)
    _assert_healthy(db, 2)
    assert db.execute("SELECT COUNT(*) FROM artifact_binding").fetchone() == (2,)
    with pytest.raises(ValueError):
        upgrade(db)
    _assert_healthy(db, 2)


def test_trigger_collision_rolls_back_backfill_and_schema(db: sqlite3.Connection) -> None:
    _seed(db, [("t", "p", "o", "1", "digest")])
    db.execute("CREATE TRIGGER journal_insert AFTER INSERT ON project BEGIN SELECT 1; END")
    before = _snapshot(db)
    with pytest.raises(sqlite3.OperationalError):
        upgrade(db)
    _assert_healthy(db, 2)
    assert _snapshot(db) == before
    db.execute("DROP TRIGGER journal_insert")
    upgrade(db)
    assert _journal(db) == [(1, "t", "p", "o", "1", "digest")]


def test_failed_drop_restores_trigger_and_journal(db: sqlite3.Connection) -> None:
    _seed(db, [("t", "p", "o", "1", "digest")])
    upgrade(db)
    before = _snapshot(db)

    def deny_journal_drop(
        action: int,
        name: str | None,
        detail: str | None,
        database: str | None,
        source: str | None,
    ) -> int:
        if action == sqlite3.SQLITE_DROP_TABLE and name == "candidate_journal":
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    db.set_authorizer(deny_journal_drop)
    try:
        with pytest.raises(sqlite3.DatabaseError):
            downgrade(db)
    finally:
        db.set_authorizer(None)
    _assert_healthy(db, 3)
    assert _snapshot(db) == before
    with db:
        _insert(db, ("t", "p", "next", "1", "next-digest"))
    assert _journal(db)[-1] == (2, "t", "p", "next", "1", "next-digest")
    downgrade(db)
    _assert_healthy(db, 2)


@pytest.mark.parametrize(
    "mutation",
    [
        "UPDATE candidate_journal SET seq = -1 WHERE seq = 1",
        "UPDATE candidate_journal SET seq = 0 WHERE seq = 1",
        "UPDATE candidate_journal SET seq = 4 WHERE seq = 3",
        "UPDATE candidate_journal SET seq = seq + 10",
        "UPDATE candidate_journal SET tenant_id = 'T' WHERE seq = 1",
        "UPDATE candidate_journal SET project_id = 'P' WHERE seq = 1",
        "UPDATE candidate_journal SET object_id = 'wrong' WHERE seq = 1",
        "UPDATE candidate_journal SET content_version = 'other' WHERE seq = 1",
        "UPDATE candidate_journal SET digest = 'wrong' WHERE seq = 1",
        "DELETE FROM candidate_journal WHERE seq = 3",
        "DELETE FROM candidate_version WHERE object_id = 'c'",
        "INSERT INTO candidate_journal VALUES (4, 't', 'p', 'a', '1', 'da')",
        "UPDATE candidate_journal SET object_id = 'a', digest = 'da' WHERE seq = 2",
    ],
)
def test_downgrade_rejects_sequence_or_projection_drift(
    db: sqlite3.Connection, mutation: str
) -> None:
    _seed(
        db,
        [
            ("t", "p", "a", "1", "da"),
            ("t", "p", "b", "1", "db"),
            ("t", "p", "c", "1", "dc"),
        ],
    )
    upgrade(db)
    with db:
        db.execute(mutation)
    _assert_healthy(db, 3)
    before = _snapshot(db)
    with pytest.raises(ValueError):
        downgrade(db)
    _assert_healthy(db, 3)
    assert _snapshot(db) == before


def test_downgrade_compares_multiset_independently_of_sequence_order(
    db: sqlite3.Connection,
) -> None:
    _seed(db, [("t", "p", "a", "1", "da"), ("t", "p", "b", "1", "db")])
    upgrade(db)
    with db:
        db.execute("UPDATE candidate_journal SET seq = 3 WHERE seq = 1")
        db.execute("UPDATE candidate_journal SET seq = 1 WHERE seq = 2")
        db.execute("UPDATE candidate_journal SET seq = 2 WHERE seq = 3")
    downgrade(db)
    _assert_healthy(db, 2)
    assert db.execute("SELECT COUNT(*) FROM candidate_version").fetchone() == (2,)


def test_trigger_and_replay_follow_caller_rollback(db: sqlite3.Connection) -> None:
    _seed(db, [("t", "p", "a", "1", "da")])
    upgrade(db)
    before = _snapshot(db)
    _insert(db, ("t", "p", "b", "2", "db"))
    changes = db.total_changes
    assert read_page(db, "t", "p", 1, 1) == [(2, "b", "2", "db")]
    assert db.in_transaction
    assert db.total_changes == changes
    db.rollback()
    assert _snapshot(db) == before
    assert read_page(db, "t", "p", 1, 1) == []
    with db:
        _insert(db, ("t", "p", "c", "3", "dc"))
    assert read_page(db, "t", "p", 1, 1) == [(2, "c", "3", "dc")]
    downgrade(db)
    _assert_healthy(db, 2)


def test_failed_candidate_insert_does_not_append(db: sqlite3.Connection) -> None:
    _seed(db, [("t", "p", "a", "1", "da")])
    upgrade(db)
    before = _snapshot(db)
    with pytest.raises(sqlite3.IntegrityError), db:
        db.execute("INSERT INTO candidate_version VALUES ('t', 'p', 'b', '1', 'missing')")
    with pytest.raises(sqlite3.IntegrityError), db:
        db.execute("INSERT INTO candidate_version VALUES ('t', 'p', 'a', '1', 'da')")
    assert _snapshot(db) == before
    assert _journal(db) == [(1, "t", "p", "a", "1", "da")]


@pytest.mark.parametrize("backfill_count", [0, 3, 7])
@pytest.mark.parametrize("page_size", [1, 2, 100])
@pytest.mark.parametrize(
    ("tenant", "project"),
    [("t", "p"), ("t", "q"), ("u", "p"), ("u", "q"), ("missing", "p")],
)
def test_independent_scoped_paging_matrix(
    db: sqlite3.Connection,
    backfill_count: int,
    page_size: int,
    tenant: str,
    project: str,
) -> None:
    rows: list[Candidate] = [
        ("u", "p", "same", "1", "d1"),
        ("t", "p", "same", "2", "d2"),
        ("t", "q", "same", "1", "d3"),
        ("t", "p", "same", "1", "d4"),
        ("u", "q", "same", "1", "d5"),
        ("t", "p", "another", "1", "d6"),
        ("u", "p", "last", "1", "d7"),
    ]
    initial = rows[:backfill_count]
    later = rows[backfill_count:]
    _seed(db, initial)
    upgrade(db)
    _seed(db, later)
    sequence = sorted(initial, key=lambda row: row[:4]) + later
    expected: list[PageRow] = [
        (seq, obj, version, digest)
        for seq, (owner, scope, obj, version, digest) in enumerate(sequence, start=1)
        if (owner, scope) == (tenant, project)
    ]
    before = _snapshot(db)
    cursor = 0
    received: list[PageRow] = []
    for offset in range(0, len(expected), page_size):
        page = read_page(db=db, tenant_id=tenant, project_id=project, after=cursor, limit=page_size)
        assert page == expected[offset : offset + page_size]
        assert all(type(row) is tuple for row in page)
        received.extend(page)
        cursor = page[-1][0]
    assert received == expected
    assert read_page(db, tenant, project, cursor, page_size) == []
    for after in range(len(rows) + 1):
        remaining = [row for row in expected if row[0] > after]
        assert read_page(db, tenant, project, after, page_size) == remaining[:page_size]
    assert not db.in_transaction
    assert _snapshot(db) == before


def test_scope_is_literal_case_sensitive_and_untrimmed(db: sqlite3.Connection) -> None:
    rows: list[Candidate] = [
        (" t ", " p ", "spaced", "1", "d1"),
        ("t", "p", "plain", "1", "d2"),
        ("T", "p", "upper-tenant", "1", "d3"),
        ("t", "P", "upper-project", "1", "d4"),
        ("' OR 1=1 --", "%_", "literal", "1", "d5"),
    ]
    upgrade(db)
    _seed(db, rows)
    for seq, (tenant, project, obj, version, digest) in enumerate(rows, start=1):
        assert read_page(db, tenant, project, 0, 100) == [(seq, obj, version, digest)]
    assert read_page(db, " t ", "p", 0, 100) == []
    assert read_page(db, "t", "%", 0, 100) == []
    assert read_page(db, "' OR 1=1 --", "p", 0, 100) == []


def test_page_upper_bound_and_maximum_cursor(db: sqlite3.Connection) -> None:
    upgrade(db)
    rows: list[Candidate] = [("t", "p", f"o{i}", "1", f"d{i}") for i in range(101)]
    _seed(db, rows)
    first = read_page(db, "t", "p", 0, 100)
    assert first == [(i + 1, f"o{i}", "1", f"d{i}") for i in range(100)]
    assert read_page(db, "t", "p", 100, 100) == [(101, "o100", "1", "d100")]
    assert read_page(db, "t", "p", 2**63 - 1, 100) == []


@pytest.mark.parametrize("version", [0, 1, 2, 4])
def test_replay_rejects_wrong_version_even_with_journal(
    db: sqlite3.Connection, version: int
) -> None:
    upgrade(db)
    db.execute(f"PRAGMA user_version = {version}")
    before = _snapshot(db)
    with pytest.raises(ValueError):
        read_page(db, "t", "p", 0, 10)
    assert _snapshot(db) == before
    assert not db.in_transaction


@pytest.mark.parametrize("field", ["tenant", "project"])
@pytest.mark.parametrize("invalid", [None, False, 1, b"scope", "", " ", "\t\n", "\u2003"])
def test_invalid_scope(db: sqlite3.Connection, field: str, invalid: object) -> None:
    upgrade(db)
    tenant = cast(str, invalid) if field == "tenant" else "t"
    project = cast(str, invalid) if field == "project" else "p"
    with pytest.raises(ValueError):
        read_page(db, tenant, project, 0, 1)
    assert not db.in_transaction


class _IntSubclass(int):
    pass


@pytest.mark.parametrize(
    "invalid", [-1, 2**63, 2**100, True, False, 0.0, "0", None, _IntSubclass(1)]
)
def test_invalid_cursor(db: sqlite3.Connection, invalid: object) -> None:
    upgrade(db)
    with pytest.raises(ValueError):
        read_page(db, "t", "p", cast(int, invalid), 1)
    assert not db.in_transaction


@pytest.mark.parametrize(
    "invalid", [-1, 0, 101, 2**100, True, False, 1.0, "1", None, _IntSubclass(1)]
)
def test_invalid_limit(db: sqlite3.Connection, invalid: object) -> None:
    upgrade(db)
    with pytest.raises(ValueError):
        read_page(db, "t", "p", 0, cast(int, invalid))
    assert not db.in_transaction


def test_replay_read_only_with_row_factory_and_shadow_table(db: sqlite3.Connection) -> None:
    _seed(db, [("t", "p", "a", "1", "da")])
    upgrade(db)
    db.execute("CREATE TEMP TABLE candidate_journal (unrelated TEXT)")
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA query_only = ON")
    changes = db.total_changes
    page = read_page(db, "t", "p", 0, 1)
    assert page == [(1, "a", "1", "da")]
    assert type(page[0]) is tuple
    assert not db.in_transaction
    assert db.total_changes == changes


def test_replay_propagates_sqlite_failure_without_ending_transaction(
    db: sqlite3.Connection,
) -> None:
    upgrade(db)
    db.execute("BEGIN")
    db.execute("DROP TABLE candidate_journal")
    with pytest.raises(sqlite3.OperationalError):
        read_page(db, "t", "p", 0, 1)
    assert db.in_transaction
    db.rollback()
    assert read_page(db, "t", "p", 0, 1) == []
