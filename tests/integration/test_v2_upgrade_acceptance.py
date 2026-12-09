"""Acceptance tests for the pre-merge migration/backup checklist.

Checklist item covered:

    Populated v2 database upgrades to the latest schema without losing
    coaching records; SQLite integrity and foreign-key checks pass.
    Backup and rollback verified on an isolated database.

These tests intentionally build a real, populated v2 database (source data and
locally authored coaching records), migrate it to the current schema, and
assert row-level preservation plus ``PRAGMA integrity_check`` /
``PRAGMA foreign_key_check``. They also take a SQLite backup-API snapshot
before the upgrade, restore it as an isolated copy (rollback evidence), and
force a mid-chain migration failure to prove partial upgrades roll back.

Every database lives under pytest's ``tmp_path``; no live athlete database is
touched. Mutable v2 tables that later migrations rebuild are compared on their
stable legacy columns so added columns are not treated as data loss.
"""

from __future__ import annotations

import shutil
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import aiosqlite
import pytest

from pacebase.adapters.sqlite.database import (  # type: ignore[import-untyped]
    SCHEMA_VERSION,
    run_migrations,
)
from pacebase.adapters.sqlite.schema import apply_initial_schema  # type: ignore[import-untyped]
from pacebase.adapters.sqlite.schema_v2 import apply_v2_schema  # type: ignore[import-untyped]

# Stable legacy columns: later migrations add columns to these tables, so
# ``SELECT *`` before and after an upgrade is not comparable.
_STABLE_COLUMNS: dict[str, tuple[str, tuple[str, ...]]] = {
    "activities": (
        "activities",
        (
            "id",
            "source",
            "external_id",
            "type",
            "start_time",
            "duration",
            "distance",
            "elevation_gain",
            "average_hr",
            "max_hr",
            "perceived_effort",
        ),
    ),
    "daily_wellness": (
        "daily_wellness",
        ("id", "date", "resting_hr", "hrv", "sleep_duration"),
    ),
    "raw_payloads": (
        "raw_payloads",
        (
            "id",
            "source",
            "entity_type",
            "entity_external_id",
            "fetch_time",
            "payload_json",
            "request_path",
            "request_cursor",
        ),
    ),
    "goals": (
        "goals",
        (
            "id",
            "event",
            "target_date",
            "distance_m",
            "ascent_m",
            "status",
            "gpx_xml",
            "route_geojson",
            "created_at",
            "updated_at",
            "deleted_at",
        ),
    ),
    "plans": (
        "plans",
        ("id", "title", "description", "created_at", "updated_at"),
    ),
    "plan_weeks": (
        "plan_weeks",
        ("id", "plan_id", "week_start", "outline", "position"),
    ),
    "plan_targets": (
        "plan_targets",
        (
            "id",
            "week_id",
            "kind",
            "distance_m",
            "duration_s",
            "ascent_m",
            "description",
            "position",
        ),
    ),
    "plan_goal_links": ("plan_goal_links", ("plan_id", "goal_id")),
    "subjective_feelings": (
        "subjective_feelings",
        (
            "id",
            "timestamp",
            "energy",
            "sleep_quality",
            "soreness",
            "stress",
            "motivation",
            "note",
            "created_at",
            "updated_at",
        ),
    ),
}

_LATER_TABLES = {
    "athlete_profile",
    "athlete_profile_zones",
    "athlete_profile_hrv_references",
    "training_constraints",
    "plan_blocks",
    "planned_workouts",
    "plan_revisions",
    "activity_feedback",
    "activity_feedback_idempotency",
    "race_results",
    "race_result_idempotency",
}


