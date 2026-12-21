"""Populated v2/v4 → v5 migration tests for typed goals.

The v5 migration rebuilds the existing ``goals`` table so non-race goals can
omit a target date and use the extended statuses, then rebuilds
``plan_goal_links`` around the new table. Every legacy column, id, GPX payload,
plan link, plan/target and feeling must survive unchanged.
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

_LEGACY_GOAL_COLUMNS = (
    "id, event, target_date, distance_m, ascent_m, status, gpx_xml, "
    "route_geojson, created_at, updated_at, deleted_at"
)

_LEGACY_PLAN_COLUMNS = "id, title, description, created_at, updated_at"
_LEGACY_WEEK_COLUMNS = "id, plan_id, week_start, outline, position"
_LEGACY_TARGET_COLUMNS = (
    "id, week_id, kind, distance_m, duration_s, ascent_m, description, position"
)


async def _insert_legacy_rows(db: aiosqlite.Connection) -> None:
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


async def _make_populated_v2(path: Any) -> None:
    async with aiosqlite.connect(path) as db:
        await db.execute("PRAGMA foreign_keys = ON")
        await apply_initial_schema(db)
        await apply_v2_schema(db)
        await _insert_legacy_rows(db)
        await db.execute("PRAGMA user_version = 2")
        await db.commit()


async def _make_populated_v4(path: Any) -> None:
    async with aiosqlite.connect(path) as db:
        await db.execute("PRAGMA foreign_keys = ON")
        await apply_initial_schema(db)
        await apply_v2_schema(db)
        await apply_v3_schema(db)
        await apply_v4_schema(db)
        await _insert_legacy_rows(db)
        await db.execute(
            "INSERT INTO training_constraints ("
            "constraint_type, scope, notes, start_date, end_date, version, "
            "created_at, updated_at"
            ") VALUES ('travel', 'running', 'work trip', '2026-09-01', '2026-09-05', 0, "
            "'2026-08-01T10:00:00+00:00', '2026-08-01T10:00:00+00:00')"
        )
        await db.execute("PRAGMA user_version = 4")
        await db.commit()


async def _rows(db: aiosqlite.Connection, sql: str) -> list[dict[str, Any]]:
    db.row_factory = aiosqlite.Row
    cursor = await db.execute(sql)
    rows = await cursor.fetchall()
    return [dict(row) for row in rows]


async def _snapshot(db: aiosqlite.Connection) -> dict[str, list[dict[str, Any]]]:
    return {
        "goals": await _rows(db, f"SELECT {_LEGACY_GOAL_COLUMNS} FROM goals ORDER BY id"),
        "plans": await _rows(db, f"SELECT {_LEGACY_PLAN_COLUMNS} FROM plans ORDER BY id"),
        "weeks": await _rows(db, f"SELECT {_LEGACY_WEEK_COLUMNS} FROM plan_weeks ORDER BY id"),
        "targets": await _rows(
            db, f"SELECT {_LEGACY_TARGET_COLUMNS} FROM plan_targets ORDER BY id"
        ),
        "links": await _rows(db, "SELECT * FROM plan_goal_links ORDER BY plan_id, goal_id"),
        "feelings": await _rows(db, "SELECT * FROM subjective_feelings ORDER BY id"),
    }


@pytest.mark.asyncio
async def test_v5_upgrades_populated_v2_preserving_legacy_goals(db_path) -> None:
    await _make_populated_v2(db_path)
    async with aiosqlite.connect(db_path) as db:
        await db.execute("PRAGMA foreign_keys = ON")
        db.row_factory = aiosqlite.Row
        before = await _snapshot(db)

        await run_migrations(db)

        version_row = await (await db.execute("PRAGMA user_version")).fetchone()
        assert version_row[0] == SCHEMA_VERSION
        assert await _snapshot(db) == before
        assert await _rows(db, "PRAGMA foreign_key_check") == []

        goals = await _rows(db, "SELECT * FROM goals ORDER BY id")
        assert len(goals) == 1
        migrated = goals[0]
        assert migrated["goal_type"] == "race"
        assert migrated["priority"] is None
        assert migrated["effective_start"] is None
        assert migrated["metric"] is None
        assert migrated["target_min"] is None
        assert migrated["target_max"] is None

        columns = {row["name"] for row in await _rows(db, "PRAGMA table_info(goals)")}
        assert {
            "goal_type",
            "priority",
            "effective_start",
            "notes",
            "category",
            "terrain",
            "target_time_s",
            "completion_objective",
            "event_url",
            "metric",
            "unit",
            "period",
            "target_min",
            "target_max",
        } <= columns

        tables = {
            row["name"]
            for row in await _rows(db, "SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert "goals_new" not in tables
        assert "plan_goal_links_new" not in tables

        # Non-race measurable goals may omit target_date and use draft status.
        await db.execute(
            "INSERT INTO goals (event, target_date, status, goal_type, effective_start, "
            "metric, unit, period, target_min, target_max, created_at, updated_at) "
            "VALUES ('Weekly volume', NULL, 'draft', 'volume', '2026-08-01', "
            "'run_distance', 'm', 'calendar_week', 35000, 45000, "
            "'2026-08-01T10:00:00+00:00', '2026-08-01T10:00:00+00:00')"
        )
        await db.commit()
        typed = await _rows(
            db,
            "SELECT goal_type, status, target_date, target_min, target_max FROM goals "
            "WHERE event = 'Weekly volume'",
        )
        assert typed == [
            {
                "goal_type": "volume",
                "status": "draft",
                "target_date": None,
                "target_min": 35000.0,
                "target_max": 45000.0,
            }
        ]


@pytest.mark.asyncio
async def test_v5_upgrades_populated_v4_preserving_profile_and_constraints(db_path) -> None:
    await _make_populated_v4(db_path)
    async with aiosqlite.connect(db_path) as db:
        await db.execute("PRAGMA foreign_keys = ON")
        db.row_factory = aiosqlite.Row
        before = await _snapshot(db)
        before_profile = await _rows(db, "SELECT * FROM athlete_profile")
        before_constraints = await _rows(db, "SELECT * FROM training_constraints")

        await run_migrations(db)

        version_row = await (await db.execute("PRAGMA user_version")).fetchone()
        assert version_row[0] == SCHEMA_VERSION
        assert await _snapshot(db) == before
        assert await _rows(db, "SELECT * FROM athlete_profile") == before_profile
        assert await _rows(db, "SELECT * FROM training_constraints") == before_constraints
        assert await _rows(db, "PRAGMA foreign_key_check") == []


@pytest.mark.asyncio
async def test_failed_v5_migration_rolls_back_rebuild(
    db_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _make_populated_v2(db_path)
    async with aiosqlite.connect(db_path) as db:
        await db.execute("PRAGMA foreign_keys = ON")
        db.row_factory = aiosqlite.Row
        before = await _snapshot(db)

        async def failing_apply(db: aiosqlite.Connection) -> None:
            await db.execute("CREATE TABLE goals_new (id INTEGER PRIMARY KEY)")
            raise RuntimeError("simulated v5 migration failure")

        from pacebase.adapters.sqlite import schema_v5

        monkeypatch.setattr(schema_v5, "apply_v5_schema", failing_apply)

        with pytest.raises(RuntimeError, match="simulated v5 migration failure"):
            await run_migrations(db)

        version_row = await (await db.execute("PRAGMA user_version")).fetchone()
        assert version_row[0] == 4
        assert await _snapshot(db) == before
        tables = {
            row["name"]
            for row in await _rows(db, "SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert "goals_new" not in tables
        columns = {row["name"] for row in await _rows(db, "PRAGMA table_info(goals)")}
        assert "goal_type" not in columns
