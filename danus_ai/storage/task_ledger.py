"""Host-only append storage. No invocation, retry, grant or money conversion."""

import json
import sqlite3
from dataclasses import dataclass
from hashlib import sha256
from typing import Literal

from danus_ai.contracts.execution_records import InvocationRecord
from danus_ai.contracts.planning import ResearchTask
from danus_ai.contracts.references import RecordLocator
from danus_ai.contracts.transitions import AttemptSnapshot

from . import execution_store as facts
from .candidates import CandidateStore

type Scope = tuple[str, str, str]
type Kind = Literal["raw", "report"]
type Outcome = Literal["success", "failed", "not_sent"]
_SCHEMA = """CREATE TABLE task_entry (
 tenant TEXT NOT NULL, project TEXT NOT NULL, task TEXT NOT NULL, revision INTEGER NOT NULL,
 kind TEXT NOT NULL, name TEXT NOT NULL, body BLOB NOT NULL, digest TEXT NOT NULL,
 PRIMARY KEY(tenant,project,task,kind,name),
 FOREIGN KEY(tenant,project,task,revision)
 REFERENCES research_task(tenant_id,project_id,id,revision)
) STRICT, WITHOUT ROWID"""
_WHERE = "tenant=? AND project=? AND task=?"


def _present(db: sqlite3.Connection) -> bool:
    rows = db.execute(
        "SELECT type,sql FROM main.sqlite_schema WHERE lower(tbl_name)='task_entry'"
    ).fetchall()
    if rows and rows != [("table", _SCHEMA)]:
        raise ValueError("task ledger schema mismatch")
    return bool(rows)


def upgrade(store: CandidateStore) -> None:
    with store._transaction(write=True) as db:
        if not facts._present(db):
            raise ValueError("execution upgrade required")
        if not _present(db):
            db.execute(_SCHEMA)


def rollback_empty(store: CandidateStore) -> None:
    with store._transaction(write=True) as db:
        if _present(db):
            if db.execute("SELECT 1 FROM main.task_entry LIMIT 1").fetchone():
                raise ValueError("nonempty task ledger")
            db.execute("DROP TABLE main.task_entry")


def _tokens(n: int) -> int:
    if type(n) is not int or not 0 <= n <= 2**63 - 1:
        raise ValueError("invalid tokens")
    return n


