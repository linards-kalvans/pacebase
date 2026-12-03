"""Pure goal-progress analytics tests.

Progress uses the same category summaries and clean-coverage intervals as
the history reads. Incomplete, open and unknown periods never become a
failure; target verdicts require both a completed calendar period and
complete source coverage.
"""

from __future__ import annotations

from datetime import UTC, date, datetime

from pacebase.analytics.goals import (
    PROGRESS_AFTER_DEADLINE,
    PROGRESS_IN_PROGRESS,
    PROGRESS_NOT_MEASURABLE,
    PROGRESS_NOT_STARTED,
    PROGRESS_PERIOD_COMPLETE,
    TARGET_AT_LEAST,
    TARGET_AT_MOST,
    TARGET_RANGE,
    build_goal_progress,
    plan_goal_progress,
)
from pacebase.analytics.history import calculate_period_summary
from pacebase.domain.entities import Activity, DatasetCoverage, Goal


def _activity(day: str, distance_m: float, activity_type: str = "run") -> dict[str, object]:
    return {
        "start_time": datetime.fromisoformat(f"{day}T08:00:00+00:00"),
        "activity_type": activity_type,
        "distance": distance_m,
        "duration": 3600,
        "elevation_gain": 100.0,
        "training_load": 50.0,
    }


def _summary(
    start: date,
    end: date,
    activities: list[dict[str, object]] | None = None,
    covered: bool = True,
):
    coverage = [DatasetCoverage(dataset="activities", start=start, end=end)] if covered else []
    return calculate_period_summary(
        activities or [],
        start=start,
        end=end,
        coverage=coverage,
        tz=UTC,
    )


def _volume_goal(**overrides: object) -> Goal:
    values: dict[str, object] = {
        "id": 7,
        "event": "Weekly volume",
        "goal_type": "volume",
        "status": "active",
        "metric": "run_distance",
        "unit": "m",
        "period": "calendar_week",
        "target_min": 35000.0,
        "target_max": 45000.0,
    }
    values.update(overrides)
    return Goal(**values)  # type: ignore[arg-type]


def test_in_progress_week_reports_elapsed_and_no_target_verdict() -> None:
    goal = _volume_goal()
    as_of = date(2026, 8, 12)  # Wednesday
    activities = [
        _activity("2026-08-10", 10000.0),
        _activity("2026-08-11", 15000.0),
        _activity("2026-08-12", 12000.0),
    ]
    plan = plan_goal_progress(goal, as_of=as_of)
    assert plan.window is not None
    summary = _summary(plan.window.start, plan.window.data_end, activities)  # type: ignore[arg-type]

    result = build_goal_progress(
        goal, as_of=as_of, plan=plan, summary=summary, timezone_name="Europe/Riga"
    )

    assert result.period_start == date(2026, 8, 10)
    assert result.period_end == date(2026, 8, 16)
    assert result.total_days == 7
    assert result.elapsed_days == 3
    assert result.remaining_days == 4
    assert result.is_period_complete is False
    assert result.actual == 37000.0
    assert result.coverage.status == "complete"
    assert result.target_met is None
    assert result.progress_status == PROGRESS_IN_PROGRESS
    assert result.target_comparison == TARGET_RANGE


def test_completed_covered_week_reaches_a_target_verdict() -> None:
    goal = _volume_goal()
    as_of = date(2026, 8, 20)
    activities = [
        _activity("2026-08-10", 20000.0),
        _activity("2026-08-12", 20000.0),
    ]
    plan = plan_goal_progress(goal, as_of=as_of, period_start=date(2026, 8, 10))
    summary = _summary(date(2026, 8, 10), date(2026, 8, 16), activities)

    result = build_goal_progress(goal, as_of=as_of, plan=plan, summary=summary, timezone_name="UTC")

    assert result.is_period_complete is True
    assert result.remaining_days == 0
    assert result.actual == 40000.0
    assert result.target_met is True
    assert result.progress_status == PROGRESS_PERIOD_COMPLETE


