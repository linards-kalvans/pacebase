"""Populated v8 → v9 migration tests for activity feedback.

v9 adds ``activity_feedback`` and ``activity_feedback_idempotency``. Existing
activities, plans, workouts and feelings must be copied untouched and no
feedback rows may be fabricated. A failed migration rolls back schema and
version together.
"""

from __future__ import annotations

from typing import Any

import aiosqlite
import pytest

from pacebase.adapters.sqlite.database import (
    SCHEMA_VERSION,
    run_migrations,  # type: ignore[import-untyped]
)
from pacebase.adapters.sqlite.schema import apply_initial_schema  # type: ignore[import-untyped]
from pacebase.adapters.sqlite.schema_v2 import apply_v2_schema  # type: ignore[import-untyped]
from pacebase.adapters.sqlite.schema_v3 import apply_v3_schema  # type: ignore[import-untyped]
from pacebase.adapters.sqlite.schema_v4 import apply_v4_schema  # type: ignore[import-untyped]
from pacebase.adapters.sqlite.schema_v5 import apply_v5_schema  # type: ignore[import-untyped]
from pacebase.adapters.sqlite.schema_v6 import apply_v6_schema  # type: ignore[import-untyped]
from pacebase.adapters.sqlite.schema_v7 import apply_v7_schema  # type: ignore[import-untyped]
from pacebase.adapters.sqlite.schema_v8 import apply_v8_schema  # type: ignore[import-untyped]


async def _make_populated_v8(path: Any) -> None:
    async with aiosqlite.connect(path) as db:
        await db.execute("PRAGMA foreign_keys = ON")
        await apply_initial_schema(db)
        await apply_v2_schema(db)
        await db.execute(
            "INSERT INTO activities (id, source, external_id, type, start_time, "
            "duration, distance, perceived_effort) VALUES "
            "(81, 'intervals', 'act-81', 'Run', '2026-08-10T06:00:00+00:00', "
            "3600, 10000.0, 8)"
        )
        await db.execute(
            "INSERT INTO plans (id, title, description, created_at, updated_at) "
            "VALUES (21, 'Feedback base', NULL, "
            "'2026-08-01T11:00:00+00:00', '2026-08-02T11:00:00+00:00')"
        )
        await db.execute(
            "INSERT INTO plan_weeks (id, plan_id, week_start, outline, position) "
            "VALUES (31, 21, '2026-08-10', 'Base week', 0)"
        )
        await db.execute(
            "INSERT INTO plan_targets (id, week_id, kind, distance_m, duration_s, "
            "ascent_m, description, position) "
            "VALUES (41, 31, 'long_run', 25000, NULL, 300, 'Trail long run', 0)"
        )
        await apply_v3_schema(db)
        await apply_v4_schema(db)
        await apply_v5_schema(db)
        await apply_v6_schema(db)
        await apply_v7_schema(db)
        await apply_v8_schema(db)
        await db.execute(
            "INSERT INTO planned_workouts (id, week_id, scheduled_date, sport, "
            "workout_type, purpose, description, priority, flexible, status, "
            "position, created_at, updated_at) "
            "VALUES (71, 31, '2026-08-11', 'running', 'easy', 'aerobic', "
            "'easy run', 'normal', 0, 'planned', 0, "
            "'2026-08-01T12:00:00+00:00', '2026-08-02T12:00:00+00:00')"
        )
        await db.execute(
            "INSERT INTO subjective_feelings (id, timestamp, energy, created_at, updated_at) "
            "VALUES (91, '2026-08-11T07:00:00+00:00', 4, "
            "'2026-08-11T07:00:00+00:00', '2026-08-11T07:00:00+00:00')"
        )
        await db.execute("PRAGMA user_version = 8")
        await db.commit()


async def _rows(db: aiosqlite.Connection, sql: str) -> list[dict[str, Any]]:
    db.row_factory = aiosqlite.Row
    cursor = await db.execute(sql)
    rows = await cursor.fetchall()
    return [dict(row) for row in rows]


