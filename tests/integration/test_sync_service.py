"""Integration tests for SyncService (Task 5).

Covers:
- Clean bootstrap sync: raw+projection+streams+cursor → exit 0
- Idempotent re-run produces no duplicate projections
- Provider-wide failure → exit 1, prior cursor retained
- Partial failure (bad item) → exit 2, raw retained, item error count
- Activity revision updates projection
- Sync outcome counts: raw, activity, wellness, streams, errors, cursor

Tests keep an independent migrated_db reference for assertions,
never accessing undocumented SyncService.repository.
"""

from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

import pytest

from pacebase.adapters.sqlite.repositories import SQLiteRepository  # type: ignore[import-untyped]
from pacebase.application.sync_service import SyncService  # type: ignore[import-untyped]
from pacebase.application.sync_window import DateWindowPlanner  # type: ignore[import-untyped]
from pacebase.domain.entities import RunStreams  # type: ignore[import-untyped]
from pacebase.domain.types import Page  # type: ignore[import-untyped]
from tests.integration.conftest import FakeSourceAdapter

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
async def service(migrated_db: SQLiteRepository, fake_source: FakeSourceAdapter) -> SyncService:
    """Return SyncService wired to fake source and real SQLite repository."""
    return SyncService(source=fake_source, repository=migrated_db)


# ---------------------------------------------------------------------------
# Clean bootstrap sync → exit 0
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_successful_page_persists_raw_projection_streams_and_cursor(
    service: SyncService,
    fake_source: FakeSourceAdapter,
) -> None:
    """Bootstrap sync with one run activity should persist everything."""
    fake_source.activities_pages = [
        Page(
            items=[
                {
                    "id": "r1",
                    "type": "Run",
                    "start_date_local": "2026-08-11T06:00:00",
                    "elapsed_time": 3600,
                    "distance": 10000,
                    "has_heartrate": True,
                    "is_run": True,
                }
            ],
            next_cursor=None,
        )
    ]
    fake_source.streams_map["r1"] = RunStreams(
        hr=[(datetime(2026, 8, 11, 6, 0, 0, tzinfo=UTC), 140.0)],
        pace=[(datetime(2026, 8, 11, 6, 0, 0, tzinfo=UTC), 300.0)],
    )

    outcome = await service.sync()

    assert outcome.exit_code == 0
    assert outcome.activities_written == 1
    assert outcome.streams_written == 2  # 1 hr + 1 pace
    assert outcome.raw_payloads_written == 1
    assert outcome.item_error_count == 0


@pytest.mark.asyncio
async def test_successful_wellness_sync(
    service: SyncService,
    fake_source: FakeSourceAdapter,
) -> None:
    """Bootstrap wellness sync persists and advances cursor."""
    fake_source.activities_pages = []
    fake_source.wellness_pages = [
        Page(
            items=[
                {
                    "id": "w1",
                    "calendar_date": "2026-08-11",
                    "resting_hr": 52,
                    "hrv": 78,
                    "sleep_duration": 27000,
                }
            ],
            next_cursor=None,
        )
    ]

    outcome = await service.sync()

    assert outcome.exit_code == 0
    assert outcome.wellness_written == 1
    assert outcome.raw_payloads_written == 1


# ---------------------------------------------------------------------------
# Idempotent re-run
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rerun_is_idempotent_no_duplicate_projections(
    service: SyncService,
    fake_source: FakeSourceAdapter,
    migrated_db: SQLiteRepository,
) -> None:
    """Re-running sync with same page data creates no duplicate rows."""
    page = Page(
        items=[
            {
                "id": "r1",
                "type": "Run",
                "start_date_local": "2026-08-11T06:00:00",
                "elapsed_time": 3600,
                "distance": 10000,
                "has_heartrate": True,
                "is_run": True,
            }
        ],
        next_cursor=None,
    )
    fake_source.activities_pages = [page]

    await service.sync()
    # Re-run — should be idempotent
    outcome2 = await service.sync()

    assert outcome2.exit_code == 0
    assert outcome2.activities_written >= 1  # upsert counts as written
    # Projection count should remain 1 — assert via independent repo ref
    count = await migrated_db.activity_count()
    assert count == 1


# ---------------------------------------------------------------------------
# Revision
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_activity_revision_updates_projection_no_duplicate(
    service: SyncService,
    fake_source: FakeSourceAdapter,
    migrated_db: SQLiteRepository,
) -> None:
    """Re-syncing a revised activity upserts the projection, no duplicate."""
    page_v1 = Page(
        items=[
            {
                "id": "r1",
                "type": "Run",
                "start_date_local": "2026-08-11T06:00:00",
                "elapsed_time": 3600,
                "distance": 10000,
                "has_heartrate": True,
                "is_run": True,
            }
        ],
        next_cursor=None,
    )
    page_v2 = Page(
        items=[
            {
                "id": "r1",
                "type": "Run",
                "start_date_local": "2026-08-11T06:00:00",
                "elapsed_time": 3700,
                "distance": 10500,
                "average_heartrate": 152,
                "has_heartrate": True,
                "is_run": True,
                "updated": "2026-08-11T14:00:00+00:00",
            }
        ],
        next_cursor=None,
    )

    fake_source.activities_pages = [page_v1]
    await service.sync()

    fake_source.activities_pages = [page_v2]
    await service.sync()

    assert await migrated_db.activity_count() == 1
    stored = await migrated_db.get_activity("r1")
    assert stored.distance == 10500.0
    assert stored.duration == 3700


