"""Acceptance coverage for populated v11 -> v14 and v2 -> v14 upgrades.

This file is dedicated to Phase 3 review acceptance item 2: migrate populated
legacy databases through the current schema while proving exact row-level
preservation of locally authored coaching state, race measurement provenance,
``PRAGMA integrity_check`` and ``PRAGMA foreign_key_check``, plus a verified
backup/restore of a populated v11 database.

The v11 fixture is deliberately rich. It carries goals with and without
measurements, a v2-structure plan with goal links, blocks, weeks, legacy targets
and a structured weekly objective, planned workouts with an explicit activity
link, immutable plan revisions, tracked and untracked activity feedback,
feedback idempotency, subjective feelings, normalized provider rows and sync
metadata. Every database is an isolated temporary file; no live athlete database
or credential is read.

Intermediate-v14 index caveat (no migration change is proposed here):
schema v14 adds result-provenance columns and then replaces the v12/v13
``idx_race_results_activity`` unique index with a partial index over live rows
(``invalidated_at IS NULL``). A database that had only executed the v14
``ALTER TABLE`` statements while retaining the old index would still reject a
corrected re-link of a retracted activity identity. That intermediate state is
not observable through ``run_migrations`` because the whole v14 step commits in
one transaction. These tests therefore exercise the real chain and assert the
final partial index; they never assemble v14 from individual DDL statements.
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

_GOAL_V11_COLUMNS = (
    "id, event, target_date, distance_m, ascent_m, status, gpx_xml, "
    "route_geojson, created_at, updated_at, deleted_at, goal_type, priority, "
    "effective_start, notes, category, terrain, target_time_s, "
    "completion_objective, event_url, metric, unit, period, target_min, target_max"
)

_GOAL_V2_COLUMNS = (
    "id, event, target_date, distance_m, ascent_m, status, gpx_xml, "
    "route_geojson, created_at, updated_at, deleted_at"
)

# These tables are not altered by v12-v14, so every stored column must match
# byte-for-byte before and after the upgrade.
_V11_FULL_TABLES = (
    "activities",
    "activity_streams",
    "daily_wellness",
    "raw_payloads",
    "sync_runs",
    "sync_cursors",
    "dataset_sync_attempts",
    "plans",
    "plan_blocks",
    "plan_weeks",
    "plan_targets",
    "plan_goal_links",
    "planned_workouts",
    "plan_revisions",
    "activity_feedback",
    "activity_feedback_idempotency",
    "subjective_feelings",
    "subjective_feeling_idempotency",
)

_LATER_TABLES = {
    "race_results",
    "race_result_idempotency",
}


@pytest.fixture(autouse=True)
def _sanitized_migration_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep every test off a real dotenv, provider key or live database."""
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "1")
    monkeypatch.setenv("INTERVALS_API_KEY", "test-dummy-key")
    monkeypatch.setenv("PACEBASE_TIMEZONE", "UTC")


