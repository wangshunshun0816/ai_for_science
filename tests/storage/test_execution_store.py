import os
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from danus_ai.contracts.execution_records import InvocationRecord, Usage
from danus_ai.contracts.planning import ResearchTask, ResearchTaskDraft
from danus_ai.contracts.references import RecordLocator, ScientificRef
from danus_ai.contracts.transitions import AttemptSnapshot
from danus_ai.storage.candidates import CandidateStore
from danus_ai.storage.execution_store import TaskFacts, inventory, rollback_empty, upgrade
from danus_ai.storage.local_paths import check_run, new_run, storage_root
from danus_ai.storage.migration import upgrade as journal
from danus_ai.storage.recovery import backup, restore
from tests.storage.test_candidate_slice import store as store


def ref(k: str, r: int = 1) -> RecordLocator:
    return RecordLocator(record_type=k, record_id="demo", revision=r)


def sci(k: str) -> ScientificRef:
    return ScientificRef(object_type=k, object_id="demo", content_version="input:v1:" + "a" * 64)


task = ResearchTask(
    tenant_id="tenant",
    project_id="project",
    task_ref=ref("ResearchTask"),
    budget_ref=ref("Budget"),
    draft=ResearchTaskDraft(
        question="classify", constraints=[], mode="analysis", original_input="classify"
    ),
    status="draft",
    active_snapshot=None,
)
attempt = AttemptSnapshot(
    attempt_ref=ref("Attempt"),
    run_ref=sci("RunRequest"),
    status="queued",
    external_id=None,
    fencing_token=1,
    billing_pending=True,
    reason_ref=None,
)
inv = InvocationRecord(
    tenant_id="tenant",
    project_id="project",
    locator=ref("InvocationRecord"),
    purpose="audit",
    model_profile_ref=sci("ModelProfile"),
    request_digest="1" * 64,
    response_version=None,
    retry_refs=[],
    usage_ref=None,
    cost_ref=None,
)
usage = Usage(
    tenant_id="tenant",
    project_id="project",
    locator=ref("Usage"),
    subject=inv.locator,
    purpose="audit",
    currency="USD",
    unit="microcurrency",
    kind="estimate",
    amount=None,
)


@pytest.mark.parametrize("v", [task, attempt, inv, usage])
def test_contract(v: ResearchTask | AttemptSnapshot | InvocationRecord | Usage) -> None:
    assert type(v).model_validate_json(v.model_dump_json()) == v


linux = pytest.mark.skipif(os.environ.get("DANUS_P13_TEST") != "1", reason="WSL only")


@linux
@pytest.mark.parametrize("v", [2, 3])
def test_schema(store: CandidateStore, v: int) -> None:
    if v == 3:
        with store._transaction() as c:
            assert c.execute("pragma user_version").fetchone() == (2,)
        from contextlib import closing

        with closing(store._connect(store.database)) as db:
            journal(db)
    upgrade(store)
    upgrade(store)
    rollback_empty(store)
    rollback_empty(store)
    with store._transaction() as c:
        assert c.execute("pragma user_version").fetchone() == (v,)
        assert not inventory(c)
    upgrade(store)
    facts = TaskFacts(store, "tenant", "project", task.task_ref)
    with pytest.raises(ValueError):
        facts.append(attempt)
    assert facts.append(task)
    with pytest.raises(ValueError):
        rollback_empty(store)
    with pytest.raises(ValueError):
        facts.append(usage)
    for item in (task, attempt, inv, usage):
        facts.append(item)
        assert not facts.append(item)
    with pytest.raises(ValueError):
        facts.append(inv.model_copy(update={"purpose": "changed"}))
    with pytest.raises(ValueError):
        TaskFacts(store, "tenant", "side", task.task_ref).append(task)
    with pytest.raises(KeyError):
        TaskFacts(store, "tenant", "side", task.task_ref).read(inv.locator)
    with store._transaction() as c:
        assert len(inventory(c)) == 4
    backup(store)
    restored = TaskFacts(restore(store), "tenant", "project", task.task_ref)
    for key, value in zip(
        (task.task_ref, attempt.attempt_ref, inv.locator, usage.locator),
        (task, attempt, inv, usage),
        strict=True,
    ):
        assert restored.read(key) == value
    with store._transaction(write=True) as c:
        c.execute("UPDATE budget_event SET digest='wrong'")
    with pytest.raises(ValueError):
        facts.read(usage.locator)


@linux
def test_configured(store: CandidateStore, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DANUS_P13_TEST")
    with pytest.raises(ValueError):
        check_run(store.run)
    with TemporaryDirectory(dir=Path.home(), prefix=".danus-stage-") as folder:
        root = Path(folder)
        with storage_root(root):
            run = new_run()
            prod = CandidateStore(run, store.authorities)
            prod.initialize()
            upgrade(prod)
            run.chmod(0o755)
            with pytest.raises(ValueError):
                check_run(run)
            run.chmod(0o700)
            link = root / "slice-link"
            link.symlink_to(run)
            with pytest.raises(ValueError):
                check_run(link)
        root.chmod(0o755)
        with pytest.raises(ValueError), storage_root(root):
            pass
    with pytest.raises(ValueError), storage_root(Path("/mnt/c")):
        pass


def test_foreign_root() -> None:
    with pytest.raises(ValueError), storage_root(Path("/mnt/d")):
        pass


@linux
def test_schema_tamper(store: CandidateStore) -> None:
    upgrade(store)
    with store._transaction(write=True) as c:
        c.execute("CREATE TRIGGER fake AFTER INSERT ON research_task BEGIN SELECT 1; END")
    with pytest.raises(ValueError):
        upgrade(store)