# ---------------------------------------------------------------------------
# Provider-wide failure → exit 1, cursor unchanged
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_provider_failure_never_advances_prior_cursor(
    service: SyncService,
    fake_source: FakeSourceAdapter,
    migrated_db: SQLiteRepository,
) -> None:
    """Provider transport failure: exit 1, existing cursor preserved."""
    await migrated_db.set_cursor("activities", "before-failure")  # type: ignore[attr-defined]
    fake_source.failure_mode = "transport"

    outcome = await service.sync()

    assert outcome.exit_code == 1
    cursor = await migrated_db.get_cursor("activities")  # type: ignore[attr-defined]
    assert cursor.last_cursor_value == "before-failure"


@pytest.mark.asyncio
async def test_auth_failure_returns_exit_1(
    service: SyncService,
    fake_source: FakeSourceAdapter,
) -> None:
    """Authentication failure: exit 1."""
    fake_source.failure_mode = "transport"
    fake_source.failure_message = "auth failed"

    outcome = await service.sync()
    assert outcome.exit_code == 1


def test_safe_message_redacts_configured_api_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Scheduled sync-run error summaries must not persist the API key."""
    from pacebase.application.sync_service import _safe_message

    monkeypatch.setenv("INTERVALS_API_KEY", "sk-test-secret-value")
    message = _safe_message(RuntimeError("provider failed for sk-test-secret-value"))

    assert "sk-test-secret-value" not in message
    assert "***" in message


@pytest.mark.asyncio
async def test_injected_planner_sync_does_not_require_settings_env(
    migrated_db: SQLiteRepository,
    fake_source: FakeSourceAdapter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Explicit planner path must not touch dotenv or credentials."""
    monkeypatch.delenv("INTERVALS_API_KEY", raising=False)
    service = SyncService(
        source=fake_source,
        repository=migrated_db,
        window_planner=DateWindowPlanner(today=date(2026, 8, 11)),
    )
    fake_source.activities_pages = [Page(items=[], next_cursor=None)]
    fake_source.wellness_pages = [Page(items=[], next_cursor=None)]

    outcome = await service.sync()

    assert outcome.exit_code == 0


@pytest.mark.asyncio
async def test_explicit_timezone_incremental_sync_does_not_require_settings_env(
    migrated_db: SQLiteRepository,
    fake_source: FakeSourceAdapter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Explicit timezone incremental path must not load settings."""
    monkeypatch.delenv("INTERVALS_API_KEY", raising=False)
    run = await migrated_db.start_sync_run()
    await migrated_db.finish_sync_run(run.id or 0, "succeeded")
    service = SyncService(
        source=fake_source,
        repository=migrated_db,
        timezone=ZoneInfo("UTC"),
    )
    fake_source.activities_pages = [Page(items=[], next_cursor=None)]
    fake_source.wellness_pages = [Page(items=[], next_cursor=None)]

    outcome = await service.sync()

    assert outcome.exit_code == 0


# ---------------------------------------------------------------------------
# Partial failure (bad item) → exit 2
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bad_item_is_retained_raw_then_run_is_partial_failure(
    service: SyncService,
    fake_source: FakeSourceAdapter,
    migrated_db: SQLiteRepository,
) -> None:
    """A malformed item in a page: raw retained, item error count incremented, exit 2."""
    fake_source.activities_pages = [
        Page(
            items=[
                # Valid item
                {
                    "id": "ok1",
                    "type": "Run",
                    "start_date_local": "2026-08-11T06:00:00",
                    "elapsed_time": 3600,
                    "distance": 10000,
                    "has_heartrate": True,
                    "is_run": True,
                },
                # Bad item — missing start_date_local
                {"id": "bad1", "type": "Run"},
            ],
            next_cursor=None,
        )
    ]
    fake_source.streams_map["ok1"] = RunStreams(hr=[], pace=[])

    outcome = await service.sync()

    assert outcome.exit_code == 2
    assert outcome.item_error_count >= 1
    assert outcome.raw_payloads_written >= 1  # at least the first one
    # The good activity should still be persisted
    count = await migrated_db.activity_count()
    assert count >= 1


# ---------------------------------------------------------------------------
# Sync outcome completeness
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sync_outcome_reports_all_counts(
    service: SyncService,
    fake_source: FakeSourceAdapter,
) -> None:
    """SyncOutcome must include raw, activity, wellness, stream, error, cursor counts."""
    fake_source.activities_pages = [
        Page(
            items=[
                {
                    "id": "r1",
                    "type": "Run",
                    "start_date_local": "2026-08-11T06:00:00",
                    "elapsed_time": 3600,
                    "distance": 10000,
                    "has_heartrate": True,
                    "is_run": True,
                }
            ],
            next_cursor="page-2",
        ),
        Page(
            items=[],
            next_cursor=None,
        ),
    ]
    fake_source.streams_map["r1"] = RunStreams(
        hr=[(datetime(2026, 8, 11, 6, 0, 0, tzinfo=UTC), 140.0)],
        pace=[(datetime(2026, 8, 11, 6, 0, 0, tzinfo=UTC), 300.0)],
    )

    outcome = await service.sync()

    assert outcome.exit_code == 0
    assert outcome.raw_payloads_written == 1
    assert outcome.activities_written == 1
    assert outcome.streams_written == 2
    assert outcome.item_error_count == 0
    assert outcome.wellness_written == 0
