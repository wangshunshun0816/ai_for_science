"""Local fixtures, no sender or model credentials."""

import os
import subprocess
import sys
from dataclasses import replace
from hashlib import sha256

import pytest

from danus_ai.contracts.references import RecordLocator
from danus_ai.storage import task_ledger as ledger
from danus_ai.storage.candidates import CandidateStore
from danus_ai.storage.execution_store import TaskFacts, upgrade
from danus_ai.storage.recovery import backup, restore
from tests.storage.test_candidate_slice import store as store
from tests.storage.test_execution_store import attempt, inv, ref, task

pytestmark = pytest.mark.skipif(os.environ.get("DANUS_P13_TEST") != "1", reason="WSL only")


def setup(store: CandidateStore) -> ledger.TaskLedger:
    upgrade(store)
    ledger.upgrade(store)
    f = TaskFacts(store, "tenant", "project", task.task_ref)
    f.append(task)
    f.append(attempt)
    for name in ("one", "two", "three", "four"):
        f.append(inv.model_copy(update={"locator": call(name)}))
    t = ledger.TaskLedger(f)
    assert t.limit(100)
    assert not t.limit(100)
    return t


def call(name: str) -> RecordLocator:
    return inv.locator.model_copy(update={"record_id": name})


CHILD = """
import sys,time
from pathlib import Path
from danus_ai.storage.task_ledger import TaskLedger
from danus_ai.storage.execution_store import TaskFacts
from danus_ai.storage.candidates import CandidateStore
from danus_ai.contracts.references import RecordLocator
root,name,action=sys.argv[1:]
def ref(k,i):
    return RecordLocator(record_type=k,record_id=i,revision=1)
f=TaskFacts(CandidateStore(Path(root),None),"tenant","project",ref("ResearchTask","demo"))
l=TaskLedger(f)
key=ref("InvocationRecord",name)
if action=='race':
    print("ready",flush=True)
    assert input()=="go"
    try:print(l.reserve(key,70))
    except ValueError as exc:print(str(exc))
elif action=='kill':
    assert l.reserve(key,70)
    print("committed",flush=True)
    time.sleep(30)
elif action=='recover':
    assert [x.locator for x in l.unresolved()]==[key]
    assert l.balance().held==70
    assert not l.reserve(key,70)
    assert l.balance().reservations==1
    print("recovered")
"""


def child(store: CandidateStore, name: str, action: str) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, "-I", "-c", CHILD, str(store.run), name, action],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        env={k: os.environ[k] for k in ("PATH", "HOME", "DANUS_P13_TEST")},
    )


def test_race(store: CandidateStore) -> None:
    t = setup(store)
    with child(store, "one", "race") as a, child(store, "two", "race") as b:
        for p in (a, b):
            assert p.stdout and p.stdout.readline().strip() == "ready"
        for p in (a, b):
            assert p.stdin
            p.stdin.write("go\n")
            p.stdin.flush()
        out = sorted(p.communicate(timeout=20)[0].strip() for p in (a, b))
        assert out == ["True", "token limit"]
        assert a.returncode == b.returncode == 0
    assert t.balance().held == 70 and t.balance().available == 30
    assert len(t.unresolved()) == 1


def test_kill(store: CandidateStore) -> None:
    t = setup(store)
    with child(store, "one", "kill") as p:
        assert p.stdout and p.stdout.readline().strip() == "committed"
        p.kill()
        assert p.wait(timeout=10) == -9
    with child(store, "one", "recover") as other:
        assert other.communicate(timeout=20)[0].strip() == "recovered"
        assert other.returncode == 0
    assert t.balance().confirmed_calls == 0
    assert t.balance().pending == (call("one"),)


def test_recovery(store: CandidateStore) -> None:
    t = setup(store)
    assert t.reserve(call("one"), 40)
    assert t.finish(call("one"), "success", 17)
    assert not t.finish(call("one"), "success", 17)
    assert t.reserve(call("two"), 60)
    assert t.finish(call("two"), "failed", 13)
    assert t.reserve(call("three"), 50)
    assert t.finish(call("three"), "not_sent", 0)
    assert t.reserve(call("four"), 65)
    kinds: tuple[ledger.Kind, ...] = ("raw", "report")
    for k in kinds:
        data = k.encode() + b"\x00\xff"
        digest = sha256(data).hexdigest()
        assert t.save(k, "item", data, digest)
        assert not t.save(k, "item", data, digest)
        with pytest.raises(ValueError):
            t.save(k, "item", b"x", sha256(b"x").hexdigest())
        with pytest.raises(ValueError):
            t.save(k, "other", data, "0" * 64)
    assert t.balance() == ledger.Balance(100, 65, 30, 5, False, 4, 2, (call("four"),))
    backup(store)
    other = ledger.TaskLedger(replace(t.bound, store=restore(store)))
    assert other.latest() == task and other.unfinished() == [attempt]
    assert other.balance() == t.balance() and other.unresolved() == t.unresolved()
    assert other.evidence() == t.evidence() and len(other.evidence()) == 2
    for e in other.evidence():
        assert e.content_sha256 == sha256(e.kind.encode() + b"\x00\xff").hexdigest()


def test_fail_closed(store: CandidateStore) -> None:
    t = setup(store)
    with pytest.raises(ValueError):
        t.limit(101)
    with pytest.raises(ValueError):
        t.reserve(call("one"), 101)
    assert t.balance().reservations == 0
    assert t.reserve(call("one"), 10)
    with pytest.raises(ValueError):
        t.finish(call("one"), "not_sent", 2)
    assert t.balance().held == 10
    assert t.finish(call("one"), "failed", 14)
    assert t.balance().halted and t.balance().spent == 14
    with pytest.raises(ValueError):
        t.reserve(call("two"), 1)
    with pytest.raises(ValueError):
        t.finish(call("one"), "success", 0)
    with pytest.raises(ValueError):
        ledger.rollback_empty(store)


def test_scope(store: CandidateStore) -> None:
    t = setup(store)
    t.reserve(call("one"), 75)
    t.save("raw", "r", b"r", sha256(b"r").hexdigest())
    for other in (
        replace(t.bound, tenant="other", project="b1"),
        replace(t.bound, project="side"),
        replace(t.bound, task=task.task_ref.model_copy(update={"record_id": "different"})),
    ):
        scoped = ledger.TaskLedger(other)
        assert not scoped.evidence() and not scoped.unresolved() and not scoped.unfinished()
        assert scoped.balance().available == 0
        with pytest.raises(KeyError):
            scoped.latest()
        with pytest.raises(ValueError):
            scoped.reserve(call("one"), 5)
    revised = task.model_copy(update={"task_ref": ref("ResearchTask", 2)})
    next_scope = replace(t.bound, task=revised.task_ref)
    next_scope.append(revised)
    assert t.latest() == revised and ledger.TaskLedger(next_scope).balance().available == 25
    t.bound.append(
        attempt.model_copy(update={"attempt_ref": ref("Attempt", 2), "status": "failed"})
    )
    assert t.unfinished() == []


def test_corrupt(store: CandidateStore) -> None:
    t = setup(store)
    t.save("report", "r", b"x", sha256(b"x").hexdigest())
    with store._transaction(write=True) as db:
        db.execute("UPDATE task_entry SET body=x'00' WHERE kind='report'")
    with pytest.raises(ValueError):
        t.evidence()
    with pytest.raises(ValueError):
        backup(store)
