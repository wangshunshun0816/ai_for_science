"""Internal immutable observations. No grants, billing, state transitions or dispatch."""

import json
import sqlite3
from dataclasses import dataclass
from hashlib import sha256

from danus_ai.contracts.execution_records import InvocationRecord, Usage
from danus_ai.contracts.planning import ResearchTask
from danus_ai.contracts.references import RecordLocator
from danus_ai.contracts.transitions import AttemptSnapshot

from .candidates import CandidateStore

type Fact = ResearchTask | AttemptSnapshot | InvocationRecord | Usage
_TABLES: dict[str, tuple[str, type[Fact]]] = {
    "ResearchTask": ("research_task", ResearchTask),
    "Attempt": ("run_attempt", AttemptSnapshot),
    "InvocationRecord": ("model_invocation", InvocationRecord),
    "Usage": ("budget_event", Usage),
}


def _ddl(name: str) -> str:
    return f"""CREATE TABLE {name} (
    tenant_id TEXT NOT NULL, project_id TEXT NOT NULL,
    id TEXT NOT NULL, revision INTEGER NOT NULL CHECK (revision>=0),
    task_id TEXT NOT NULL, task_revision INTEGER NOT NULL,
    body BLOB NOT NULL, digest TEXT NOT NULL,
    PRIMARY KEY(tenant_id,project_id,id,revision),
    FOREIGN KEY(tenant_id,project_id) REFERENCES project(tenant_id,id),
    FOREIGN KEY(tenant_id,project_id,task_id,task_revision)
      REFERENCES research_task(tenant_id,project_id,id,revision)
    ) STRICT, WITHOUT ROWID"""


def _present(db: sqlite3.Connection) -> bool:
    expected = {n: _ddl(n) for n, _ in _TABLES.values()}
    rows = db.execute(
        "SELECT name,sql FROM main.sqlite_schema WHERE lower(tbl_name) IN (?,?,?,?)",
        tuple(expected),
    ).fetchall()
    if rows and (len(rows) != 4 or dict(rows) != expected):
        raise ValueError("execution schema mismatch")
    return bool(rows)


def upgrade(store: CandidateStore) -> None:
    with store._transaction(write=True) as db:
        if not _present(db):
            for name, _ in _TABLES.values():
                db.execute(_ddl(name))
            if not _present(db):
                raise ValueError("missing schema")


def rollback_empty(store: CandidateStore) -> None:
    """Never silently discard a fact. Existing databases retain the original user_version."""
    with store._transaction(write=True) as db:
        if _present(db):
            for name, _ in reversed(list(_TABLES.values())):
                if db.execute(f"SELECT 1 FROM main.{name} LIMIT 1").fetchone():
                    raise ValueError("nonempty execution store")
                db.execute(f"DROP TABLE main.{name}")


def _ref(value: Fact) -> RecordLocator:
    if isinstance(value, ResearchTask):
        return value.task_ref
    if isinstance(value, AttemptSnapshot):
        return value.attempt_ref
    return value.locator


@dataclass(frozen=True)
class TaskFacts:
    """Bound by the trusted host to one project and one exact task revision."""

    store: CandidateStore
    tenant: str
    project: str
    task: RecordLocator

    def _key(self, ref: RecordLocator) -> tuple[str, str, str, int, str, int]:
        if self.task.record_type != "ResearchTask" or ref.record_type not in _TABLES:
            raise ValueError("wrong locator")
        return (
            self.tenant,
            self.project,
            ref.record_id,
            ref.revision,
            self.task.record_id,
            self.task.revision,
        )

    def append(self, value: Fact) -> bool:
        ref = _ref(value)
        key = self._key(ref)
        table, cls = _TABLES[ref.record_type]
        if type(value) is not cls:
            raise ValueError("wrong fact type")
        body = value.model_dump_json().encode()
        digest = _digest(ref.record_type, key, body)
        with self.store._transaction(write=True) as db:
            if not _present(db):
                raise ValueError("upgrade required")
            _decode(db, ref.record_type, (*key, body, digest))
            old = _get(db, table, key)
            if old:
                if old != (*key, body, digest):
                    raise ValueError("immutable conflict")
                return False
            db.execute(f"INSERT INTO main.{table} VALUES (?,?,?,?,?,?,?,?)", (*key, body, digest))
            return True

    def read(self, ref: RecordLocator) -> Fact:
        key = self._key(ref)
        with self.store._transaction() as db:
            if not _present(db):
                raise ValueError("upgrade required")
            row = _get(db, _TABLES[ref.record_type][0], key)
            if not row or row[4:6] != key[4:6]:
                raise KeyError(ref.record_id)
            return _decode(db, ref.record_type, row)


type Row = tuple[str, str, str, int, str, int, bytes, str]


def _get(
    db: sqlite3.Connection, table: str, key: tuple[str, str, str, int, str, int]
) -> Row | None:
    row: Row | None = db.execute(
        f"SELECT * FROM main.{table} WHERE tenant_id=? AND project_id=? AND id=? AND revision=?",
        key[:4],
    ).fetchone()
    return row


def _digest(kind: str, key: tuple[str, str, str, int, str, int], body: bytes) -> str:
    return sha256(
        json.dumps([kind, *key], separators=(",", ":")).encode() + b"\x00" + body
    ).hexdigest()


def _decode(db: sqlite3.Connection, kind: str, row: Row) -> Fact:
    t, p, i, r, task, rev, body, digest = row
    if _digest(kind, (t, p, i, r, task, rev), body) != digest:
        raise ValueError("execution digest mismatch")
    value = _TABLES[kind][1].model_validate_json(body)
    ref = _ref(value)
    if (kind, i, r) != (
        ref.record_type,
        ref.record_id,
        ref.revision,
    ) or body != value.model_dump_json().encode():
        raise ValueError("identity mismatch")
    if not isinstance(value, AttemptSnapshot) and (value.tenant_id, value.project_id) != (t, p):
        raise ValueError("project mismatch")
    if isinstance(value, ResearchTask):
        if (i, r) != (task, rev):
            raise ValueError("task mismatch")
    else:
        parent = _get(db, "research_task", (t, p, task, rev, task, rev))
        if not parent:
            raise ValueError("unknown task")
        _decode(db, "ResearchTask", parent)
    if isinstance(value, Usage) and isinstance(value.subject, RecordLocator):
        sub = value.subject
        related = _get(
            db, _TABLES[sub.record_type][0], (t, p, sub.record_id, sub.revision, task, rev)
        )
        if not related or related[4:6] != (task, rev):
            raise ValueError("unknown fee subject")
        _decode(db, sub.record_type, related)
    return value


def inventory(db: sqlite3.Connection) -> list[list[object]]:
    result: list[list[object]] = []
    if _present(db):
        for kind, (table, _) in _TABLES.items():
            for row in db.execute(f"SELECT * FROM main.{table} ORDER BY 1,2,3,4"):
                _decode(db, kind, row)
                result.append([kind, *row[:6], row[7]])
    return result
