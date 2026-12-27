import sqlite3

import pytest

from danus_ai.storage.audit_service import audit


def sample() -> sqlite3.Connection:
    db = sqlite3.connect(":memory:")
    for name in ("artifact_binding", "candidate_version"):
        db.execute(
            f"create table {name}(tenant_id,project_id,"
            "object_id,content_version,digest,"
            "unique(tenant_id,project_id,object_id,content_version))"
        )
        db.executemany(
            f"insert into {name} values(?,?,?,?,?)",
            [
                ("t", "p", "a", "1", "x"),
                ("t", "p", "b", "1", "y"),
                ("t", "p", "c", "1", "z"),
                ("u", "p", "a", "1", "other"),
            ],
        )
    return db


def test_stop_at_conflict() -> None:
    db = sample()
    cursor, _, delta = audit(
        db, "t", "p", None, [("a", "1", "x"), ("b", "1", "wrong"), ("c", "1", "z")]
    )
    assert cursor == ("a", "1")
    assert delta["conflict"] == ["1:b1"]
    assert db.in_transaction
    db.close()


def test_missing_binding() -> None:
    db = sample()
    db.execute("delete from artifact_binding where object_id='b'")
    with pytest.raises(ValueError):
        audit(db, "t", "p", None, [])
    db.close()


def test_require_snapshot() -> None:
    db = sample()
    db.commit()
    with pytest.raises(ValueError):
        audit(db, "t", "p", None, [])
    db.close()


def test_resume() -> None:
    db = sample()
    cursor, _, delta = audit(db, "t", "p", ("a", "1"), [("b", "1", "y"), ("c", "1", "z")], 2)
    assert cursor == ("c", "1") and not any(delta.values())
    db.close()
