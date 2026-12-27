from __future__ import annotations

import hashlib
import json


def fingerprint(rows: list[tuple[str, str, str]]) -> str:
    if not isinstance(rows, list):
        raise ValueError("rows must be a list")

    seen: set[tuple[str, str]] = set()
    for row in rows:
        if not isinstance(row, tuple) or len(row) != 3:
            raise ValueError("each row must be a tuple of three strings")
        if any(not isinstance(value, str) or not value.strip() for value in row):
            raise ValueError("row values must be non-blank strings")

        key = (row[0], row[1])
        if key in seen:
            raise ValueError("duplicate object_id and content_version")
        seen.add(key)

    payload = json.dumps(sorted(rows), ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()
