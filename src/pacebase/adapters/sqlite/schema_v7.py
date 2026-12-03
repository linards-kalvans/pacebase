"""Adaptive plan structure — v7 schema.

Extends the existing ``plans`` / ``plan_weeks`` / ``plan_targets`` hierarchy
instead of creating a second plan store:

- ``plans`` gains an explicit nullable lifecycle status, an optimistic
  concurrency ``version`` and a ``structure_version`` marker. Legacy rows keep
  ``status = NULL`` (no inferred active/completed state), ``version = 0`` and
  ``structure_version = 1``.
- ``plan_blocks`` adds the optional training block layer.
- ``plan_weeks`` gains an optional block link, purpose and an explicit nullable
  recovery-week flag.
- ``plan_targets`` is rebuilt so it can hold either a legacy kind target or a
  structured weekly objective (metric, unit and target range). Legacy rows are
  copied unchanged, including ids and ``kind``.
- ``planned_workouts`` stores scheduled or flexibly assigned sessions with
  stable ids, local dates, explicit nullable targets and an explicit intensity
  method.

A partial unique index enforces at most one ``active`` plan at a time. The
migration never selects an active plan for legacy data and never invents dates,
statuses or workouts.
"""

from __future__ import annotations

import aiosqlite

_PLAN_TARGET_LEGACY_COLUMNS = (
    "id, week_id, kind, distance_m, duration_s, ascent_m, description, position"
)

