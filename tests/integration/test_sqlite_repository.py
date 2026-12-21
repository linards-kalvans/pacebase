"""Integration tests for SQLite repository (Task 3).

Covers:
- Migration creates six tables and required indexes
- Raw payloads are append-only (immutable)
- Projection upsert is unique by (source, external_id)
- Newer source_updated_at replaces projection
- Rerun creates no duplicate projection row
- Transaction rollback preserves prior cursor (genuine FK failure)
- Activity streams stored for runs
- Cursor advances only after successful page persistence
- Wellness UNIQUE(date) constraint
"""

import sqlite3
from datetime import UTC, date, datetime

import aiosqlite
import pytest

from pacebase.adapters.sqlite.database import run_migrations  # type: ignore[import-untyped]
from pacebase.adapters.sqlite.repositories import SQLiteRepository  # type: ignore[import-untyped]
from pacebase.domain.entities import (  # type: ignore[import-untyped]
    Activity,
    DailyWellness,
    RawPayload,
    RunStreams,
    SyncCursor,
)

# ---------------------------------------------------------------------------
# Migration — asserted via sqlite_master through test-owned connection
# ---------------------------------------------------------------------------

EXPECTED_TABLES = {
    "activities",
    "activity_streams",
    "daily_wellness",
    "raw_payloads",
    "sync_runs",
    "sync_cursors",
}

EXPECTED_INDEXES = {
    "idx_activities_start_time",
    "idx_activities_type",
    "idx_activity_streams_activity",
    "idx_activity_streams_type",
    "idx_wellness_date",
    "idx_raw_payload_lookup",
}


@pytest.mark.asyncio
async def test_migration_creates_all_tables(db_path) -> None:
    """Initial migration creates exactly the six schema tables."""
    async with aiosqlite.connect(db_path) as db:
        await run_migrations(db)
        cursor = await db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
        rows = await cursor.fetchall()
    tables = {r[0] for r in rows}
    assert EXPECTED_TABLES.issubset(tables)


@pytest.mark.asyncio
async def test_migration_creates_all_indexes(db_path) -> None:
    """Initial migration creates the required performance indexes."""
    async with aiosqlite.connect(db_path) as db:
        await run_migrations(db)
        cursor = await db.execute("SELECT name FROM sqlite_master WHERE type='index' ORDER BY name")
        rows = await cursor.fetchall()
    indexes = {r[0] for r in rows}
    for idx in EXPECTED_INDEXES:
        assert idx in indexes, f"Index {idx} not found in {indexes}"


@pytest.mark.asyncio
async def test_migration_is_idempotent(db_path) -> None:
    """Running migration on already-migrated database does not fail."""
    # Migrate once
    async with aiosqlite.connect(db_path) as db:
        await run_migrations(db)
    # Open a second connection and migrate again — must not raise
    async with aiosqlite.connect(db_path) as db:
        await run_migrations(db)


# ---------------------------------------------------------------------------
# Activity upsert: uniqueness and revision
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_upsert_creates_activity(migrated_db: SQLiteRepository) -> None:
    """First persist creates a single activity row."""
    activity = Activity(
        source="intervals",
        external_id="i1",
        activity_type="run",
        start_time=datetime(2026, 8, 11, 6, 0, 0, tzinfo=UTC),
        source_updated_at=None,
        duration=3600,
        distance=10000.0,
    )
    raw = RawPayload(
        source="intervals",
        entity_type="activity",
        entity_external_id="i1",
        fetch_time=datetime(2026, 8, 11, 12, 0, 0, tzinfo=UTC),
        payload_json='{"id":"i1"}',
        request_path="/athlete/0/activities",
        request_cursor=None,
    )
    await migrated_db.persist_page(
        raw_payloads=[raw], activities=[activity], wellness=[], streams={}, cursor=None
    )
    assert await migrated_db.activity_count() == 1
    assert await migrated_db.raw_payload_count("activity", "i1") == 1


