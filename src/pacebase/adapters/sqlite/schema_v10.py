"""Explicit workout activity links — v10 schema.

Extends ``planned_workouts`` with an optional link to a stable activity
identity ``(source, external_id)``. Activity row ids are deliberately not
stored: reimports upsert the same identity, so a link survives metric
corrections and activity re-fetches.

A partial unique index guarantees that one recorded activity can be linked to
at most one planned workout, preventing duplicate adherence counts. The index
is global across plans and historical rows: an activity linked to a workout in
an older plan cannot also be linked to a newer plan until the old link is
explicitly unlinked. This preserves historic links instead of allowing
cross-plan double counting. Existing workouts keep every column ``NULL``; the
migration does not invent links, completions or matching methods.
"""

from __future__ import annotations

import aiosqlite

V10_SCHEMA_STATEMENTS: tuple[str, ...] = (
    "ALTER TABLE planned_workouts ADD COLUMN activity_source TEXT",
    "ALTER TABLE planned_workouts ADD COLUMN external_activity_id TEXT",
    """
    ALTER TABLE planned_workouts ADD COLUMN link_method TEXT CHECK(
        link_method IS NULL OR link_method IN ('manual', 'explicit', 'suggested')
    )
    """,
    "ALTER TABLE planned_workouts ADD COLUMN linked_at TEXT",
    """
    ALTER TABLE planned_workouts ADD COLUMN completion_method TEXT CHECK(
        completion_method IS NULL
        OR completion_method IN ('linked_activity', 'manual_untracked')
    )
    """,
    """
    CREATE UNIQUE INDEX idx_planned_workouts_activity_link
    ON planned_workouts(activity_source, external_activity_id)
    WHERE external_activity_id IS NOT NULL
    """,
    """
    CREATE INDEX idx_planned_workouts_activity_identity
    ON planned_workouts(activity_source, external_activity_id)
    """,
)


async def apply_v10_schema(db: aiosqlite.Connection) -> None:
    """Add stable activity links and enforce one workout per activity."""
    for statement in V10_SCHEMA_STATEMENTS:
        await db.execute(statement)
