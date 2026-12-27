from __future__ import annotations

import sqlite3


def page(
    db: sqlite3.Connection,
    tenant: str,
    project: str,
    after: tuple[str, str] | None,
    limit: int,
) -> list[tuple[str, str, str]]:
    if not isinstance(tenant, str) or not tenant.strip():
        raise ValueError("tenant must be a nonblank string")
    if not isinstance(project, str) or not project.strip():
        raise ValueError("project must be a nonblank string")
    if type(limit) is not int or not 1 <= limit <= 1000:
        raise ValueError("limit must be an integer between 1 and 1000")
    if after is not None and (
        not isinstance(after, tuple)
        or len(after) != 2
        or any(not isinstance(value, str) or not value.strip() for value in after)
    ):
        raise ValueError("after must be a tuple of two nonblank strings or None")

    cursor = db.cursor()
    try:
        cursor.row_factory = None
        if after is None:
            cursor.execute(
                """
                SELECT c.object_id, c.content_version, c.digest,
                       b.tenant_id IS NOT NULL
                FROM main.candidate_version AS c
                LEFT JOIN main.artifact_binding AS b
                  ON b.tenant_id = c.tenant_id
                 AND b.project_id = c.project_id
                 AND b.object_id = c.object_id
                 AND b.content_version = c.content_version
                 AND b.digest = c.digest
                WHERE c.tenant_id = ?
                  AND c.project_id = ?
                ORDER BY c.object_id ASC, c.content_version ASC
                LIMIT ?
                """,
                (tenant, project, limit),
            )
        else:
            cursor.execute(
                """
                SELECT c.object_id, c.content_version, c.digest,
                       b.tenant_id IS NOT NULL
                FROM main.candidate_version AS c
                LEFT JOIN main.artifact_binding AS b
                  ON b.tenant_id = c.tenant_id
                 AND b.project_id = c.project_id
                 AND b.object_id = c.object_id
                 AND b.content_version = c.content_version
                 AND b.digest = c.digest
                WHERE c.tenant_id = ?
                  AND c.project_id = ?
                  AND (c.object_id, c.content_version) > (?, ?)
                ORDER BY c.object_id ASC, c.content_version ASC
                LIMIT ?
                """,
                (tenant, project, after[0], after[1], limit),
            )

        rows: list[tuple[str, str, str]] = []
        for object_id, content_version, digest, matched in cursor:
            if not matched:
                raise ValueError("candidate version lacks an identical artifact binding")
            rows.append((object_id, content_version, digest))
        return rows
    finally:
        cursor.close()