async def _make_populated_v11(path: Path) -> None:
    """Build a populated schema-v11 database at ``path`` (closed on return)."""
    async with aiosqlite.connect(path) as db:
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

        await db.executemany(
            "INSERT INTO activities (id, source, external_id, type, start_time, "
            "duration, distance, elevation_gain, average_hr, max_hr, perceived_effort) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    1,
                    "intervals",
                    "act-1",
                    "Run",
                    "2026-07-08T06:00:00+00:00",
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
                    "2026-07-15T06:00:00+00:00",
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
            "INSERT INTO activity_streams (id, activity_id, type, timestamp, value) "
            "VALUES (?, ?, ?, ?, ?)",
            [
                (1, 1, "hr", "2026-07-08T06:00:00+00:00", 140.0),
                (2, 1, "pace", "2026-07-08T06:00:00+00:00", 360.0),
            ],
        )
        await db.executemany(
            "INSERT INTO daily_wellness (id, date, resting_hr, hrv, sleep_duration) "
            "VALUES (?, ?, ?, ?, ?)",
            [(1, "2026-07-08", 50, 70, 7.5)],
        )
        await db.execute(
            "INSERT INTO raw_payloads (id, source, entity_type, entity_external_id, "
            "fetch_time, payload_json, request_path, request_cursor) VALUES "
            "(1, 'intervals', 'activity', 'act-1', '2026-07-09T00:00:00+00:00', "
            "'{\"id\":\"act-1\"}', '/api/v1/activity/act-1', NULL)"
        )
        await db.execute(
            "INSERT INTO sync_runs (id, started_at, completed_at, status, error_summary) "
            "VALUES (1, '2026-07-09T00:00:00+00:00', '2026-07-09T00:01:00+00:00', "
            "'succeeded', NULL)"
        )
        await db.execute(
            "INSERT INTO sync_cursors (id, dataset, last_cursor_value, last_synced_at) "
            "VALUES (1, 'activities', '2026-07-09T00:01:00+00:00', "
            "'2026-07-09T00:01:00+00:00')"
        )
        await db.execute(
            "INSERT INTO dataset_sync_attempts (id, dataset, request_kind, "
            "requested_start, requested_end, attempted_at, completed_at, outcome, "
            "error_reason) VALUES (1, 'activities', 'scheduled', '2026-07-01', "
            "'2026-07-09', '2026-07-09T00:00:00+00:00', "
            "'2026-07-09T00:01:00+00:00', 'clean', NULL)"
        )
        await db.executemany(
            "INSERT INTO goals (id, event, target_date, distance_m, ascent_m, status, "
            "gpx_xml, route_geojson, created_at, updated_at, deleted_at, goal_type, "
            "priority, effective_start, notes, category, terrain, target_time_s, "
            "completion_objective, event_url, metric, unit, period, target_min, "
            "target_max) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
            "?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    11,
                    "UTMB",
                    "2027-08-01",
                    35000.0,
                    1200.0,
                    "active",
                    "<gpx>utmb</gpx>",
                    '{"type":"LineString","coordinates":[]}',
                    "2026-07-01T10:00:00+00:00",
                    "2026-07-02T10:00:00+00:00",
                    None,
                    "race",
                    "A",
                    None,
                    "goal note",
                    "running",
                    "trail",
                    36000,
                    "finish",
                    "https://example.test/utmb",
                    None,
                    None,
                    None,
                    None,
                    None,
                ),
                (
                    12,
                    "City half",
                    "2026-09-13",
                    21097.5,
                    None,
                    "active",
                    None,
                    None,
                    "2026-07-01T11:00:00+00:00",
                    "2026-07-02T11:00:00+00:00",
                    None,
                    "race",
                    "B",
                    None,
                    None,
                    "running",
                    "road",
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                ),
                (
                    13,
                    "No measurements",
                    "2026-10-04",
                    None,
                    None,
                    "active",
                    None,
                    None,
                    "2026-07-01T12:00:00+00:00",
                    "2026-07-02T12:00:00+00:00",
                    None,
                    "race",
                    None,
                    None,
                    None,
                    "cycling",
                    "road",
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                ),
            ],
        )
        await db.execute(
            "INSERT INTO plans (id, title, description, created_at, updated_at, "
            "status, version, structure_version, audited, current_revision) VALUES "
            "(21, 'UTMB build', 'Base block', '2026-07-01T00:00:00+00:00', "
            "'2026-07-02T00:00:00+00:00', 'active', 1, 2, 1, 1)"
        )
        await db.executemany(
            "INSERT INTO plan_goal_links (plan_id, goal_id) VALUES (?, ?)",
            [(21, 11), (21, 12)],
        )
        await db.execute(
            "INSERT INTO plan_blocks (id, plan_id, title, phase, purpose, start_date, "
            "end_date, position, created_at, updated_at) VALUES "
            "(31, 21, 'Base block', 'base', 'aerobic', '2026-07-06', '2026-08-02', "
            "0, '2026-07-01T00:00:00+00:00', '2026-07-02T00:00:00+00:00')"
        )
        await db.executemany(
            "INSERT INTO plan_weeks (id, plan_id, week_start, outline, position, "
            "block_id, purpose, recovery_week) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (41, 21, "2026-07-06", "Base week", 0, 31, "base", 0),
                (42, 21, "2026-07-13", "Build week", 1, 31, "build", 1),
            ],
        )
        await db.executemany(
            "INSERT INTO plan_targets (id, week_id, kind, distance_m, duration_s, "
            "ascent_m, description, metric, unit, min_value, max_value, target_value, "
            "position) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    51,
                    41,
                    "long_run",
                    25000.0,
                    None,
                    300.0,
                    "Trail long run",
                    None,
                    None,
                    None,
                    None,
                    None,
                    0,
                ),
                (
                    52,
                    42,
                    None,
                    None,
                    None,
                    None,
                    "Weekly volume",
                    "run_distance",
                    "m",
                    40000.0,
                    50000.0,
                    None,
                    0,
                ),
            ],
        )
        await db.executemany(
            "INSERT INTO planned_workouts (id, week_id, scheduled_date, sport, "
            "workout_type, purpose, description, priority, flexible, status, "
            "distance_min_m, distance_max_m, duration_min_s, duration_max_s, "
            "ascent_min_m, ascent_max_m, intensity_method, intensity_scale, "
            "intensity_unit, intensity_min, intensity_max, position, created_at, "
            "updated_at, activity_source, external_activity_id, link_method, "
            "linked_at, completion_method) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
            "?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    61,
                    41,
                    "2026-07-08",
                    "running",
                    "long",
                    "endurance",
                    "Long trail run",
                    "high",
                    0,
                    "completed",
                    24000.0,
                    26000.0,
                    7200,
                    9000,
                    250.0,
                    350.0,
                    "heart_rate_zone",
                    "Z2",
                    "bpm",
                    130.0,
                    145.0,
                    0,
                    "2026-07-01T00:00:00+00:00",
                    "2026-07-08T08:00:00+00:00",
                    "intervals",
                    "act-1",
                    "manual",
                    "2026-07-08T08:00:00+00:00",
                    "linked_activity",
                ),
                (
                    62,
                    42,
                    "2026-07-15",
                    "running",
                    "easy",
                    "recovery",
                    "Easy run",
                    "normal",
                    0,
                    "planned",
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    0,
                    "2026-07-01T00:00:00+00:00",
                    "2026-07-01T00:00:00+00:00",
                    None,
                    None,
                    None,
                    None,
                    None,
                ),
            ],
        )
        await db.execute(
            "INSERT INTO plan_revisions (id, plan_id, revision, base_version, version, "
            "reason, actor, source, created_at, idempotency_key, request_fingerprint, "
            "snapshot_json, diff_json, warnings_json) VALUES "
            "(71, 21, 1, 0, 1, 'Initial v2 plan', 'coach', 'manual', "
            "'2026-07-02T00:00:00+00:00', 'rev-key-1', 'rev-fingerprint-1', "
            "'{\"plan\":21}', '{\"weeks\":[]}', '[]')"
        )
        await db.executemany(
            "INSERT INTO activity_feedback (id, activity_source, external_activity_id, "
            "planned_workout_id, is_untracked, session_rpe, perceived_difficulty, "
            "enjoyment, discomfort_notes, notes, created_at, updated_at) VALUES "
            "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    81,
                    "intervals",
                    "act-1",
                    61,
                    0,
                    7,
                    4,
                    5,
                    "left calf tight",
                    "felt strong",
                    "2026-07-08T20:00:00+00:00",
                    "2026-07-08T20:00:00+00:00",
                ),
                (
                    82,
                    None,
                    None,
                    62,
                    1,
                    5,
                    None,
                    None,
                    None,
                    "untracked easy run",
                    "2026-07-15T20:00:00+00:00",
                    "2026-07-15T20:00:00+00:00",
                ),
            ],
        )
        await db.execute(
            "INSERT INTO activity_feedback_idempotency (idempotency_key, "
            "request_fingerprint, feedback_id, created_at) VALUES "
            "('fb-key-1', 'fb-fingerprint-1', 81, '2026-07-08T20:00:00+00:00')"
        )
        await db.execute(
            "INSERT INTO subjective_feelings (id, timestamp, energy, sleep_quality, "
            "soreness, stress, motivation, note, created_at, updated_at) VALUES "
            "(91, '2026-07-08T20:00:00+00:00', 4, 4, 2, 2, 5, 'good day', "
            "'2026-07-08T20:00:00+00:00', '2026-07-08T20:00:00+00:00')"
        )
        await db.execute(
            "INSERT INTO subjective_feeling_idempotency (idempotency_key, "
            "request_fingerprint, feeling_id, created_at) VALUES "
            "('feel-key-1', 'feel-fingerprint-1', 91, '2026-07-08T20:00:00+00:00')"
        )
        await db.execute("PRAGMA user_version = 11")
        await db.commit()


