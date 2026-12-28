"""Codex membership transport. Local owner pins the approval digest outside the study."""

import asyncio
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

from .connector import _reply, _request, render
from .manifest import _directory, _read
from .member import _unique, audit
from .plan import digest, encode

VERSION = "codex-cli 0.167.0"
FEATURES = (
    "shell_tool unified_exec view_image sleep_tool code_mode code_mode_host code_mode_only "
    "multi_agent multi_agent_v2 apps memories hooks goals plugins remote_plugin skill_search "
    "tool_suggest image_generation browser_use computer_use in_app_browser"
)
OFF = (
    "tools.experimental_request_user_input.enabled tools.update_plan.enabled "
    "skills.include_instructions skills.bundled.enabled include_permissions_instructions "
    "include_apps_instructions include_collaboration_mode_instructions include_environment_context"
)


def ensure(condition: bool, code: str) -> None:
    if not condition:
        raise ValueError(code)


def pinned(path: Path, expected: str) -> dict[str, Any]:
    fd = _directory(path.parent)
    try:
        return _read(fd, path.name, expected)
    finally:
        os.close(fd)


def command(exe: Path, folder: Path, model: str, effort: str) -> list[str]:
    config: dict[str, Any] = dict(
        model_catalog_json=str(folder / "catalog.json"),
        model_instructions_file=str(folder / "instruction.txt"),
        web_search="disabled",
        model_reasoning_effort=effort,
        project_doc_max_bytes=0,
    )
    config.update(dict.fromkeys(OFF.split(), False))
    config["model_provider"] = "pilot"
    provider = dict(
        name="locked",
        wire_api="responses",
        requires_openai_auth=True,
        request_max_retries=0,
        stream_max_retries=0,
        supports_websockets=False,
        base_url="https://chatgpt.com/backend-api/codex",
    )
    for k, v in provider.items():
        config["model_providers.pilot." + k] = v
    return (
        [
            str(exe),
            "exec",
            "--json",
            "--ignore-user-config",
            "--ignore-rules",
            "--skip-git-repo-check",
            "-s",
            "read-only",
            "-m",
            model,
        ]
        + [s for k in FEATURES.split() for s in ("--disable", k)]
        + [s for k, v in config.items() for s in ("-c", k + "=" + json.dumps(v))]
        + ["-"]
    )


