"""Populated v2 → latest migration tests for partial subjective feedback.

The v6 migration rebuilds ``subjective_feelings`` so ratings are nullable and
adds the idempotency ledger. Every legacy id, timestamp, rating and note must
survive unchanged, and no unknown rating may be backfilled with 3.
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
    await db.execute("INSERT INTO plan_goal_links (plan_id, goal_id) VALUES (21, 11)")
    await db.execute(
        "INSERT INTO subjective_feelings (id, timestamp, energy, sleep_quality, "
        "soreness, stress, motivation, note, created_at, updated_at) "
        "VALUES (51, '2026-08-10T07:00:00+00:00', 4, 3, 2, 2, 5, 'morning legs', "
        "'2026-08-10T07:00:00+00:00', '2026-08-10T07:00:00+00:00')"
    )
    await db.execute(
        "INSERT INTO subjective_feelings (id, timestamp, energy, sleep_quality, "
        "soreness, stress, motivation, note, created_at, updated_at) "
        "VALUES (52, '2026-08-10T21:00:00+00:00', 2, 2, 4, 4, 2, '', "
        "'2026-08-10T21:00:00+00:00', '2026-08-10T21:00:00+00:00')"
    )


async def _make_populated_v2(path: Any) -> None:
    async with aiosqlite.connect(path) as db:
        await db.execute("PRAGMA foreign_keys = ON")
        await apply_initial_schema(db)
        await apply_v2_schema(db)
        await _insert_legacy_rows(db)
        await db.execute("PRAGMA user_version = 2")
        await db.commit()


async def _rows(db: aiosqlite.Connection, sql: str) -> list[dict[str, Any]]:
    db.row_factory = aiosqlite.Row
    cursor = await db.execute(sql)
    rows = await cursor.fetchall()
    return [dict(row) for row in rows]


@pytest.mark.asyncio
async def test_v6_upgrades_populated_v2_preserving_feelings(db_path) -> None:
    await _make_populated_v2(db_path)
    async with aiosqlite.connect(db_path) as db:
        await db.execute("PRAGMA foreign_keys = ON")
        foreign_keys = await (await db.execute("PRAGMA foreign_keys")).fetchone()
        assert foreign_keys is not None and foreign_keys[0] == 1
        db.row_factory = aiosqlite.Row
        before = await _rows(db, "SELECT * FROM subjective_feelings ORDER BY id")

        await run_migrations(db)

        version_row = await (await db.execute("PRAGMA user_version")).fetchone()
        assert version_row[0] == SCHEMA_VERSION
        assert await _rows(db, "SELECT * FROM subjective_feelings ORDER BY id") == before
        assert await _rows(db, "PRAGMA foreign_key_check") == []

        columns = {
            row["name"]: row for row in await _rows(db, "PRAGMA table_info(subjective_feelings)")
        }
        for name in ("energy", "sleep_quality", "soreness", "stress", "motivation"):
            assert columns[name]["notnull"] == 0

        tables = {
            row["name"]
            for row in await _rows(db, "SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert "subjective_feelings_new" not in tables
        assert "subjective_feeling_idempotency" in tables

        # A note-only observation is valid; unknown ratings stay NULL.
        await db.execute(
            "INSERT INTO subjective_feelings (timestamp, note, created_at, updated_at) "
            "VALUES ('2026-08-11T20:00:00+00:00', 'rest day', "
            "'2026-08-11T20:00:00+00:00', '2026-08-11T20:00:00+00:00')"
        )
        await db.commit()
        note_only = await _rows(
            db,
            "SELECT energy, sleep_quality, soreness, stress, motivation, note "
            "FROM subjective_feelings WHERE id = 53",
        )
        assert note_only == [
            {
                "energy": None,
                "sleep_quality": None,
                "soreness": None,
                "stress": None,
                "motivation": None,
                "note": "rest day",
            }
        ]

        with pytest.raises(aiosqlite.IntegrityError):
            await db.execute(
                "INSERT INTO subjective_feelings (timestamp, note, created_at, updated_at) "
                "VALUES ('2026-08-11T21:00:00+00:00', '   ', "
                "'2026-08-11T21:00:00+00:00', '2026-08-11T21:00:00+00:00')"
            )


@pytest.mark.asyncio
async def test_failed_v6_migration_rolls_back_rebuild(
    db_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _make_populated_v2(db_path)
    async with aiosqlite.connect(db_path) as db:
        await db.execute("PRAGMA foreign_keys = ON")
        db.row_factory = aiosqlite.Row
        before = await _rows(db, "SELECT * FROM subjective_feelings ORDER BY id")

        async def failing_apply(db: aiosqlite.Connection) -> None:
            await db.execute("CREATE TABLE subjective_feelings_new (id INTEGER PRIMARY KEY)")
            raise RuntimeError("simulated v6 migration failure")

        from pacebase.adapters.sqlite import schema_v6

        monkeypatch.setattr(schema_v6, "apply_v6_schema", failing_apply)

        with pytest.raises(RuntimeError, match="simulated v6 migration failure"):
            await run_migrations(db)

        version_row = await (await db.execute("PRAGMA user_version")).fetchone()
        assert version_row[0] == 5
        assert await _rows(db, "SELECT * FROM subjective_feelings ORDER BY id") == before
        tables = {
            row["name"]
            for row in await _rows(db, "SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert "subjective_feelings_new" not in tables
        assert "subjective_feeling_idempotency" not in tables