def test_completed_covered_week_with_no_activities_is_known_zero() -> None:
    goal = _volume_goal()
    as_of = date(2026, 8, 20)
    plan = plan_goal_progress(goal, as_of=as_of, period_start=date(2026, 8, 10))
    summary = _summary(date(2026, 8, 10), date(2026, 8, 16))

    result = build_goal_progress(goal, as_of=as_of, plan=plan, summary=summary, timezone_name="UTC")

    assert result.actual == 0.0
    assert result.target_met is False


def test_unknown_coverage_keeps_actual_unknown_and_suppresses_verdict() -> None:
    goal = _volume_goal()
    as_of = date(2026, 8, 20)
    plan = plan_goal_progress(goal, as_of=as_of, period_start=date(2026, 8, 10))
    summary = _summary(date(2026, 8, 10), date(2026, 8, 16), covered=False)

    result = build_goal_progress(goal, as_of=as_of, plan=plan, summary=summary, timezone_name="UTC")

    assert result.actual is None
    assert result.coverage.status == "uncovered"
    assert result.target_met is None
    assert "coverage_incomplete" in result.reasons
    assert "actual_unknown_without_complete_coverage" in result.reasons


def test_partial_coverage_suppresses_target_verdict() -> None:
    goal = _volume_goal()
    as_of = date(2026, 8, 20)
    plan = plan_goal_progress(goal, as_of=as_of, period_start=date(2026, 8, 10))
    summary = calculate_period_summary(
        [_activity("2026-08-10", 40000.0)],
        start=date(2026, 8, 10),
        end=date(2026, 8, 16),
        coverage=[
            DatasetCoverage(dataset="activities", start=date(2026, 8, 10), end=date(2026, 8, 11))
        ],
        tz=UTC,
    )

    result = build_goal_progress(goal, as_of=as_of, plan=plan, summary=summary, timezone_name="UTC")

    assert result.coverage.status == "partial"
    assert result.actual == 40000.0
    assert result.target_met is None
    assert "coverage_incomplete" in result.reasons


def test_open_once_period_has_unknown_remaining_days_and_no_failure() -> None:
    goal = _volume_goal(
        period="once",
        effective_start=date(2026, 8, 1),
        target_min=100000.0,
        target_max=None,
    )
    as_of = date(2026, 8, 10)
    plan = plan_goal_progress(goal, as_of=as_of)
    assert plan.window is not None
    summary = _summary(date(2026, 8, 1), date(2026, 8, 10), [_activity("2026-08-05", 42000.0)])

    result = build_goal_progress(goal, as_of=as_of, plan=plan, summary=summary, timezone_name="UTC")

    assert result.period_is_open is True
    assert result.total_days is None
    assert result.elapsed_days == 10
    assert result.remaining_days is None
    assert result.is_period_complete is False
    assert result.actual == 42000.0
    assert result.target_met is None
    assert result.progress_status == PROGRESS_IN_PROGRESS
    assert result.target_comparison == TARGET_AT_LEAST


def test_once_period_with_earlier_explicit_start_clamps_to_effective_start() -> None:
    goal = _volume_goal(
        period="once",
        effective_start=date(2026, 8, 10),
        target_min=100000.0,
        target_max=None,
    )

    plan = plan_goal_progress(
        goal,
        as_of=date(2026, 8, 20),
        period_start=date(2026, 8, 1),
    )

    assert plan.status == PROGRESS_IN_PROGRESS
    assert plan.window is not None
    assert plan.window.start == date(2026, 8, 10)
    assert plan.window.data_end == date(2026, 8, 20)

    result = build_goal_progress(
        goal,
        as_of=date(2026, 8, 20),
        plan=plan,
        summary=_summary(date(2026, 8, 10), date(2026, 8, 20)),
        timezone_name="UTC",
    )

    assert result.period_start == date(2026, 8, 10)
    assert result.elapsed_days == 11


