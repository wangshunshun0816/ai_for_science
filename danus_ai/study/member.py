"""Archived Codex exec 0.167.0 receipts only. No live provider until one-send proof."""

import json
from typing import Any

from .connector import _reply, _request


def _unique(items: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = dict(items)
    if len(obj) != len(items):
        raise ValueError("duplicate archive field")
    return obj


def audit(archive: bytes, prompt: str, instruction: str, model: str) -> dict[str, Any]:
    messages = []
    contexts = []
    usage = []
    events = []
    sessions = []
    for i, line in enumerate(archive.decode("utf-8").splitlines()):
        r = json.loads(line, object_pairs_hook=_unique)
        if r["ordinal"] != i or not isinstance(r["payload"], dict):
            raise ValueError("archive gap")
        p = r["payload"]
        match r["type"]:
            case "session_meta":
                sessions.append(p["id"])
            case "world_state":
                continue
            case "turn_context":
                contexts.append(p)
            case "token_usage_record":
                usage.append(p)
            case "event_msg":
                event = p["type"]
                if event not in (
                    "task_started",
                    "thread_settings_applied",
                    "item_completed",
                    "task_complete",
                    "token_count",
                ):
                    raise ValueError("unexpected event")
                if event == "item_completed" and p["item"]["type"] not in (
                    "UserMessage",
                    "AgentMessage",
                    "Reasoning",
                ):
                    raise ValueError("unexpected completed item")
                events.append(event)
            case "response_item":
                if p["type"] == "reasoning":
                    continue
                if p["type"] != "message":
                    raise ValueError("tool or other response item")
                role = p["role"]
                parts = p["content"]
                kind = "output_text" if role == "assistant" else "input_text"
                if not parts or any(c["type"] != kind for c in parts):
                    raise ValueError("invalid content")
                messages.append((role, "".join(c["text"] for c in parts)))
            case _:
                raise ValueError("unknown archive record")
    if (
        len(sessions) != 1
        or len(contexts) != 1
        or events.count("task_started") != 1
        or events.count("task_complete") != 1
        or events[-1] != "task_complete"
        or len(messages) != 3
        or messages[0][0] != "developer"
        or messages[0][1].strip() != instruction.strip()
        or messages[1] != ("user", prompt)
        or messages[2][0] != "assistant"
        or not messages[2][1].strip()
    ):
        raise ValueError("incomplete or ambiguous archive")
    ctx = contexts[0]
    if (
        ctx["model"] != model
        or ctx["collaboration_mode"]["settings"]["reasoning_effort"] != "medium"
    ):
        raise ValueError("model or effort drift")
    if (
        len(usage) != 1
        or usage[0]["turn_id"] != ctx["turn_id"]
        or usage[0]["thread_id"] != sessions[0]
    ):
        raise ValueError("unknown usage")
    tokens = usage[0]["usage"]
    if (
        any(
            type(tokens[k]) is not int or tokens[k] < 0
            for k in ("input_tokens", "output_tokens", "total_tokens")
        )
        or tokens["total_tokens"] <= 0
        or tokens["input_tokens"] + tokens["output_tokens"] != tokens["total_tokens"]
    ):
        raise ValueError("inconsistent usage")
    return _reply(ctx["model"], messages[2][1], tokens["total_tokens"], True)


class ArchiveReplay:
    """Read-only gateway transport for one archived mock response."""

    def __init__(self, archive: bytes, instruction: str, weekly: int | None):
        self.archive = archive
        self.instruction = instruction
        self.weekly = weekly
        self.used = False

    def __call__(self, payload: bytes) -> dict[str, Any]:
        if self.used or type(self.weekly) is not int or not 30 <= self.weekly <= 100:
            raise RuntimeError("weekly unavailable, low or duplicate")
        self.used = True
        req = _request(payload)
        return audit(self.archive, req["input"], self.instruction, req["model"])
