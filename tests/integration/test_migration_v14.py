"""v13 → v14 race-result correction/retraction provenance migration tests.

Builds a populated v13 database with an explicit result row, upgrades it, and
verifies that the existing result is preserved with no invented correction or
retraction state while the retry ledger is added empty. No real athlete database
is read or written.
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
from pacebase.adapters.sqlite.schema_v13 import apply_v13_schema  # type: ignore[import-untyped]

_RESULT_COLUMNS = {
    "invalidated_at",
    "invalidation_reason",
    "corrected_at",
    "correction_reason",
}


async def _make_populated_v13(db_path: Path) -> int:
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
            apply_v13_schema,
        ):
            await apply(db)
        await db.execute("PRAGMA user_version = 13")
        cursor = await db.execute(
            "INSERT INTO goals (event, target_date, distance_m, ascent_m, status, "
            "created_at, updated_at, goal_type, category, official_distance_m, "
            "distance_source) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "v13 race",
                "2026-10-04",
                10_000.0,
                100.0,
                "active",
                "2026-10-01T00:00:00+00:00",
                "2026-10-01T00:00:00+00:00",
                "race",
                "running",
                10_000.0,
                "official",
            ),
        )
        goal_id = cursor.lastrowid
        assert goal_id is not None
        await db.execute(
            "INSERT INTO race_results (goal_id, activity_source, "
            "external_activity_id, completion_status, elapsed_time_s, "
            "official_result, notes, source, recorded_at, is_primary, "
            "created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)",
            (
                goal_id,
                "intervals",
                "v13-race",
                "finished",
                3_000,
                "chip 50:00",
                "entered before v14",
                "manual",
                "2026-10-04T12:00:00+00:00",
                "2026-10-05T08:00:00+00:00",
                "2026-10-05T08:00:00+00:00",
            ),
        )
        await db.commit()
        return int(goal_id)


async def _result_columns(db: aiosqlite.Connection) -> set[str]:
    return {
        row[1] for row in await (await db.execute("PRAGMA table_info(race_results)")).fetchall()
    }


@pytest.mark.asyncio
async def test_v13_upgrade_adds_provenance_columns_and_preserves_results(
    db_path: Path,
) -> None:
    goal_id = await _make_populated_v13(db_path)

    async with aiosqlite.connect(db_path) as db:
        await db.execute("PRAGMA foreign_keys = ON")
        await run_migrations(db)
        version = await (await db.execute("PRAGMA user_version")).fetchone()
        columns = await _result_columns(db)
        foreign_keys = await (await db.execute("PRAGMA foreign_key_check")).fetchall()
        integrity = await (await db.execute("PRAGMA integrity_check")).fetchone()
        cursor = await db.execute(
            "SELECT goal_id, activity_source, external_activity_id, completion_status, "
            "elapsed_time_s, is_primary, invalidated_at, invalidation_reason, "
            "corrected_at, correction_reason FROM race_results"
        )
        results = [tuple(row) for row in await cursor.fetchall()]
        ledger = await (await db.execute("SELECT COUNT(*) FROM race_result_idempotency")).fetchone()

    assert version is not None and int(version[0]) == SCHEMA_VERSION
    assert _RESULT_COLUMNS <= columns
    assert foreign_keys == []
    assert integrity is not None and integrity[0] == "ok"
    assert results == [
        (
            goal_id,
            "intervals",
            "v13-race",
            "finished",
            3_000,
            1,
            None,
            None,
            None,
            None,
        )
    ]
    assert ledger is not None and int(ledger[0]) == 0


@pytest.mark.asyncio
async def test_migrated_result_reads_through_repository_without_invented_state(
    db_path: Path,
) -> None:
    goal_id = await _make_populated_v13(db_path)

    async with aiosqlite.connect(db_path) as db:
        await run_migrations(db)
        repository = SQLiteRepository(db)
        results = await repository.list_race_results(goal_id)

    assert len(results) == 1
    result = results[0]
    assert result.invalidated_at is None
    assert result.invalidation_reason is None
    assert result.corrected_at is None
    assert result.correction_reason is None
    assert result.is_primary is True


@pytest.mark.asyncio
async def test_v14_activity_identity_uniqueness_ignores_retracted_rows(
    db_path: Path,
) -> None:
    """The rebuilt index must free a retracted identity for a corrected re-link."""
    goal_id = await _make_populated_v13(db_path)

    async with aiosqlite.connect(db_path) as db:
        await db.execute("PRAGMA foreign_keys = ON")
        await run_migrations(db)
        await db.execute(
            "UPDATE race_results SET invalidated_at = ?, invalidation_reason = ? WHERE goal_id = ?",
            ("2026-10-06T08:00:00+00:00", "duplicate entry", goal_id),
        )
        await db.execute(
            "INSERT INTO race_results (goal_id, activity_source, external_activity_id, "
            "completion_status, elapsed_time_s, source, recorded_at, is_primary, "
            "created_at, updated_at) "
            "VALUES (?, 'intervals', 'v13-race', 'finished', 3100, 'manual', "
            "'2026-10-06T09:00:00+00:00', 0, '2026-10-06T09:00:00+00:00', "
            "'2026-10-06T09:00:00+00:00')",
            (goal_id,),
        )
        await db.commit()
        with pytest.raises(sqlite3.IntegrityError):
            await db.execute(
                "INSERT INTO race_results (goal_id, activity_source, external_activity_id, "
                "completion_status, elapsed_time_s, source, recorded_at, is_primary, "
                "created_at, updated_at) "
                "VALUES (?, 'intervals', 'v13-race', 'finished', 3200, 'manual', "
                "'2026-10-06T10:00:00+00:00', 0, '2026-10-06T10:00:00+00:00', "
                "'2026-10-06T10:00:00+00:00')",
                (goal_id,),
            )
        await db.rollback()
        rows = await (
            await db.execute(
                "SELECT id, invalidated_at FROM race_results WHERE goal_id = ? ORDER BY id",
                (goal_id,),
            )
        ).fetchall()
        index_sql = await (
            await db.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'index' "
                "AND name = 'idx_race_results_activity'"
            )
        ).fetchone()

    assert len(rows) == 2
    assert rows[0][1] is not None
    assert rows[1][1] is None
    assert index_sql is not None and "invalidated_at IS NULL" in str(index_sql[0])


@pytest.mark.asyncio
async def test_v14_migration_is_idempotent_and_ledger_enforces_result_link(
    db_path: Path,
) -> None:
    goal_id = await _make_populated_v13(db_path)

    async with aiosqlite.connect(db_path) as db:
        await db.execute("PRAGMA foreign_keys = ON")
        await run_migrations(db)
        await run_migrations(db)
        version = await (await db.execute("PRAGMA user_version")).fetchone()
        result_id = await (
            await db.execute("SELECT id FROM race_results WHERE goal_id = ?", (goal_id,))
        ).fetchone()
        assert result_id is not None
        await db.execute(
            "INSERT INTO race_result_idempotency ("
            "idempotency_key, request_fingerprint, race_result_id, created_at"
            ") VALUES ('key-1', 'fingerprint-1', ?, '2026-10-05T08:00:00+00:00')",
            (int(result_id[0]),),
        )
        with pytest.raises(sqlite3.IntegrityError):
            await db.execute(
                "INSERT INTO race_result_idempotency ("
                "idempotency_key, request_fingerprint, race_result_id, created_at"
                ") VALUES ('key-2', 'fingerprint-2', 999999, "
                "'2026-10-05T08:00:00+00:00')"
            )
        await db.rollback()
        rows = await (await db.execute("SELECT COUNT(*) FROM race_result_idempotency")).fetchone()

    assert version is not None and int(version[0]) == SCHEMA_VERSION
    assert rows is not None and int(rows[0]) == 0