async def _make_populated_v2(path: Path) -> None:
    """Build a small populated v2 database with measurable race goals."""
    async with aiosqlite.connect(path) as db:
        await db.execute("PRAGMA foreign_keys = ON")
        await apply_initial_schema(db)
        await apply_v2_schema(db)
        await db.executemany(
            "INSERT INTO goals (id, event, target_date, distance_m, ascent_m, status, "
            "gpx_xml, route_geojson, created_at, updated_at, deleted_at) VALUES "
            "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    1,
                    "Legacy measured",
                    "2026-09-01",
                    42195.0,
                    450.0,
                    "active",
                    "<gpx/>",
                    '{"type":"LineString"}',
                    "2026-01-01T00:00:00+00:00",
                    "2026-01-01T00:00:00+00:00",
                    None,
                ),
                (
                    2,
                    "Legacy distance only",
                    "2026-10-01",
                    5000.0,
                    None,
                    "active",
                    None,
                    None,
                    "2026-01-01T00:00:00+00:00",
                    "2026-01-01T00:00:00+00:00",
                    None,
                ),
                (
                    3,
                    "Legacy no measurements",
                    "2026-11-01",
                    None,
                    None,
                    "active",
                    None,
                    None,
                    "2026-01-01T00:00:00+00:00",
                    "2026-01-01T00:00:00+00:00",
                    None,
                ),
            ],
        )
        await db.execute(
            "INSERT INTO plans (id, title, description, created_at, updated_at) "
            "VALUES (1, 'Legacy plan', NULL, '2026-01-01T00:00:00+00:00', "
            "'2026-01-01T00:00:00+00:00')"
        )
        await db.execute("INSERT INTO plan_goal_links (plan_id, goal_id) VALUES (1, 1)")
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


