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


def _study_seed(store: Any, tenant_id: str, project_id: str, /) -> None:
    from contextlib import closing

    from danus_ai.contracts.ownership import PersonalAccount, PersonalTenant, Project
    from danus_ai.contracts.references import RecordLocator

    account = RecordLocator(record_type="PersonalAccount", record_id="local-account", revision=1)
    tenant = RecordLocator(record_type="PersonalTenant", record_id=tenant_id, revision=1)
    project = RecordLocator(record_type="Project", record_id=project_id, revision=1)
    with closing(store._connect(store.database, readonly=True)) as db:
        db.execute("BEGIN")
        accounts = db.execute("SELECT * FROM account").fetchall()
        tenants = db.execute("SELECT * FROM tenant").fetchall()
        projects = db.execute("SELECT * FROM project").fetchall()
    if accounts or tenants or projects:
        if (
            accounts != [(account.record_id, 1, "local-study", tenant_id, 1)]
            or tenants != [(tenant_id, 1, account.record_id, 1)]
            or projects != [(tenant_id, project_id, 1, 1)]
        ):
            raise RuntimeError("OWNERSHIP_MISMATCH")
        return
    store.seed_ownership(
        PersonalAccount(locator=account, login_subject="local-study", personal_tenant_ref=tenant),
        PersonalTenant(locator=tenant, owner_account_ref=account),
        Project(locator=project, tenant_ref=tenant),
    )


def _study_run(
    hidden: dict[str, Any],
    replies: dict[str, Any],
    plan: dict[str, Any],
    run: Any,
    task_id: str,
    /,
    online: Any = None,
    next_round: Any = None,
    old_grader: str | None = None,
) -> dict[str, Any]:
    import sys
    import time
    from typing import cast

    from danus_ai.contracts.references import RecordLocator, ScientificRef
    from danus_ai.storage import execution_store, task_ledger
    from danus_ai.storage.candidates import CandidateStore
    from danus_ai.study.connector import generate, recorded, render
    from danus_ai.study.plan import digest, encode, execute
    from danus_ai.study.runner import run_pairs

    store = CandidateStore(run, cast(Any, None))
    store.initialize()
    execution_store.upgrade(store)
    task_ledger.upgrade(store)
    scope = ("local-tenant", "local-project", task_id, 1)
    _study_seed(store, scope[0], scope[1])
    task = RecordLocator(record_type="ResearchTask", record_id=task_id, revision=1)
    ledger = task_ledger.TaskLedger(execution_store.TaskFacts(store, scope[0], scope[1], task))
    if old_grader is not None:
        from danus_ai.study.paired_v2 import blind
        from danus_ai.study.plan import _checked_balance

        _checked_balance(ledger)
        return blind(plan, ledger, hidden, old_grader)
    grant = RecordLocator(record_type="AuthorizationGrant", record_id=task_id, revision=1)

    profile = ScientificRef(
        object_type="ModelProfile",
        object_id=plan["model"],
        content_version="model:v1:" + digest(plan["model"].encode()),
    )
    protocol_hash = digest(encode(plan["protocol"]))
    protocol = ScientificRef(
        object_type="Protocol", object_id=task_id, content_version="protocol:v1:" + protocol_hash
    )
    manifest = {"input/plan": digest(encode(plan)), "input/protocol": protocol_hash}
    expires = online.expires if online else time.time() + 3600

    def authority(
        requested: tuple[str, str, str, int], reference: RecordLocator, /
    ) -> dict[str, Any]:
        if requested != scope or reference != grant:
            raise ValueError("SCOPE_DENIED")
        return {
            "expires": expires,
            "requirement_digest": digest(plan["id"].encode()),
            "model": profile,
            "limit": plan["limit"],
            "data": dict(manifest),
            "fields": ["model", "input", "max_output_tokens"],
        }

    api = build(store, authority, online or recorded(plan, replies))

    def approved(payload: bytes) -> int:
        import json

        req = json.loads(payload)
        if (
            set(req) != {"model", "input", "max_output_tokens"}
            or req["model"] != plan["model"]
            or req["max_output_tokens"] != plan["max_output_tokens"]
        ):
            raise ValueError("request mismatch")
        if not any(
            render(plan, u, a) == req["input"] for u in active["units"] for a in plan["templates"]
        ):
            raise ValueError("prompt mismatch")
        return int(plan["per_call"])

    active = plan

    def generate_local(unit: dict[str, Any], arm: str, /) -> str:
        if online:
            online.preflight()
        result = generate(
            api,
            ledger,
            scope,
            grant,
            profile,
            {**unit, **{k: plan[k] for k in ("templates", "per_call", "max_output_tokens")}},
            arm,
            approved_bound=approved,
            allow_empty="execution" in plan,
        )

        if online:
            return result
        entry = replies[unit["id"]][arm]
        if isinstance(entry, dict):
            from danus_ai.study.runner import Recording

            return Recording(result, entry["finish"])
        return result

    def progress(checkpoint: str, /) -> None:
        print(f"checkpoint={checkpoint}", file=sys.stderr, flush=True)

    result = execute(
        plan,
        run,
        api,
        ledger,
        scope,
        grant,
        protocol,
        lambda *args: run_pairs(*args, hidden=hidden),
        generate_local,
        progress,
    )

    if online and result["status"] == "calibration_only":
        import json

        from danus_ai.study.plan import _checked_balance
        from danus_ai.study.runner import _scheduled

        def decision(a: dict[str, Any]) -> str:
            if a["stopped"] or a["scored"] != 20:
                return "review"
            return "harder" if a["failed"] < 7 else "easier" if a["failed"] > 15 else "target"

        result["difficulty"] = decision(result["audit"])
        if next_round is not None:
            from danus_ai.study.online import ensure

            ensure(result["difficulty"] in ("harder", "easier"), "ROUND_TWO_DENIED")
            active, second_hidden, second = next_round
            ensure(
                online.expires == second.expires
                and online.grant["issued"] == second.grant["issued"]
                and online.grant["home"] == second.grant["home"],
                "AUTH_CHANGED",
            )
            for field in plan.keys() - {"execution", "units", "private_sha256"}:
                ensure(active[field] == plan[field], "STUDY_CHANGED")
            for field in ("id", "spec"):
                ensure(
                    not {u[field] for u in plan["units"]}.intersection(
                        u[field] for u in active["units"]
                    ),
                    "OVERLAPPING_COHORT",
                )
            ensure(
                len(plan["units"]) == len(active["units"]) == 20
                and active["execution"]["stage"] == "calibration",
                "ROUND_SIZE",
            )
            body = encode(active)
            key = "runtime/second-plan"
            saved = [e.body for e in ledger.evidence() if e.name == key]
            if saved:
                ensure(saved == [body], "SECOND_ROUND_CHANGED")
            else:
                ledger.save("raw", key, body, digest(body))
            online = second
            api = build(store, authority, online)
            names = _scheduled(active, ledger, generate_local, progress, second_hidden, True)
            summary = json.loads(
                next(e.body for e in ledger.evidence() if e.name == names["audit"])
            )
            result.update(
                second=summary, budget=_checked_balance(ledger), difficulty=decision(summary)
            )
            if summary["stopped"]:
                result["status"] = "paused"
            elif result["difficulty"] != "target":
                result["difficulty"] = "stop"
    if online:
        result["confound"] = (
            "The candidate emits additional text before coding. "
            "A difference cannot isolate the checklist from the effect of extra output."
        )
        result["limit_note"] = "Final call may exceed reservation. No resend for unknown usage."
    return result


