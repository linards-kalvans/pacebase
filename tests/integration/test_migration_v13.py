"""v12 → v13 official race measurement provenance migration tests.

Builds a populated v12 database, upgrades it, and verifies that legacy goals
keep their effective distance/ascent untouched while the new official columns
stay NULL and their origin is recorded as ``legacy_unknown``. The migration must
never promote an unverifiable historical value to an official measurement.
"""

from __future__ import annotations

import sqlite3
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
from pacebase.adapters.sqlite.schema_v12 import apply_v12_schema  # type: ignore[import-untyped]


async def _make_populated_v12(db_path: Path) -> None:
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
            apply_v12_schema,
        ):
            await apply(db)
        await db.execute("PRAGMA user_version = 12")
        await db.executemany(
            "INSERT INTO goals (id, event, target_date, distance_m, ascent_m, status, "
            "gpx_xml, route_geojson, created_at, updated_at, goal_type, category) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    1,
                    "legacy with gpx",
                    "2026-06-01",
                    42195.0,
                    450.0,
                    "active",
                    "<gpx/>",
                    '{"type": "LineString", "coordinates": []}',
                    "2026-01-01T00:00:00+00:00",
                    "2026-01-01T00:00:00+00:00",
                    "race",
                    "running",
                ),
                (
                    2,
                    "legacy distance only",
                    "2026-07-01",
                    5000.0,
                    None,
                    "active",
                    None,
                    None,
                    "2026-01-01T00:00:00+00:00",
                    "2026-01-01T00:00:00+00:00",
                    "race",
                    "running",
                ),
                (
                    3,
                    "legacy without measurements",
                    "2026-08-01",
                    None,
                    None,
                    "active",
                    None,
                    None,
                    "2026-01-01T00:00:00+00:00",
                    "2026-01-01T00:00:00+00:00",
                    "race",
                    None,
                ),
            ],
        )
        await db.execute(
            "INSERT INTO plans (id, title, description, created_at, updated_at) "
            "VALUES (1, 'legacy plan', NULL, "
            "'2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00')"
        )
        await db.execute("INSERT INTO plan_goal_links (plan_id, goal_id) VALUES (1, 1)")
        await db.commit()


async def _goal_rows(db: aiosqlite.Connection) -> list[dict[str, object]]:
    db.row_factory = aiosqlite.Row
    cursor = await db.execute(
        "SELECT id, distance_m, ascent_m, official_distance_m, official_ascent_m, "
        "distance_source, ascent_source, gpx_xml, route_geojson "
        "FROM goals ORDER BY id"
    )
    return [dict(row) for row in await cursor.fetchall()]


@pytest.mark.asyncio
async def test_v12_upgrade_preserves_effective_values_and_marks_legacy_unknown(
    db_path: Path,
) -> None:
    await _make_populated_v12(db_path)

    async with aiosqlite.connect(db_path) as db:
        await db.execute("PRAGMA foreign_keys = ON")
        await run_migrations(db)
        version = await (await db.execute("PRAGMA user_version")).fetchone()
        columns = {
            row[1] for row in await (await db.execute("PRAGMA table_info(goals)")).fetchall()
        }
        foreign_keys = await (await db.execute("PRAGMA foreign_key_check")).fetchall()
        integrity = await (await db.execute("PRAGMA integrity_check")).fetchone()
        rows = await _goal_rows(db)
        links = await (await db.execute("SELECT plan_id, goal_id FROM plan_goal_links")).fetchall()

    assert version is not None and int(version[0]) == SCHEMA_VERSION
    assert {
        "official_distance_m",
        "official_ascent_m",
        "distance_source",
        "ascent_source",
    } <= columns
    assert foreign_keys == []
    assert integrity is not None and integrity[0] == "ok"
    assert [tuple(row) for row in links] == [(1, 1)]

    # Legacy effective values are untouched and no historical value is claimed
    # official.
    assert [(row["distance_m"], row["ascent_m"]) for row in rows] == [
        (42195.0, 450.0),
        (5000.0, None),
        (None, None),
    ]
    assert all(row["official_distance_m"] is None for row in rows)
    assert all(row["official_ascent_m"] is None for row in rows)
    assert [row["distance_source"] for row in rows] == [
        "legacy_unknown",
        "legacy_unknown",
        None,
    ]
    assert [row["ascent_source"] for row in rows] == [
        "legacy_unknown",
        None,
        None,
    ]
    # The stored GPX payload is not rewritten by the migration.
    assert rows[0]["gpx_xml"] == "<gpx/>"
    assert rows[0]["route_geojson"] == '{"type": "LineString", "coordinates": []}'


@pytest.mark.asyncio
async def test_migrated_rows_read_through_repository_as_legacy_unknown(
    db_path: Path,
) -> None:
    await _make_populated_v12(db_path)

    async with aiosqlite.connect(db_path) as db:
        await run_migrations(db)
        repository = SQLiteRepository(db)
        goal = await repository.get_goal(1)

    assert goal is not None
    assert goal.distance_m == 42195.0
    assert goal.ascent_m == 450.0
    assert goal.official_distance_m is None
    assert goal.official_ascent_m is None
    assert goal.distance_source == "legacy_unknown"
    assert goal.ascent_source == "legacy_unknown"


@pytest.mark.asyncio
async def test_measurement_columns_enforce_provenance_and_non_negative_values(
    db_path: Path,
) -> None:
    await _make_populated_v12(db_path)

    async with aiosqlite.connect(db_path) as db:
        await run_migrations(db)
        with pytest.raises(sqlite3.IntegrityError):
            await db.execute("UPDATE goals SET distance_source = 'guessed' WHERE id = 1")
        with pytest.raises(sqlite3.IntegrityError):
            await db.execute("UPDATE goals SET official_distance_m = -1.0 WHERE id = 1")
        with pytest.raises(sqlite3.IntegrityError):
            await db.execute("UPDATE goals SET official_ascent_m = -1.0 WHERE id = 1")


@pytest.mark.asyncio
async def test_migration_is_idempotent_after_upgrade(db_path: Path) -> None:
    await _make_populated_v12(db_path)

    async with aiosqlite.connect(db_path) as db:
        await run_migrations(db)
        await run_migrations(db)
        version = await (await db.execute("PRAGMA user_version")).fetchone()
        rows = await _goal_rows(db)

    assert version is not None and int(version[0]) == SCHEMA_VERSION
    assert len(rows) == 3