def _goal_rows(path: Path, columns: str) -> list[dict[str, Any]]:
    return _rows(path, f"SELECT {columns} FROM goals ORDER BY id")


def _snapshot(path: Path) -> dict[str, Any]:
    """Stable row-level snapshot that survives the v12-v14 column additions."""
    snapshot: dict[str, Any] = {
        table: _rows(path, f"SELECT * FROM {table} ORDER BY rowid") for table in _V11_FULL_TABLES
    }
    from pacebase.domain.measurements import ACTIVITY_METRICS, WELLNESS_METRICS

    for table, columns in (
        ("activities", (*ACTIVITY_METRICS, "provider_type", "parent_external_id")),
        ("daily_wellness", WELLNESS_METRICS),
    ):
        for row in snapshot[table]:
            for name in columns:
                if name in row:
                    assert row.pop(name) is None
    snapshot["goals"] = _goal_rows(path, _GOAL_V11_COLUMNS)
    return snapshot


def _user_version(path: Path) -> int:
    return int(_rows(path, "PRAGMA user_version")[0]["user_version"])


def _tables(path: Path) -> set[str]:
    return {row["name"] for row in _rows(path, "SELECT name FROM sqlite_master WHERE type='table'")}


def _assert_integrity(path: Path) -> None:
    with _sqlite(path) as connection:
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []


def _assert_race_result_foreign_keys(path: Path) -> None:
    """Check the new v12/v14 race tables keep their declared references."""
    with _sqlite(path) as connection:
        connection.execute("PRAGMA foreign_keys = ON")
        assert {
            row["table"] for row in connection.execute("PRAGMA foreign_key_list(race_results)")
        } == {"goals"}
        assert {
            row["table"]
            for row in connection.execute("PRAGMA foreign_key_list(race_result_idempotency)")
        } == {"race_results"}

        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO race_results (goal_id, completion_status, source, "
                "recorded_at, is_primary, created_at, updated_at) VALUES "
                "(999999, 'finished', 'manual', '2026-07-09T00:00:00+00:00', "
                "0, '2026-07-09T00:00:00+00:00', '2026-07-09T00:00:00+00:00')"
            )
        connection.rollback()

        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO race_result_idempotency (idempotency_key, "
                "request_fingerprint, race_result_id, created_at) VALUES "
                "('orphan-key', 'orphan-fingerprint', 999999, "
                "'2026-07-09T00:00:00+00:00')"
            )
        connection.rollback()


def _backup(source: Path, destination: Path) -> None:
    """Take a consistent snapshot with the SQLite backup API (WAL-safe)."""
    with _sqlite(source) as source_connection, _sqlite(destination) as destination_connection:
        source_connection.backup(destination_connection)