@pytest.mark.asyncio
async def test_upsert_revision_no_duplicate_projection(migrated_db: SQLiteRepository) -> None:
    """Re-persisting same (source, external_id) creates no duplicate activity row."""

    def make(dist):
        return Activity(
            source="intervals",
            external_id="i1",
            activity_type="run",
            start_time=datetime(2026, 8, 11, 6, 0, 0, tzinfo=UTC),
            source_updated_at=datetime(2026, 8, 11, 14, 0, 0, tzinfo=UTC),
            duration=3600,
            distance=dist,
        )

    raw = RawPayload(
        source="intervals",
        entity_type="activity",
        entity_external_id="i1",
        fetch_time=datetime(2026, 8, 11, 12, 0, 0, tzinfo=UTC),
        payload_json='{"id":"i1"}',
        request_path="/",
        request_cursor=None,
    )

    await migrated_db.persist_page(
        raw_payloads=[raw], activities=[make(10000.0)], wellness=[], streams={}, cursor=None
    )
    await migrated_db.persist_page(
        raw_payloads=[raw], activities=[make(10500.0)], wellness=[], streams={}, cursor=None
    )

    assert await migrated_db.activity_count() == 1
    assert await migrated_db.raw_payload_count("activity", "i1") == 2
    stored = await migrated_db.get_activity("i1")
    assert stored.distance == 10500.0


# ---------------------------------------------------------------------------
# Raw payload immutability
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_raw_payloads_are_append_only(migrated_db: SQLiteRepository) -> None:
    """Raw payload rows must be immutable — every fetch appends a new row."""
    raw = RawPayload(
        source="intervals",
        entity_type="activity",
        entity_external_id="i1",
        fetch_time=datetime(2026, 8, 11, 12, 0, 0, tzinfo=UTC),
        payload_json='{"id":"i1","v":1}',
        request_path="/",
        request_cursor=None,
    )
    raw2 = RawPayload(
        source="intervals",
        entity_type="activity",
        entity_external_id="i1",
        fetch_time=datetime(2026, 8, 12, 12, 0, 0, tzinfo=UTC),
        payload_json='{"id":"i1","v":2}',
        request_path="/",
        request_cursor="page-2",
    )
    await migrated_db.persist_page(
        raw_payloads=[raw], activities=[], wellness=[], streams={}, cursor=None
    )
    await migrated_db.persist_page(
        raw_payloads=[raw2], activities=[], wellness=[], streams={}, cursor=None
    )
    assert await migrated_db.raw_payload_count("activity", "i1") == 2


# ---------------------------------------------------------------------------
# Wellness upsert
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_wellness_upsert_unique_by_date(migrated_db: SQLiteRepository) -> None:
    """Wellness upsert is unique by date — second write updates, not inserts."""
    w1 = DailyWellness(
        date=date(2026, 8, 11),
        source_updated_at=None,
        hrv=78,
        resting_hr=52,
    )
    w2 = DailyWellness(
        date=date(2026, 8, 11),
        source_updated_at=None,
        hrv=80,
        resting_hr=50,
    )
    await migrated_db.persist_page(
        raw_payloads=[], activities=[], wellness=[w1], streams={}, cursor=None
    )
    await migrated_db.persist_page(
        raw_payloads=[], activities=[], wellness=[w2], streams={}, cursor=None
    )
    count = await migrated_db.wellness_count()  # type: ignore[attr-defined]
    assert count == 1


@pytest.mark.asyncio
async def test_wellness_preserves_null_measurements(migrated_db: SQLiteRepository) -> None:
    """Wellness with None measurements must be stored as NULL in db."""
    w = DailyWellness(
        date=date(2026, 8, 11),
        source_updated_at=None,
        hrv=None,
        resting_hr=None,
    )
    await migrated_db.persist_page(
        raw_payloads=[], activities=[], wellness=[w], streams={}, cursor=None
    )
    stored = await migrated_db.get_wellness(date(2026, 8, 11))  # type: ignore[attr-defined]
    assert stored.hrv is None
    assert stored.resting_hr is None