def test_once_period_with_earlier_explicit_start_is_not_started_before_effective_start() -> None:
    goal = _volume_goal(
        period="once",
        effective_start=date(2026, 8, 10),
        target_min=100000.0,
        target_max=None,
    )

    plan = plan_goal_progress(
        goal,
        as_of=date(2026, 8, 5),
        period_start=date(2026, 8, 1),
    )

    assert plan.status == PROGRESS_NOT_STARTED
    assert plan.window is not None
    assert plan.window.start == date(2026, 8, 10)


def test_passed_deadline_is_not_a_failure() -> None:
    goal = _volume_goal(target_date=date(2026, 8, 5))
    plan = plan_goal_progress(goal, as_of=date(2026, 8, 10))
    result = build_goal_progress(
        goal,
        as_of=date(2026, 8, 10),
        plan=plan,
        summary=None,
        timezone_name="UTC",
    )

    assert plan.status == PROGRESS_AFTER_DEADLINE
    assert result.progress_status == PROGRESS_AFTER_DEADLINE
    assert result.target_met is None
    assert "goal_deadline_passed" in result.reasons


def test_race_is_not_measurable_and_incomplete_performance_stays_unknown() -> None:
    race = Goal(event="UTMB", target_date=date(2027, 8, 1), goal_type="race")
    race_plan = plan_goal_progress(race, as_of=date(2026, 8, 10))
    race_result = build_goal_progress(
        race,
        as_of=date(2026, 8, 10),
        plan=race_plan,
        summary=None,
        timezone_name="UTC",
    )
    assert race_result.progress_status == PROGRESS_NOT_MEASURABLE
    assert "race_progress_limited_to_event_details" in race_result.reasons
    assert race_result.days_until_target is not None

    performance = Goal(
        event="10k benchmark",
        goal_type="performance",
        effective_start=date(2026, 8, 1),
    )
    performance_plan = plan_goal_progress(performance, as_of=date(2026, 8, 10))
    performance_result = build_goal_progress(
        performance,
        as_of=date(2026, 8, 10),
        plan=performance_plan,
        summary=None,
        timezone_name="UTC",
    )
    assert performance_result.progress_status == PROGRESS_NOT_MEASURABLE
    assert "performance_benchmark_requires_positive_distance" in performance_result.reasons


def _performance_goal(**overrides: object) -> Goal:
    values: dict[str, object] = {
        "id": 9,
        "event": "10k benchmark",
        "goal_type": "performance",
        "status": "active",
        "distance_m": 10000.0,
        "category": "running",
        "target_time_s": 2700,
        "period": "once",
        "effective_start": date(2026, 8, 1),
        "target_date": date(2026, 8, 31),
    }
    values.update(overrides)
    return Goal(**values)  # type: ignore[arg-type]


def test_performance_benchmark_uses_fastest_exact_whole_activity() -> None:
    goal = _performance_goal()
    as_of = date(2026, 8, 31)
    plan = plan_goal_progress(goal, as_of=as_of)
    summary = _summary(date(2026, 8, 1), date(2026, 8, 31), covered=True)
    activities = [
        Activity(activity_type="run", distance=10000.0, duration=2800),
        Activity(activity_type="run", distance=10000.0, duration=2650),
        # Not exact: no guessed tolerance is applied.
        Activity(activity_type="run", distance=10000.5, duration=2500),
        # Not fully recorded.
        Activity(activity_type="run", distance=10000.0, duration=None),
        # Wrong category.
        Activity(activity_type="ride", distance=10000.0, duration=2400),
    ]

    result = build_goal_progress(
        goal,
        as_of=as_of,
        plan=plan,
        summary=summary,
        timezone_name="UTC",
        activities=activities,
    )

    assert result.actual == 2650.0
    assert result.actual_unit == "s"
    assert result.target_comparison == TARGET_AT_MOST
    assert result.target_met is True
    assert result.progress_status == PROGRESS_PERIOD_COMPLETE


