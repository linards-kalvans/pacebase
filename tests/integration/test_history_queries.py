"""SQLite integration tests for calendar-history reads.

These tests exercise the real repository, coverage records and
athlete-local date boundaries. They never use stream reads and cover
zero provider records vs unknown, partial buckets, rolling windows, DST and the
athlete summary's reuse of recovery quality.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from pacebase.application.query_service import QueryService  # type: ignore[import-untyped]
from pacebase.domain.entities import (  # type: ignore[import-untyped]
    Activity,
    DailyWellness,
)


def _activity(
    external_id: str,
    start: datetime,
    *,
    activity_type: str = "run",
    distance: float | None = 10000.0,
    duration: int | None = 3600,
    elevation_gain: float | None = 100.0,
    training_load: float | None = 50.0,
) -> Activity:
    return Activity(
        source="intervals",
        external_id=external_id,
        activity_type=activity_type,
        start_time=start,
        source_updated_at=None,
        duration=duration,
        distance=distance,
        elevation_gain=elevation_gain,
        training_load=training_load,
    )


async def _persist(repo: Any, activities: list[Activity], wellness: list[DailyWellness]) -> None:
    await repo.persist_page(
        raw_payloads=[],
        activities=activities,
        wellness=wellness,
        streams={},
        cursor=None,
    )


async def _cover(repo: Any, start: date, end: date) -> None:
    attempt = await repo.start_dataset_attempt(
        dataset="activities",
        request_kind="scheduled",
        requested_start=start,
        requested_end=end,
    )
    await repo.finish_dataset_attempt(attempt.id or 0, "clean")


def _no_streams(monkeypatch: pytest.MonkeyPatch, repo: Any) -> None:
    async def _fail(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("history reads must not request streams")

    monkeypatch.setattr(repo, "get_streams", _fail)


@pytest.mark.asyncio
async def test_period_training_summary_uses_exact_sqlite_range(
    migrated_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    start, end = date(2026, 8, 3), date(2026, 8, 9)
    await _persist(
        migrated_db,
        [
            _activity("run-1", datetime(2026, 8, 3, 6, tzinfo=UTC), distance=5000.0),
            _activity(
                "run-2",
                datetime(2026, 8, 5, 6, tzinfo=UTC),
                distance=7000.0,
                duration=2400,
                elevation_gain=150.0,
                training_load=40.0,
            ),
            _activity(
                "ride-1",
                datetime(2026, 8, 6, 6, tzinfo=UTC),
                activity_type="ride",
                distance=30000.0,
            ),
            _activity("outside", datetime(2026, 8, 10, 6, tzinfo=UTC), distance=99999.0),
        ],
        [],
    )
    await _cover(migrated_db, start, end)
    _no_streams(monkeypatch, migrated_db)
    service = QueryService(repository=migrated_db, tz=UTC)

    result = await service.period_training_summary(start=start, end=end)

    assert result.schema_version == "1.0"
    assert result.summary is not None
    period = result.summary
    assert period.start_date == start
    assert period.end_date == end
    assert period.is_complete is True
    assert period.coverage_status == "complete"
    assert period.by_category["running"].activity_count == 2
    assert period.by_category["running"].active_days == 2
    assert period.by_category["running"].distance_m == 12000.0
    assert period.by_category["cycling"].distance_m == 30000.0
    # Fully covered with zero provider-recorded activities.
    assert period.by_category["swimming"].distance_m == 0.0


@pytest.mark.asyncio
async def test_rolling_summary_returns_full_windows_and_ignores_old_activity(
    migrated_db: Any,
) -> None:
    as_of = date(2026, 8, 11)
    await _persist(
        migrated_db,
        [
            _activity("recent", datetime(2026, 8, 10, 6, tzinfo=UTC), distance=5000.0),
            _activity("older", datetime(2026, 8, 1, 6, tzinfo=UTC), distance=7000.0),
        ],
        [],
    )
    await _cover(migrated_db, date(2026, 7, 15), as_of)
    service = QueryService(repository=migrated_db, tz=UTC)

    result = await service.rolling_training_summary(as_of=as_of)

    assert result.as_of == as_of
    assert [window.total_days for window in result.windows] == [7, 28]
    assert result.windows[0].by_category["running"].distance_m == 5000.0
    assert result.windows[1].by_category["running"].distance_m == 12000.0
    assert all(window.is_partial is False for window in result.windows)


@pytest.mark.asyncio
async def test_training_history_marks_partial_weeks_and_zero_provider_records(
    migrated_db: Any,
) -> None:
    start, end = date(2026, 8, 12), date(2026, 8, 25)
    await _persist(
        migrated_db,
        [
            _activity("mid-week", datetime(2026, 8, 13, 6, tzinfo=UTC), distance=5000.0),
            _activity("next-week", datetime(2026, 8, 17, 6, tzinfo=UTC), distance=6000.0),
        ],
        [],
    )
    await _cover(migrated_db, start, end)
    service = QueryService(repository=migrated_db, tz=UTC)

    result = await service.training_history(start=start, end=end, group_by="calendar_week")

    assert result.group_by == "calendar_week"
    assert len(result.periods) == 3
    assert [p.is_partial for p in result.periods] == [True, False, True]
    assert [p.is_complete for p in result.periods] == [False, True, False]
    assert result.periods[1].by_category["running"].distance_m == 6000.0
    assert result.periods[1].by_category["cycling"].distance_m == 0.0


@pytest.mark.asyncio
async def test_training_history_supports_calendar_month(migrated_db: Any) -> None:
    start, end = date(2026, 1, 15), date(2026, 3, 10)
    await _cover(migrated_db, start, end)
    service = QueryService(repository=migrated_db, tz=UTC)

    result = await service.training_history(start=start, end=end, group_by="calendar_month")

    assert [(p.start_date, p.end_date) for p in result.periods] == [
        (date(2026, 1, 1), date(2026, 1, 31)),
        (date(2026, 2, 1), date(2026, 2, 28)),
        (date(2026, 3, 1), date(2026, 3, 31)),
    ]
    assert [p.is_partial for p in result.periods] == [True, False, True]


@pytest.mark.asyncio
async def test_period_training_summary_uses_athlete_local_dst_boundaries(
    migrated_db: Any,
) -> None:
    riga = ZoneInfo("Europe/Riga")
    day = date(2026, 3, 29)
    await _persist(
        migrated_db,
        [
            _activity(
                "before-dst-shift",
                datetime(2026, 3, 28, 22, 30, tzinfo=UTC),
                distance=1000.0,
            ),
            _activity(
                "after-dst-shift",
                datetime(2026, 3, 29, 22, 30, tzinfo=UTC),
                distance=2000.0,
            ),
        ],
        [],
    )
    await _cover(migrated_db, day, day)
    service = QueryService(repository=migrated_db, tz=riga)

    result = await service.period_training_summary(start=day, end=day)

    assert result.summary is not None
    assert result.summary.by_category["running"].activity_count == 1
    assert result.summary.by_category["running"].distance_m == 1000.0


def _six_week_activities() -> list[Activity]:
    week_starts = [date(2026, 7, 20) + timedelta(weeks=index) for index in range(6)]
    weekly_distances = [100000.0, 100000.0, 100000.0, 0.0, 0.0, 100000.0]
    activities: list[Activity] = []
    for index, (week_start, distance) in enumerate(zip(week_starts, weekly_distances, strict=True)):
        if distance == 0.0:
            continue
        activities.append(
            _activity(
                f"week-{index}",
                datetime.combine(
                    week_start + timedelta(days=1),
                    datetime.min.time(),
                    tzinfo=UTC,
                ),
                distance=distance,
                duration=6000,
                elevation_gain=200.0,
                training_load=100.0,
            )
        )
    activities.append(
        _activity(
            "strength-1",
            datetime(2026, 7, 22, 8, tzinfo=UTC),
            activity_type="weighttraining",
            distance=None,
            duration=2400,
            elevation_gain=None,
            training_load=None,
        )
    )
    return activities


@pytest.mark.asyncio
async def test_athlete_summary_reuses_recovery_and_reports_sustained_weeks(
    migrated_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    as_of = date(2026, 8, 30)
    start = date(2026, 7, 20)
    await _persist(
        migrated_db,
        _six_week_activities(),
        [
            DailyWellness(
                date=as_of,
                source_updated_at=None,
                resting_hr=50,
                hrv=80,
                hrv_type="sdnn",
                sleep_duration=7.5,
            )
        ],
    )
    await _cover(migrated_db, start, as_of)
    _no_streams(monkeypatch, migrated_db)
    service = QueryService(repository=migrated_db, tz=UTC)

    summary = await service.athlete_summary(as_of=as_of, lookback_days=42)

    assert summary.schema_version == "1.0"
    assert summary.as_of == as_of
    assert summary.requested_start == start
    assert summary.complete_week_count == 6
    assert summary.coverage is not None
    assert summary.coverage.status == "complete"
    assert summary.by_category["running"].weekly.mean_distance_m == pytest.approx(400000.0 / 6)
    assert summary.by_category["strength"].weekly.mean_session_count == pytest.approx(1 / 6)
    # Four separated best weeks total 400 km; the consecutive maximum is 300 km.
    assert summary.sustained_four_week_running.distance_m == 300000.0
    assert summary.sustained_four_week_running.start_date == date(2026, 7, 20)
    assert summary.sustained_four_week_running.end_date == date(2026, 8, 16)

    assert summary.recovery is not None
    assert summary.recovery.as_of == as_of
    assert summary.recovery.hrv.value == 80
    assert summary.recovery.hrv.metric_type == "sdnn"

    # 42 requested days cannot qualify the 90/365-day windows.
    assert [w.qualified for w in summary.longest_run_windows] == [False, False]
    assert all(w.reason == "window_exceeds_requested_range" for w in summary.longest_run_windows)


@pytest.mark.asyncio
async def test_history_validation_is_bounded(migrated_db: Any) -> None:
    service = QueryService(repository=migrated_db, tz=UTC)

    with pytest.raises(ValueError):
        await service.period_training_summary(start=date(2026, 8, 11), end=date(2026, 8, 10))
    with pytest.raises(ValueError, match="at most 3650"):
        await service.period_training_summary(start=date(2010, 1, 1), end=date(2026, 8, 10))
    with pytest.raises(ValueError, match="at least one"):
        await service.rolling_training_summary(windows=[])
    with pytest.raises(ValueError, match="at most 10"):
        await service.rolling_training_summary(windows=list(range(1, 12)))
    with pytest.raises(ValueError, match="duplicates"):
        await service.rolling_training_summary(windows=[7, 7])
    with pytest.raises(ValueError, match="1..3650"):
        await service.rolling_training_summary(windows=[0])
    with pytest.raises(ValueError, match="group_by"):
        await service.training_history(
            start=date(2026, 8, 1), end=date(2026, 8, 10), group_by="day"
        )
    with pytest.raises(ValueError, match="lookback_days"):
        await service.athlete_summary(lookback_days=0)
