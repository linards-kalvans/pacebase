"""Unit tests for pure calendar-history analytics.

Covers hand-calculated exact totals, per-category zero provider records vs unknown,
coverage-qualified longest runs, Monday/week and month boundaries,
consecutive four-week sustained volume, rolling windows and DST-local
activity dates. No SQLite or MCP transport is involved.
"""

from __future__ import annotations

import dataclasses
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from pacebase.analytics.history import (
    COVERAGE_COMPLETE,
    COVERAGE_PARTIAL,
    COVERAGE_UNCOVERED,
    calculate_athlete_summary,
    calculate_period_summary,
    calculate_rolling_summaries,
    calculate_training_history,
)
from pacebase.analytics.recovery_quality import RecoveryQualityResult
from pacebase.domain.entities import DatasetCoverage


def _activity(
    day: datetime,
    *,
    activity_type: str = "run",
    distance: float | None = 10000.0,
    duration: int | None = 3600,
    elevation_gain: float | None = 100.0,
    training_load: float | None = 50.0,
) -> dict[str, object]:
    return {
        "start_time": day,
        "activity_type": activity_type,
        "distance": distance,
        "duration": duration,
        "elevation_gain": elevation_gain,
        "training_load": training_load,
    }


def _cover(start: date, end: date) -> list[DatasetCoverage]:
    return [DatasetCoverage(dataset="activities", start=start, end=end)]


def test_period_hand_calculated_category_totals_and_zero_provider_records() -> None:
    start, end = date(2026, 8, 3), date(2026, 8, 9)
    activities = [
        _activity(
            datetime(2026, 8, 3, 6, tzinfo=UTC),
            distance=5000.0,
            duration=1800,
            elevation_gain=50.0,
            training_load=30.0,
        ),
        _activity(
            datetime(2026, 8, 3, 18, tzinfo=UTC),
            distance=3000.0,
            duration=1200,
            elevation_gain=20.0,
            training_load=20.0,
        ),
        _activity(
            datetime(2026, 8, 5, 7, tzinfo=UTC),
            activity_type="ride",
            distance=30000.0,
            duration=3600,
            elevation_gain=300.0,
            training_load=40.0,
        ),
        _activity(
            datetime(2026, 8, 7, 8, tzinfo=UTC),
            activity_type="weighttraining",
            distance=None,
            duration=2400,
            elevation_gain=None,
            training_load=None,
        ),
        _activity(datetime(2026, 8, 10, 6, tzinfo=UTC), distance=99999.0),
    ]

    period = calculate_period_summary(
        activities, start=start, end=end, coverage=_cover(start, end), tz=UTC
    )

    running = period.by_category["running"]
    assert running.activity_count == 2
    assert running.active_days == 1
    assert running.distance_m == 8000.0
    assert running.duration_s == 3000
    assert running.elevation_gain_m == 70.0
    assert running.garmin_training_load == 50.0
    assert running.garmin_training_load_sample_count == 2
    assert running.max_session_distance_m == 5000.0
    assert running.max_session_duration_s == 1800

    cycling = period.by_category["cycling"]
    assert cycling.activity_count == 1
    assert cycling.distance_m == 30000.0
    assert cycling.elevation_gain_m == 300.0

    strength = period.by_category["strength"]
    assert strength.activity_count == 1
    assert strength.duration_s == 2400
    # A recorded session without a distance is unknown, never zero.
    assert strength.distance_m is None
    assert strength.elevation_gain_m is None
    assert strength.garmin_training_load is None

    # Fully covered with zero provider-recorded activities.
    swimming = period.by_category["swimming"]
    assert swimming.activity_count == 0
    assert swimming.distance_m == 0.0
    assert swimming.duration_s == 0
    assert swimming.garmin_training_load == 0.0

    assert period.coverage_status == COVERAGE_COMPLETE
    assert period.covered_days == 7
    assert period.total_days == 7
    assert period.is_partial is False
    assert period.is_complete is True


def test_partial_coverage_keeps_observed_totals_but_no_empty_zero() -> None:
    start, end = date(2026, 8, 3), date(2026, 8, 9)
    activities = [_activity(datetime(2026, 8, 4, 6, tzinfo=UTC), distance=7000.0)]

    period = calculate_period_summary(
        activities,
        start=start,
        end=end,
        coverage=_cover(start, date(2026, 8, 5)),
        tz=UTC,
    )

    assert period.coverage_status == COVERAGE_PARTIAL
    assert period.covered_days == 3
    assert period.is_complete is False
    assert period.by_category["running"].distance_m == 7000.0
    # Unknown missing portion is not zero provider records.
    assert period.by_category["cycling"].activity_count == 0
    assert period.by_category["cycling"].distance_m is None
    assert period.by_category["cycling"].duration_s is None