async def _existing_snapshot(db: aiosqlite.Connection) -> dict[str, list[dict[str, Any]]]:
    return {
        "activities": await _rows(
            db,
            "SELECT id, source, external_id, type, start_time, duration, "
            "distance, perceived_effort FROM activities ORDER BY id",
        ),
        "plans": await _rows(
            db,
            "SELECT id, title, description, status, version, audited, "
            "current_revision FROM plans ORDER BY id",
        ),
        "workouts": await _rows(
            db,
            "SELECT id, week_id, scheduled_date, sport, workout_type, purpose, "
            "description, priority, flexible, status, distance_min_m, distance_max_m, "
            "duration_min_s, duration_max_s, ascent_min_m, ascent_max_m, "
            "intensity_method, intensity_scale, intensity_unit, intensity_min, "
            "intensity_max, position, created_at, updated_at "
            "FROM planned_workouts ORDER BY id",
        ),
        "feelings": await _rows(db, "SELECT * FROM subjective_feelings ORDER BY id"),
    }


@pytest.mark.asyncio
async def test_v9_adds_feedback_tables_without_inventing_rows(db_path) -> None:
    await _make_populated_v8(db_path)
    async with aiosqlite.connect(db_path) as db:
        await db.execute("PRAGMA foreign_keys = ON")
        db.row_factory = aiosqlite.Row
        before = await _existing_snapshot(db)

        await run_migrations(db)

        version_row = await (await db.execute("PRAGMA user_version")).fetchone()
        assert version_row[0] == SCHEMA_VERSION
        assert await _existing_snapshot(db) == before

        tables = {
            row["name"]
            for row in await _rows(db, "SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert {"activity_feedback", "activity_feedback_idempotency"} <= tables
        columns = {row["name"] for row in await _rows(db, "PRAGMA table_info(activity_feedback)")}
        assert {
            "activity_source",
            "external_activity_id",
            "planned_workout_id",
            "is_untracked",
            "session_rpe",
            "perceived_difficulty",
            "enjoyment",
            "discomfort_notes",
            "notes",
            "created_at",
            "updated_at",
        } <= columns
        assert await _rows(db, "SELECT * FROM activity_feedback") == []
        assert await _rows(db, "SELECT * FROM activity_feedback_idempotency") == []
        assert await _rows(db, "PRAGMA foreign_key_check") == []


@pytest.mark.asyncio
async def test_v9_migration_is_idempotent(db_path) -> None:
    await _make_populated_v8(db_path)
    async with aiosqlite.connect(db_path) as db:
        await db.execute("PRAGMA foreign_keys = ON")
        await run_migrations(db)
        await run_migrations(db)
        version_row = await (await db.execute("PRAGMA user_version")).fetchone()
        assert version_row[0] == SCHEMA_VERSION


@pytest.mark.asyncio
async def test_failed_v9_migration_rolls_back(db_path, monkeypatch: pytest.MonkeyPatch) -> None:
    await _make_populated_v8(db_path)
    async with aiosqlite.connect(db_path) as db:
        await db.execute("PRAGMA foreign_keys = ON")
        db.row_factory = aiosqlite.Row
        before = await _existing_snapshot(db)

        async def failing_apply(db_conn: aiosqlite.Connection) -> None:
            await db_conn.execute("CREATE TABLE activity_feedback (id INTEGER PRIMARY KEY)")
            raise RuntimeError("simulated v9 migration failure")

        from pacebase.adapters.sqlite import schema_v9

        monkeypatch.setattr(schema_v9, "apply_v9_schema", failing_apply)

        with pytest.raises(RuntimeError, match="simulated v9 migration failure"):
            await run_migrations(db)

        version_row = await (await db.execute("PRAGMA user_version")).fetchone()
        assert version_row[0] == 8
        assert await _existing_snapshot(db) == before
        tables = {
            row["name"]
            for row in await _rows(db, "SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert "activity_feedback" not in tables
