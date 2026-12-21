"""End-to-end integration tests using full fixture data (Task 10).

Covers:
- Bootstrap with full fixture: raw + normalized activity/wellness
- Activity revision: no duplicate, updated values
- Re-run idempotent: same data re-synced = same state
- Failed sync cursor safety: prior cursor unchanged
- Missing wellness records preserved in storage
- Timezone boundary activities mapped correctly
"""

import json
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from pacebase.adapters.sqlite.database import (  # type: ignore[import-untyped]
    open_database,
    run_migrations,
)
from pacebase.adapters.sqlite.repositories import SQLiteRepository  # type: ignore[import-untyped]
from pacebase.application.sync_service import (  # type: ignore[import-untyped]
    SyncService,
)
from pacebase.domain.entities import RunStreams  # type: ignore[import-untyped]
from pacebase.domain.types import Page  # type: ignore[import-untyped]
from tests.integration.conftest import FakeSourceAdapter

FIXTURE_DIR = Path(__file__).parent.parent / "fixtures" / "intervals"


def _load_json(name: str) -> list | dict:
    return json.loads((FIXTURE_DIR / name).read_text())


# ---------------------------------------------------------------------------
# Bootstrap with full fixture
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fixture_bootstrap_stores_all_raw_and_normalized_data(
    tmp_path: Path,
) -> None:
    """Full fixture sync: raw payloads, activities, wellness, streams all persisted."""
    db_path = tmp_path / "test.db"
    async with open_database(db_path) as db:
        await run_migrations(db)
        repo = SQLiteRepository(db)
        source = FakeSourceAdapter()

        # Load fixture activities. Represent the current provider field only:
        # drop the legacy alias and set icu_training_load explicitly so the
        # mapper must read icu_training_load to persist the load.
        activities = _load_json("activities.json")
        activities[0].pop("training_load", None)
        activities[0]["icu_training_load"] = 85.5
        source.activities_pages = [Page(items=activities, next_cursor=None)]
        source.wellness_pages = [Page(items=_load_json("wellness.json"), next_cursor=None)]
        # Streams for the run activity "i1"
        source.streams_map["i1"] = RunStreams(
            hr=[
                (datetime(2026, 8, 11, 6, 0, 0, tzinfo=UTC), 135.0),
                (datetime(2026, 8, 11, 6, 1, 0, tzinfo=UTC), 140.0),
            ],
            pace=[
                (datetime(2026, 8, 11, 6, 0, 0, tzinfo=UTC), 333.33),
                (datetime(2026, 8, 11, 6, 1, 0, tzinfo=UTC), 344.83),
            ],
        )

        service = SyncService(source=source, repository=repo)
        outcome = await service.sync()

        assert outcome.exit_code == 0
        assert outcome.raw_payloads_written >= 3  # activities payloads
        assert outcome.activities_written == 3
        assert outcome.streams_written == 4  # 2 hr + 2 pace
        assert outcome.wellness_written == 3
        assert outcome.item_error_count == 0

        # Verify data in repo
        assert await repo.activity_count() == 3
        assert await repo.wellness_count() == 3  # type: ignore[attr-defined]

        # Verify run activity
        activity = await repo.get_activity("i1")
        assert activity.activity_type == "run"
        assert activity.distance == 10000.0
        assert activity.training_load == 85.5

        # Verify wellness
        w = await repo.get_wellness(date(2026, 8, 11))  # type: ignore[attr-defined]
        assert w.hrv == 78


@pytest.mark.asyncio
async def test_sync_labels_generic_wellness_hrv_from_configuration(
    tmp_path: Path,
) -> None:
    """Configured generic HRV type flows through sync into stored wellness."""
    db_path = tmp_path / "test.db"
    async with open_database(db_path) as db:
        await run_migrations(db)
        repo = SQLiteRepository(db)
        source = FakeSourceAdapter()
        source.wellness_pages = [
            Page(
                items=[
                    {
                        "id": "2026-08-11",
                        "calendar_date": "2026-08-11",
                        "hrv": 78,
                    }
                ],
                next_cursor=None,
            )
        ]

        service = SyncService(source=source, repository=repo, generic_hrv_type="rmssd")
        outcome = await service.sync()

        assert outcome.exit_code == 0
        stored = await repo.get_wellness(date(2026, 8, 11))
        assert stored is not None
        assert stored.hrv == 78
        assert stored.hrv_type == "rmssd"


@pytest.mark.asyncio
async def test_sync_without_generic_hrv_type_keeps_generic_hrv_untyped(
    tmp_path: Path,
) -> None:
    """Unset generic HRV type keeps provider HRV provenance strict."""
    db_path = tmp_path / "test.db"
    async with open_database(db_path) as db:
        await run_migrations(db)
        repo = SQLiteRepository(db)
        source = FakeSourceAdapter()
        source.wellness_pages = [
            Page(
                items=[
                    {
                        "id": "2026-08-11",
                        "calendar_date": "2026-08-11",
                        "hrv": 78,
                    }
                ],
                next_cursor=None,
            )
        ]

        service = SyncService(source=source, repository=repo)
        outcome = await service.sync()

        assert outcome.exit_code == 0
        stored = await repo.get_wellness(date(2026, 8, 11))
        assert stored is not None
        assert stored.hrv == 78
        assert stored.hrv_type is None


