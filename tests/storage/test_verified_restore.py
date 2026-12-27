import os
from contextlib import closing
from pathlib import Path

import pytest

from danus_ai.contracts.guards import ContractBlocked
from danus_ai.storage.candidates import CandidateStore
from danus_ai.storage.migration import downgrade, upgrade
from danus_ai.storage.online_restore import restore_next
from danus_ai.storage.test_paths import new_run
from tests.contracts.test_batch5 import NOW
from tests.storage.test_candidate_slice import (
    DRAFT,
    Authorities,
    grant,
    save,
)
from tests.storage.test_candidate_slice import (
    store as store,
)

pytestmark = pytest.mark.skipif(
    os.environ.get("DANUS_P13_TEST") != "1",
    reason="Requires the signed WSL isolated test path and umask 077",
)

REJECTED = (ValueError, ContractBlocked, OSError)


@pytest.fixture
def target() -> CandidateStore:
    port = Authorities()
    result = CandidateStore(new_run(), port)
    result.initialize()
    for account, tenant, projects in (
        ("owner", "tenant", ("project", "side")),
        ("b", "other", ("b1",)),
    ):
        result.seed_ownership(
            port.accounts[account], port.tenants[tenant], *(port.projects[p] for p in projects)
        )
    return result


def _upgrade(source: CandidateStore) -> None:
    with closing(source._connect(source.database)) as db:
        upgrade(db)
    source.initialize()


def _snapshot(target: CandidateStore) -> tuple[str, ...]:
    with closing(target._connect(target.database)) as db:
        return tuple(db.iterdump())


def _files(source: CandidateStore) -> set[Path]:
    return {
        path
        for path in source.artifacts.rglob("*")
        if path.is_file() and not path.name.startswith(source.database.name)
    }


@pytest.mark.parametrize("v3_target", [False, True])
def test_verified_restore(store: CandidateStore, target: CandidateStore, v3_target: bool) -> None:
    ref = save(store)
    _upgrade(store)
    if v3_target:
        _upgrade(target)
    read = grant(store, ref)
    write = grant(target, ref, write=True)
    assert restore_next(store, target, read, write, NOW) == (1, 1)
    restored = _snapshot(target)
    assert restore_next(store, target, read, write, NOW) == (1, 0)
    assert _snapshot(target) == restored
    with closing(store._connect(store.database)) as db:
        downgrade(db)
    _upgrade(store)
    read = grant(store, ref)
    write = grant(target, ref, write=True)
    assert restore_next(store, target, read, write, NOW) == (1, 0)
    assert _snapshot(target) != restored  # Epoch changed, payload did not.
    assert target.query(ref, grant(target, ref), NOW) == store.query(ref, grant(store, ref), NOW)


@pytest.mark.parametrize("failure", ["read_scope", "write_scope", "read_only", "side", "b1"])
def test_rejected_grant_preserves_cursor(
    store: CandidateStore, target: CandidateStore, failure: str
) -> None:
    ref = save(store)
    _upgrade(store)
    read = grant(store, DRAFT.scope_ref if failure == "read_scope" else ref)
    write = grant(
        target,
        DRAFT.scope_ref if failure == "write_scope" else ref,
        project=failure if failure in ("side", "b1") else "project",
        write=failure != "read_only",
    )
    before = _snapshot(target)
    with pytest.raises(REJECTED):
        restore_next(store, target, read, write, NOW)
    assert _snapshot(target) == before
    read = grant(store, ref)
    write = grant(target, ref, write=True)
    assert restore_next(store, target, read, write, NOW) == (1, 1)
    assert restore_next(store, target, read, write, NOW) == (1, 0)


@pytest.mark.parametrize("missing", [True, False])
def test_invalid_artifact_preserves_cursor(
    store: CandidateStore, target: CandidateStore, missing: bool
) -> None:
    existing = _files(store)
    ref = save(store)
    (artifact,) = _files(store) - existing
    _upgrade(store)
    read = grant(store, ref)
    write = grant(target, ref, write=True)
    before = _snapshot(target)
    original = artifact.read_bytes()
    try:
        if missing:
            artifact.unlink()
        else:
            artifact.write_bytes(original + b"\n")
        with pytest.raises(REJECTED):
            restore_next(store, target, read, write, NOW)
        assert _snapshot(target) == before
    finally:
        artifact.write_bytes(original)
    read = grant(store, ref)
    write = grant(target, ref, write=True)
    assert restore_next(store, target, read, write, NOW) == (1, 1)
    assert restore_next(store, target, read, write, NOW) == (1, 0)
