"""Transaction-scoped storage for immutable business records."""

import re
import sqlite3

type Key = tuple[str, str, str, str, int]

_COLUMNS = "tenant_id, project_id, kind, object_id, revision"
_WHERE = "tenant_id=? AND project_id=? AND kind=? AND object_id=? AND revision=?"
_SCHEMA = """
CREATE TABLE main.business_record (
    tenant_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    object_id TEXT NOT NULL,
    revision INTEGER NOT NULL CHECK (revision >= 0),
    body BLOB NOT NULL,
    digest TEXT NOT NULL,
    PRIMARY KEY (tenant_id, project_id, kind, object_id, revision),
    FOREIGN KEY (tenant_id, project_id) REFERENCES project (tenant_id, id)
) STRICT, WITHOUT ROWID
"""


def _transaction(db: sqlite3.Connection) -> None:
    if not db.in_transaction:
        raise ValueError("active transaction required")


def _validate(key: Key) -> None:
    if type(key) is not tuple or len(key) != 5:
        raise ValueError("invalid record key")
    if any(type(part) is not str or not part.strip() for part in key[:4]):
        raise ValueError("invalid record key component")
    if type(key[4]) is not int or not 0 <= key[4] <= 2**63 - 1:
        raise ValueError("invalid revision")


def _tokens(sql: str) -> list[str]:
    return re.findall(r"[A-Za-z_][A-Za-z_0-9]*|[0-9]+|[^\s]", sql.lower())


def _exists(db: sqlite3.Connection) -> bool:
    _transaction(db)
    row = db.execute(
        "SELECT type, sql FROM main.sqlite_schema "
        "WHERE name = ? COLLATE NOCASE AND type IN ('table', 'view')",
        ("business_record",),
    ).fetchone()
    if row is None:
        return False
    if (
        row[0] != "table"
        or type(row[1]) is not str
        or _tokens(row[1]) != _tokens(_SCHEMA.replace("main.", "", 1))
    ):
        raise ValueError("incompatible business_record schema")
    if db.execute(
        "SELECT 1 FROM main.sqlite_schema WHERE type='trigger' "
        "AND tbl_name='business_record' COLLATE NOCASE LIMIT 1"
    ).fetchone():
        raise ValueError("Unexpected business record trigger")
    return True


def initialize(db: sqlite3.Connection) -> None:
    if not _exists(db):
        db.execute(_SCHEMA)


def fetch(db: sqlite3.Connection, key: Key) -> tuple[bytes, str] | None:
    _validate(key)
    if not _exists(db):
        raise ValueError("business_record table missing")
    row = db.execute(
        f"SELECT body, digest FROM main.business_record WHERE {_WHERE}", key
    ).fetchone()
    if row is None:
        return None
    body, digest = row
    if type(body) is not bytes or type(digest) is not str:
        raise ValueError("invalid stored record")
    return body, digest


def append(db: sqlite3.Connection, key: Key, body: bytes, digest: str) -> bool:
    if type(body) is not bytes or type(digest) is not str:
        raise ValueError("invalid record value")
    existing = fetch(db, key)
    if existing is not None:
        if existing != (body, digest):
            raise ValueError("immutable record conflict")
        return False
    cursor = db.execute(
        f"INSERT INTO main.business_record ({_COLUMNS}, body, digest) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (*key, body, digest),
    )
    if cursor.rowcount != 1 or fetch(db, key) != (body, digest):
        raise ValueError("record insertion ignored or altered")
    return True


def inventory(db: sqlite3.Connection) -> list[tuple[Key, bytes, str]]:
    if not _exists(db):
        return []
    records: list[tuple[Key, bytes, str]] = []
    for row in db.execute(
        f"SELECT {_COLUMNS}, body, digest FROM main.business_record ORDER BY {_COLUMNS}"
    ):
        key: Key = (row[0], row[1], row[2], row[3], row[4])
        _validate(key)
        body, digest = row[5], row[6]
        if type(body) is not bytes or type(digest) is not str:
            raise ValueError("invalid stored record")
        records.append((key, body, digest))
    return records
