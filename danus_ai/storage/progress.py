"""Transactional source identity and verified restore progress."""

import re
import secrets
import sqlite3

_PREFIX = "candidate_journal_epoch_"
_MAX_POSITION = (1 << 63) - 1


def _cursor(db: sqlite3.Connection) -> sqlite3.Cursor:
    if not isinstance(db, sqlite3.Connection) or not db.in_transaction:
        raise ValueError("An active SQLite transaction is required")
    cursor = db.cursor()
    cursor.row_factory = None
    return cursor


def _epoch(value: object) -> str:
    if type(value) is not str or re.fullmatch(r"[0-9a-f]{32}", value) is None:
        raise ValueError("Invalid journal epoch")
    return value


def _position(value: object) -> int:
    if type(value) is not int or not 0 <= value <= _MAX_POSITION:
        raise ValueError("Invalid restore position")
    return value


def _key(tenant: str, project: str, epoch: str) -> None:
    for value in (tenant, project):
        if type(value) is not str or not value.strip() or "\x00" in value:
            raise ValueError("Invalid tenant or project")
    _epoch(epoch)


def source_epoch(db: sqlite3.Connection) -> str:
    """Return or create the journal epoch in the caller's transaction."""
    cur = _cursor(db)
    if cur.execute("PRAGMA main.user_version").fetchone() != (3,):
        raise ValueError("Epoch identity requires schema revision 3")
    if cur.execute("PRAGMA foreign_keys").fetchone() != (1,):
        raise ValueError("Foreign key enforcement is required")
    if (
        cur.execute(
            """
        SELECT 1 FROM main.sqlite_schema
        WHERE type = 'table' AND name = 'candidate_journal'
        """
        ).fetchone()
        is None
    ):
        raise ValueError("The candidate journal is missing")

    markers = cur.execute(
        """
        SELECT name FROM main.sqlite_schema
        WHERE type = 'trigger' AND tbl_name = 'candidate_journal'
          AND name GLOB ?
        LIMIT 2
        """,
        (_PREFIX + "*",),
    ).fetchall()
    if len(markers) > 1:
        raise ValueError("Multiple candidate journal epoch markers")
    if markers:
        name = markers[0][0]
        if type(name) is not str or not name.startswith(_PREFIX):
            raise ValueError("Invalid candidate journal epoch marker")
        return _epoch(name.removeprefix(_PREFIX))

    token = secrets.token_hex(16)
    cur.execute(
        f"""
        CREATE TRIGGER main.{_PREFIX}{token}
        AFTER INSERT ON main.candidate_journal
        WHEN 0
        BEGIN
            SELECT 1;
        END
        """
    )
    return token


def _current(cur: sqlite3.Cursor, tenant: str, project: str) -> tuple[str, int] | None:
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS main.verified_restore_position (
            tenant TEXT NOT NULL,
            project TEXT NOT NULL,
            epoch TEXT NOT NULL CHECK (
                length(epoch) = 32 AND epoch NOT GLOB '*[^0-9a-f]*'
            ),
            position INTEGER NOT NULL CHECK (position >= 0),
            PRIMARY KEY (tenant, project)
        ) STRICT, WITHOUT ROWID
        """
    )
    rows = cur.execute(
        """
        SELECT tenant, project, epoch, position, typeof(position)
        FROM main.verified_restore_position
        WHERE tenant = ? AND project = ?
        LIMIT 2
        """,
        (tenant, project),
    ).fetchall()
    if not rows:
        return None
    if len(rows) != 1:
        raise ValueError("Duplicate restore positions")
    owner, name, epoch, position, storage = rows[0]
    if owner != tenant or name != project or storage != "integer":
        raise ValueError("Invalid restore position row")
    return _epoch(epoch), _position(position)


def _store(
    cur: sqlite3.Cursor,
    tenant: str,
    project: str,
    epoch: str,
    after: int,
    current: tuple[str, int] | None,
) -> None:
    if current is None:
        cur.execute(
            """
            INSERT INTO main.verified_restore_position
                (tenant, project, epoch, position)
            VALUES (?, ?, ?, ?)
            """,
            (tenant, project, epoch, after),
        )
    else:
        cur.execute(
            """
            UPDATE main.verified_restore_position
            SET epoch = ?, position = ?
            WHERE tenant = ? AND project = ? AND epoch = ? AND position = ?
            """,
            (epoch, after, tenant, project, *current),
        )
    if cur.rowcount != 1 or _current(cur, tenant, project) != (epoch, after):
        raise ValueError("Restore position update failed")


def read_position(db: sqlite3.Connection, tenant: str, project: str, epoch: str) -> int:
    """Start each change of journal epoch at zero."""
    cur = _cursor(db)
    _key(tenant, project, epoch)
    current = _current(cur, tenant, project)
    if current is None or current[0] != epoch:
        _store(cur, tenant, project, epoch, 0, current)
        return 0
    return current[1]


def rewind(db: sqlite3.Connection, tenant: str, project: str, epoch: str, expected: int) -> None:
    """Only reset the position observed in the same target transaction."""
    cur = _cursor(db)
    _key(tenant, project, epoch)
    if _current(cur, tenant, project) != (epoch, _position(expected)):
        raise ValueError("Stale restore checkpoint")
    _store(cur, tenant, project, epoch, 0, (epoch, expected))


def advance(
    db: sqlite3.Connection,
    tenant: str,
    project: str,
    epoch: str,
    expected: int,
    after: int,
) -> None:
    """Compare and advance the position in the caller's transaction."""
    cur = _cursor(db)
    _key(tenant, project, epoch)
    if _position(after) < _position(expected):
        raise ValueError("Restore position cannot decrease")
    current = _current(cur, tenant, project)
    if current != (epoch, expected):
        raise ValueError("Restore position mismatch")
    _store(cur, tenant, project, epoch, after, current)