@pytest.mark.asyncio
async def test_wellness_upsert_preserves_existing_hrv_type_on_null(
    migrated_db: SQLiteRepository,
) -> None:
    """Incoming NULL provenance must not erase a stored HRV measurement type."""
    original = DailyWellness(
        date=date(2026, 8, 11),
        source_updated_at=None,
        hrv=60,
        hrv_type="sdnn",
    )
    incoming = DailyWellness(
        date=date(2026, 8, 11),
        source_updated_at=None,
        hrv=70,
        hrv_type=None,
    )
    await migrated_db.persist_page(
        raw_payloads=[], activities=[], wellness=[original], streams={}, cursor=None
    )
    await migrated_db.persist_page(
        raw_payloads=[], activities=[], wellness=[incoming], streams={}, cursor=None
    )

    stored = await migrated_db.get_wellness(date(2026, 8, 11))  # type: ignore[attr-defined]
    assert stored.hrv == 70
    assert stored.hrv_type == "sdnn"


@pytest.mark.asyncio
async def test_wellness_upsert_incoming_hrv_type_wins(
    migrated_db: SQLiteRepository,
) -> None:
    """Incoming non-NULL provenance replaces the stored measurement type."""
    original = DailyWellness(
        date=date(2026, 8, 11),
        source_updated_at=None,
        hrv=70,
        hrv_type=None,
    )
    incoming = DailyWellness(
        date=date(2026, 8, 11),
        source_updated_at=None,
        hrv=72,
        hrv_type="rmssd",
    )
    await migrated_db.persist_page(
        raw_payloads=[], activities=[], wellness=[original], streams={}, cursor=None
    )
    await migrated_db.persist_page(
        raw_payloads=[], activities=[], wellness=[incoming], streams={}, cursor=None
    )

    stored = await migrated_db.get_wellness(date(2026, 8, 11))  # type: ignore[attr-defined]
    assert stored.hrv == 72
    assert stored.hrv_type == "rmssd"


# ---------------------------------------------------------------------------
# Transaction rollback — genuine FK failure via streams to absent activity
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_transaction_rollback_leaves_cursor_unchanged(
    migrated_db: SQLiteRepository,
) -> None:
    """A failed persist_page must rollback and never advance the cursor.

    Trigger a genuine FK violation: provide streams keyed to an
    external_id that is absent from both the page activities list
    and the database. The activity_streams insert will fail because
    the parent activity row does not exist.
    """
    await migrated_db.set_cursor("activities", "before")  # type: ignore[attr-defined]

    # Streams keyed to "ghost-999" — no activity with that external_id
    # exists in this page or the database → FK violation on activity_streams.
    ghost_streams = {
        "ghost-999": [
            {"type": "hr", "timestamp": datetime(2026, 8, 11, 6, 0, 0, tzinfo=UTC), "value": 140.0},
        ],
    }

    with pytest.raises(sqlite3.IntegrityError):
        await migrated_db.persist_page(
            raw_payloads=[],
            activities=[],
            wellness=[],
            streams=ghost_streams,
            cursor=None,
        )

    cursor = await migrated_db.get_cursor("activities")  # type: ignore[attr-defined]
    assert cursor.last_cursor_value == "before"  # type: ignore[union-attr]


# ---------------------------------------------------------------------------
# Cursor safety
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cursor_advances_only_on_successful_page_persist(
    migrated_db: SQLiteRepository,
) -> None:
    """Cursor advances only after successful persist_page."""
    await migrated_db.set_cursor("activities", "old-cursor")  # type: ignore[attr-defined]

    await migrated_db.persist_page(
        raw_payloads=[],
        activities=[],
        wellness=[],
        streams={},
        cursor=SyncCursor(
            dataset="activities",
            last_cursor_value="new-cursor",
            last_synced_at=datetime(2026, 8, 11, 12, 0, 0, tzinfo=UTC),
        ),
    )
    cursor = await migrated_db.get_cursor("activities")  # type: ignore[attr-defined]
    assert cursor.last_cursor_value == "new-cursor"  # type: ignore[union-attr]


