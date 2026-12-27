"""Initial migration for the isolated CandidateHypothesis test slice."""

import sqlite3

from .layout import audit_layout, require_layout
from .schema_sql import BINDING_MIGRATION as BINDING_MIGRATION
from .schema_sql import INITIAL_SCHEMA as INITIAL_SCHEMA

VERSION = 2


def _writer_index(db: sqlite3.Connection) -> None:
    db.execute(
        "CREATE INDEX IF NOT EXISTS main.candidate_version_digest_idx ON candidate_version(digest)"
    )


def migrate(db: sqlite3.Connection) -> None:
    # Execute each statement under one lock so an unchecked v1 row cannot arrive
    # between the empty-table check and the schema change.
    db.execute("BEGIN IMMEDIATE")
    with db:
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version in (VERSION, 3):
            audit_layout(db)
            _writer_index(db)
            return
        if version == 0:
            for statement in INITIAL_SCHEMA.strip().rstrip(";").split(";"):
                db.execute(statement)
        elif version != 1:
            raise ValueError("Unsupported migration revision")
        if db.execute("SELECT 1 FROM candidate_version LIMIT 1").fetchone() is not None:
            raise ValueError("V1 candidates lack artifact bindings; start a fresh test run")
        for statement in BINDING_MIGRATION.strip().rstrip(";").split(";"):
            db.execute(statement)
        _writer_index(db)


def _validate_journal_migration(db: sqlite3.Connection) -> int:
    version = db.execute("PRAGMA main.user_version").fetchone()[0]
    if type(version) is not int or version not in (2, 3):
        raise ValueError("Unsupported migration revision")
    if db.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
        raise ValueError("Foreign key enforcement is required")
    if db.execute("PRAGMA main.foreign_key_check").fetchone() is not None:
        raise ValueError("Foreign key violations detected")
    return version


def _validate_artifact_bindings(db: sqlite3.Connection) -> None:
    orphan = db.execute(
        """
        SELECT 1
        FROM main.artifact_binding AS b
        WHERE NOT EXISTS (
            SELECT 1
            FROM main.candidate_version AS c
            WHERE c.tenant_id = b.tenant_id
              AND c.project_id = b.project_id
              AND c.object_id = b.object_id
              AND c.content_version = b.content_version
              AND c.digest = b.digest
        )
        LIMIT 1
        """
    ).fetchone()
    if orphan is not None:
        raise ValueError("Artifact binding lacks a matching candidate")


def upgrade(db: sqlite3.Connection) -> None:
    """Opt in to the v3 insertion journal with a fresh cursor epoch."""
    if db.in_transaction:
        raise ValueError("Upgrade requires a connection without an active transaction")

    db.execute("BEGIN IMMEDIATE")
    with db:
        version = _validate_journal_migration(db)
        if version == 3:
            require_layout(db)
            return

        _validate_artifact_bindings(db)
        db.execute(
            """
            CREATE TABLE main.candidate_journal (
                seq INTEGER PRIMARY KEY,
                tenant_id TEXT NOT NULL,
                project_id TEXT NOT NULL,
                object_id TEXT NOT NULL,
                content_version TEXT NOT NULL,
                digest TEXT NOT NULL
            )
            """
        )
        db.execute(
            """
            INSERT INTO main.candidate_journal (
                tenant_id, project_id, object_id, content_version, digest
            )
            SELECT tenant_id, project_id, object_id, content_version, digest
            FROM main.candidate_version
            ORDER BY tenant_id COLLATE BINARY ASC,
                     project_id COLLATE BINARY ASC,
                     object_id COLLATE BINARY ASC,
                     content_version COLLATE BINARY ASC
            """
        )
        db.execute(
            """
            CREATE TRIGGER main.journal_insert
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
        )
        db.execute("PRAGMA main.user_version = 3")


def _validate_rollback_journal(db: sqlite3.Connection) -> None:
    for expected, (seq,) in enumerate(
        db.execute("SELECT seq FROM main.candidate_journal ORDER BY seq"), start=1
    ):
        if type(seq) is not int or seq != expected:
            raise ValueError("Journal sequences must be contiguous positive integers from 1")

    mismatch = db.execute(
        """
        SELECT 1
        FROM (
            SELECT tenant_id, project_id, object_id, content_version, digest,
                   COUNT(*) AS balance
            FROM main.candidate_version
            GROUP BY tenant_id, project_id, object_id, content_version, digest
            UNION ALL
            SELECT tenant_id, project_id, object_id, content_version, digest,
                   -COUNT(*) AS balance
            FROM main.candidate_journal
            GROUP BY tenant_id, project_id, object_id, content_version, digest
        )
        GROUP BY tenant_id, project_id, object_id, content_version, digest
        HAVING SUM(balance) != 0
        LIMIT 1
        """
    ).fetchone()
    if mismatch is not None:
        raise ValueError("Journal projection does not match current candidates")


def downgrade(db: sqlite3.Connection) -> None:
    """Restore v2 only when the journal can be rebuilt without losing history."""
    if db.in_transaction:
        raise ValueError("Downgrade requires a connection without an active transaction")

    db.execute("BEGIN IMMEDIATE")
    with db:
        version = _validate_journal_migration(db)
        if version == 2:
            return

        _validate_rollback_journal(db)
        db.execute("DROP TRIGGER main.journal_insert")
        db.execute("DROP TABLE main.candidate_journal")
        db.execute("PRAGMA main.user_version = 2")
