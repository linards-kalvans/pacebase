"""Initial SQLite schema — tables, indexes, constraints."""

from __future__ import annotations

import aiosqlite

SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE activities (
        id              INTEGER PRIMARY KEY,
        source          TEXT NOT NULL DEFAULT 'intervals',
        external_id     TEXT NOT NULL,
        source_updated_at TEXT,
        type            TEXT NOT NULL,
        start_time      TEXT NOT NULL,
        duration        INTEGER,
        distance        REAL,
        elevation_gain  REAL,
        average_hr      INTEGER,
        max_hr          INTEGER,
        average_pace    REAL,
        average_speed   REAL,
        training_load   REAL,
        perceived_effort INTEGER,
        UNIQUE(source, external_id)
    )
    """,
    """
    CREATE TABLE activity_streams (
        id              INTEGER PRIMARY KEY,
        activity_id     INTEGER NOT NULL REFERENCES activities(id) ON DELETE CASCADE,
        type            TEXT NOT NULL CHECK(type IN ('hr', 'pace')),
        timestamp       TEXT NOT NULL,
        value           REAL NOT NULL
    )
    """,
    """
    CREATE TABLE daily_wellness (
        id              INTEGER PRIMARY KEY,
        date            TEXT NOT NULL,
        source_updated_at TEXT,
        resting_hr      INTEGER,
        hrv             INTEGER,
        sleep_duration  REAL,
        sleep_score     REAL,
        stress          REAL,
        readiness       REAL,
        weight          REAL,
        vo2max          REAL,
        UNIQUE(date)
    )
    """,
    """
    CREATE TABLE raw_payloads (
        id              INTEGER PRIMARY KEY,
        source          TEXT NOT NULL,
        entity_type     TEXT NOT NULL,
        entity_external_id TEXT NOT NULL,
        fetch_time      TEXT NOT NULL,
        payload_json    TEXT NOT NULL,
        request_path    TEXT NOT NULL,
        request_cursor  TEXT
    )
    """,
    """
    CREATE TABLE sync_runs (
        id              INTEGER PRIMARY KEY,
        started_at      TEXT NOT NULL,
        completed_at    TEXT,
        status          TEXT NOT NULL CHECK(status IN ('started', 'succeeded', 'failed', 'partial-failure')),
        error_summary   TEXT
    )
    """,
    """
    CREATE TABLE sync_cursors (
        id              INTEGER PRIMARY KEY,
        dataset         TEXT NOT NULL UNIQUE CHECK(dataset IN ('activities', 'wellness')),
        last_cursor_value TEXT NOT NULL,
        last_synced_at  TEXT
    )
    """,
    "CREATE INDEX idx_activities_start_time ON activities(start_time)",
    "CREATE INDEX idx_activities_type ON activities(type)",
    "CREATE INDEX idx_activity_streams_activity ON activity_streams(activity_id)",
    "CREATE INDEX idx_activity_streams_type ON activity_streams(type)",
    "CREATE INDEX idx_wellness_date ON daily_wellness(date)",
    "CREATE INDEX idx_raw_payload_lookup ON raw_payloads(entity_type, entity_external_id)",
)


async def apply_initial_schema(db: aiosqlite.Connection) -> None:
    """Create all tables and indexes for schema version 1."""
    for statement in SCHEMA_STATEMENTS:
        await db.execute(statement)