# ---------------------------------------------------------------------------
# Revision: revised activity updated, no duplicate
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_revision_produces_no_duplicate(tmp_path: Path) -> None:
    """Re-syncing a revised activity updates the row, no duplicate created."""
    db_path = tmp_path / "test.db"
    async with open_database(db_path) as db:
        await run_migrations(db)
        repo = SQLiteRepository(db)

        # Initial sync with v1
        source_v1 = FakeSourceAdapter()
        source_v1.activities_pages = [
            Page(
                items=[_load_json("activities.json")[0]],  # i1, distance=10000
                next_cursor=None,
            )
        ]
        svc1 = SyncService(source=source_v1, repository=repo)
        await svc1.sync()
        assert await repo.activity_count() == 1

        # Re-sync with v2 (revised)
        source_v2 = FakeSourceAdapter()
        revised_payload = _load_json("revised_activity.json")
        source_v2.activities_pages = [Page(items=[revised_payload], next_cursor=None)]
        svc2 = SyncService(source=source_v2, repository=repo)
        outcome = await svc2.sync()

        assert await repo.activity_count() == 1
        assert outcome.exit_code == 0

        activity = await repo.get_activity("i1")
        assert activity.distance == 10500.0
        assert activity.duration == 3700
        assert activity.average_hr == 152


# ---------------------------------------------------------------------------
# Re-run idempotent
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rerun_is_idempotent(tmp_path: Path) -> None:
    """Re-running the same sync data produces identical database state."""
    db_path = tmp_path / "test.db"
    async with open_database(db_path) as db:
        await run_migrations(db)
        repo = SQLiteRepository(db)

        async def do_sync():
            source = FakeSourceAdapter()
            source.activities_pages = [Page(items=_load_json("activities.json"), next_cursor=None)]
            source.wellness_pages = [Page(items=_load_json("wellness.json"), next_cursor=None)]
            svc = SyncService(source=source, repository=repo)
            return await svc.sync()

        outcome1 = await do_sync()
        outcome2 = await do_sync()

        # Both runs succeed
        assert outcome1.exit_code == 0
        assert outcome2.exit_code == 0

        # Activity count stays the same
        assert await repo.activity_count() == 3
        assert await repo.wellness_count() == 3  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# Failed cursor safety
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_failed_provider_wide_sync_does_not_move_cursor(
    tmp_path: Path,
) -> None:
    """When provider fails, the cursor must remain at its prior value."""
    db_path = tmp_path / "test.db"
    async with open_database(db_path) as db:
        await run_migrations(db)
        repo = SQLiteRepository(db)

        # Set initial cursor
        await repo.set_cursor("activities", "safe-cursor-value")

        # Now try a sync that fails
        source = FakeSourceAdapter()
        source.failure_mode = "transport"
        source.failure_message = "provider down"

        svc = SyncService(source=source, repository=repo)
        outcome = await svc.sync()

        assert outcome.exit_code == 1
        cursor = await repo.get_cursor("activities")
        assert cursor.last_cursor_value == "safe-cursor-value"


# ---------------------------------------------------------------------------
# Missing wellness
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_missing_wellness_preserved_as_nulls(tmp_path: Path) -> None:
    """Wellness with all-null metrics persists correctly."""
    db_path = tmp_path / "test.db"
    async with open_database(db_path) as db:
        await run_migrations(db)
        repo = SQLiteRepository(db)

        payload = _load_json("missing_wellness.json")
        source = FakeSourceAdapter()
        source.wellness_pages = [Page(items=[payload], next_cursor=None)]
        svc = SyncService(source=source, repository=repo)
        outcome = await svc.sync()

        assert outcome.exit_code == 0
        w = await repo.get_wellness(date(2026, 8, 11))  # type: ignore[attr-defined]
        assert w.hrv is None
        assert w.resting_hr is None
        assert w.sleep_duration is None
        assert w.sleep_score is None
        assert w.weight is None
        assert w.vo2max is None
        assert w.stress is None
        assert w.readiness is None


# ---------------------------------------------------------------------------
# Timezone boundary
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_timezone_boundary_activity_preserves_crossing_timestamp(
    tmp_path: Path,
) -> None:
    """Activity at timezone boundary retains original tz-aware timestamp."""
    db_path = tmp_path / "test.db"
    async with open_database(db_path) as db:
        await run_migrations(db)
        repo = SQLiteRepository(db)

        payload = _load_json("timezone_boundary.json")
        source = FakeSourceAdapter()
        source.activities_pages = [Page(items=[payload], next_cursor=None)]
        svc = SyncService(source=source, repository=repo)
        outcome = await svc.sync()

        assert outcome.exit_code == 0
        activity = await repo.get_activity("i-tz")
        # Timestamp from fixture: 2026-08-10T23:30:00-04:00
        # → stored as 2026-08-11T03:30:00 UTC
        assert activity.start_time.tzinfo is not None
        assert activity.start_time.hour == 3
        assert activity.start_time.day == 11


