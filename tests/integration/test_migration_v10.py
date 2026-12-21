"""Populated v9 → v10 migration tests for explicit workout activity links.

v10 adds nullable link columns to ``planned_workouts`` and a partial unique
index preventing one activity from being counted against two workouts.
Existing rows, plans, revisions and feedback must be copied untouched and no
link may be fabricated.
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
from pacebase.adapters.sqlite.schema_v9 import apply_v9_schema  # type: ignore[import-untyped]


async def _make_populated_v9(path: Any) -> None:
    async with aiosqlite.connect(path) as db:
        await db.execute("PRAGMA foreign_keys = ON")
        await apply_initial_schema(db)
        await apply_v2_schema(db)
        await db.execute(
            "INSERT INTO activities (id, source, external_id, type, start_time, "
            "duration, distance, perceived_effort) VALUES "
            "(81, 'intervals', 'act-81', 'Run', '2026-08-11T06:00:00+00:00', "
            "3600, 10000.0, 8)"
        )
        await db.execute(
            "INSERT INTO plans (id, title, description, created_at, updated_at) "
            "VALUES (21, 'Link base', NULL, "
            "'2026-08-01T11:00:00+00:00', '2026-08-02T11:00:00+00:00')"
        )
        await db.execute(
            "INSERT INTO plan_weeks (id, plan_id, week_start, outline, position) "
            "VALUES (31, 21, '2026-08-10', 'Base week', 0)"
        )
        await apply_v3_schema(db)
        await apply_v4_schema(db)
        await apply_v5_schema(db)
        await apply_v6_schema(db)
        await apply_v7_schema(db)
        await apply_v8_schema(db)
        await apply_v9_schema(db)
        await db.execute(
            "INSERT INTO planned_workouts (id, week_id, scheduled_date, sport, "
            "workout_type, purpose, description, priority, flexible, status, "
            "position, created_at, updated_at) "
            "VALUES (71, 31, '2026-08-11', 'running', 'easy', 'aerobic', "
            "'easy run', 'normal', 0, 'completed', 0, "
            "'2026-08-01T12:00:00+00:00', '2026-08-02T12:00:00+00:00')"
        )
        await db.execute(
            "INSERT INTO activity_feedback (id, activity_source, "
            "external_activity_id, is_untracked, session_rpe, created_at, updated_at) "
            "VALUES (91, 'intervals', 'act-81', 0, 5, "
            "'2026-08-11T07:00:00+00:00', '2026-08-11T07:00:00+00:00')"
        )
        await db.execute("PRAGMA user_version = 9")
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
        "feedback": await _rows(db, "SELECT * FROM activity_feedback ORDER BY id"),
    }


@pytest.mark.asyncio
async def test_v10_adds_link_columns_without_inventing_links(db_path) -> None:
    await _make_populated_v9(db_path)
    async with aiosqlite.connect(db_path) as db:
        await db.execute("PRAGMA foreign_keys = ON")
        db.row_factory = aiosqlite.Row
        before = await _existing_snapshot(db)

        await run_migrations(db)

        version_row = await (await db.execute("PRAGMA user_version")).fetchone()
        assert version_row[0] == SCHEMA_VERSION
        assert await _existing_snapshot(db) == before

        columns = {row["name"] for row in await _rows(db, "PRAGMA table_info(planned_workouts)")}
        assert {
            "activity_source",
            "external_activity_id",
            "link_method",
            "linked_at",
            "completion_method",
        } <= columns
        workout = (await _rows(db, "SELECT * FROM planned_workouts"))[0]
        assert workout["activity_source"] is None
        assert workout["external_activity_id"] is None
        assert workout["link_method"] is None
        assert workout["linked_at"] is None
        assert workout["completion_method"] is None
        indexes = {
            row["name"]
            for row in await _rows(db, "SELECT name FROM sqlite_master WHERE type='index'")
        }
        assert "idx_planned_workouts_activity_link" in indexes
        assert await _rows(db, "PRAGMA foreign_key_check") == []


@pytest.mark.asyncio
async def test_v10_unique_index_prevents_duplicate_activity_links(db_path) -> None:
    await _make_populated_v9(db_path)
    async with aiosqlite.connect(db_path) as db:
        await db.execute("PRAGMA foreign_keys = ON")
        await run_migrations(db)
        await db.execute(
            "INSERT INTO planned_workouts (id, week_id, scheduled_date, sport, "
            "workout_type, priority, flexible, status, position, created_at, "
            "updated_at, activity_source, external_activity_id, link_method, "
            "linked_at, completion_method) VALUES (72, 31, '2026-08-11', "
            "'running', 'easy', 'normal', 0, 'completed', 1, "
            "'2026-08-01T12:00:00+00:00', '2026-08-02T12:00:00+00:00', "
            "'intervals', 'act-81', 'explicit', '2026-08-11T08:00:00+00:00', "
            "'linked_activity')"
        )
        with pytest.raises(aiosqlite.IntegrityError):
            await db.execute(
                "UPDATE planned_workouts SET activity_source = 'intervals', "
                "external_activity_id = 'act-81', link_method = 'explicit', "
                "linked_at = '2026-08-11T08:00:00+00:00', "
                "completion_method = 'linked_activity' WHERE id = 71"
            )


@pytest.mark.asyncio
async def test_v10_migration_is_idempotent(db_path) -> None:
    await _make_populated_v9(db_path)
    async with aiosqlite.connect(db_path) as db:
        await db.execute("PRAGMA foreign_keys = ON")
        await run_migrations(db)
        await run_migrations(db)
        version_row = await (await db.execute("PRAGMA user_version")).fetchone()
        assert version_row[0] == SCHEMA_VERSION


@pytest.mark.asyncio
async def test_failed_v10_migration_rolls_back(db_path, monkeypatch: pytest.MonkeyPatch) -> None:
    await _make_populated_v9(db_path)
    async with aiosqlite.connect(db_path) as db:
        await db.execute("PRAGMA foreign_keys = ON")
        db.row_factory = aiosqlite.Row
        before = await _existing_snapshot(db)

        async def failing_apply(db_conn: aiosqlite.Connection) -> None:
            await db_conn.execute("ALTER TABLE planned_workouts ADD COLUMN activity_source TEXT")
            raise RuntimeError("simulated v10 migration failure")

        from pacebase.adapters.sqlite import schema_v10

        monkeypatch.setattr(schema_v10, "apply_v10_schema", failing_apply)

        with pytest.raises(RuntimeError, match="simulated v10 migration failure"):
            await run_migrations(db)

        version_row = await (await db.execute("PRAGMA user_version")).fetchone()
        assert version_row[0] == 9
        assert await _existing_snapshot(db) == before
        columns = {row["name"] for row in await _rows(db, "PRAGMA table_info(planned_workouts)")}
        assert "activity_source" not in columns
