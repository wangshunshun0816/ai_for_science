"""Acceptance scenarios for live WAL stores, including durable failure boundaries."""

import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from uuid import UUID

import pytest

from danus_ai.contracts.guards import ContractBlocked
from danus_ai.contracts.references import ScientificRef
from danus_ai.storage import candidates, online_restore
from danus_ai.storage.candidates import CandidateStore
from danus_ai.storage.layout import audit_layout
from danus_ai.storage.migration import downgrade, upgrade
from danus_ai.storage.online_restore import restore_next
from danus_ai.storage.recovery import backup, restore
from tests.contracts.test_batch5 import NOW
from tests.storage.test_candidate_slice import grant, save
from tests.storage.test_candidate_slice import store as store
from tests.storage.test_verified_restore import target as target

pytestmark = pytest.mark.skipif(os.environ.get("DANUS_P13_TEST") != "1", reason="WSL isolated only")


def step(a: CandidateStore, b: CandidateStore, r: ScientificRef) -> tuple[int, int]:
    return restore_next(a, b, grant(a, r), grant(b, r, write=True), NOW)


def v3(a: CandidateStore) -> None:
    with closing(a._connect(a.database)) as db:
        upgrade(db)


def test_fake_v2() -> None:
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("pragma foreign_keys=on;pragma user_version=2;begin")
        with pytest.raises(ValueError):
            audit_layout(db)


def test_ignored_insert(store: CandidateStore) -> None:
    with store._transaction(write=True) as db:
        for table in ["candidate_version", "artifact_binding"]:
            db.execute(
                f"create trigger skip_{table} before insert on {table} "
                "begin select raise(ignore); end"
            )
    with pytest.raises((ContractBlocked, ValueError)):
        save(store)


@pytest.mark.parametrize("reset", ["upgrade", "same_generation"])
def test_b_a(
    store: CandidateStore, target: CandidateStore, monkeypatch: pytest.MonkeyPatch, reset: str
) -> None:
    v3(store)
    with monkeypatch.context() as patch:
        patch.setattr(candidates, "uuid4", lambda: UUID(int=2))
        b = save(store)
        patch.setattr(candidates, "uuid4", lambda: UUID(int=1))
        a = save(store)
    assert step(store, target, b) == (1, 1)
    with closing(store._connect(store.database)) as db:
        if reset == "upgrade":
            downgrade(db)
            upgrade(db)
        else:
            db.execute("begin immediate")
            with db:
                db.execute("delete from candidate_journal")
                db.execute(
                    "insert into candidate_journal select "
                    "row_number() over(order by object_id),* from candidate_version"
                )
    assert step(store, target, a) == (1, 1)
    assert step(store, target, b) == (2, 0)
    assert step(store, target, b) == (2, 0)
    for ref in (b, a):
        assert target.query(ref, grant(target, ref), NOW) == store.query(
            ref, grant(store, ref), NOW
        )


def test_backup_cycle(store: CandidateStore) -> None:
    old = save(store)
    v3(store)
    store.initialize()
    new = save(store)
    backup(store)
    clone = restore(store)
    for item in (old, new):
        assert clone.query(item, grant(clone, item), NOW).object_id == item.object_id
    with closing(store._connect(store.database)) as db:
        downgrade(db)
    store.initialize()
    for item in (old, new, save(store)):
        assert store.query(item, grant(store, item), NOW).object_id == item.object_id


def test_noop_journal(store: CandidateStore) -> None:
    v3(store)
    with store._transaction(write=True) as db:
        db.execute("drop trigger journal_insert")
        db.execute(
            "create trigger journal_insert after insert on candidate_version begin select 1;end"
        )
    with pytest.raises(ValueError):
        store.initialize()
    with pytest.raises(ValueError):
        save(store)


