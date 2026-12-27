"""Read a bounded audit page on a caller-owned consistent SQLite snapshot."""

import sqlite3

from .audit_chain import verify
from .audit_page import page
from .audit_resume import checkpoint
from .load_digest import fingerprint
from .repair_plan import compare


def audit(
    db: sqlite3.Connection,
    tenant: str,
    project: str,
    after: tuple[str, str] | None,
    expected: list[tuple[str, str, str]],
    limit: int = 500,
) -> tuple[tuple[str, str] | None, str, dict[str, list[str]]]:
    """Stop at the first mismatch. The cursor never advances across a missing key."""
    if not db.in_transaction:
        raise ValueError("Caller must pin a read snapshot")
    if len(expected) > limit:
        raise ValueError("Reference page too large")
    verify([expected])
    if after is not None and expected and expected[0][:2] <= after:
        raise ValueError("Reference cursor overlap")
    actual = page(db, tenant, project, after, limit)
    verify([actual])

    def keyed(rows: list[tuple[str, str, str]]) -> list[tuple[str, str]]:
        # Length prefix preserves the boundary even for keys containing colons.
        return [(f"{len(k)}:{k}{v}", d) for k, v, d in rows]

    delta = compare(keyed(expected), keyed(actual))
    prefix = [
        (k, v, int(i < len(expected) and expected[i] == (k, v, d)))
        for i, (k, v, d) in enumerate(actual)
    ]
    return checkpoint(prefix, after), fingerprint(actual), delta