def _study_main() -> int:
    import fcntl
    import os
    import sys
    from pathlib import Path

    from danus_ai.study.manifest import load
    from danus_ai.study.plan import digest, encode

    previous = os.umask(0o077)
    try:
        args = sys.argv[1:]
        old_grader = None
        if args[:1] == ["--blind-regrade"] and len(args) >= 2:
            old_grader = args[1]
            args = args[2:]
        calibration = args[:1] == ["--calibrate"]
        if calibration:
            args = args[1:]
        approval = None
        extra = None
        if len(args) >= 3 and args[0] == "--approval":
            approval = args[1:3]
            args = args[3:]
        if len(args) == 7 and args[2] == "--second" and approval and calibration:
            extra = args[3:]
            args = args[:2]
        if len(args) != 2:
            raise ValueError("usage: python -m danus_ai.bootstrap STUDY.json SHA256")
        plan, hidden, replies = load(Path(args[0]), args[1])
        if calibration != (plan.get("execution", {}).get("stage") == "calibration"):
            raise ValueError("stage mismatch")
        if ("online" in plan) != bool(approval):
            raise ValueError("APPROVAL_REQUIRED")
        if old_grader is not None and (not approval or calibration):
            raise ValueError("BLIND_REPLAY_ONLY")
        task_id = digest(plan["id"].encode())
        from danus_ai.storage.local_paths import check_run, storage_root

        root = Path.home() / ".danus-locked"
        root.mkdir(mode=0o700, exist_ok=True)
        with storage_root(root):
            run = root / f"slice-{task_id}"
            run.mkdir(mode=0o700, exist_ok=True)
            check_run(run)
            descriptor = os.open(run, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as exc:
                    raise RuntimeError("STUDY_ALREADY_RUNNING") from exc
                check_run(run)
                online = None
                next_round = None
                if approval:
                    from danus_ai.study.online import Online

                    online = Online(plan, Path(approval[0]), approval[1], args[1], run)
                    if extra:
                        more, priv, _ = load(Path(extra[0]), extra[1])
                        next_round = (
                            more,
                            priv,
                            Online(more, Path(extra[2]), extra[3], extra[1], run),
                        )
                    pin = run / "approval.sha256"
                    if not pin.exists():
                        with pin.open("x") as fp:
                            fp.write(approval[1])
                            fp.flush()
                            os.fsync(fp.fileno())
                    if pin.is_symlink() or pin.read_text() != approval[1]:
                        raise ValueError("APPROVAL_CHANGED")
                # Immutable lock by logical identity before submitting a task or dispatching.
                marker = run / "study.sha256"
                if not marker.exists():
                    temp = run / "study.new"
                    with os.fdopen(
                        os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600),
                        "w",
                    ) as stream:
                        stream.write(args[1])
                        stream.flush()
                        os.fsync(stream.fileno())
                    os.replace(temp, marker)
                    os.fsync(descriptor)
                if marker.is_symlink() or marker.read_text() != args[1]:
                    raise ValueError("LOCK_MISMATCH")
                result = _study_run(
                    hidden, replies, plan, run, task_id, online, next_round, old_grader
                )
                print(encode(result).decode("utf-8"), flush=True)
            finally:
                os.close(descriptor)
        return 0
    except Exception as exc:
        print(str(exc), file=sys.stderr, flush=True)
        return 1
    finally:
        os.umask(previous)


if __name__ == "__main__":
    raise SystemExit(_study_main())
