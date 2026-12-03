"""Performance tests — read queries under 1 second for 10,000 activities (Task 10).

Covers:
- Seed 10,000 deterministic activities (no HTTP)
- recent_activities < 1.0s
- get_activity < 1.0s
- training_summary < 1.0s
- training_history full range < 1.0s
- athlete_summary full lookback < 1.0s
- recovery_status < 1.0s
- trail_race_readiness < 1.0s
- training_readiness < 1.0s
- assess_session_load < 1.0s
"""

from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from time import perf_counter

import pytest

from pacebase.adapters.sqlite.database import (  # type: ignore[import-untyped]
    open_database,
    run_migrations,
)
from pacebase.adapters.sqlite.repositories import SQLiteRepository  # type: ignore[import-untyped]
from pacebase.application.query_service import QueryService  # type: ignore[import-untyped]
from pacebase.domain.entities import (  # type: ignore[import-untyped]
    Activity,
    DailyWellness,
    RawPayload,
)

PERF_THRESHOLD = 1.0  # seconds
TOTAL_ACTIVITIES = 10_000


async def _seed_10k(repo: SQLiteRepository) -> None:
    """Seed the repository with 10,000 deterministic activities plus wellness."""
    activities = []
    base = datetime(2026, 8, 11, 6, 0, 0, tzinfo=UTC)
    for i in range(TOTAL_ACTIVITIES):
        # Run-type activities get deterministic varied elevation; non-run (ride) get numeric training_load every third.
        is_run = i % 3 != 0
        # Every third non-run has numeric training_load
        non_run_index = i // 3 if not is_run else 0
        has_training_load = not is_run and non_run_index % 3 == 0
        activities.append(
            Activity(
                source="intervals",
                external_id=f"perf-{i:05d}",
                activity_type="run" if is_run else "ride",
                start_time=base - timedelta(minutes=60 * i),
                source_updated_at=None,
                duration=3600,
                distance=10000.0 + (i % 1000) * 10,
                elevation_gain=(200.0 + (i % 100)) if is_run else 500.0,
                average_hr=140 + (i % 30),
                average_pace=330.0 + (i % 50),
                training_load=(40.0 + (i % 60)) if has_training_load else None,
            )
        )
    # Seed in batches of 1000 to avoid memory issues
    batch_size = 1000
    for batch_start in range(0, TOTAL_ACTIVITIES, batch_size):
        batch = activities[batch_start : batch_start + batch_size]
        raw_batch = [
            RawPayload(
                source="intervals",
                entity_type="activity",
                entity_external_id=a.external_id,
                fetch_time=datetime(2026, 8, 11, 12, 0, 0, tzinfo=UTC),
                payload_json="{}",
                request_path="/",
                request_cursor=None,
            )
            for a in batch
        ]
        await repo.persist_page(
            raw_payloads=raw_batch,
            activities=batch,
            wellness=[],
            streams={},
            cursor=None,
        )

    # Add wellness records
    wellness_batch = []
    for d in range(30):
        wellness_batch.append(
            DailyWellness(
                date=date(2026, 8, 11) - timedelta(days=d),
                source_updated_at=None,
                hrv=78 - d % 5,
                resting_hr=52 + d % 3,
                sleep_duration=7.5,
            )
        )
    await repo.persist_page(
        raw_payloads=[], activities=[], wellness=wellness_batch, streams={}, cursor=None
    )


# ---------------------------------------------------------------------------
# Performance tests
# ---------------------------------------------------------------------------


@pytest.mark.slow
@pytest.mark.asyncio
async def test_recent_activities_under_one_second_for_10k(tmp_path: Path) -> None:
    """recent_activities must complete under 1.0s with 10,000 activities."""
    db_path = tmp_path / "perf.db"
    async with open_database(db_path) as db:
        await run_migrations(db)
        repo = SQLiteRepository(db)
        await _seed_10k(repo)

        service = QueryService(repository=repo, tz=UTC)

        started = perf_counter()
        result = await service.recent_activities(days=30)
        elapsed = perf_counter() - started

        assert result is not None
        assert elapsed < PERF_THRESHOLD, (
            f"recent_activities took {elapsed:.3f}s, threshold is {PERF_THRESHOLD}s"
        )


@pytest.mark.slow
@pytest.mark.asyncio
async def test_get_activity_under_one_second_for_10k(tmp_path: Path) -> None:
    """get_activity must complete under 1.0s with 10,000 activities."""
    db_path = tmp_path / "perf.db"
    async with open_database(db_path) as db:
        await run_migrations(db)
        repo = SQLiteRepository(db)
        await _seed_10k(repo)

        service = QueryService(repository=repo, tz=UTC)

        started = perf_counter()
        result = await service.activity(activity_id=1, include_streams=True)
        elapsed = perf_counter() - started

        assert result is not None
        assert elapsed < PERF_THRESHOLD, (
            f"get_activity took {elapsed:.3f}s, threshold is {PERF_THRESHOLD}s"
        )


@pytest.mark.slow
@pytest.mark.asyncio
async def test_training_summary_under_one_second_for_10k(tmp_path: Path) -> None:
    """training_summary must complete under 1.0s with 10,000 activities."""
    db_path = tmp_path / "perf.db"
    async with open_database(db_path) as db:
        await run_migrations(db)
        repo = SQLiteRepository(db)
        await _seed_10k(repo)

        service = QueryService(repository=repo, tz=UTC)

        started = perf_counter()
        result = await service.training_summary(start=date(2026, 7, 15), end=date(2026, 8, 11))
        elapsed = perf_counter() - started

        assert result is not None
        assert elapsed < PERF_THRESHOLD, (
            f"training_summary took {elapsed:.3f}s, threshold is {PERF_THRESHOLD}s"
        )