async def _upgrade(path: Path) -> None:
    async with aiosqlite.connect(path) as db:
        await db.execute("PRAGMA foreign_keys = ON")
        await run_migrations(db)


@pytest.mark.asyncio
async def test_populated_v11_upgrades_to_v14_preserving_every_authored_row(
    db_path: Path,
) -> None:
    await _make_populated_v11(db_path)
    before = _snapshot(db_path)
    assert _user_version(db_path) == 11
    assert len(before["plan_revisions"]) == 1
    assert len(before["activity_feedback"]) == 2
    assert len(before["planned_workouts"]) == 2
    assert before["planned_workouts"][0]["external_activity_id"] == "act-1"

    await _upgrade(db_path)

    assert _user_version(db_path) == SCHEMA_VERSION
    _assert_integrity(db_path)
    _assert_race_result_foreign_keys(db_path)
    # Exact row-level preservation: goals keep their legacy/effective columns and
    # every table not altered after v11 matches column-for-column.
    assert _snapshot(db_path) == before

    goals = _rows(
        db_path,
        "SELECT id, distance_m, ascent_m, official_distance_m, official_ascent_m, "
        "distance_source, ascent_source FROM goals ORDER BY id",
    )
    assert goals == [
        {
            "id": 11,
            "distance_m": 35000.0,
            "ascent_m": 1200.0,
            "official_distance_m": None,
            "official_ascent_m": None,
            "distance_source": "legacy_unknown",
            "ascent_source": "legacy_unknown",
        },
        {
            "id": 12,
            "distance_m": 21097.5,
            "ascent_m": None,
            "official_distance_m": None,
            "official_ascent_m": None,
            "distance_source": "legacy_unknown",
            "ascent_source": None,
        },
        {
            "id": 13,
            "distance_m": None,
            "ascent_m": None,
            "official_distance_m": None,
            "official_ascent_m": None,
            "distance_source": None,
            "ascent_source": None,
        },
    ]
    assert _LATER_TABLES <= _tables(db_path)
    assert _rows(db_path, "SELECT * FROM race_results") == []
    assert _rows(db_path, "SELECT * FROM race_result_idempotency") == []

    # The real v14 chain finishes with the live-row partial index. This is the
    # post-upgrade state; the non-atomic intermediate state described in the
    # module docstring is intentionally not asserted.
    index_rows = _rows(
        db_path,
        "SELECT sql FROM sqlite_master WHERE type = 'index' AND name = 'idx_race_results_activity'",
    )
    assert len(index_rows) == 1
    assert "invalidated_at IS NULL" in str(index_rows[0]["sql"])

    # The migrated rows remain readable through the production repository API.
    async with aiosqlite.connect(db_path) as db:
        repository = SQLiteRepository(db)
        goal = await repository.get_goal(11)
        revisions = await repository.list_plan_revisions(21)
        feedback = await repository.get_activity_feedback(81)
        workout = await repository.get_planned_workout(61)

    assert goal is not None
    assert (goal.distance_m, goal.ascent_m) == (35000.0, 1200.0)
    assert goal.official_distance_m is None
    assert goal.official_ascent_m is None
    assert goal.distance_source == "legacy_unknown"
    assert goal.ascent_source == "legacy_unknown"
    assert [revision.idempotency_key for revision in revisions] == ["rev-key-1"]
    assert feedback is not None
    assert feedback.feedback.planned_workout_id == 61
    assert feedback.planned_workout_found is True
    assert workout is not None
    assert workout.activity_source == "intervals"
    assert workout.external_activity_id == "act-1"


