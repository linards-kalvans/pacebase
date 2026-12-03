"""Auditable plan revisions — v8 schema.

Adds an immutable revision log on top of the v7 plan hierarchy. Every applied
revision stores a complete JSON snapshot of the resulting plan plus a compact
before/after diff, the reason, actor/source when available, the plan versions
before and after the write and an optional idempotency key.

Legacy and v7 rows keep ``audited = 0`` and ``current_revision = 0``. The
migration never fabricates historical revisions.
"""

from __future__ import annotations

import aiosqlite

V8_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    ALTER TABLE plans ADD COLUMN audited INTEGER NOT NULL DEFAULT 0
        CHECK(audited IN (0, 1))
    """,
    """
    ALTER TABLE plans ADD COLUMN current_revision INTEGER NOT NULL DEFAULT 0
        CHECK(current_revision >= 0)
    """,
    """
    CREATE TABLE plan_revisions (
        id                  INTEGER PRIMARY KEY,
        plan_id             INTEGER NOT NULL REFERENCES plans(id) ON DELETE CASCADE,
        revision            INTEGER NOT NULL CHECK(revision > 0),
        base_version        INTEGER NOT NULL CHECK(base_version >= 0),
        version             INTEGER NOT NULL CHECK(version >= 0),
        reason              TEXT NOT NULL,
        actor               TEXT,
        source              TEXT,
        created_at          TEXT NOT NULL,
        idempotency_key     TEXT,
        request_fingerprint TEXT,
        snapshot_json       TEXT NOT NULL,
        diff_json           TEXT NOT NULL,
        warnings_json       TEXT NOT NULL DEFAULT '[]',
        UNIQUE(plan_id, revision),
        UNIQUE(plan_id, idempotency_key),
        CHECK(version >= base_version)
    )
    """,
    "CREATE INDEX idx_plan_revisions_plan ON plan_revisions(plan_id, revision DESC)",
    "CREATE INDEX idx_plan_revisions_created ON plan_revisions(plan_id, created_at)",
)


async def apply_v8_schema(db: aiosqlite.Connection) -> None:
    """Add audit columns and the immutable plan revision log."""
    for statement in V8_SCHEMA_STATEMENTS:
        await db.execute(statement)
