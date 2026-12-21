"""Populated v3 → v4 migration tests for durable coaching configuration.

The v4 migration seeds an empty singleton athlete profile (version 0) and
creates effective-dated child configuration plus training constraints. No
athlete values are invented. Existing v2/v3 rows and identifiers survive.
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


async def _make_populated_v3(path: Any) -> None:
    async with aiosqlite.connect(path) as db:
        await db.execute("PRAGMA foreign_keys = ON")
        await apply_initial_schema(db)
        await apply_v2_schema(db)
        await apply_v3_schema(db)
        await db.execute("PRAGMA user_version = 3")
        await db.execute(
            "INSERT INTO daily_wellness (date, resting_hr, hrv, hrv_type) "
            "VALUES ('2026-08-10', 50, 70, 'sdnn')"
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
async def test_v4_upgrades_populated_v3_and_seeds_empty_profile(db_path) -> None:
    await _make_populated_v3(db_path)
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
        after_wellness = await _rows(db, "SELECT * FROM daily_wellness ORDER BY id")
        from pacebase.adapters.sqlite.schema_v15 import WELLNESS_COLUMNS

        for row in after_wellness:
            for name in WELLNESS_COLUMNS:
                assert row.pop(name) is None
        assert after_wellness == before_wellness

        profiles = await _rows(db, "SELECT * FROM athlete_profile")
        assert len(profiles) == 1
        profile = profiles[0]
        assert profile["id"] == 1
        assert profile["version"] == 0
        assert profile["primary_sport"] is None
        assert profile["secondary_sports"] == "[]"
        assert profile["terrain_preferences"] == "[]"
        assert profile["preferred_long_run_days"] == "[]"
        assert profile["available_days"] == "[]"
        assert profile["availability"] == "[]"
        assert profile["strength_equipment"] == "[]"
        assert profile["coaching_preferences"] == "{}"
        assert await _rows(db, "SELECT * FROM athlete_profile_zones") == []
        assert await _rows(db, "SELECT * FROM athlete_profile_hrv_references") == []
        assert await _rows(db, "SELECT * FROM training_constraints") == []

        tables = {
            row["name"]
            for row in await _rows(db, "SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert {
            "athlete_profile",
            "athlete_profile_zones",
            "athlete_profile_hrv_references",
            "training_constraints",
        } <= tables


@pytest.mark.asyncio
async def test_v4_migration_is_idempotent(db_path) -> None:
    await _make_populated_v3(db_path)
    async with aiosqlite.connect(db_path) as db:
        await db.execute("PRAGMA foreign_keys = ON")
        await run_migrations(db)
        await run_migrations(db)
        version_row = await (await db.execute("PRAGMA user_version")).fetchone()
        assert version_row[0] == SCHEMA_VERSION
        profiles = await (await db.execute("SELECT COUNT(*) FROM athlete_profile")).fetchone()
        assert profiles[0] == 1


@pytest.mark.asyncio
async def test_failed_v4_migration_rolls_back_schema_and_version(
    db_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _make_populated_v3(db_path)

    async def failing_apply(db: aiosqlite.Connection) -> None:
        await db.execute(
            "CREATE TABLE athlete_profile (id INTEGER PRIMARY KEY, version INTEGER NOT NULL)"
        )
        raise RuntimeError("simulated v4 migration failure")

    from pacebase.adapters.sqlite import schema_v4

    monkeypatch.setattr(schema_v4, "apply_v4_schema", failing_apply)

    async with aiosqlite.connect(db_path) as db:
        await db.execute("PRAGMA foreign_keys = ON")
        with pytest.raises(RuntimeError, match="simulated v4 migration failure"):
            await run_migrations(db)

        version_row = await (await db.execute("PRAGMA user_version")).fetchone()
        assert version_row[0] == 3
        tables = {
            row["name"]
            for row in await _rows(db, "SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert "athlete_profile" not in tables
        assert "training_constraints" not in tables