# ---------------------------------------------------------------------------
# Activity streams
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_activity_streams_stored_for_runs(migrated_db: SQLiteRepository) -> None:
    """Activity stream records (hr, pace) are stored and retrievable."""
    activity = Activity(
        source="intervals",
        external_id="r1",
        activity_type="run",
        start_time=datetime(2026, 8, 11, 6, 0, 0, tzinfo=UTC),
        source_updated_at=None,
    )
    raw = RawPayload(
        source="intervals",
        entity_type="activity",
        entity_external_id="r1",
        fetch_time=datetime(2026, 8, 11, 12, 0, 0, tzinfo=UTC),
        payload_json='{"id":"r1"}',
        request_path="/",
        request_cursor=None,
    )
    streams = {
        "r1": [
            {"type": "hr", "timestamp": datetime(2026, 8, 11, 6, 0, 0, tzinfo=UTC), "value": 140.0},
            {"type": "hr", "timestamp": datetime(2026, 8, 11, 6, 0, 1, tzinfo=UTC), "value": 145.0},
            {
                "type": "pace",
                "timestamp": datetime(2026, 8, 11, 6, 0, 0, tzinfo=UTC),
                "value": 300.0,
            },
        ],
    }
    await migrated_db.persist_page(
        raw_payloads=[raw], activities=[activity], wellness=[], streams=streams, cursor=None
    )
    stored = await migrated_db.get_activity("r1")
    assert stored is not None
    stream_count = await migrated_db.stream_count(stored.id)  # type: ignore[attr-defined]
    assert stream_count == 3


@pytest.mark.asyncio
async def test_ride_activity_streams_not_stored(migrated_db: SQLiteRepository) -> None:
    """Only running activities retain HR/pace streams. Ride streams are dropped.

    Persist a ride Activity with an hr stream mapping, then assert the
    stored stream count is zero — the repository must silently skip
    streams for non-run activity types.
    """
    ride = Activity(
        source="intervals",
        external_id="b1",
        activity_type="ride",
        start_time=datetime(2026, 8, 11, 8, 0, 0, tzinfo=UTC),
        source_updated_at=None,
        duration=5400,
        distance=40000.0,
    )
    raw = RawPayload(
        source="intervals",
        entity_type="activity",
        entity_external_id="b1",
        fetch_time=datetime(2026, 8, 11, 12, 0, 0, tzinfo=UTC),
        payload_json='{"id":"b1"}',
        request_path="/",
        request_cursor=None,
    )
    # Provide streams keyed to the ride's external_id
    streams = {
        "b1": [
            {"type": "hr", "timestamp": datetime(2026, 8, 11, 8, 0, 0, tzinfo=UTC), "value": 140.0},
        ],
    }
    await migrated_db.persist_page(
        raw_payloads=[raw], activities=[ride], wellness=[], streams=streams, cursor=None
    )
    stored = await migrated_db.get_activity("b1")
    assert stored is not None
    assert stored.activity_type == "ride"
    stream_count = await migrated_db.stream_count(stored.id)  # type: ignore[attr-defined]
    assert stream_count == 0


@pytest.mark.asyncio
async def test_unknown_stream_activity_rollback_preserves_existing_data(
    migrated_db: SQLiteRepository,
) -> None:
    """FK failure from unknown stream activity must not DELETE existing rows.

    Persist a valid activity first. Then attempt persist_page with streams
    keyed to an unknown external_id (no matching activity). The FK violation
    must roll back, leaving the original activity untouched — proving no
    stray DELETE-side-effect on activity_id -1 or similar.
    """
    activity = Activity(
        source="intervals",
        external_id="survivor",
        activity_type="run",
        start_time=datetime(2026, 8, 11, 6, 0, 0, tzinfo=UTC),
        source_updated_at=None,
        duration=3600,
        distance=10000.0,
    )
    raw = RawPayload(
        source="intervals",
        entity_type="activity",
        entity_external_id="survivor",
        fetch_time=datetime(2026, 8, 11, 12, 0, 0, tzinfo=UTC),
        payload_json='{"id":"survivor"}',
        request_path="/",
        request_cursor=None,
    )
    await migrated_db.persist_page(
        raw_payloads=[raw], activities=[activity], wellness=[], streams={}, cursor=None
    )
    assert await migrated_db.activity_count() == 1

    ghost_streams = {
        "ghost-999": [
            {"type": "hr", "timestamp": datetime(2026, 8, 11, 6, 0, 0, tzinfo=UTC), "value": 140.0},
        ],
    }
    with pytest.raises(sqlite3.IntegrityError):
        await migrated_db.persist_page(
            raw_payloads=[],
            activities=[],
            wellness=[],
            streams=ghost_streams,
            cursor=None,
        )

    # Survivor must still be present — no DELETE was issued during rollback
    assert await migrated_db.activity_count() == 1
    survivor = await migrated_db.get_activity("survivor")
    assert survivor is not None
    assert survivor.external_id == "survivor"


