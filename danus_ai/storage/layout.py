"""Validate the candidate storage layout within a caller-owned transaction."""

import re
import sqlite3

from .schema_sql import BINDING_MIGRATION, INITIAL_SCHEMA

_JOURNAL_SQL = """
CREATE TABLE candidate_journal (
    seq INTEGER PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    object_id TEXT NOT NULL,
    content_version TEXT NOT NULL,
    digest TEXT NOT NULL
)
"""

_TRIGGER_SQL = """
CREATE TRIGGER journal_insert
AFTER INSERT ON main.candidate_version
BEGIN
    INSERT INTO candidate_journal (
        tenant_id, project_id, object_id, content_version, digest
    ) VALUES (
        NEW.tenant_id, NEW.project_id, NEW.object_id,
        NEW.content_version, NEW.digest
    );
END
"""

_TOKEN = re.compile(r"[ \t\r\n\f]+|--|/\*|'(?:''|[^'])*'|[A-Za-z_][A-Za-z_0-9]*|[(),.;]")


def _normalize_sql(sql: str) -> tuple[str, ...]:
    """Normalize SQL tokens without changing literals or merging identifiers."""
    tokens: list[str] = []
    position = 0
    while position < len(sql):
        match = _TOKEN.match(sql, position)
        if match is None:
            raise ValueError("Unexpected token in journal schema")
        token = match.group()
        position = match.end()
        if token in ("--", "/*"):
            raise ValueError("Comments are not permitted in journal schema")
        if token.isspace():
            continue
        tokens.append(token if token.startswith("'") else token.lower())
    return tuple(tokens)


_BASE = {
    statement.split()[2]: _normalize_sql(statement)
    for statement in (INITIAL_SCHEMA + BINDING_MIGRATION).split(";")
    if statement.strip().startswith("CREATE TABLE")
}

_EXPECTED_JOURNAL = _normalize_sql(_JOURNAL_SQL)
_EXPECTED_TRIGGERS = frozenset(
    (
        _normalize_sql(_TRIGGER_SQL),
        _normalize_sql(_TRIGGER_SQL.replace("ON main.", "ON ")),
    )
)


def _pragma_int(db: sqlite3.Connection, statement: str) -> int:
    row = db.execute(statement).fetchone()
    if row is None:
        raise ValueError("Required SQLite pragma is unavailable")
    value: object = row[0]
    if type(value) is not int:
        raise ValueError("Invalid SQLite pragma value")
    return value


def require_layout(db: sqlite3.Connection) -> int:
    """Check the active layout without scanning application data."""
    if not db.in_transaction:
        raise ValueError("Layout validation requires an active transaction")

    try:
        if _pragma_int(db, "PRAGMA foreign_keys") != 1:
            raise ValueError("Foreign key enforcement is required")

        version = _pragma_int(db, "PRAGMA main.user_version")
        if version not in (2, 3):
            raise ValueError("Unsupported migration revision")

        base = {
            name: _normalize_sql(sql)
            for name, sql in db.execute(
                "SELECT name,sql FROM main.sqlite_schema WHERE type='table'"
            )
            if name in _BASE
        }
        if base != _BASE:
            raise ValueError("Missing or incompatible candidate base tables")
        rows = db.execute(
            """
            SELECT type, name, tbl_name, sql
            FROM main.sqlite_schema
            WHERE name COLLATE NOCASE IN ('candidate_journal', 'journal_insert')
            """
        ).fetchall()

        if version == 2:
            if rows:
                raise ValueError("Unexpected journal objects in v2 layout")
            return version

        if len(rows) != 2:
            raise ValueError("Missing or conflicting v3 journal objects")

        seen: set[str] = set()
        for kind, name, table, sql in rows:
            if not (isinstance(name, str) and isinstance(table, str) and isinstance(sql, str)):
                raise ValueError("Invalid journal schema metadata")

            name = name.lower()
            table = table.lower()
            if name in seen:
                raise ValueError("Duplicate journal schema object")
            seen.add(name)

            if name == "candidate_journal":
                if (
                    kind != "table"
                    or table != "candidate_journal"
                    or _normalize_sql(sql) != _EXPECTED_JOURNAL
                ):
                    raise ValueError("Invalid candidate journal schema")
            elif name == "journal_insert":
                if (
                    kind != "trigger"
                    or table != "candidate_version"
                    or _normalize_sql(sql) not in _EXPECTED_TRIGGERS
                ):
                    raise ValueError("Invalid journal insertion trigger")
            else:
                raise ValueError("Unexpected journal schema object")

        return version
    except sqlite3.DatabaseError as exc:
        raise ValueError("Unable to validate storage layout") from exc


def audit_layout(db: sqlite3.Connection) -> None:
    """Verify the v3 journal sequence and both complete row multisets."""
    version = require_layout(db)
    if db.execute("PRAGMA main.foreign_key_check").fetchone() is not None:
        raise ValueError("SQLite foreign key check failed")
    if version == 2:
        if db.execute(
            "SELECT * FROM main.artifact_binding EXCEPT "
            "SELECT * FROM main.candidate_version LIMIT 1"
        ).fetchone():
            raise ValueError("Orphaned artifact binding")
        return

    try:
        for expected, (seq,) in enumerate(
            db.execute("SELECT seq FROM main.candidate_journal ORDER BY seq"),
            start=1,
        ):
            if type(seq) is not int or seq != expected:
                raise ValueError("Journal sequences must be contiguous positive integers from 1")

        mismatch = db.execute(
            """
            WITH projections AS (
                SELECT tenant_id, project_id, object_id, content_version, digest,
                       1 AS journal_count, 0 AS candidate_count, 0 AS binding_count
                FROM main.candidate_journal
                UNION ALL
                SELECT tenant_id, project_id, object_id, content_version, digest,
                       0, 1, 0
                FROM main.candidate_version
                UNION ALL
                SELECT tenant_id, project_id, object_id, content_version, digest,
                       0, 0, 1
                FROM main.artifact_binding
            )
            SELECT 1
            FROM projections
            GROUP BY tenant_id COLLATE BINARY,
                     project_id COLLATE BINARY,
                     object_id COLLATE BINARY,
                     content_version COLLATE BINARY,
                     digest COLLATE BINARY
            HAVING SUM(journal_count) != SUM(candidate_count)
                OR SUM(journal_count) != SUM(binding_count)
            LIMIT 1
            """
        ).fetchone()
        if mismatch is not None:
            raise ValueError("Journal rows do not match candidates and artifact bindings")
    except sqlite3.DatabaseError as exc:
        raise ValueError("Unable to audit storage layout") from exc