def environment() -> dict[str, str]:
    return {
        k: os.environ[k]
        for k in ("PATH", "HOME", "CODEX_HOME", "LANG", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY")
        if k in os.environ
    }


async def quota(exe: Path, cwd: str) -> int:
    p = await asyncio.create_subprocess_exec(
        str(exe),
        "app-server",
        cwd=cwd,
        env=environment(),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        limit=2**20,
    )

    async def ask(idx: int, method: str, params: dict[str, Any]) -> Any:
        if p.stdin is None or p.stdout is None:
            raise ValueError("NO_QUOTA_PIPE")
        p.stdin.write(encode(dict(method=method, id=idx, params=params)) + b"\n")
        while line := await p.stdout.readline():
            rec = json.loads(line)
            if rec.get("id") == idx and "method" not in rec:
                return rec["result"]
        raise ValueError("QUOTA_UNKNOWN")

    try:
        async with asyncio.timeout(45):
            await ask(1, "initialize", dict(clientInfo=dict(name="danus", version="0.1")))
            if p.stdin is None:
                raise ValueError("NO_QUOTA_PIPE")
            p.stdin.write(b'{"method":"initialized"}\n')
            a = (await ask(2, "account/read", dict(refreshToken=False)))["account"]
            ensure(a["type"] == "chatgpt" and a["planType"] in ("pro", "prolite"), "PRO_REQUIRED")
            data = await ask(3, "account/rateLimits/read", {})
            z = (data.get("rateLimitsByLimitId") or {}).get("codex") or data["rateLimits"]
            ensure(
                z.get("planType", a["planType"]) == a["planType"]
                and not z.get("rateLimitReachedType")
                and not z.get("spendControlReached"),
                "LIMITED",
            )
            (week,) = [
                w
                for w in (z.get("primary"), z.get("secondary"))
                if w and w["windowDurationMins"] == 10080
            ]
            used = week["usedPercent"]
            ensure(
                type(used) is int and 0 <= used <= 100 and week["resetsAt"] > time.time(),
                "QUOTA_UNKNOWN",
            )
            return 100 - int(used)
    finally:
        if p.returncode is None:
            p.terminate()
            try:
                await asyncio.wait_for(p.wait(), 4)
            except TimeoutError:
                p.kill()
                await p.wait()


class Online:
    def __init__(self, plan: dict[str, Any], path: Path, sha: str, study_sha: str, run: Path):
        self.path, self.sha, self.plan, self.run = path, sha, plan, run
        self.folder = path.parent.resolve()
        self.exe = Path(shutil.which("codex") or "").resolve(strict=True)
        self.home = Path(os.environ["CODEX_HOME"]).resolve(strict=True)
        self.cfg = plan["online"]
        self.effort = self.cfg["effort"]
        self.model = plan["model"]
        self.argv = command(self.exe, self.folder, self.model, self.effort)
        self.instruction = (self.folder / "instruction.txt").read_text()
        self.grant = pinned(path, sha)
        self.expires = self.grant["expires"]
        self.prompts = {}
        by_id = {u["id"]: u for u in plan["units"]}
        for uid, arm in plan["execution"]["order"]:
            text = render(plan, by_id[uid], arm)
            ensure(
                len(text.encode()) + 2 * len(self.instruction.encode()) + plan["max_output_tokens"]
                <= plan["per_call"],
                "PROMPT_TOO_LARGE",
            )
            self.prompts[text] = [uid, arm, digest(text.encode())]
        ensure(
            type(self.expires) is int
            and type(self.grant["issued"]) is int
            and self.expires - self.grant["issued"] <= 604800,
            "INVALID_EXPIRY",
        )
        expected = dict(
            study_sha256=study_sha,
            task=plan["id"],
            stage=plan["execution"]["stage"],
            model=self.model,
            effort=self.effort,
            version=VERSION,
            config=digest(encode(self.cfg)),
            argv=digest(encode(self.argv)),
            home=digest(str(self.home).encode()),
            limit=plan["limit"],
            per_call=plan["per_call"],
            outbound=list(self.prompts.values()),
            issued=self.grant["issued"],
            expires=self.expires,
            approved=True,
        )
        ensure(encode(self.grant) == encode(expected), "GRANT_MISMATCH")
        ensure(
            subprocess.check_output([self.exe, "--version"], env=environment(), timeout=10)
            .decode()
            .strip()
            == VERSION,
            "VERSION_MISMATCH",
        )
        self.verify()
        self.before: int | None = None

    def verify(self) -> None:
        ensure(self.grant["issued"] <= time.time() < self.expires, "GRANT_EXPIRED")
        ensure(pinned(self.path, self.sha) == self.grant, "APPROVAL_CHANGED")
        ensure(digest(self.exe.read_bytes()) == self.cfg["cli"], "CLI_CHANGED")
        ensure(
            digest((self.folder / "instruction.txt").read_bytes()) == self.cfg["instruction"],
            "INSTRUCTION_CHANGED",
        )
        (entry,) = pinned(self.folder / "catalog.json", self.cfg["catalog"])["models"]
        ensure(
            entry["slug"] == self.model
            and entry["shell_type"] == "disabled"
            and entry["tool_mode"] is None
            and entry["multi_agent_version"] is None
            and entry["experimental_supported_tools"] == []
            and entry["apply_patch_tool_type"] is None
            and entry["supports_search_tool"] is False,
            "TOOLS_ENABLED",
        )
        ensure(not (self.run / "STOP").exists(), "STOP_REQUESTED")

    def preflight(self) -> None:
        self.verify()
        with tempfile.TemporaryDirectory(dir="/tmp") as blank:
            self.before = asyncio.run(quota(self.exe, blank))
            ensure(self.before >= 30, "WEEKLY_LOW")

    def __call__(self, payload: bytes) -> dict[str, Any]:
        request = _request(payload)
        text = request["input"]
        ensure(
            request["model"] == self.model
            and request["max_output_tokens"] == self.plan["max_output_tokens"]
            and text in self.prompts,
            "OUTBOUND_DENIED",
        )
        ensure(self.before is not None and self.before >= 30, "QUOTA_UNKNOWN")
        self.verify()
        dest = self.run / "member" / digest(payload)
        dest.mkdir(parents=True, mode=0o700)
        (dest / "weekly").write_bytes(encode(self.before))
        self.before = None
        with tempfile.TemporaryDirectory(dir="/tmp") as cwd:
            with (dest / "events").open("xb") as ev, (dest / "stderr").open("xb") as err:
                proc = subprocess.run(
                    self.argv,
                    cwd=cwd,
                    env=environment(),
                    input=text.encode(),
                    stdout=ev,
                    stderr=err,
                    timeout=600,
                )
        events = [
            json.loads(x, object_pairs_hook=_unique)
            for x in (dest / "events").read_bytes().splitlines()
        ]
        (sid,) = [e["thread_id"] for e in events if e["type"] == "thread.started"]
        ensure(re.fullmatch("[0-9a-f-]{36}", sid) is not None, "THREAD_INVALID")
        (archive,) = (self.home / "sessions").rglob("rollout-*-" + sid + ".jsonl")
        b = archive.read_bytes()
        (dest / "archive.jsonl").write_bytes(b)
        rows = [json.loads(x, object_pairs_hook=_unique) for x in b.splitlines()]
        contexts = [x["payload"] for x in rows if x["type"] == "turn_context"]
        (ctx,) = contexts
        usage = [x["payload"] for x in rows if x["type"] == "token_usage_record"]
        ensure(
            bool(usage) and len({x["response_id"] for x in usage}) == len(usage), "USAGE_UNKNOWN"
        )
        total = 0
        for u in usage:
            t = u["usage"]
            ensure(
                u["thread_id"] == sid
                and u["turn_id"] == ctx["turn_id"]
                and type(t["total_tokens"]) is int
                and t["total_tokens"] == t["input_tokens"] + t["output_tokens"] > 0,
                "USAGE_UNKNOWN",
            )
            total += t["total_tokens"]
            ensure(u["turn_token_usage"]["total_tokens"] == total, "USAGE_UNKNOWN")
        tool = any(
            x["type"] == "response_item" and x["payload"]["type"] not in ("message", "reasoning")
            for x in rows
        )
        ensure(not tool or len(usage) >= 2, "TOOL_USAGE_UNKNOWN")
        try:
            ensure(proc.returncode == 0 and ctx["cwd"] == cwd and not tool, "INVALID_RUN")
            result = audit(b, text, self.instruction, self.model, self.effort)
            ensure(result["actual_tokens"] == total, "USAGE_MISMATCH")
            return result
        except (ValueError, KeyError, TypeError):
            return _reply(self.model, "invalid member archive " + digest(b), total, False)