def _json(*values: object) -> bytes:
    return json.dumps(values, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()


@dataclass(frozen=True)
class Entry:
    revision: int
    kind: str
    name: str
    body: bytes

    @property
    def content_sha256(self) -> str:
        return sha256(self.body).hexdigest()

    def digest(self, scope: Scope) -> str:
        return sha256(
            _json(*scope, self.revision, self.kind, self.name) + b"\0" + self.body
        ).hexdigest()


def _entries(db: sqlite3.Connection, scope: Scope, *, documents: bool = False) -> list[Entry]:
    if not _present(db):
        raise ValueError("task ledger upgrade required")
    clause = " AND kind IN ('raw','report')" if documents else " AND kind NOT IN ('raw','report')"
    result = []
    for rev, kind, name, body, digest in db.execute(
        "SELECT revision,kind,name,body,digest FROM main.task_entry WHERE "
        + _WHERE
        + clause
        + " ORDER BY kind,name",
        scope,
    ):
        e = Entry(rev, kind, name, body)
        if e.digest(scope) != digest:
            raise ValueError("task entry digest mismatch")
        result.append(e)
    return result


def _write(db: sqlite3.Connection, scope: Scope, e: Entry) -> bool:
    if not _present(db) or not e.name.strip() or not e.body:
        raise ValueError("invalid task entry")
    row = (*scope, e.revision, e.kind, e.name, e.body, e.digest(scope))
    old = db.execute(
        "SELECT * FROM main.task_entry WHERE " + _WHERE + " AND kind=? AND name=?",
        (*scope, e.kind, e.name),
    ).fetchone()
    if old:
        if old != row:
            raise ValueError("immutable conflict")
        return False
    db.execute("INSERT INTO main.task_entry VALUES (?,?,?,?,?,?,?,?)", row)
    return True


@dataclass(frozen=True)
class Balance:
    limit: int
    held: int
    spent: int
    available: int
    halted: bool
    reservations: int
    confirmed_calls: int
    pending: tuple[RecordLocator, ...]


def _call(
    db: sqlite3.Connection, scope: Scope, rev: int, name: str, version: int
) -> InvocationRecord:
    row = facts._get(db, "model_invocation", (*scope[:2], name, version, scope[2], rev))
    if not row or row[4:6] != (scope[2], rev):
        raise ValueError("invocation outside task")
    call = facts._decode(db, "InvocationRecord", row)
    if not isinstance(call, InvocationRecord):
        raise ValueError("invocation required")
    return call


def _balance(db: sqlite3.Connection, scope: Scope) -> Balance:
    rows = _entries(db, scope)
    ledger = {(e.kind, e.name): e for e in rows}
    cap = ledger.pop(("limit", "tokens"), None)
    if cap is None:
        if rows:
            raise ValueError("missing limit")
        return Balance(0, 0, 0, 0, False, 0, 0, ())
    (limit,) = json.loads(cap.body)
    _tokens(limit)
    held = spent = calls = reservations = 0
    pending = []
    halted = False
    for e in rows:
        if e.kind != "hold":
            continue
        reservations += 1
        ledger.pop((e.kind, e.name))
        version, n = json.loads(e.body)
        if not _tokens(n):
            raise ValueError("empty hold")
        call = _call(db, scope, e.revision, e.name, version)
        end = ledger.pop(("settle", e.name), None)
        if end is None:
            held += n
            pending.append(call.locator)
            continue
        outcome, actual = json.loads(end.body)
        if end.revision != e.revision or outcome not in ("not_sent", "success", "failed"):
            raise ValueError("invalid settlement")
        if outcome == "not_sent" and actual != 0:
            raise ValueError("unsent charge")
        spent += _tokens(actual)
        calls += int(outcome != "not_sent")
        halted |= actual > n
        if n > actual and ledger.pop(("release", e.name), None) != Entry(
            e.revision, "release", e.name, _json(n - actual)
        ):
            raise ValueError("incorrect release")
    if ledger:
        raise ValueError("unpaired ledger entries")
    return Balance(
        limit, held, spent, limit - held - spent, halted, reservations, calls, tuple(pending)
    )


@dataclass(frozen=True)
class TaskLedger:
    """Scope is host-owned. A task shares one immutable ceiling across revisions."""

    bound: facts.TaskFacts

    @property
    def scope(self) -> Scope:
        self.bound._key(self.bound.task)
        return self.bound.tenant, self.bound.project, self.bound.task.record_id

    def latest(self) -> ResearchTask:
        with self.bound.store._transaction() as db:
            row = db.execute(
                "SELECT * FROM main.research_task WHERE tenant_id=? AND project_id=? AND id=? "
                "ORDER BY revision DESC LIMIT 1",
                self.scope,
            ).fetchone()
            if row is None:
                raise KeyError(self.scope)
            value = facts._decode(db, "ResearchTask", row)
            assert isinstance(value, ResearchTask)
            return value

    def unfinished(self) -> list[AttemptSnapshot]:
        items = []
        seen = set()
        with self.bound.store._transaction() as db:
            for row in db.execute(
                "SELECT * FROM main.run_attempt WHERE tenant_id=? AND project_id=? AND task_id=? "
                "ORDER BY id,revision DESC",
                self.scope,
            ):
                if row[2] in seen:
                    continue
                seen.add(row[2])
                value = facts._decode(db, "Attempt", row)
                assert isinstance(value, AttemptSnapshot)
                if value.status not in ("succeeded", "failed", "cancelled"):
                    items.append(value)
        return items

    def balance(self) -> Balance:
        with self.bound.store._transaction() as db:
            return _balance(db, self.scope)

    def unresolved(self) -> list[InvocationRecord]:
        with self.bound.store._transaction() as db:
            state = _balance(db, self.scope)
            pending = set(x.record_id for x in state.pending)
            return [
                _call(db, self.scope, e.revision, e.name, json.loads(e.body)[0])
                for e in _entries(db, self.scope)
                if e.kind == "hold" and e.name in pending
            ]

    def limit(self, tokens: int) -> bool:
        with self.bound.store._transaction(write=True) as db:
            return _write(
                db,
                self.scope,
                Entry(self.bound.task.revision, "limit", "tokens", _json(_tokens(tokens))),
            )

    def reserve(self, call: RecordLocator, maximum: int) -> bool:
        if call.record_type != "InvocationRecord" or not _tokens(maximum):
            raise ValueError("invalid reservation")
        rev = self.bound.task.revision
        with self.bound.store._transaction(write=True) as db:
            _call(db, self.scope, rev, call.record_id, call.revision)
            state = _balance(db, self.scope)
            hold = Entry(rev, "hold", call.record_id, _json(call.revision, maximum))
            if not _write(db, self.scope, hold):
                return False
            if state.halted or state.available < maximum:
                raise ValueError("token limit")
            return True

    def finish(self, call: RecordLocator, outcome: Outcome, actual: int) -> bool:
        _tokens(actual)
        name = call.record_id
        rev = self.bound.task.revision
        with self.bound.store._transaction(write=True) as db:
            hold = next(
                (e for e in _entries(db, self.scope) if e.kind == "hold" and e.name == name), None
            )
            if hold is None or hold.revision != rev or call.record_type != "InvocationRecord":
                raise ValueError("missing hold")
            version, n = json.loads(hold.body)
            if version != call.revision:
                raise ValueError("wrong revision")
            inserted = _write(db, self.scope, Entry(rev, "settle", name, _json(outcome, actual)))
            if inserted and actual < n:
                _write(db, self.scope, Entry(rev, "release", name, _json(n - actual)))
            _balance(db, self.scope)
            return inserted

    def save(self, kind: Kind, name: str, data: bytes, digest: str) -> bool:
        if (
            kind not in ("raw", "report")
            or type(data) is not bytes
            or sha256(data).hexdigest() != digest
        ):
            raise ValueError("invalid artifact")
        with self.bound.store._transaction(write=True) as db:
            return _write(db, self.scope, Entry(self.bound.task.revision, kind, name, data))

    def evidence(self) -> list[Entry]:
        with self.bound.store._transaction() as db:
            return _entries(db, self.scope, documents=True)


def inventory(db: sqlite3.Connection) -> list[list[object]]:
    result: list[list[object]] = []
    if _present(db):
        for scope in db.execute(
            "SELECT DISTINCT tenant,project,task FROM main.task_entry ORDER BY 1,2,3"
        ):
            _balance(db, scope)
            for e in _entries(db, scope) + _entries(db, scope, documents=True):
                result.append(["task_entry", *scope, e.revision, e.kind, e.name, e.digest(scope)])
    return result
