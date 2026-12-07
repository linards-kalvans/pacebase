"""Explicit race-result linkage — v12 schema.

Adds a dedicated result table instead of overloading goal notes or status.
A result row is either an explicit activity reference, a reported outcome, or
both. Existing goals, plans, revisions and activities are untouched, so the
upgrade invents no historical results and no goal is completed automatically.
"""

from __future__ import annotations

import aiosqlite

V12_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE race_results (
        id                      INTEGER PRIMARY KEY,
        goal_id                 INTEGER NOT NULL REFERENCES goals(id) ON DELETE RESTRICT,
        activity_source         TEXT,
        external_activity_id    TEXT,
        completion_status       TEXT NOT NULL DEFAULT 'unknown' CHECK(
            completion_status IN ('finished', 'dnf', 'dns', 'unknown')
        ),
        elapsed_time_s          INTEGER CHECK(
            elapsed_time_s IS NULL OR elapsed_time_s > 0
        ),
        official_result         TEXT,
        notes                   TEXT,
        source                  TEXT NOT NULL,
        recorded_at             TEXT NOT NULL,
        is_primary              INTEGER NOT NULL DEFAULT 0 CHECK(is_primary IN (0, 1)),
        created_at              TEXT NOT NULL,
        updated_at              TEXT NOT NULL,
        CHECK(
            (activity_source IS NULL) = (external_activity_id IS NULL)
        ),
        CHECK(
            activity_source IS NOT NULL
            OR completion_status <> 'unknown'
            OR elapsed_time_s IS NOT NULL
            OR official_result IS NOT NULL
            OR notes IS NOT NULL
        )
    )
    """,
    """
    CREATE UNIQUE INDEX idx_race_results_one_primary
    ON race_results(goal_id) WHERE is_primary = 1
    """,
    """
    CREATE UNIQUE INDEX idx_race_results_activity
    ON race_results(goal_id, activity_source, external_activity_id)
    WHERE activity_source IS NOT NULL
    """,
    "CREATE INDEX idx_race_results_goal ON race_results(goal_id, recorded_at, id)",
)


async def apply_v12_schema(db: aiosqlite.Connection) -> None:
    """Create the explicit race-result linkage table."""
    for statement in V12_SCHEMA_STATEMENTS:
        await db.execute(statement)