# ---------------------------------------------------------------------------
# Comprehensive acceptance test
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fixture_bootstrap_revision_rerun_and_failed_cursor_safety(
    tmp_path: Path,
) -> None:
    """Full acceptance: bootstrap + revision + rerun + failed cursor test."""
    db_path = tmp_path / "test.db"
    async with open_database(db_path) as db:
        await run_migrations(db)
        repo = SQLiteRepository(db)

        # --- Bootstrap ---
        source = FakeSourceAdapter()
        source.activities_pages = [Page(items=_load_json("activities.json"), next_cursor=None)]
        source.wellness_pages = [Page(items=_load_json("wellness.json"), next_cursor=None)]
        source.streams_map["i1"] = RunStreams(
            hr=[(datetime(2026, 8, 11, 6, 0, 0, tzinfo=UTC), 140.0)],
            pace=[(datetime(2026, 8, 11, 6, 0, 0, tzinfo=UTC), 300.0)],
        )
        svc = SyncService(source=source, repository=repo)
        outcome = await svc.sync()
        assert outcome.exit_code == 0

        # --- Revision: no duplicate ---
        source_rev = FakeSourceAdapter()
        revised = _load_json("revised_activity.json")
        source_rev.activities_pages = [Page(items=[revised], next_cursor=None)]
        svc2 = SyncService(source=source_rev, repository=repo)
        outcome2 = await svc2.sync()
        assert outcome2.exit_code == 0
        assert await repo.activity_count() == 3  # no extra row for revised

        # --- Re-run: idempotent ---
        source_re3 = FakeSourceAdapter()
        source_re3.activities_pages = [Page(items=_load_json("activities.json"), next_cursor=None)]
        svc3 = SyncService(source=source_re3, repository=repo)
        outcome3 = await svc3.sync()
        assert outcome3.exit_code == 0
        assert await repo.activity_count() == 3

        # --- Failed cursor safety ---
        await repo.set_cursor("activities", "keeper")
        source_fail = FakeSourceAdapter()
        source_fail.failure_mode = "transport"
        svc_fail = SyncService(source=source_fail, repository=repo)
        outcome_fail = await svc_fail.sync()
        assert outcome_fail.exit_code == 1
        cursor = await repo.get_cursor("activities")
        assert cursor.last_cursor_value == "keeper"


# ---------------------------------------------------------------------------
# Stream retention — run and trailrun retain streams, ride does not
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_streams_retained_for_run_and_trailrun_not_ride(tmp_path: Path) -> None:
    """The sync path retains streams for run and trailrun, but drops them for ride."""
    db_path = tmp_path / "test.db"
    async with open_database(db_path) as db:
        await run_migrations(db)
        repo = SQLiteRepository(db)
        source = FakeSourceAdapter()
        source.activities_pages = [
            Page(
                items=[
                    {
                        "id": "run-1",
                        "type": "Run",
                        "start_date_local": "2026-08-11T06:00:00",
                        "elapsed_time": 3600,
                        "distance": 10000,
                    },
                    {
                        "id": "trail-1",
                        "type": "Trailrun",
                        "start_date_local": "2026-08-11T07:00:00",
                        "elapsed_time": 3600,
                        "distance": 12000,
                    },
                    {
                        "id": "ride-1",
                        "type": "Ride",
                        "start_date_local": "2026-08-11T08:00:00",
                        "elapsed_time": 5400,
                        "distance": 40000,
                    },
                ],
                next_cursor=None,
            )
        ]
        for ext in ("run-1", "trail-1", "ride-1"):
            source.streams_map[ext] = RunStreams(
                hr=[(datetime(2026, 8, 11, 6, 0, 0, tzinfo=UTC), 140.0)],
                pace=[(datetime(2026, 8, 11, 6, 0, 0, tzinfo=UTC), 300.0)],
            )

        service = SyncService(source=source, repository=repo)
        outcome = await service.sync()
        assert outcome.exit_code == 0

        run_act = await repo.get_activity("run-1")
        trail_act = await repo.get_activity("trail-1")
        ride_act = await repo.get_activity("ride-1")
        assert run_act is not None and run_act.activity_type == "run"
        assert trail_act is not None and trail_act.activity_type == "trailrun"
        assert ride_act is not None and ride_act.activity_type == "ride"

        assert await repo.stream_count(run_act.id) == 2  # type: ignore[attr-defined]
        assert await repo.stream_count(trail_act.id) == 2  # type: ignore[attr-defined]
        assert await repo.stream_count(ride_act.id) == 0  # type: ignore[attr-defined]
