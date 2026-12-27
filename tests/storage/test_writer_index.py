"""The digest lookup should stay indexed across explicit storage migrations."""

import sqlite3
from contextlib import closing

from danus_ai.storage.migration import downgrade, migrate, upgrade

NAME = "candidate_version_digest_idx"


def _check(db: sqlite3.Connection) -> None:
    indexes = db.execute("PRAGMA main.index_list('candidate_version')").fetchall()
    assert [x[1] for x in indexes].count(NAME) == 1
    plan = db.execute(
        "EXPLAIN QUERY PLAN SELECT * FROM candidate_version WHERE "
        "(tenant_id=? AND project_id=? AND object_id=? AND content_version=?) OR digest=?",
        ("t", "p", "obj", "v", "d"),
    ).fetchall()
    assert any(NAME in row[3] for row in plan)
    assert not any("SCAN " in row[3] for row in plan)


def test_reopen_writable_v2_and_rebuild() -> None:
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("PRAGMA foreign_keys=ON")
        migrate(db)
        _check(db)
        db.execute("DROP INDEX candidate_version_digest_idx")
        with db:
            db.execute("INSERT INTO account VALUES('a',1,'login','t',1)")
            db.execute("INSERT INTO tenant VALUES('t',1,'a',1)")
            db.execute("INSERT INTO project VALUES('t','p',1,1)")
            for name in ("artifact_binding", "candidate_version"):
                db.execute(f"INSERT INTO {name} VALUES('t','p','obj','v','d')")
        migrate(db)
        migrate(db)
        _check(db)
        upgrade(db)
        _check(db)
        downgrade(db)
        _check(db)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        assert db.execute("SELECT digest FROM candidate_version").fetchall() == [("d",)]
