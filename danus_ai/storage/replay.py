"""Read scoped candidate insertions within a single journal upgrade epoch."""

import sqlite3


def read_page(
    db: sqlite3.Connection,
    tenant_id: str,
    project_id: str,
    after: int,
    limit: int,
) -> list[tuple[int, str, str, str]]:
    """Return the next scoped page using an exclusive global sequence cursor."""
    if not isinstance(tenant_id, str) or not tenant_id.strip():
        raise ValueError("A nonblank tenant_id is required")
    if not isinstance(project_id, str) or not project_id.strip():
        raise ValueError("A nonblank project_id is required")
    if type(after) is not int or not 0 <= after <= 2**63 - 1:
        raise ValueError("after must be a nonnegative signed 64-bit integer")
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("limit must be an integer from 1 through 100")

    version = db.execute("PRAGMA main.user_version").fetchone()[0]
    if type(version) is not int or version != 3:
        raise ValueError("Candidate replay requires schema revision 3")

    rows = db.execute(
        """
        SELECT seq, object_id, content_version, digest
        FROM main.candidate_journal
        WHERE tenant_id = ? AND project_id = ? AND seq > ?
        ORDER BY seq ASC
        LIMIT ?
        """,
        (tenant_id, project_id, after, limit),
    )
    return [
        (seq, object_id, content_version, digest)
        for seq, object_id, content_version, digest in rows
    ]
