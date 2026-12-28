import json
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

from danus_ai.study import online as o
from danus_ai.study.order import schedule
from danus_ai.study.plan import digest, encode


def setup_plan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[dict[str, Any], dict[str, Any]]:
    def write(name: str, v: bytes) -> str:
        (tmp_path / name).write_bytes(v)
        return digest(v)

    exe = tmp_path / "codex"
    model = "demo"
    cli = write("codex", b"fixture")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setattr(shutil, "which", lambda _: str(exe))
    monkeypatch.setattr(subprocess, "check_output", lambda *_a, **_kw: o.VERSION.encode())
    entry: dict[str, Any] = dict(
        slug=model,
        shell_type="disabled",
        tool_mode=None,
        multi_agent_version=None,
        experimental_supported_tools=[],
        apply_patch_tool_type=None,
        supports_search_tool=False,
    )
    cfg = dict(
        cli=cli,
        instruction=write("instruction.txt", b"example"),
        catalog=write("catalog.json", encode(dict(models=[entry]))),
        effort="low",
    )
    units = [dict(id=str(i), spec=str(i), split="final") for i in range(6)]
    plan: dict[str, Any] = dict(
        id="demo",
        model=model,
        templates=dict(baseline="a{spec}", candidate="b{spec}"),
        online=cfg,
        units=units,
        execution=schedule([u["id"] for u in units], 1, "paired"),
        limit=60000,
        per_call=5000,
        max_output_tokens=512,
    )
    grant = dict(
        task="demo",
        study_sha256=digest(encode(plan)),
        stage="paired",
        model=model,
        version=o.VERSION,
        effort="low",
        config=digest(encode(cfg)),
        argv=digest(encode(o.command(exe, tmp_path, model, "low"))),
        home=digest(str(tmp_path).encode()),
        limit=60000,
        per_call=5000,
        outbound=[
            [u, a, digest((("a" if a == "baseline" else "b") + u).encode())]
            for u, a in plan["execution"]["order"]
        ],
        issued=int(time.time()) - 1,
        expires=int(time.time()) + 3600,
        approved=True,
    )
    return plan, grant


def instance(p: Path, plan: dict[str, Any], grant: dict[str, Any]) -> o.Online:
    path = p / "grant.json"
    path.write_bytes(encode(grant))
    return o.Online(plan, path, digest(encode(grant)), digest(encode(plan)), p)


@pytest.mark.parametrize(
    "field",
    [
        "task",
        "study_sha256",
        "version",
        "outbound",
        "stage",
        "model",
        "effort",
        "home",
        "argv",
        "approved",
        "limit",
        "per_call",
        "config",
        "expires",
    ],
)
def test_wrong_approval(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str) -> None:
    plan, grant = setup_plan(tmp_path, monkeypatch)
    grant[field] = 0
    with pytest.raises(ValueError):
        instance(tmp_path, plan, grant)


def test_quota_and_stop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    plan, grant = setup_plan(tmp_path, monkeypatch)
    t = instance(tmp_path, plan, grant)

    async def below(*args: Any) -> int:
        return 29

    monkeypatch.setattr(o, "quota", below)
    with pytest.raises(ValueError, match="WEEKLY_LOW"):
        t.preflight()
    (tmp_path / "STOP").touch()
    with pytest.raises(ValueError, match="STOP_REQUESTED"):
        t.preflight()
    (tmp_path / "instruction.txt").write_text("drift")
    with pytest.raises(ValueError, match="INSTRUCTION_CHANGED"):
        t.verify()


def test_outbound(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    plan, grant = setup_plan(tmp_path, monkeypatch)
    t = instance(tmp_path, plan, grant)
    assert len(t.prompts) == 12
    assert "exec" in t.argv and "--ignore-rules" in t.argv
    with pytest.raises(ValueError, match="OUTBOUND_DENIED"):
        t(encode(dict(input="secret", model="demo", max_output_tokens=512)))
    plan["units"][0]["spec"] = "x" * 5000
    with pytest.raises(ValueError, match="PROMPT_TOO_LARGE"):
        instance(tmp_path, plan, grant)


def test_receipts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    plan, grant = setup_plan(tmp_path, monkeypatch)
    t = instance(tmp_path, plan, grant)
    t.before = 91

    def mock(argv: list[str], **kw: Any) -> Any:
        from types import SimpleNamespace

        thread = "a" * 36
        kw["stdout"].write(encode(dict(type="thread.started", thread_id=thread)))
        records: list[tuple[str, Any]] = [
            ("turn_context", dict(turn_id="u", cwd=kw["cwd"])),
            ("response_item", dict(type="function_call")),
        ]
        for i in (1, 2):
            records.append(
                (
                    "token_usage_record",
                    dict(
                        response_id=str(i),
                        turn_id="u",
                        thread_id=thread,
                        usage=dict(input_tokens=20, output_tokens=10, total_tokens=30),
                        turn_token_usage=dict(total_tokens=i * 30),
                    ),
                )
            )
        folder = tmp_path / "sessions"
        folder.mkdir()
        (folder / ("rollout-local-" + thread + ".jsonl")).write_bytes(
            b"\n".join(encode(dict(type=k, payload=v)) for k, v in records)
        )
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(subprocess, "run", mock)
    reply = t(encode(dict(input="a0", model="demo", max_output_tokens=512)))
    assert reply["outcome"] == "failed" and reply["actual_tokens"] == 60
    assert json.loads(reply["response"])["total_tokens"] == 60
