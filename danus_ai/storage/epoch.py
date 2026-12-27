"""Persistent identity for a single generation of the v3 candidate journal."""

import sqlite3

from .progress import source_epoch


def ensure_epoch(db: sqlite3.Connection) -> str:
    """Return the journal's epoch, creating an inert marker on first access."""
    if not isinstance(db, sqlite3.Connection):
        raise ValueError("Epoch identity requires a SQLite connection")
    if db.in_transaction:
        raise ValueError("Epoch identity requires an idle connection")

    db.execute("BEGIN IMMEDIATE")
    try:
        token = source_epoch(db)
        db.execute("COMMIT")
    except BaseException:
        if db.in_transaction:
            db.execute("ROLLBACK")
        raise
    return token