async def _make_populated_v2(path: Path) -> None:
    """Build a populated v2 database at ``path`` (closed on return)."""
    async with aiosqlite.connect(path) as db:
        await db.execute("PRAGMA foreign_keys = ON")
        await apply_initial_schema(db)
        await apply_v2_schema(db)
        await db.executemany(
            "INSERT INTO activities (id, source, external_id, type, start_time, "
            "duration, distance, elevation_gain, average_hr, max_hr, "
            "perceived_effort) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    1,
                    "intervals",
                    "act-1",
                    "Run",
                    "2026-08-09T06:00:00+00:00",
                    3600,
                    10000.0,
                    120.0,
                    145,
                    168,
                    7,
                ),
                (
                    2,
                    "intervals",
                    "act-2",
                    "Run",
                    "2026-08-10T06:00:00+00:00",
                    5400,
                    15000.0,
                    350.0,
                    150,
                    175,
                    8,
                ),
            ],
        )
        await db.executemany(
            "INSERT INTO daily_wellness (id, date, resting_hr, hrv, sleep_duration) "
            "VALUES (?, ?, ?, ?, ?)",
            [
                (1, "2026-08-09", 50, 70, 7.5),
                (2, "2026-08-10", 51, 72, 8.0),
            ],
        )
        await db.execute(
            "INSERT INTO raw_payloads (id, source, entity_type, entity_external_id, "
            "fetch_time, payload_json, request_path, request_cursor) VALUES "
            "(1, 'intervals', 'activity', 'act-1', '2026-08-11T00:00:00+00:00', "
            "'{\"id\":\"act-1\"}', '/api/v1/activity/act-1', NULL)"
        )
        await db.execute(
            "INSERT INTO goals (id, event, target_date, distance_m, ascent_m, status, "
            "gpx_xml, route_geojson, created_at, updated_at, deleted_at) VALUES "
            "(11, 'UTMB', '2027-08-01', 35000, 1200, 'active', "
            "'<gpx>original</gpx>', '{\"type\":\"LineString\"}', "
            "'2026-08-01T10:00:00+00:00', '2026-08-02T10:00:00+00:00', NULL)"
        )
        await db.execute(
            "INSERT INTO plans (id, title, description, created_at, updated_at) "
            "VALUES (21, 'UTMB build', 'Base', "
            "'2026-08-01T11:00:00+00:00', '2026-08-02T11:00:00+00:00')"
        )
        await db.executemany(
            "INSERT INTO plan_weeks (id, plan_id, week_start, outline, position) "
            "VALUES (?, ?, ?, ?, ?)",
            [
                (31, 21, "2026-08-10", "Base week", 0),
                (32, 21, "2026-08-17", "Build week", 1),
            ],
        )
        await db.executemany(
            "INSERT INTO plan_targets (id, week_id, kind, distance_m, duration_s, "
            "ascent_m, description, position) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (41, 31, "long_run", 25000.0, None, 300.0, "Trail long run", 0),
                (42, 32, "speed", 5000.0, 1200, None, None, 0),
            ],
        )
        await db.execute("INSERT INTO plan_goal_links (plan_id, goal_id) VALUES (21, 11)")
        await db.executemany(
            "INSERT INTO subjective_feelings (id, timestamp, energy, sleep_quality, "
            "soreness, stress, motivation, note, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    51,
                    "2026-08-09T20:00:00+00:00",
                    4,
                    3,
                    2,
                    2,
                    5,
                    "steady",
                    "2026-08-09T20:00:00+00:00",
                    "2026-08-09T20:00:00+00:00",
                ),
                (
                    52,
                    "2026-08-10T20:00:00+00:00",
                    3,
                    4,
                    3,
                    1,
                    4,
                    "tired legs",
                    "2026-08-10T20:00:00+00:00",
                    "2026-08-10T20:00:00+00:00",
                ),
            ],
        )
        await db.execute("PRAGMA user_version = 2")
        await db.commit()


@contextmanager
def _sqlite(path: Path) -> Iterator[sqlite3.Connection]:
    connection = sqlite3.connect(path)
    connection.row_factory = sqlite3.Row
    try:
        yield connection
    finally:
        connection.close()


def _rows(path: Path, sql: str) -> list[dict[str, Any]]:
    with _sqlite(path) as connection:
        return [dict(row) for row in connection.execute(sql).fetchall()]


def _stable_rows(path: Path) -> dict[str, list[dict[str, Any]]]:
    return {
        table: _rows(path, f"SELECT {', '.join(columns)} FROM {table} ORDER BY {columns[0]}")
        for table, (name, columns) in _STABLE_COLUMNS.items()
    }


def _user_version(path: Path) -> int:
    return int(_rows(path, "PRAGMA user_version")[0]["user_version"])


def _tables(path: Path) -> set[str]:
    return {row["name"] for row in _rows(path, "SELECT name FROM sqlite_master WHERE type='table'")}


def _columns(path: Path, table: str) -> set[str]:
    return {row["name"] for row in _rows(path, f"PRAGMA table_info({table})")}


def _assert_integrity(path: Path) -> None:
    with _sqlite(path) as connection:
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []


def _backup(source: Path, destination: Path) -> None:
    """Consistent snapshot via the SQLite backup API (WAL-safe)."""
    with _sqlite(source) as source_connection, _sqlite(destination) as destination_connection:
        source_connection.backup(destination_connection)


@pytest.mark.asyncio
async def test_populated_v2_upgrades_to_current_version_without_losing_rows(
    db_path: Path,
) -> None:
    """v2 → current keeps every source and coaching row and stays referentially clean."""
    await _make_populated_v2(db_path)
    before = _stable_rows(db_path)
    assert _user_version(db_path) == 2
    assert len(before["goals"]) == 1
    assert len(before["plan_weeks"]) == 2
    assert len(before["plan_targets"]) == 2
    assert len(before["plan_goal_links"]) == 1
    assert len(before["subjective_feelings"]) == 2

    async with aiosqlite.connect(db_path) as db:
        await db.execute("PRAGMA foreign_keys = ON")
        await run_migrations(db)
        version_row = await (await db.execute("PRAGMA user_version")).fetchone()

    assert version_row is not None and version_row[0] == SCHEMA_VERSION
    assert _stable_rows(db_path) == before
    _assert_integrity(db_path)

    tables = _tables(db_path)
    assert _LATER_TABLES <= tables
    planned_workout_columns = _columns(db_path, "planned_workouts")
    assert {
        "activity_source",
        "external_activity_id",
        "link_method",
        "linked_at",
        "completion_method",
    } <= planned_workout_columns
    # No workout, revision or feedback rows may be invented by the migration chain.
    assert _rows(db_path, "SELECT * FROM planned_workouts") == []
    assert _rows(db_path, "SELECT * FROM plan_revisions") == []
    assert _rows(db_path, "SELECT * FROM activity_feedback") == []
    assert _rows(db_path, "SELECT * FROM race_results") == []