def test_uncovered_period_reports_observed_activity_and_unknown_rest() -> None:
    start, end = date(2026, 8, 3), date(2026, 8, 9)
    activities = [_activity(datetime(2026, 8, 4, 6, tzinfo=UTC), distance=7000.0)]

    period = calculate_period_summary(activities, start=start, end=end, coverage=[], tz=UTC)

    assert period.coverage_status == COVERAGE_UNCOVERED
    assert period.is_complete is False
    assert period.by_category["running"].activity_count == 1
    assert period.by_category["running"].distance_m == 7000.0
    assert period.by_category["cycling"].distance_m is None


def test_rolling_windows_are_full_and_independent_of_caller_range() -> None:
    as_of = date(2026, 8, 11)
    activities = [
        _activity(datetime(2026, 8, 10, 6, tzinfo=UTC), distance=5000.0),
        _activity(datetime(2026, 8, 1, 6, tzinfo=UTC), distance=7000.0),
    ]

    periods = calculate_rolling_summaries(
        activities,
        as_of=as_of,
        windows=[7, 28],
        coverage=_cover(date(2026, 7, 15), as_of),
        tz=UTC,
    )

    assert [p.total_days for p in periods] == [7, 28]
    assert periods[0].start_date == date(2026, 8, 5)
    assert periods[0].by_category["running"].distance_m == 5000.0
    assert periods[1].start_date == date(2026, 7, 15)
    assert periods[1].by_category["running"].distance_m == 12000.0
    assert all(p.coverage_status == COVERAGE_COMPLETE for p in periods)


def test_weekly_history_marks_partial_boundaries_and_includes_empty_weeks() -> None:
    start, end = date(2026, 8, 12), date(2026, 8, 25)
    activities = [
        _activity(datetime(2026, 8, 13, 6, tzinfo=UTC), distance=5000.0),
        _activity(datetime(2026, 8, 17, 6, tzinfo=UTC), distance=6000.0),
    ]

    periods = calculate_training_history(
        activities,
        start=start,
        end=end,
        group_by="calendar_week",
        coverage=_cover(start, end),
        tz=UTC,
    )

    assert [p.start_date for p in periods] == [
        date(2026, 8, 10),
        date(2026, 8, 17),
        date(2026, 8, 24),
    ]
    assert [p.end_date for p in periods] == [
        date(2026, 8, 16),
        date(2026, 8, 23),
        date(2026, 8, 30),
    ]
    assert [p.is_partial for p in periods] == [True, False, True]
    assert [p.is_complete for p in periods] == [False, True, False]
    assert periods[0].included_start == date(2026, 8, 12)
    assert periods[2].included_end == date(2026, 8, 25)
    assert periods[0].by_category["running"].distance_m == 5000.0
    assert periods[1].by_category["running"].distance_m == 6000.0
    # Covered empty category in the middle complete week has zero provider records.
    assert periods[1].by_category["cycling"].distance_m == 0.0


def test_monthly_history_boundaries() -> None:
    start, end = date(2026, 1, 15), date(2026, 3, 10)

    periods = calculate_training_history(
        [],
        start=start,
        end=end,
        group_by="calendar_month",
        coverage=_cover(start, end),
        tz=UTC,
    )

    assert [(p.start_date, p.end_date) for p in periods] == [
        (date(2026, 1, 1), date(2026, 1, 31)),
        (date(2026, 2, 1), date(2026, 2, 28)),
        (date(2026, 3, 1), date(2026, 3, 31)),
    ]
    assert [p.is_partial for p in periods] == [True, False, True]
    assert [p.is_complete for p in periods] == [False, True, False]
    assert periods[1].total_days == 28


def test_activity_local_date_follows_dst_offset() -> None:
    riga = ZoneInfo("Europe/Riga")
    day = date(2026, 3, 29)
    activities = [
        # 2026-03-28 22:30 UTC = 2026-03-29 00:30 EET (+02:00).
        _activity(datetime(2026, 3, 28, 22, 30, tzinfo=UTC), distance=1000.0),
        # 2026-03-29 22:30 UTC = 2026-03-30 01:30 EEST (+03:00).
        _activity(datetime(2026, 3, 29, 22, 30, tzinfo=UTC), distance=2000.0),
    ]

    period = calculate_period_summary(
        activities, start=day, end=day, coverage=_cover(day, day), tz=riga
    )

    assert period.by_category["running"].activity_count == 1
    assert period.by_category["running"].distance_m == 1000.0


