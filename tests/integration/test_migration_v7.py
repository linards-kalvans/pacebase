"""Populated v2/v6 → v7 migration tests for adaptive plan structure.

The v7 migration extends the existing plan hierarchy with lifecycle metadata,
optional blocks, structured weekly objectives and planned workouts. Legacy
plans must survive with no inferred status, dates, workouts or completions.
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

_LEGACY_PLAN_COLUMNS = "id, title, description, created_at, updated_at"
_LEGACY_WEEK_COLUMNS = "id, plan_id, week_start, outline, position"
_LEGACY_TARGET_COLUMNS = (
    "id, week_id, kind, distance_m, duration_s, ascent_m, description, position"
)


async def _insert_legacy_rows(db: aiosqlite.Connection) -> None:
    await db.execute(
        "INSERT INTO goals (id, event, target_date, distance_m, ascent_m, status, "
        "created_at, updated_at) VALUES (11, 'UTMB', '2027-08-01', 35000, 1200, "
        "'active', '2026-08-01T10:00:00+00:00', '2026-08-02T10:00:00+00:00')"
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
    # v2's plan_targets table permits these values even though the current
    # domain validation would reject new writes. The migration must copy them
    # verbatim rather than normalize or reject legacy data.
    await db.execute(
        "INSERT INTO plan_targets (id, week_id, kind, distance_m, duration_s, "
        "ascent_m, description, position) "
        "VALUES (42, 31, 'speed', -5, 0, -2, 'legacy edge row', 1)"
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


async def _make_populated_v6(path: Any) -> None:
    async with aiosqlite.connect(path) as db:
        await db.execute("PRAGMA foreign_keys = ON")
        await apply_initial_schema(db)
        await apply_v2_schema(db)
        await _insert_legacy_rows(db)
        await apply_v3_schema(db)
        await apply_v4_schema(db)
        await apply_v5_schema(db)
        await apply_v6_schema(db)
        await db.execute("PRAGMA user_version = 6")
        await db.commit()


async def _rows(db: aiosqlite.Connection, sql: str) -> list[dict[str, Any]]:
    db.row_factory = aiosqlite.Row
    cursor = await db.execute(sql)
    rows = await cursor.fetchall()
    return [dict(row) for row in rows]


async def _legacy_snapshot(db: aiosqlite.Connection) -> dict[str, list[dict[str, Any]]]:
    return {
        "plans": await _rows(db, f"SELECT {_LEGACY_PLAN_COLUMNS} FROM plans ORDER BY id"),
        "weeks": await _rows(db, f"SELECT {_LEGACY_WEEK_COLUMNS} FROM plan_weeks ORDER BY id"),
        "targets": await _rows(
            db, f"SELECT {_LEGACY_TARGET_COLUMNS} FROM plan_targets ORDER BY id"
        ),
        "links": await _rows(db, "SELECT * FROM plan_goal_links ORDER BY plan_id, goal_id"),
    }


async def _assert_v7_legacy_plan_untouched(db: aiosqlite.Connection) -> None:
    plan = await _rows(db, "SELECT * FROM plans WHERE id = 21")
    assert len(plan) == 1
    assert plan[0]["status"] is None
    assert plan[0]["version"] == 0
    assert plan[0]["structure_version"] == 1

    week = await _rows(db, "SELECT * FROM plan_weeks WHERE id = 31")
    assert len(week) == 1
    assert week[0]["block_id"] is None
    assert week[0]["purpose"] is None
    assert week[0]["recovery_week"] is None

    target = await _rows(db, "SELECT * FROM plan_targets WHERE id = 41")
    assert len(target) == 1
    assert target[0]["kind"] == "long_run"
    assert target[0]["metric"] is None
    assert target[0]["unit"] is None
    assert target[0]["min_value"] is None
    assert target[0]["max_value"] is None
    assert target[0]["target_value"] is None

    edge = await _rows(db, "SELECT * FROM plan_targets WHERE id = 42")
    assert len(edge) == 1
    assert edge[0]["kind"] == "speed"
    assert edge[0]["distance_m"] == -5
    assert edge[0]["duration_s"] == 0
    assert edge[0]["ascent_m"] == -2
    assert edge[0]["description"] == "legacy edge row"
    assert edge[0]["metric"] is None

    assert await _rows(db, "SELECT * FROM plan_blocks") == []
    assert await _rows(db, "SELECT * FROM planned_workouts") == []
    assert await _rows(db, "PRAGMA foreign_key_check") == []


@pytest.mark.asyncio
@pytest.mark.parametrize("factory", [_make_populated_v2, _make_populated_v6])
async def test_v7_upgrades_populated_database_without_inventing_plan_state(
    db_path, factory
) -> None:
    await factory(db_path)
    async with aiosqlite.connect(db_path) as db:
        await db.execute("PRAGMA foreign_keys = ON")
        db.row_factory = aiosqlite.Row
        before = await _legacy_snapshot(db)

        await run_migrations(db)

        version_row = await (await db.execute("PRAGMA user_version")).fetchone()
        assert version_row[0] == SCHEMA_VERSION
        assert await _legacy_snapshot(db) == before
        await _assert_v7_legacy_plan_untouched(db)

        tables = {
            row["name"]
            for row in await _rows(db, "SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert {"plan_blocks", "planned_workouts"} <= tables
        assert "plan_targets_new" not in tables

        week_columns = {row["name"] for row in await _rows(db, "PRAGMA table_info(plan_weeks)")}
        assert {"block_id", "purpose", "recovery_week"} <= week_columns
        target_columns = {row["name"] for row in await _rows(db, "PRAGMA table_info(plan_targets)")}
        assert {
            "metric",
            "unit",
            "min_value",
            "max_value",
            "target_value",
        } <= target_columns


@pytest.mark.asyncio
async def test_v7_enforces_single_active_plan(db_path) -> None:
    await _make_populated_v6(db_path)
    async with aiosqlite.connect(db_path) as db:
        await db.execute("PRAGMA foreign_keys = ON")
        await run_migrations(db)
        await db.execute(
            "INSERT INTO plans (title, description, status, created_at, updated_at) "
            "VALUES ('A', NULL, 'active', '2026-08-01T00:00:00+00:00', "
            "'2026-08-01T00:00:00+00:00')"
        )
        await db.commit()
        with pytest.raises(aiosqlite.IntegrityError):
            await db.execute(
                "INSERT INTO plans (title, description, status, created_at, updated_at) "
                "VALUES ('B', NULL, 'active', '2026-08-01T00:00:00+00:00', "
                "'2026-08-01T00:00:00+00:00')"
            )


@pytest.mark.asyncio
async def test_failed_v7_migration_rolls_back(db_path, monkeypatch: pytest.MonkeyPatch) -> None:
    await _make_populated_v6(db_path)
    async with aiosqlite.connect(db_path) as db:
        await db.execute("PRAGMA foreign_keys = ON")
        db.row_factory = aiosqlite.Row
        before = await _legacy_snapshot(db)

        async def failing_apply(db: aiosqlite.Connection) -> None:
            await db.execute("CREATE TABLE plan_blocks (id INTEGER PRIMARY KEY)")
            raise RuntimeError("simulated v7 migration failure")

        from pacebase.adapters.sqlite import schema_v7

        monkeypatch.setattr(schema_v7, "apply_v7_schema", failing_apply)

        with pytest.raises(RuntimeError, match="simulated v7 migration failure"):
            await run_migrations(db)

        version_row = await (await db.execute("PRAGMA user_version")).fetchone()
        assert version_row[0] == 6
        assert await _legacy_snapshot(db) == before
        tables = {
            row["name"]
            for row in await _rows(db, "SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert "plan_blocks" not in tables