@pytest.mark.asyncio
async def test_populated_v11_backup_restores_and_reupgrades_without_loss(
    db_path: Path,
    tmp_path: Path,
) -> None:
    await _make_populated_v11(db_path)

    # Keep the writer open so the newest feedback row lives in the WAL when the
    # backup API snapshots the database; a naive file copy could miss it.
    async with aiosqlite.connect(db_path) as live:
        await live.execute("PRAGMA journal_mode = WAL")
        mode = await (await live.execute("PRAGMA journal_mode")).fetchone()
        assert mode is not None and mode[0] == "wal"
        # Keep the committed row in the WAL while it is open. Without this a
        # checkpoint can move it into the main file and the backup would still
        # pass even though the WAL path was never exercised.
        await live.execute("PRAGMA wal_autocheckpoint = 0")
        autocheckpoint = await (await live.execute("PRAGMA wal_autocheckpoint")).fetchone()
        assert autocheckpoint is not None and int(autocheckpoint[0]) == 0
        await live.execute(
            "INSERT INTO activity_feedback (id, activity_source, external_activity_id, "
            "planned_workout_id, is_untracked, session_rpe, notes, created_at, "
            "updated_at) VALUES (83, 'intervals', 'act-2', 62, 0, 6, "
            "'post-WAL feedback', '2026-07-15T21:00:00+00:00', "
            "'2026-07-15T21:00:00+00:00')"
        )
        await live.commit()

        wal_path = db_path.with_name(db_path.name + "-wal")
        assert wal_path.exists()
        # A WAL header alone is 32 bytes; anything larger proves frames exist.
        assert wal_path.stat().st_size > 32

        before = _snapshot(db_path)
        assert len(before["activity_feedback"]) == 3
        assert _user_version(db_path) == 11

        backup_path = tmp_path / "pre-upgrade-v11.db"
        _backup(db_path, backup_path)
        assert _user_version(backup_path) == 11
        assert _snapshot(backup_path) == before
        _assert_integrity(backup_path)

    await _upgrade(db_path)
    assert _user_version(db_path) == SCHEMA_VERSION
    assert _snapshot(db_path) == before
    _assert_integrity(db_path)

    # Restore the snapshot as an isolated rollback copy, prove it is still a
    # complete v11 database, then prove it also upgrades cleanly.
    restored_path = tmp_path / "restored-v11.db"
    shutil.copy2(backup_path, restored_path)
    assert _user_version(restored_path) == 11
    assert _snapshot(restored_path) == before
    assert _LATER_TABLES.isdisjoint(_tables(restored_path))
    _assert_integrity(restored_path)

    await _upgrade(restored_path)
    assert _user_version(restored_path) == SCHEMA_VERSION
    assert _snapshot(restored_path) == before
    assert _rows(restored_path, "SELECT * FROM race_results") == []
    _assert_integrity(restored_path)


@pytest.mark.asyncio
async def test_populated_v2_goals_gain_conservative_provenance_without_rewrites(
    db_path: Path,
) -> None:
    await _make_populated_v2(db_path)
    goals_before = _goal_rows(db_path, _GOAL_V2_COLUMNS)
    plan_before = _rows(
        db_path,
        "SELECT id, title, description, created_at, updated_at FROM plans ORDER BY id",
    )
    links_before = _rows(
        db_path,
        "SELECT plan_id, goal_id FROM plan_goal_links ORDER BY plan_id, goal_id",
    )
    assert _user_version(db_path) == 2

    await _upgrade(db_path)

    assert _user_version(db_path) == SCHEMA_VERSION
    _assert_integrity(db_path)
    assert _goal_rows(db_path, _GOAL_V2_COLUMNS) == goals_before
    assert (
        _rows(
            db_path,
            "SELECT id, title, description, created_at, updated_at FROM plans ORDER BY id",
        )
        == plan_before
    )
    assert (
        _rows(
            db_path,
            "SELECT plan_id, goal_id FROM plan_goal_links ORDER BY plan_id, goal_id",
        )
        == links_before
    )

    goals = _rows(
        db_path,
        "SELECT id, distance_m, ascent_m, official_distance_m, official_ascent_m, "
        "distance_source, ascent_source FROM goals ORDER BY id",
    )
    assert goals == [
        {
            "id": 1,
            "distance_m": 42195.0,
            "ascent_m": 450.0,
            "official_distance_m": None,
            "official_ascent_m": None,
            "distance_source": "legacy_unknown",
            "ascent_source": "legacy_unknown",
        },
        {
            "id": 2,
            "distance_m": 5000.0,
            "ascent_m": None,
            "official_distance_m": None,
            "official_ascent_m": None,
            "distance_source": "legacy_unknown",
            "ascent_source": None,
        },
        {
            "id": 3,
            "distance_m": None,
            "ascent_m": None,
            "official_distance_m": None,
            "official_ascent_m": None,
            "distance_source": None,
            "ascent_source": None,
        },
    ]
    assert _LATER_TABLES <= _tables(db_path)
    assert _rows(db_path, "SELECT * FROM race_results") == []
    assert _rows(db_path, "SELECT * FROM plan_revisions") == []
    assert _rows(db_path, "SELECT * FROM activity_feedback") == []
