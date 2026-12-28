import json
from typing import Any

import pytest

from danus_ai.study.member import ArchiveReplay


def receipt(
    model: str = "m", prompt: str = "q", answer: str = "raw", total: int = 70, fault: str = ""
) -> bytes:
    rows: list[tuple[str, dict[str, Any]]] = [
        ("session_meta", {"id": "s"}),
        ("event_msg", {"type": "task_started"}),
        (
            "turn_context",
            {
                "model": model,
                "turn_id": "t",
                "collaboration_mode": {"settings": {"reasoning_effort": "medium"}},
            },
        ),
    ]
    for role, value in [("developer", "d"), ("user", prompt), ("assistant", answer)]:
        rows.append(
            (
                "response_item",
                {
                    "type": "message",
                    "role": role,
                    "content": [
                        {
                            "type": "output_text" if role == "assistant" else "input_text",
                            "text": value,
                        }
                    ],
                },
            )
        )
    if fault == "double":
        rows.append(rows[-1])
    if fault == "tool":
        rows.append(("response_item", {"type": "function_call"}))
    if fault != "unknown":
        rows.append(
            (
                "token_usage_record",
                {
                    "thread_id": "s",
                    "turn_id": "t",
                    "usage": {"input_tokens": total - 1, "output_tokens": 1, "total_tokens": total},
                },
            )
        )
    rows.append(("event_msg", {"type": "task_complete"}))
    return b"\n".join(
        json.dumps({"ordinal": i, "type": k, "payload": v}).encode()
        for i, (k, v) in enumerate(rows)
    )


def test_replay() -> None:
    payload = b'{"model":"m","input":"q","max_output_tokens":20}'
    for archive in (
        receipt(fault="double"),
        receipt(fault="tool"),
        receipt(fault="unknown"),
        receipt(model="other"),
        b"",
        b"{",
    ):
        with pytest.raises(ValueError):
            ArchiveReplay(archive, "d", 90)(payload)
    for left in (29, None):
        with pytest.raises(RuntimeError):
            ArchiveReplay(receipt(), "d", left)(payload)
    replay = ArchiveReplay(receipt(), "d", 30)
    assert json.loads(replay(payload)["response"])["source"] == "raw"
    with pytest.raises(RuntimeError):
        replay(payload)