def test_performance_benchmark_without_comparable_activity_is_unknown() -> None:
    goal = _performance_goal()
    as_of = date(2026, 8, 31)
    plan = plan_goal_progress(goal, as_of=as_of)
    summary = _summary(date(2026, 8, 1), date(2026, 8, 31), covered=True)
    activities = [
        Activity(activity_type="run", distance=10000.5, duration=2500),
        Activity(activity_type="run", distance=10000.0, duration=None),
    ]

    result = build_goal_progress(
        goal,
        as_of=as_of,
        plan=plan,
        summary=summary,
        timezone_name="UTC",
        activities=activities,
    )

    assert result.actual is None
    assert result.target_met is None
    assert "no_comparable_benchmark_activity" in result.reasons


def test_performance_actual_survives_incomplete_coverage_but_not_a_verdict() -> None:
    goal = _performance_goal()
    as_of = date(2026, 8, 31)
    plan = plan_goal_progress(goal, as_of=as_of)
    summary = _summary(date(2026, 8, 1), date(2026, 8, 31), covered=False)
    activities = [Activity(activity_type="run", distance=10000.0, duration=2500)]

    result = build_goal_progress(
        goal,
        as_of=as_of,
        plan=plan,
        summary=summary,
        timezone_name="UTC",
        activities=activities,
    )

    assert result.actual == 2500.0
    assert result.coverage.status == "uncovered"
    assert result.target_met is None
    assert "coverage_incomplete" in result.reasons


def test_performance_actual_survives_incomplete_window_but_not_a_verdict() -> None:
    goal = _performance_goal()
    as_of = date(2026, 8, 15)
    plan = plan_goal_progress(goal, as_of=as_of)
    summary = _summary(date(2026, 8, 1), date(2026, 8, 15), covered=True)
    activities = [Activity(activity_type="run", distance=10000.0, duration=2500)]

    result = build_goal_progress(
        goal,
        as_of=as_of,
        plan=plan,
        summary=summary,
        timezone_name="UTC",
        activities=activities,
    )

    assert result.actual == 2500.0
    assert result.is_period_complete is False
    assert result.target_met is None


def test_pre_effective_recurring_period_is_not_a_deadline_failure() -> None:
    goal = _volume_goal(effective_start=date(2026, 9, 1))
    as_of = date(2026, 8, 10)
    plan = plan_goal_progress(goal, as_of=as_of)

    assert plan.status == PROGRESS_NOT_STARTED
    assert plan.window is not None
    result = build_goal_progress(
        goal,
        as_of=as_of,
        plan=plan,
        summary=None,
        timezone_name="UTC",
    )

    assert result.progress_status == PROGRESS_NOT_STARTED
    assert "goal_deadline_passed" not in result.reasons
    assert result.elapsed_days == 0
    assert result.remaining_days == result.total_days


def test_empty_count_metric_outside_coverage_is_unknown_not_zero() -> None:
    goal = Goal(
        id=10,
        event="Strength consistency",
        goal_type="consistency",
        status="active",
        metric="strength_session_count",
        unit="count",
        period="calendar_week",
        target_min=3,
    )
    as_of = date(2026, 8, 20)
    plan = plan_goal_progress(goal, as_of=as_of, period_start=date(2026, 8, 10))

    uncovered = _summary(date(2026, 8, 10), date(2026, 8, 16), covered=False)
    unknown = build_goal_progress(
        goal,
        as_of=as_of,
        plan=plan,
        summary=uncovered,
        timezone_name="UTC",
    )
    assert unknown.actual is None
    assert "actual_unknown_without_complete_coverage" in unknown.reasons

    observed = _summary(
        date(2026, 8, 10),
        date(2026, 8, 16),
        [_activity("2026-08-12", 0.0, activity_type="weighttraining")],
        covered=False,
    )
    counted = build_goal_progress(
        goal,
        as_of=as_of,
        plan=plan,
        summary=observed,
        timezone_name="UTC",
    )
    assert counted.actual == 1.0
    assert counted.target_met is None


def test_month_period_uses_calendar_month_bounds() -> None:
    goal = _volume_goal(period="calendar_month", target_min=None, target_max=100000.0)
    plan = plan_goal_progress(goal, as_of=date(2026, 8, 15))
    assert plan.window is not None
    assert plan.window.start == date(2026, 8, 1)
    assert plan.window.end == date(2026, 8, 31)