@pytest.mark.slow
@pytest.mark.asyncio
async def test_history_full_range_under_one_second_for_10k(tmp_path: Path) -> None:
    """Full-range history and athlete summary must stay under 1.0s for 10k."""
    db_path = tmp_path / "perf.db"
    async with open_database(db_path) as db:
        await run_migrations(db)
        repo = SQLiteRepository(db)
        await _seed_10k(repo)

        as_of = date(2026, 8, 11)
        start = as_of - timedelta(days=3650 - 1)
        attempt = await repo.start_dataset_attempt(
            dataset="activities",
            request_kind="scheduled",
            requested_start=start,
            requested_end=as_of,
        )
        await repo.finish_dataset_attempt(attempt.id or 0, "clean")

        service = QueryService(repository=repo, tz=UTC)

        started = perf_counter()
        history = await service.training_history(start=start, end=as_of, group_by="calendar_week")
        history_elapsed = perf_counter() - started

        assert len(history.periods) >= 500
        assert history_elapsed < PERF_THRESHOLD, (
            f"training_history took {history_elapsed:.3f}s, threshold is {PERF_THRESHOLD}s"
        )

        started = perf_counter()
        summary = await service.athlete_summary(as_of=as_of, lookback_days=3650)
        summary_elapsed = perf_counter() - started

        assert summary.complete_week_count >= 500
        assert summary_elapsed < PERF_THRESHOLD, (
            f"athlete_summary took {summary_elapsed:.3f}s, threshold is {PERF_THRESHOLD}s"
        )


@pytest.mark.slow
@pytest.mark.asyncio
async def test_recovery_status_under_one_second_for_10k(tmp_path: Path) -> None:
    """recovery_status must complete under 1.0s with 10,000 activities."""
    db_path = tmp_path / "perf.db"
    async with open_database(db_path) as db:
        await run_migrations(db)
        repo = SQLiteRepository(db)
        await _seed_10k(repo)

        service = QueryService(repository=repo, tz=UTC)

        started = perf_counter()
        result = await service.recovery_status(day=date(2026, 8, 11))
        elapsed = perf_counter() - started

        assert result is not None
        assert elapsed < PERF_THRESHOLD, (
            f"recovery_status took {elapsed:.3f}s, threshold is {PERF_THRESHOLD}s"
        )


@pytest.mark.slow
@pytest.mark.asyncio
async def test_trail_race_readiness_under_one_second_for_10k(tmp_path: Path) -> None:
    """trail_race_readiness must complete under 1.0s with 10,000 activities."""
    db_path = tmp_path / "perf.db"
    async with open_database(db_path) as db:
        await run_migrations(db)
        repo = SQLiteRepository(db)
        await _seed_10k(repo)

        service = QueryService(repository=repo, tz=UTC)
        service._now = lambda: datetime(2026, 8, 14, 12, 0, tzinfo=UTC)  # type: ignore[method-assign]

        started = perf_counter()
        result = await service.trail_race_readiness(
            race_date=date(2026, 9, 23),
            distance_m=35000.0,
            elevation_gain_m=1600.0,
        )
        elapsed = perf_counter() - started

        assert result is not None
        assert elapsed < PERF_THRESHOLD, (
            f"trail_race_readiness took {elapsed:.3f}s, threshold is {PERF_THRESHOLD}s"
        )


@pytest.mark.slow
@pytest.mark.asyncio
async def test_training_readiness_under_one_second_for_10k(tmp_path: Path) -> None:
    """training_readiness must complete under 1.0s with 10,000 activities."""
    db_path = tmp_path / "perf.db"
    async with open_database(db_path) as db:
        await run_migrations(db)
        repo = SQLiteRepository(db)
        await _seed_10k(repo)

        service = QueryService(repository=repo, tz=UTC)

        started = perf_counter()
        result = await service.training_readiness(day=date(2026, 8, 11))
        elapsed = perf_counter() - started

        assert result is not None
        assert elapsed < PERF_THRESHOLD, (
            f"training_readiness took {elapsed:.3f}s, threshold is {PERF_THRESHOLD}s"
        )


@pytest.mark.slow
@pytest.mark.asyncio
async def test_assess_session_load_under_one_second_for_10k(tmp_path: Path) -> None:
    """assess_session_load must complete under 1.0s with 10,000 activities."""
    db_path = tmp_path / "perf.db"
    async with open_database(db_path) as db:
        await run_migrations(db)
        repo = SQLiteRepository(db)
        await _seed_10k(repo)

        service = QueryService(repository=repo, tz=UTC)

        started = perf_counter()
        result = await service.assess_session_load(
            activity_type="run",
            distance_m=15000.0,
            duration_s=None,
            elevation_gain_m=600.0,
            planned_week_run_distance_m=42000.0,
            day=date(2026, 8, 11),
        )
        elapsed = perf_counter() - started

        assert result is not None
        assert elapsed < PERF_THRESHOLD, (
            f"assess_session_load took {elapsed:.3f}s, threshold is {PERF_THRESHOLD}s"
        )
