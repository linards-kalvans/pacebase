"""Typed goal details — v5 schema.

Extends the existing ``goals`` table in place rather than creating a second
goal store. The table is rebuilt because SQLite cannot relax the non-null
``target_date`` or extend the ``status`` CHECK constraint with ``ALTER TABLE``.
The rebuild copies every legacy column and primary key, and rebuilds
``plan_goal_links`` with the same rows so GPX routes, identifiers and plan
links survive.

Legacy rows receive ``goal_type = 'race'``; no typed metric values are
invented for them. Non-race goals may omit ``target_date`` and measurable
goals use the additive metric/target columns.
"""

from __future__ import annotations

import aiosqlite

_GOAL_COLUMNS = (
    "id, event, target_date, distance_m, ascent_m, status, gpx_xml, "
    "route_geojson, created_at, updated_at, deleted_at"
)

V5_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE goals_new (
        id                      INTEGER PRIMARY KEY,
        event                   TEXT NOT NULL,
        target_date             TEXT,
        distance_m              REAL,
        ascent_m                REAL,
        status                  TEXT NOT NULL CHECK(
            status IN ('active', 'completed', 'archived', 'draft', 'cancelled')
        ),
        gpx_xml                 TEXT,
        route_geojson           TEXT,
        created_at              TEXT NOT NULL,
        updated_at              TEXT NOT NULL,
        deleted_at              TEXT,
        goal_type               TEXT NOT NULL DEFAULT 'race' CHECK(
            goal_type IN ('race', 'volume', 'consistency', 'performance')
        ),
        priority                TEXT CHECK(priority IS NULL OR priority IN ('A', 'B', 'C')),
        effective_start         TEXT,
        notes                   TEXT,
        category                TEXT CHECK(
            category IS NULL OR category IN (
                'running', 'cycling', 'swimming', 'strength', 'walking_hiking', 'other'
            )
        ),
        terrain                 TEXT,
        target_time_s           INTEGER CHECK(target_time_s IS NULL OR target_time_s > 0),
        completion_objective    TEXT,
        event_url               TEXT,
        metric                  TEXT CHECK(
            metric IS NULL OR metric IN (
                'run_distance', 'run_duration', 'run_elevation_gain',
                'run_session_count', 'strength_session_count'
            )
        ),
        unit                    TEXT CHECK(unit IS NULL OR unit IN ('m', 's', 'count')),
        period                  TEXT CHECK(
            period IS NULL OR period IN ('calendar_week', 'calendar_month', 'once')
        ),
        target_min              REAL CHECK(target_min IS NULL OR target_min >= 0),
        target_max              REAL CHECK(target_max IS NULL OR target_max >= 0),
        CHECK(target_min IS NULL OR target_max IS NULL OR target_min <= target_max)
    )
    """,
    f"""
    INSERT INTO goals_new ({_GOAL_COLUMNS}, goal_type)
    SELECT {_GOAL_COLUMNS}, 'race' FROM goals
    """,
    """
    CREATE TABLE plan_goal_links_new (
        plan_id         INTEGER NOT NULL REFERENCES plans(id) ON DELETE CASCADE,
        goal_id         INTEGER NOT NULL REFERENCES goals_new(id) ON DELETE RESTRICT,
        PRIMARY KEY(plan_id, goal_id)
    )
    """,
    "INSERT INTO plan_goal_links_new (plan_id, goal_id) SELECT plan_id, goal_id FROM plan_goal_links",
    "DROP TABLE plan_goal_links",
    "DROP TABLE goals",
    "ALTER TABLE goals_new RENAME TO goals",
    "ALTER TABLE plan_goal_links_new RENAME TO plan_goal_links",
    "CREATE INDEX idx_goals_status ON goals(status)",
    "CREATE INDEX idx_goals_deleted_at ON goals(deleted_at)",
    "CREATE INDEX idx_goals_type ON goals(goal_type)",
    "CREATE INDEX idx_goals_priority ON goals(priority)",
    "CREATE INDEX idx_plan_goal_links_plan ON plan_goal_links(plan_id)",
    "CREATE INDEX idx_plan_goal_links_goal ON plan_goal_links(goal_id)",
)


async def apply_v5_schema(db: aiosqlite.Connection) -> None:
    """Rebuild goals with typed detail while preserving ids, GPX and links."""
    for statement in V5_SCHEMA_STATEMENTS:
        await db.execute(statement)
