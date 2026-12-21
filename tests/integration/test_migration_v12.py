"""v11 → v12 race-result linkage migration tests.

Builds a populated v11 database, upgrades it, and verifies that existing rows
survive while the new ``race_results`` table enforces explicit-result
constraints. No real athlete database is read or written.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, date, datetime
from pathlib import Path

import aiosqlite
import pytest

from pacebase.adapters.sqlite.database import (
    SCHEMA_VERSION,
    run_migrations,  # type: ignore[import-untyped]
)
from pacebase.adapters.sqlite.repositories import SQLiteRepository  # type: ignore[import-untyped]
from pacebase.adapters.sqlite.schema import apply_initial_schema  # type: ignore[import-untyped]
from pacebase.adapters.sqlite.schema_v2 import apply_v2_schema  # type: ignore[import-untyped]
from pacebase.adapters.sqlite.schema_v3 import apply_v3_schema  # type: ignore[import-untyped]
from pacebase.adapters.sqlite.schema_v4 import apply_v4_schema  # type: ignore[import-untyped]
from pacebase.adapters.sqlite.schema_v5 import apply_v5_schema  # type: ignore[import-untyped]
from pacebase.adapters.sqlite.schema_v6 import apply_v6_schema  # type: ignore[import-untyped]
from pacebase.adapters.sqlite.schema_v7 import apply_v7_schema  # type: ignore[import-untyped]
from pacebase.adapters.sqlite.schema_v8 import apply_v8_schema  # type: ignore[import-untyped]
from pacebase.adapters.sqlite.schema_v9 import apply_v9_schema  # type: ignore[import-untyped]
from pacebase.adapters.sqlite.schema_v10 import apply_v10_schema  # type: ignore[import-untyped]
from pacebase.adapters.sqlite.schema_v11 import apply_v11_schema  # type: ignore[import-untyped]
from pacebase.domain.entities import (  # type: ignore[import-untyped]
    Activity,
    PlanWeek,
    TrainingPlan,
)


async def _make_populated_v11(db_path: Path) -> tuple[int, int]:
    async with aiosqlite.connect(db_path) as db:
        await db.execute("PRAGMA foreign_keys = ON")
        for apply in (
            apply_initial_schema,
            apply_v2_schema,
            apply_v3_schema,
            apply_v4_schema,
            apply_v5_schema,
            apply_v6_schema,
            apply_v7_schema,
            apply_v8_schema,
            apply_v9_schema,
            apply_v10_schema,
            apply_v11_schema,
        ):
            await apply(db)
        await db.execute("PRAGMA user_version = 11")
        await db.commit()
        repository = SQLiteRepository(db)
        await repository.persist_page(
            raw_payloads=[],
            activities=[
                Activity(
                    source="intervals",
                    external_id="v11-race",
                    activity_type="run",
                    start_time=datetime(2026, 10, 4, 9, 0, tzinfo=UTC),
                    distance=10_000.0,
                    duration=3_000,
                )
            ],
            wellness=[],
            streams={},
            cursor=None,
        )
        # Insert the v11 goal with explicit v11 columns: repository goal writes
        # target the current schema and would name v13 columns that do not exist
        # yet in this pre-migration database.
        cursor = await db.execute(
            "INSERT INTO goals (event, target_date, distance_m, ascent_m, status, "
            "created_at, updated_at, goal_type, terrain) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "v11 race",
                "2026-10-04",
                10_000.0,
                None,
                "active",
                "2026-10-01T00:00:00+00:00",
                "2026-10-01T00:00:00+00:00",
                "race",
                "road",
            ),
        )
        goal_id = cursor.lastrowid
        assert goal_id is not None
        await db.commit()
        plan = await repository.save_plan(
            TrainingPlan(
                title="v11 plan",
                goal_ids=[goal_id],
                weeks=[PlanWeek(week_start=date(2026, 9, 28))],
            )
        )
        assert plan.id is not None
        return goal_id, plan.id


async def _counts(db_path: Path) -> tuple[int, int, int]:
    async with aiosqlite.connect(db_path) as db:
        goals = (await (await db.execute("SELECT COUNT(*) FROM goals")).fetchone())[0]
        plans = (await (await db.execute("SELECT COUNT(*) FROM plans")).fetchone())[0]
        results = (await (await db.execute("SELECT COUNT(*) FROM race_results")).fetchone())[0]
        return int(goals), int(plans), int(results)


@pytest.mark.asyncio
async def test_v11_upgrade_preserves_rows_and_adds_empty_race_results(db_path: Path) -> None:
    goal_id, plan_id = await _make_populated_v11(db_path)

    async with aiosqlite.connect(db_path) as db:
        await db.execute("PRAGMA foreign_keys = ON")
        await run_migrations(db)
        version = await (await db.execute("PRAGMA user_version")).fetchone()
        foreign_keys = await (await db.execute("PRAGMA foreign_key_check")).fetchall()
        integrity = await (await db.execute("PRAGMA integrity_check")).fetchone()

    assert version is not None and int(version[0]) == SCHEMA_VERSION
    assert foreign_keys == []
    assert integrity is not None and integrity[0] == "ok"
    assert await _counts(db_path) == (1, 1, 0)
    assert goal_id > 0 and plan_id > 0


@pytest.mark.asyncio
async def test_v12_race_result_constraints_reject_duplicates_and_missing_goal(
    db_path: Path,
) -> None:
    goal_id, _ = await _make_populated_v11(db_path)
    async with aiosqlite.connect(db_path) as db:
        await db.execute("PRAGMA foreign_keys = ON")
        await run_migrations(db)
        await db.execute(
            "INSERT INTO race_results (goal_id, activity_source, external_activity_id, "
            "completion_status, source, recorded_at, is_primary, created_at, updated_at) "
            "VALUES (?, 'intervals', 'v11-race', 'finished', 'manual', "
            "? , 1, ?, ?)",
            (
                goal_id,
                "2026-10-04T12:00:00+00:00",
                "2026-10-05T08:00:00+00:00",
                "2026-10-05T08:00:00+00:00",
            ),
        )
        with pytest.raises(sqlite3.IntegrityError):
            await db.execute(
                "INSERT INTO race_results (goal_id, activity_source, external_activity_id, "
                "completion_status, source, recorded_at, is_primary, created_at, updated_at) "
                "VALUES (?, 'intervals', 'v11-race', 'finished', 'manual', "
                "?, 0, ?, ?)",
                (
                    goal_id,
                    "2026-10-04T12:00:00+00:00",
                    "2026-10-05T08:00:00+00:00",
                    "2026-10-05T08:00:00+00:00",
                ),
            )
        with pytest.raises(sqlite3.IntegrityError):
            await db.execute(
                "INSERT INTO race_results (goal_id, completion_status, source, "
                "recorded_at, is_primary, created_at, updated_at) "
                "VALUES (?, 'finished', 'manual', ?, 1, ?, ?)",
                (
                    goal_id,
                    "2026-10-04T12:00:00+00:00",
                    "2026-10-05T08:00:00+00:00",
                    "2026-10-05T08:00:00+00:00",
                ),
            )
        with pytest.raises(sqlite3.IntegrityError):
            await db.execute(
                "INSERT INTO race_results (goal_id, completion_status, source, "
                "recorded_at, is_primary, created_at, updated_at) "
                "VALUES (999999, 'finished', 'manual', ?, 0, ?, ?)",
                (
                    "2026-10-04T12:00:00+00:00",
                    "2026-10-05T08:00:00+00:00",
                    "2026-10-05T08:00:00+00:00",
                ),
            )
        await db.rollback()
