"""Planning tables — v2 schema for goals, plans, and feelings.

Goals: soft delete (``deleted_at``); FK cascades are intentionally
not applied to goal changes so historic plan links survive a
goal soft delete. Plans use hard delete — cascades apply to plan
children (weeks, targets, links) to keep referential integrity in
sync with the service's hard-delete semantics.
"""

from __future__ import annotations

import aiosqlite

V2_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE goals (
        id              INTEGER PRIMARY KEY,
        event           TEXT NOT NULL,
        target_date     TEXT NOT NULL,
        distance_m      REAL,
        ascent_m        REAL,
        status          TEXT NOT NULL CHECK(status IN ('active', 'completed', 'archived')),
        gpx_xml         TEXT,
        route_geojson   TEXT,
        created_at      TEXT NOT NULL,
        updated_at      TEXT NOT NULL,
        deleted_at      TEXT
    )
    """,
    """
    CREATE TABLE plans (
        id              INTEGER PRIMARY KEY,
        title           TEXT NOT NULL,
        description     TEXT,
        created_at      TEXT NOT NULL,
        updated_at      TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE plan_weeks (
        id              INTEGER PRIMARY KEY,
        plan_id         INTEGER NOT NULL REFERENCES plans(id) ON DELETE CASCADE,
        week_start      TEXT NOT NULL,
        outline         TEXT,
        position        INTEGER NOT NULL,
        UNIQUE(plan_id, week_start)
    )
    """,
    """
    CREATE TABLE plan_targets (
        id              INTEGER PRIMARY KEY,
        week_id         INTEGER NOT NULL REFERENCES plan_weeks(id) ON DELETE CASCADE,
        kind            TEXT NOT NULL CHECK(kind IN ('long_run', 'speed', 'strength')),
        distance_m      REAL,
        duration_s      INTEGER,
        ascent_m        REAL,
        description     TEXT,
        position        INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE plan_goal_links (
        plan_id         INTEGER NOT NULL REFERENCES plans(id) ON DELETE CASCADE,
        goal_id         INTEGER NOT NULL REFERENCES goals(id) ON DELETE RESTRICT,
        PRIMARY KEY(plan_id, goal_id)
    )
    """,
    """
    CREATE TABLE subjective_feelings (
        id              INTEGER PRIMARY KEY,
        timestamp       TEXT NOT NULL,
        energy          INTEGER NOT NULL CHECK(energy BETWEEN 1 AND 5),
        sleep_quality   INTEGER NOT NULL CHECK(sleep_quality BETWEEN 1 AND 5),
        soreness        INTEGER NOT NULL CHECK(soreness BETWEEN 1 AND 5),
        stress          INTEGER NOT NULL CHECK(stress BETWEEN 1 AND 5),
        motivation      INTEGER NOT NULL CHECK(motivation BETWEEN 1 AND 5),
        note            TEXT,
        created_at      TEXT NOT NULL,
        updated_at      TEXT NOT NULL
    )
    """,
    # Indexes — names called out in the v2 migration tests
    "CREATE INDEX idx_goals_status ON goals(status)",
    "CREATE INDEX idx_goals_deleted_at ON goals(deleted_at)",
    "CREATE INDEX idx_feelings_timestamp ON subjective_feelings(timestamp)",
    "CREATE INDEX idx_plan_goal_links_plan ON plan_goal_links(plan_id)",
    "CREATE INDEX idx_plan_goal_links_goal ON plan_goal_links(goal_id)",
    "CREATE INDEX idx_plan_weeks_plan ON plan_weeks(plan_id)",
    "CREATE INDEX idx_plan_targets_week ON plan_targets(week_id)",
)


async def apply_v2_schema(db: aiosqlite.Connection) -> None:
    """Create all planning tables and indexes for schema version 2."""
    for statement in V2_SCHEMA_STATEMENTS:
        await db.execute(statement)
