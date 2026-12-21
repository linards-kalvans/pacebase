"""Populated v2 → v3 migration tests.

The v3 migration adds HRV provenance and dataset attempt metadata. These
tests start from an actually populated v2 database (goals, GPX, plans,
weeks, targets, links, feelings, wellness) and verify that every existing
row, id and timestamp survives while the version bump stays atomic. The
chain now continues to v4, so the final version is the current schema.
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


async def _make_populated_v2(path: Any) -> None:
    async with aiosqlite.connect(path) as db:
        await db.execute("PRAGMA foreign_keys = ON")
        await apply_initial_schema(db)
        await apply_v2_schema(db)
        await db.execute("PRAGMA user_version = 2")
        await db.execute(
            "INSERT INTO daily_wellness (date, resting_hr, hrv, sleep_duration) "
            "VALUES ('2026-08-10', 50, 70, 7.5)"
        )
        await db.execute(
            "INSERT INTO goals (id, event, target_date, distance_m, ascent_m, status, "
            "gpx_xml, route_geojson, created_at, updated_at) "
            "VALUES (11, 'UTMB', '2027-08-01', 35000, 1200, 'active', "
            "'<gpx>original</gpx>', '{\"type\":\"LineString\"}', "
            "'2026-08-01T10:00:00+00:00', '2026-08-02T10:00:00+00:00')"
        )
        await db.execute(
            "INSERT INTO plans (id, title, description, created_at, updated_at) "
            "VALUES (21, 'UTMB build', 'Base', "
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
        await db.execute("INSERT INTO plan_goal_links (plan_id, goal_id) VALUES (21, 11)")
        await db.execute(
            "INSERT INTO subjective_feelings (id, timestamp, energy, sleep_quality, "
            "soreness, stress, motivation, note, created_at, updated_at) "
            "VALUES (51, '2026-08-10T20:00:00+00:00', 4, 3, 2, 2, 5, 'steady', "
            "'2026-08-10T20:00:00+00:00', '2026-08-10T20:00:00+00:00')"
        )
        await db.commit()


_GOAL_LEGACY_COLUMNS = (
    "id, event, target_date, distance_m, ascent_m, status, gpx_xml, "
    "route_geojson, created_at, updated_at, deleted_at"
)

_LEGACY_PLAN_COLUMNS = "id, title, description, created_at, updated_at"
_LEGACY_WEEK_COLUMNS = "id, plan_id, week_start, outline, position"
_LEGACY_TARGET_COLUMNS = (
    "id, week_id, kind, distance_m, duration_s, ascent_m, description, position"
)


async def _rows(db: aiosqlite.Connection, sql: str) -> list[dict[str, Any]]:
    db.row_factory = aiosqlite.Row
    cursor = await db.execute(sql)
    rows = await cursor.fetchall()
    return [dict(row) for row in rows]


@pytest.mark.asyncio
async def test_v3_upgrades_populated_v2_without_changing_existing_rows(db_path) -> None:
    await _make_populated_v2(db_path)
    async with aiosqlite.connect(db_path) as db:
        await db.execute("PRAGMA foreign_keys = ON")
        db.row_factory = aiosqlite.Row
        before_goals = await _rows(db, f"SELECT {_GOAL_LEGACY_COLUMNS} FROM goals ORDER BY id")
        before_plans = await _rows(db, f"SELECT {_LEGACY_PLAN_COLUMNS} FROM plans ORDER BY id")
        before_weeks = await _rows(db, f"SELECT {_LEGACY_WEEK_COLUMNS} FROM plan_weeks ORDER BY id")
        before_targets = await _rows(
            db, f"SELECT {_LEGACY_TARGET_COLUMNS} FROM plan_targets ORDER BY id"
        )
        before_links = await _rows(db, "SELECT * FROM plan_goal_links ORDER BY plan_id, goal_id")
        before_feelings = await _rows(db, "SELECT * FROM subjective_feelings ORDER BY id")
        before_wellness = await _rows(db, "SELECT * FROM daily_wellness ORDER BY id")

        await run_migrations(db)

        version_row = await (await db.execute("PRAGMA user_version")).fetchone()
        assert version_row[0] == SCHEMA_VERSION
        assert (
            await _rows(db, f"SELECT {_GOAL_LEGACY_COLUMNS} FROM goals ORDER BY id") == before_goals
        )
        assert (
            await _rows(db, f"SELECT {_LEGACY_PLAN_COLUMNS} FROM plans ORDER BY id") == before_plans
        )
        assert (
            await _rows(db, f"SELECT {_LEGACY_WEEK_COLUMNS} FROM plan_weeks ORDER BY id")
            == before_weeks
        )
        assert (
            await _rows(db, f"SELECT {_LEGACY_TARGET_COLUMNS} FROM plan_targets ORDER BY id")
            == before_targets
        )
        assert (
            await _rows(db, "SELECT * FROM plan_goal_links ORDER BY plan_id, goal_id")
            == before_links
        )
        assert await _rows(db, "SELECT * FROM subjective_feelings ORDER BY id") == before_feelings

        wellness = await _rows(db, "SELECT * FROM daily_wellness ORDER BY id")
        assert len(wellness) == 1
        assert wellness[0]["hrv"] == before_wellness[0]["hrv"]
        assert wellness[0]["hrv_type"] is None
        assert wellness[0]["resting_hr"] == before_wellness[0]["resting_hr"]

        tables = {
            row["name"]
            for row in await _rows(db, "SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert "dataset_sync_attempts" in tables
        indexes = {
            row["name"]
            for row in await _rows(db, "SELECT name FROM sqlite_master WHERE type='index'")
        }
        assert "idx_dataset_attempts_dataset" in indexes
        assert "idx_dataset_attempts_outcome" in indexes

        attempt_columns = {
            row["name"] for row in await _rows(db, "PRAGMA table_info(dataset_sync_attempts)")
        }
        assert "error_reason" in attempt_columns
        assert "error_summary" not in attempt_columns


@pytest.mark.asyncio
async def test_v3_migration_is_idempotent(db_path) -> None:
    await _make_populated_v2(db_path)
    async with aiosqlite.connect(db_path) as db:
        await db.execute("PRAGMA foreign_keys = ON")
        await run_migrations(db)
        await run_migrations(db)
        version_row = await (await db.execute("PRAGMA user_version")).fetchone()
        assert version_row[0] == SCHEMA_VERSION
        count = await (await db.execute("SELECT COUNT(*) FROM daily_wellness")).fetchone()
        assert count[0] == 1


@pytest.mark.asyncio
async def test_failed_v3_migration_rolls_back_schema_and_version(
    db_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _make_populated_v2(db_path)

    async def failing_apply(db: aiosqlite.Connection) -> None:
        await db.execute("ALTER TABLE daily_wellness ADD COLUMN hrv_type TEXT")
        raise RuntimeError("simulated migration failure")

    from pacebase.adapters.sqlite import schema_v3

    monkeypatch.setattr(schema_v3, "apply_v3_schema", failing_apply)

    async with aiosqlite.connect(db_path) as db:
        await db.execute("PRAGMA foreign_keys = ON")
        with pytest.raises(RuntimeError, match="simulated migration failure"):
            await run_migrations(db)

        version_row = await (await db.execute("PRAGMA user_version")).fetchone()
        assert version_row[0] == 2
        columns = {row["name"] for row in await _rows(db, "PRAGMA table_info(daily_wellness)")}
        assert "hrv_type" not in columns
        tables = {
            row["name"]
            for row in await _rows(db, "SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert "dataset_sync_attempts" not in tables