# ---------------------------------------------------------------------------
# SyncRun lifecycle
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_start_sync_run_creates_started_record(migrated_db: SQLiteRepository) -> None:
    """start_sync_run creates a SyncRun with status='started'."""
    run = await migrated_db.start_sync_run()  # type: ignore[attr-defined]
    assert run.status == "started"


@pytest.mark.asyncio
async def test_finish_sync_run_updates_status(migrated_db: SQLiteRepository) -> None:
    """finish_sync_run transitions the run to a final status."""
    run = await migrated_db.start_sync_run()  # type: ignore[attr-defined]
    await migrated_db.finish_sync_run(run.id, "succeeded")  # type: ignore[attr-defined]
    run_after = await migrated_db.get_sync_run(run.id)  # type: ignore[attr-defined]
    assert run_after.status == "succeeded"  # type: ignore[union-attr]


# ---------------------------------------------------------------------------
# Trailrun stream retention
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_trailrun_activity_streams_stored(migrated_db: SQLiteRepository) -> None:
    """Trailrun activities retain HR/pace streams just like road runs."""
    trailrun = Activity(
        source="intervals",
        external_id="t1",
        activity_type="trailrun",
        start_time=datetime(2026, 8, 11, 6, 0, 0, tzinfo=UTC),
        source_updated_at=None,
        duration=3600,
        distance=12000.0,
    )
    raw = RawPayload(
        source="intervals",
        entity_type="activity",
        entity_external_id="t1",
        fetch_time=datetime(2026, 8, 11, 12, 0, 0, tzinfo=UTC),
        payload_json='{"id":"t1"}',
        request_path="/",
        request_cursor=None,
    )
    streams = {
        "t1": [
            {"type": "hr", "timestamp": datetime(2026, 8, 11, 6, 0, 0, tzinfo=UTC), "value": 140.0},
            {
                "type": "pace",
                "timestamp": datetime(2026, 8, 11, 6, 0, 0, tzinfo=UTC),
                "value": 300.0,
            },
        ],
    }
    await migrated_db.persist_page(
        raw_payloads=[raw], activities=[trailrun], wellness=[], streams=streams, cursor=None
    )
    stored = await migrated_db.get_activity("t1")
    assert stored is not None
    assert stored.activity_type == "trailrun"
    stream_count = await migrated_db.stream_count(stored.id)  # type: ignore[attr-defined]
    assert stream_count == 2


# ---------------------------------------------------------------------------
# RunStreams input for non-running page activity
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ride_activity_runstreams_input_silently_skipped(
    migrated_db: SQLiteRepository,
) -> None:
    """persist_page receiving a RunStreams value for a ride activity skips silently.

    Page activity is a ride (non-running). Streams input is a RunStreams
    value (not a sequence). The repository must persist the ride, skip the
    stream input, leave stream count zero, and not roll back the page.
    """
    ride = Activity(
        source="intervals",
        external_id="b1",
        activity_type="ride",
        start_time=datetime(2026, 8, 11, 8, 0, 0, tzinfo=UTC),
        source_updated_at=None,
        duration=5400,
        distance=40000.0,
    )
    raw = RawPayload(
        source="intervals",
        entity_type="activity",
        entity_external_id="b1",
        fetch_time=datetime(2026, 8, 11, 12, 0, 0, tzinfo=UTC),
        payload_json='{"id":"b1"}',
        request_path="/",
        request_cursor=None,
    )
    stream_input = RunStreams(
        hr=[(datetime(2026, 8, 11, 8, 0, 0, tzinfo=UTC), 140.0)],
        pace=[(datetime(2026, 8, 11, 8, 0, 0, tzinfo=UTC), 300.0)],
    )
    await migrated_db.persist_page(
        raw_payloads=[raw],
        activities=[ride],
        wellness=[],
        streams={"b1": stream_input},
        cursor=None,
    )
    stored = await migrated_db.get_activity("b1")
    assert stored is not None
    assert stored.activity_type == "ride"
    stream_count = await migrated_db.stream_count(stored.id)  # type: ignore[attr-defined]
    assert stream_count == 0
