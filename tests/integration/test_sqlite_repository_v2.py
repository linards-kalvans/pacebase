"""v2 migration assertions — appended to existing test_sqlite_repository.py.

Required by the planning feature:
- goals, plans, plan_weeks, plan_targets, plan_goal_links,
  subjective_feelings tables exist
- indexes on goals.status, plans.deleted_at, subjective_feelings.timestamp,
  plan_goal_links.plan_id exist

These tests will fail until the v2 migration is implemented.
"""

from __future__ import annotations

import aiosqlite
import pytest

from pacebase.adapters.sqlite.database import run_migrations  # type: ignore[import-untyped]

V2_EXPECTED_TABLES = {
    "goals",
    "plans",
    "plan_weeks",
    "plan_targets",
    "plan_goal_links",
    "subjective_feelings",
}

V2_EXPECTED_INDEXES = {
    "idx_goals_status",
    "idx_feelings_timestamp",
    "idx_plan_goal_links_plan",
}


@pytest.mark.asyncio
async def test_v2_migration_creates_planning_tables(db_path) -> None:
    """v2 migration creates the six planning tables."""
    async with aiosqlite.connect(db_path) as db:
        await run_migrations(db)
        cursor = await db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
        rows = await cursor.fetchall()
    tables = {r[0] for r in rows}
    for table in V2_EXPECTED_TABLES:
        assert table in tables, f"Planning table {table!r} missing after migration"


@pytest.mark.asyncio
async def test_v2_migration_creates_planning_indexes(db_path) -> None:
    """v2 migration creates the planning performance indexes."""
    async with aiosqlite.connect(db_path) as db:
        await run_migrations(db)
        cursor = await db.execute("SELECT name FROM sqlite_master WHERE type='index' ORDER BY name")
        rows = await cursor.fetchall()
    indexes = {r[0] for r in rows}
    for idx in V2_EXPECTED_INDEXES:
        assert idx in indexes, f"Planning index {idx!r} missing after migration"