@pytest.mark.asyncio
async def test_pre_upgrade_backup_restores_as_isolated_v2_rollback_copy(
    db_path: Path,
    tmp_path: Path,
) -> None:
    """A WAL-mode v2 backup restores to an intact, isolated rollback database."""
    await _make_populated_v2(db_path)

    # Keep the writer open so the newest committed row lives only in the WAL
    # when the backup API snapshots the file; a naive file copy would miss it.
    async with aiosqlite.connect(db_path) as live:
        await live.execute("PRAGMA journal_mode = WAL")
        mode = await (await live.execute("PRAGMA journal_mode")).fetchone()
        assert mode is not None and mode[0] == "wal"
        await live.execute(
            "INSERT INTO activities (id, source, external_id, type, start_time, "
            "duration, distance, elevation_gain, average_hr, max_hr, "
            "perceived_effort) VALUES (3, 'intervals', 'act-3', 'Run', "
            "'2026-08-11T06:00:00+00:00', 1800, 5000.0, 40.0, 140, 160, 5)"
        )
        await live.commit()

        before = _stable_rows(db_path)
        assert len(before["activities"]) == 3

        backup_path = tmp_path / "pre-upgrade-v2.db"
        _backup(db_path, backup_path)
        assert _user_version(backup_path) == 2
        assert _stable_rows(backup_path) == before
        _assert_integrity(backup_path)

    async with aiosqlite.connect(db_path) as db:
        await db.execute("PRAGMA foreign_keys = ON")
        await run_migrations(db)
    assert _user_version(db_path) == SCHEMA_VERSION

    # Rollback evidence: copy the snapshot to an isolated path and confirm the
    # database is a complete v2 database with all locally authored rows.
    restored_path = tmp_path / "restored-v2.db"
    shutil.copy2(backup_path, restored_path)
    assert _user_version(restored_path) == 2
    assert _stable_rows(restored_path) == before
    assert _LATER_TABLES.isdisjoint(_tables(restored_path))
    _assert_integrity(restored_path)

    # The restored copy still migrates cleanly to the current schema.
    async with aiosqlite.connect(restored_path) as db:
        await db.execute("PRAGMA foreign_keys = ON")
        await run_migrations(db)
    assert _user_version(restored_path) == SCHEMA_VERSION
    assert _stable_rows(restored_path) == before
    _assert_integrity(restored_path)


@pytest.mark.asyncio
async def test_failed_mid_chain_migration_rolls_back_to_last_good_version(
    db_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real v7 DDL runs then fails; schema and version roll back and retry succeeds."""
    await _make_populated_v2(db_path)
    before = _stable_rows(db_path)

    from pacebase.adapters.sqlite import schema_v7

    # Keep the genuine v7 migration and its real DDL, but inject a failing
    # statement after the plans ALTERs and active-plan index have executed.
    real_statements = schema_v7.V7_SCHEMA_STATEMENTS
    failing_statements = (
        real_statements[:4]
        + ("ALTER TABLE plans ADD COLUMN status TEXT",)  # duplicate column error
        + real_statements[4:]
    )
    monkeypatch.setattr(schema_v7, "V7_SCHEMA_STATEMENTS", failing_statements)

    async with aiosqlite.connect(db_path) as db:
        await db.execute("PRAGMA foreign_keys = ON")
        with pytest.raises(aiosqlite.OperationalError, match="duplicate column name"):
            await run_migrations(db)

    # v3–v6 committed individually; the failed v7 step leaves v6 intact and
    # removes every v7 DDL effect executed before the injected error.
    assert _user_version(db_path) == 6
    assert _stable_rows(db_path) == before
    assert "plan_blocks" not in _tables(db_path)
    assert "status" not in _columns(db_path, "plans")
    indexes = {
        row["name"] for row in _rows(db_path, "SELECT name FROM sqlite_master WHERE type='index'")
    }
    assert "idx_plans_active_primary" not in indexes
    _assert_integrity(db_path)

    monkeypatch.undo()
    async with aiosqlite.connect(db_path) as db:
        await db.execute("PRAGMA foreign_keys = ON")
        await run_migrations(db)

    assert _user_version(db_path) == SCHEMA_VERSION
    assert _stable_rows(db_path) == before
    _assert_integrity(db_path)
