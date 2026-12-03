"""Durable athlete profile and temporary constraints — v4 schema.

The profile is a singleton seeded empty with ``version = 0``. No athlete
values are invented during migration. Zones and HRV reference bands are
effective-dated child rows; constraints are archived rather than deleted.
Later durable-coaching work must use v5/v6, leaving this migration stable.
"""

from __future__ import annotations

import aiosqlite

V4_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE athlete_profile (
        id                      INTEGER PRIMARY KEY CHECK(id = 1),
        version                 INTEGER NOT NULL CHECK(version >= 0),
        primary_sport           TEXT,
        secondary_sports        TEXT NOT NULL DEFAULT '[]',
        terrain_preferences     TEXT NOT NULL DEFAULT '[]',
        preferred_long_run_days TEXT NOT NULL DEFAULT '[]',
        available_days          TEXT NOT NULL DEFAULT '[]',
        availability            TEXT NOT NULL DEFAULT '[]',
        strength_equipment      TEXT NOT NULL DEFAULT '[]',
        coaching_preferences    TEXT NOT NULL DEFAULT '{}',
        created_at              TEXT NOT NULL,
        updated_at              TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE athlete_profile_zones (
        id              INTEGER PRIMARY KEY,
        profile_id      INTEGER NOT NULL DEFAULT 1 REFERENCES athlete_profile(id) ON DELETE CASCADE,
        position        INTEGER NOT NULL,
        zone_type       TEXT NOT NULL CHECK(zone_type IN ('heart_rate', 'pace', 'intensity')),
        method          TEXT NOT NULL,
        unit            TEXT NOT NULL,
        lower_bound     REAL NOT NULL,
        upper_bound     REAL NOT NULL,
        source          TEXT NOT NULL CHECK(source IN ('manual', 'provider', 'derived')),
        effective_date  TEXT NOT NULL,
        description     TEXT,
        CHECK(lower_bound <= upper_bound)
    )
    """,
    """
    CREATE TABLE athlete_profile_hrv_references (
        id                  INTEGER PRIMARY KEY,
        profile_id          INTEGER NOT NULL DEFAULT 1 REFERENCES athlete_profile(id) ON DELETE CASCADE,
        position            INTEGER NOT NULL,
        source              TEXT NOT NULL CHECK(source IN ('manual', 'provider', 'derived')),
        unit                TEXT NOT NULL CHECK(length(unit) > 0),
        measurement_type    TEXT NOT NULL CHECK(measurement_type IN ('rmssd', 'sdnn')),
        reference_kind      TEXT NOT NULL CHECK(reference_kind IN ('nightly', 'rolling_7d')),
        lower_bound         REAL NOT NULL,
        upper_bound         REAL NOT NULL,
        effective_date      TEXT NOT NULL,
        description         TEXT,
        CHECK(lower_bound > 0 AND upper_bound > 0 AND lower_bound <= upper_bound)
    )
    """,
    """
    CREATE TABLE training_constraints (
        id              INTEGER PRIMARY KEY,
        constraint_type TEXT NOT NULL CHECK(
            constraint_type IN ('travel', 'time', 'load_restriction', 'other')
        ),
        scope           TEXT,
        notes           TEXT,
        start_date      TEXT NOT NULL,
        end_date        TEXT NOT NULL,
        archived_at     TEXT,
        version         INTEGER NOT NULL DEFAULT 0 CHECK(version >= 0),
        created_at      TEXT NOT NULL,
        updated_at      TEXT NOT NULL,
        CHECK(start_date <= end_date)
    )
    """,
    """
    INSERT INTO athlete_profile (
        id, version, primary_sport, secondary_sports, terrain_preferences,
        preferred_long_run_days, available_days, availability,
        strength_equipment, coaching_preferences, created_at, updated_at
    ) VALUES (
        1, 0, NULL, '[]', '[]', '[]', '[]', '[]', '[]', '{}',
        strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now'),
        strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now')
    )
    """,
    "CREATE INDEX idx_profile_zones_profile ON athlete_profile_zones(profile_id, position)",
    "CREATE INDEX idx_profile_hrv_refs_profile ON athlete_profile_hrv_references(profile_id, position)",
    "CREATE INDEX idx_constraints_dates ON training_constraints(start_date, end_date)",
    "CREATE INDEX idx_constraints_archived ON training_constraints(archived_at)",
)


async def apply_v4_schema(db: aiosqlite.Connection) -> None:
    """Create the singleton profile, effective-dated configuration and constraints."""
    for statement in V4_SCHEMA_STATEMENTS:
        await db.execute(statement)
