from types import SimpleNamespace
from typing import Any


def build(store: Any, authority: Any, transport: Any) -> Any:
    from danus_ai.contracts.references import RecordLocator
    from danus_ai.evidence.gate import Gate
    from danus_ai.model.gateway import Gateway
    from danus_ai.runtime.entry import Runtime
    from danus_ai.storage.execution_store import TaskFacts
    from danus_ai.storage.task_ledger import TaskLedger

    def ledger(S: tuple[str, str, str, int]) -> TaskLedger:
        task = RecordLocator(record_type="ResearchTask", record_id=S[2], revision=S[3])
        return TaskLedger(TaskFacts(store, S[0], S[1], task))

    gate = Gate(ledger)
    gateway = Gateway(ledger, authority, transport)
    runtime = Runtime(ledger, authority, gate, gateway)
    return SimpleNamespace(
        submit=runtime.submit,
        resume=runtime.resume,
        status=runtime.status,
        report=runtime.report,
        evaluate=gate.evaluate,
        recompute=gate.recompute,
        explain=gate.explain,
        reserve=gateway.reserve,
        invoke=gateway.invoke,
        settle=gateway.settle,
        reconcile=gateway.reconcile,
    )