def _six_week_fixture() -> tuple[date, date, list[dict[str, object]]]:
    as_of = date(2026, 8, 30)
    week_starts = [date(2026, 7, 20) + timedelta(weeks=index) for index in range(6)]
    weekly_distances = [100000.0, 100000.0, 100000.0, 0.0, 0.0, 100000.0]
    activities: list[dict[str, object]] = []
    for week_start, distance in zip(week_starts, weekly_distances, strict=True):
        if distance == 0.0:
            continue
        activities.append(
            _activity(
                datetime.combine(week_start + timedelta(days=1), datetime.min.time(), tzinfo=UTC),
                distance=distance,
                duration=6000,
                elevation_gain=200.0,
                training_load=100.0,
            )
        )
    return as_of, date(2026, 7, 20), activities


def test_athlete_summary_weekly_stats_and_consecutive_four_weeks() -> None:
    as_of, start, activities = _six_week_fixture()

    summary = calculate_athlete_summary(
        activities,
        as_of=as_of,
        lookback_days=42,
        coverage=_cover(start, as_of),
        recovery=RecoveryQualityResult(as_of=as_of),
        tz=UTC,
    )

    assert summary.complete_week_count == 6
    running = summary.by_category["running"]
    assert running.weekly.complete_week_count == 6
    assert running.weekly.distance_week_count == 6
    assert running.weekly.mean_distance_m == pytest.approx(400000.0 / 6)
    assert running.weekly.median_distance_m == 100000.0
    assert running.weekly.mean_session_count == pytest.approx(4 / 6)
    assert running.weekly.median_session_count == 1.0

    sustained = summary.sustained_four_week_running
    # Four separated best weeks would total 400 km; only consecutive
    # weeks count, so the first four complete weeks total 300 km.
    assert sustained.distance_m == 300000.0
    assert sustained.start_date == date(2026, 7, 20)
    assert sustained.end_date == date(2026, 8, 16)
    assert sustained.weeks_used == 4

    assert summary.coverage is not None
    assert summary.coverage.status == COVERAGE_COMPLETE
    assert summary.coverage.covered_days == 42
    assert summary.coverage.total_days == 42


def test_athlete_summary_reports_longest_run_only_when_window_is_qualified() -> None:
    as_of = date(2026, 8, 30)
    lookback = 90
    start = as_of - timedelta(days=lookback - 1)
    activities = [
        _activity(
            datetime(2026, 8, 1, 6, tzinfo=UTC),
            distance=42000.0,
            duration=15000,
            elevation_gain=1800.0,
        )
    ]

    summary = calculate_athlete_summary(
        activities,
        as_of=as_of,
        lookback_days=lookback,
        coverage=_cover(start, as_of),
        recovery=RecoveryQualityResult(as_of=as_of),
        tz=UTC,
    )

    ninety = next(w for w in summary.longest_run_windows if w.window_days == 90)
    year = next(w for w in summary.longest_run_windows if w.window_days == 365)
    assert ninety.qualified is True
    assert ninety.longest_distance_m == 42000.0
    assert ninety.longest_duration_s == 15000
    assert ninety.longest_elevation_gain_m == 1800.0
    assert year.qualified is False
    assert year.reason == "window_exceeds_requested_range"
    assert year.longest_distance_m is None


def test_athlete_summary_excludes_partial_and_uncovered_weeks() -> None:
    as_of = date(2026, 8, 30)
    # 42-day request but coverage starts one week late.
    activities = [_activity(datetime(2026, 8, 11, 6, tzinfo=UTC), distance=9000.0)]

    summary = calculate_athlete_summary(
        activities,
        as_of=as_of,
        lookback_days=42,
        coverage=_cover(date(2026, 7, 27), as_of),
        recovery=RecoveryQualityResult(as_of=as_of),
        tz=UTC,
    )

    assert summary.complete_week_count == 5
    assert summary.coverage is not None
    assert summary.coverage.status == COVERAGE_PARTIAL
    assert summary.coverage.covered_start == date(2026, 7, 27)
    assert summary.by_category["running"].weekly.complete_week_count == 5
    assert summary.sustained_four_week_running.distance_m == 9000.0


def test_history_dataclasses_are_frozen_with_documented_fields() -> None:
    period = calculate_period_summary(
        [],
        start=date(2026, 8, 3),
        end=date(2026, 8, 9),
        coverage=_cover(date(2026, 8, 3), date(2026, 8, 9)),
        tz=UTC,
    )
    names = {field.name for field in dataclasses.fields(period)}
    assert {
        "start_date",
        "end_date",
        "included_start",
        "included_end",
        "is_partial",
        "is_complete",
        "coverage_status",
        "covered_days",
        "total_days",
        "by_category",
    } <= names
    with pytest.raises(dataclasses.FrozenInstanceError):
        period.is_complete = False  # type: ignore[misc]