def test_interrupt(
    store: CandidateStore, target: CandidateStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    v3(store)
    ref = save(store)

    def fail(*args: object) -> None:
        raise RuntimeError("before checkpoint")

    with monkeypatch.context() as patch:
        patch.setattr(online_restore, "advance", fail)
        with pytest.raises(RuntimeError, match="before checkpoint"):
            step(store, target, ref)
    with target._transaction() as db:
        for table in ("artifact_binding", "candidate_version"):
            assert db.execute(f"select count(*) from {table}").fetchone() == (0,)
    assert step(store, target, ref) == (1, 1)
    assert step(store, target, ref) == (1, 0)


def test_race(store: CandidateStore, target: CandidateStore) -> None:
    v3(store)
    v3(target)
    ref = save(store)
    read, write = grant(store, ref), grant(target, ref, write=True)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [pool.submit(restore_next, store, target, read, write, NOW) for _ in range(2)]
        assert sorted(f.result(timeout=20) for f in results) == [(1, 0), (1, 1)]
    with target._transaction() as db:
        audit_layout(db)
        assert db.execute("select count(*) from candidate_journal").fetchone() == (1,)


def test_rolled_back_worker(store: CandidateStore, target: CandidateStore) -> None:
    """Crash only a disposable child after SQL inserts and before progress commit."""
    import subprocess
    import sys

    from tests.storage.test_candidate_slice import DRAFT

    ref = save(store)
    v3(store)
    program = """
import os,sys
from pathlib import Path
from danus_ai.storage import online_restore as api
from tests.storage.test_candidate_slice import Authorities, CandidateStore, grant, NOW
from danus_ai.contracts.references import ScientificRef
a,b=[CandidateStore(Path(name),Authorities()) for name in sys.argv[1:3]]
r=ScientificRef.model_validate_json(sys.argv[3])
api.advance=lambda *args: os._exit(73)
api.restore_next(a,b,grant(a,r),grant(b,r,write=True),NOW)
"""
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            program,
            str(store.run),
            str(target.run),
            ref.model_dump_json(),
        ],
        timeout=20,
        check=False,
    )
    assert result.returncode == 73
    with target._transaction() as db:
        assert db.execute("pragma integrity_check").fetchall() == [("ok",)]
        for name in ("artifact_binding", "candidate_version"):
            assert not db.execute(f"select 1 from {name}").fetchall()
    assert step(store, target, ref) == (1, 1)
    assert step(store, target, ref) == (1, 0)
    assert target.query(ref, grant(target, ref), NOW).prediction == DRAFT.prediction


def test_untrusted_metadata(store: CandidateStore, target: CandidateStore) -> None:
    import json
    from hashlib import sha256

    from danus_ai.contracts.canonicalization import canonicalize

    ref = save(store)
    with store._transaction(write=True) as db:
        old = db.execute("select digest from candidate_version").fetchone()[0]
        data = json.loads(store._read_artifact(old))
        payload = canonicalize(data | {"status": "selected"})
        digest = sha256(payload).hexdigest()
        store._publish(payload, digest)
        db.execute("pragma defer_foreign_keys=on")
        for table in ("artifact_binding", "candidate_version"):
            db.execute(f"update {table} set digest=?", (digest,))
    v3(store)
    with pytest.raises(ContractBlocked, match="RESTORE_AUTHORITY_UNSUPPORTED"):
        step(store, target, ref)
    with target._transaction() as db:
        assert db.execute("select count(*) from candidate_version").fetchone() == (0,)


def test_retired_api() -> None:
    from importlib.util import find_spec

    assert find_spec("danus_ai.storage.online_writer") is None
    assert find_spec("danus_ai.storage.sync") is None
    assert not hasattr(online_restore, "restore_batch")


def test_denied_before_open(
    store: CandidateStore, target: CandidateStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.storage.test_candidate_slice import DRAFT

    v3(store)
    ref = save(store)

    def forbidden(*args: object) -> None:
        pytest.fail("Opened an artifact without both grants")

    monkeypatch.setattr(store, "_read_artifact", forbidden)
    monkeypatch.setattr(target, "_publish", forbidden)
    with pytest.raises(ContractBlocked):
        restore_next(
            store, target, grant(store, ref), grant(target, DRAFT.scope_ref, write=True), NOW
        )