V7_SCHEMA_STATEMENTS: tuple[str, ...] = (
    # Plan lifecycle / concurrency, nullable for legacy rows.
    """
    ALTER TABLE plans ADD COLUMN status TEXT CHECK(
        status IS NULL OR status IN ('draft', 'active', 'completed', 'archived')
    )
    """,
    """
    ALTER TABLE plans ADD COLUMN version INTEGER NOT NULL DEFAULT 0 CHECK(version >= 0)
    """,
    """
    ALTER TABLE plans ADD COLUMN structure_version INTEGER NOT NULL DEFAULT 1
        CHECK(structure_version >= 1)
    """,
    # At most one active primary plan. Legacy NULL statuses do not participate.
    "CREATE UNIQUE INDEX idx_plans_active_primary ON plans(status) WHERE status = 'active'",
    "CREATE INDEX idx_plans_status ON plans(status)",
    # Optional training block layer.
    """
    CREATE TABLE plan_blocks (
        id          INTEGER PRIMARY KEY,
        plan_id     INTEGER NOT NULL REFERENCES plans(id) ON DELETE CASCADE,
        title       TEXT NOT NULL,
        phase       TEXT,
        purpose     TEXT,
        start_date  TEXT NOT NULL,
        end_date    TEXT NOT NULL,
        position    INTEGER NOT NULL,
        created_at  TEXT NOT NULL,
        updated_at  TEXT NOT NULL,
        CHECK(start_date <= end_date)
    )
    """,
    "CREATE INDEX idx_plan_blocks_plan ON plan_blocks(plan_id, position)",
    # Week detail on the existing week hierarchy.
    """
    ALTER TABLE plan_weeks ADD COLUMN block_id INTEGER
        REFERENCES plan_blocks(id) ON DELETE SET NULL
    """,
    "ALTER TABLE plan_weeks ADD COLUMN purpose TEXT",
    """
    ALTER TABLE plan_weeks ADD COLUMN recovery_week INTEGER
        CHECK(recovery_week IS NULL OR recovery_week IN (0, 1))
    """,
    "CREATE INDEX idx_plan_weeks_block ON plan_weeks(block_id)",
    # Rebuild plan_targets so structured weekly objectives live in the same
    # hierarchy while legacy kind targets remain readable.
    """
    CREATE TABLE plan_targets_new (
        id              INTEGER PRIMARY KEY,
        week_id         INTEGER NOT NULL REFERENCES plan_weeks(id) ON DELETE CASCADE,
        kind            TEXT CHECK(kind IS NULL OR kind IN ('long_run', 'speed', 'strength')),
        distance_m      REAL,
        duration_s      INTEGER,
        ascent_m        REAL,
        description     TEXT,
        metric          TEXT CHECK(
            metric IS NULL OR metric IN (
                'run_distance', 'run_duration', 'run_elevation_gain',
                'run_session_count', 'strength_session_count'
            )
        ),
        unit            TEXT CHECK(unit IS NULL OR unit IN ('m', 's', 'count')),
        min_value       REAL CHECK(min_value IS NULL OR min_value >= 0),
        max_value       REAL CHECK(max_value IS NULL OR max_value >= 0),
        target_value    REAL CHECK(target_value IS NULL OR target_value >= 0),
        position        INTEGER NOT NULL,
        CHECK(metric IS NULL OR unit IS NOT NULL),
        CHECK(min_value IS NULL OR max_value IS NULL OR min_value <= max_value)
    )
    """,
    f"""
    INSERT INTO plan_targets_new ({_PLAN_TARGET_LEGACY_COLUMNS})
    SELECT {_PLAN_TARGET_LEGACY_COLUMNS} FROM plan_targets
    """,
    "DROP TABLE plan_targets",
    "ALTER TABLE plan_targets_new RENAME TO plan_targets",
    "CREATE INDEX idx_plan_targets_week ON plan_targets(week_id)",
    # Planned workouts below a week.
    """
    CREATE TABLE planned_workouts (
        id                  INTEGER PRIMARY KEY,
        week_id             INTEGER NOT NULL REFERENCES plan_weeks(id) ON DELETE CASCADE,
        scheduled_date      TEXT,
        sport               TEXT NOT NULL CHECK(
            sport IN ('running', 'cycling', 'swimming', 'strength', 'walking_hiking', 'other')
        ),
        workout_type        TEXT NOT NULL CHECK(
            workout_type IN (
                'easy', 'recovery', 'long', 'intervals', 'threshold', 'hills',
                'trail', 'race', 'strength', 'mobility', 'cross_training', 'rest', 'other'
            )
        ),
        purpose             TEXT,
        description         TEXT,
        priority            TEXT NOT NULL DEFAULT 'normal'
            CHECK(priority IN ('low', 'normal', 'high')),
        flexible            INTEGER NOT NULL DEFAULT 0 CHECK(flexible IN (0, 1)),
        status              TEXT NOT NULL DEFAULT 'planned'
            CHECK(status IN ('planned', 'completed', 'modified', 'skipped', 'cancelled')),
        distance_min_m      REAL CHECK(distance_min_m IS NULL OR distance_min_m >= 0),
        distance_max_m      REAL CHECK(distance_max_m IS NULL OR distance_max_m >= 0),
        duration_min_s      INTEGER CHECK(duration_min_s IS NULL OR duration_min_s > 0),
        duration_max_s      INTEGER CHECK(duration_max_s IS NULL OR duration_max_s > 0),
        ascent_min_m        REAL CHECK(ascent_min_m IS NULL OR ascent_min_m >= 0),
        ascent_max_m        REAL CHECK(ascent_max_m IS NULL OR ascent_max_m >= 0),
        intensity_method    TEXT CHECK(
            intensity_method IS NULL OR intensity_method IN (
                'rpe', 'heart_rate_zone', 'pace_zone', 'power_zone',
                'heart_rate', 'pace', 'power'
            )
        ),
        intensity_scale     TEXT,
        intensity_unit      TEXT,
        intensity_min       REAL,
        intensity_max       REAL,
        position            INTEGER NOT NULL,
        created_at          TEXT NOT NULL,
        updated_at          TEXT NOT NULL,
        CHECK(scheduled_date IS NOT NULL OR flexible = 1),
        CHECK(
            distance_min_m IS NULL OR distance_max_m IS NULL
            OR distance_min_m <= distance_max_m
        ),
        CHECK(
            duration_min_s IS NULL OR duration_max_s IS NULL
            OR duration_min_s <= duration_max_s
        ),
        CHECK(
            ascent_min_m IS NULL OR ascent_max_m IS NULL
            OR ascent_min_m <= ascent_max_m
        ),
        CHECK(intensity_min IS NULL OR intensity_max IS NULL OR intensity_min <= intensity_max),
        CHECK(
            intensity_method IS NOT NULL
            OR (
                intensity_scale IS NULL AND intensity_unit IS NULL
                AND intensity_min IS NULL AND intensity_max IS NULL
            )
        )
    )
    """,
    "CREATE INDEX idx_planned_workouts_week ON planned_workouts(week_id, position)",
    "CREATE INDEX idx_planned_workouts_date ON planned_workouts(scheduled_date)",
    "CREATE INDEX idx_planned_workouts_status ON planned_workouts(status)",
)


async def apply_v7_schema(db: aiosqlite.Connection) -> None:
    """Extend the plan hierarchy with lifecycle, blocks, objectives and workouts."""
    for statement in V7_SCHEMA_STATEMENTS:
        await db.execute(statement)
