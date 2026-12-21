"""Populated v7 → v8 migration tests for auditable plan revisions.

v8 adds audit columns to ``plans`` and the immutable ``plan_revisions`` log.
Existing plans must keep working with ``audited = 0`` and no fabricated
revisions; a failed migration rolls back schema and version together.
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

_LEGACY_PLAN_COLUMNS = "id, title, description, created_at, updated_at"


async def _make_populated_v7(path: Any) -> None:
    async with aiosqlite.connect(path) as db:
        await db.execute("PRAGMA foreign_keys = ON")
        await apply_initial_schema(db)
        await apply_v2_schema(db)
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
        await apply_v3_schema(db)
        await apply_v4_schema(db)
        await apply_v5_schema(db)
        await apply_v6_schema(db)
        await apply_v7_schema(db)
        await db.execute(
            "INSERT INTO plan_blocks (id, plan_id, title, phase, purpose, "
            "start_date, end_date, position, created_at, updated_at) "
            "VALUES (61, 21, 'Base block', 'base', 'aerobic', '2026-08-10', "
            "'2026-08-16', 0, '2026-08-01T12:00:00+00:00', "
            "'2026-08-02T12:00:00+00:00')"
        )
        await db.execute(
            "UPDATE plan_weeks SET block_id = 61, purpose = 'base', recovery_week = 0 WHERE id = 31"
        )
        await db.execute(
            "INSERT INTO planned_workouts (id, week_id, scheduled_date, sport, "
            "workout_type, purpose, description, priority, flexible, status, "
            "duration_min_s, duration_max_s, position, created_at, updated_at) "
            "VALUES (71, 31, '2026-08-11', 'running', 'easy', 'aerobic', "
            "'easy run', 'normal', 0, 'planned', 2400, 3000, 0, "
            "'2026-08-01T12:00:00+00:00', '2026-08-02T12:00:00+00:00')"
        )
        await db.execute("PRAGMA user_version = 7")
        await db.commit()


async def _rows(db: aiosqlite.Connection, sql: str) -> list[dict[str, Any]]:
    db.row_factory = aiosqlite.Row
    cursor = await db.execute(sql)
    rows = await cursor.fetchall()
    return [dict(row) for row in rows]


async def _legacy_snapshot(db: aiosqlite.Connection) -> dict[str, list[dict[str, Any]]]:
    return {
        "plans": await _rows(db, f"SELECT {_LEGACY_PLAN_COLUMNS} FROM plans ORDER BY id"),
        "weeks": await _rows(db, "SELECT * FROM plan_weeks ORDER BY id"),
        "targets": await _rows(db, "SELECT * FROM plan_targets ORDER BY id"),
    }


@pytest.mark.asyncio
async def test_v8_adds_audit_columns_without_inventing_revisions(db_path) -> None:
    await _make_populated_v7(db_path)
    async with aiosqlite.connect(db_path) as db:
        await db.execute("PRAGMA foreign_keys = ON")
        db.row_factory = aiosqlite.Row
        before = await _legacy_snapshot(db)

        await run_migrations(db)

        version_row = await (await db.execute("PRAGMA user_version")).fetchone()
        assert version_row[0] == SCHEMA_VERSION
        assert await _legacy_snapshot(db) == before

        plan = (await _rows(db, "SELECT * FROM plans WHERE id = 21"))[0]
        assert plan["audited"] == 0
        assert plan["current_revision"] == 0
        assert plan["status"] is None
        assert plan["version"] == 0
        assert plan["structure_version"] == 1
        assert await _rows(db, "SELECT * FROM plan_revisions") == []

        block = (await _rows(db, "SELECT * FROM plan_blocks WHERE id = 61"))[0]
        assert block["plan_id"] == 21
        assert block["title"] == "Base block"
        week = (await _rows(db, "SELECT * FROM plan_weeks WHERE id = 31"))[0]
        assert week["block_id"] == 61
        assert week["purpose"] == "base"
        assert week["recovery_week"] == 0
        workout = (await _rows(db, "SELECT * FROM planned_workouts WHERE id = 71"))[0]
        assert workout["week_id"] == 31
        assert workout["scheduled_date"] == "2026-08-11"
        assert workout["status"] == "planned"
        assert await _rows(db, "PRAGMA foreign_key_check") == []

        tables = {
            row["name"]
            for row in await _rows(db, "SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert "plan_revisions" in tables
        revision_columns = {
            row["name"] for row in await _rows(db, "PRAGMA table_info(plan_revisions)")
        }
        assert {
            "snapshot_json",
            "diff_json",
            "warnings_json",
            "request_fingerprint",
            "idempotency_key",
        } <= revision_columns


@pytest.mark.asyncio
async def test_v8_migration_is_idempotent(db_path) -> None:
    await _make_populated_v7(db_path)
    async with aiosqlite.connect(db_path) as db:
        await db.execute("PRAGMA foreign_keys = ON")
        await run_migrations(db)
        await run_migrations(db)
        version_row = await (await db.execute("PRAGMA user_version")).fetchone()
        assert version_row[0] == SCHEMA_VERSION


@pytest.mark.asyncio
async def test_failed_v8_migration_rolls_back(db_path, monkeypatch: pytest.MonkeyPatch) -> None:
    await _make_populated_v7(db_path)
    async with aiosqlite.connect(db_path) as db:
        await db.execute("PRAGMA foreign_keys = ON")
        db.row_factory = aiosqlite.Row
        before = await _legacy_snapshot(db)

        async def failing_apply(db: aiosqlite.Connection) -> None:
            await db.execute("CREATE TABLE plan_revisions (id INTEGER PRIMARY KEY)")
            raise RuntimeError("simulated v8 migration failure")

        from pacebase.adapters.sqlite import schema_v8

        monkeypatch.setattr(schema_v8, "apply_v8_schema", failing_apply)

        with pytest.raises(RuntimeError, match="simulated v8 migration failure"):
            await run_migrations(db)

        version_row = await (await db.execute("PRAGMA user_version")).fetchone()
        assert version_row[0] == 7
        assert await _legacy_snapshot(db) == before
        tables = {
            row["name"]
            for row in await _rows(db, "SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert "plan_revisions" not in tables
