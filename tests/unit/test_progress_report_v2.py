"""Focused tests for the composed progress report (coaching-v2 section 2.4).

All fixtures are synthetic and offline. Tests cover category-specific metrics,
period boundary comparability, partial/missing coverage disclosure, optional
section unavailability, and reuse of the existing adherence and goal contracts.
"""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest

from pacebase.analytics.goals import PROGRESS_AFTER_DEADLINE
from pacebase.analytics.progress_report_v2 import (
    METHOD,
    REASON_ADHERENCE_INPUT_NOT_SUPPLIED,
    REASON_BENCHMARK_INPUT_NOT_SUPPLIED,
    REASON_COMPARISON_COVERAGE_INCOMPLETE,
    REASON_COMPARISON_EXCEEDS_AS_OF,
    REASON_COMPARISON_NOT_OBSERVED,
    REASON_CURRENT_COVERAGE_INCOMPLETE,
    REASON_CURRENT_EXCEEDS_AS_OF,
    REASON_CURRENT_NOT_OBSERVED,
    REASON_GOALS_ANCHOR_ONLY,
    REASON_GOALS_INPUT_NOT_SUPPLIED,
    REASON_GOALS_TIMEZONE_REQUIRED,
    REASON_INTENSITY_INPUT_NOT_SUPPLIED,
    REASON_NO_ACTIVE_GOALS,
    REASON_PERIOD_LENGTHS_NOT_COMPARABLE,
    REASON_PERIODS_OVERLAP,
    RELATION_CALENDAR_EQUIVALENT,
    RELATION_EQUAL_LENGTH,
    SCHEMA_VERSION,
    AdherenceInput,
    build_progress_report,
)
from pacebase.domain.entities import (
    Activity,
    DatasetCoverage,
    Goal,
    PlannedWorkout,
    PlanWeek,
    TrainingPlan,
)

WEEK_START = date(2026, 3, 2)
WEEK_END = date(2026, 3, 8)


def _activity(
    day: date,
    *,
    distance: float | None = 10_000.0,
    duration: int | None = 3600,
    ascent: float | None = 100.0,
    activity_type: str = "run",
) -> Activity:
    return Activity(
        source="intervals",
        external_id=f"{day.isoformat()}-{activity_type}-{distance}-{duration}",
        activity_type=activity_type,
        start_time=datetime(day.year, day.month, day.day, 8, 0, tzinfo=UTC),
        distance=distance,
        duration=duration,
        elevation_gain=ascent,
    )


def _coverage(*ranges: tuple[date, date]) -> list[DatasetCoverage]:
    return [DatasetCoverage(dataset="activities", start=start, end=end) for start, end in ranges]


def _report(
    activities: list[Activity],
    *,
    start: date = WEEK_START,
    end: date = WEEK_END,
    coverage: list[DatasetCoverage] | None = None,
    as_of: date | None = None,
    comparison_start: date | None = None,
    comparison_end: date | None = None,
    adherence: AdherenceInput | None = None,
    goals: list[Goal] | None = None,
    intensity: dict[str, object] | None = None,
    benchmarks: dict[str, object] | None = None,
):
    if coverage is None:
        coverage = _coverage((start, end))
    return build_progress_report(
        activities,
        start=start,
        end=end,
        coverage=coverage,
        tz=UTC,
        as_of=as_of,
        comparison_start=comparison_start,
        comparison_end=comparison_end,
        adherence=adherence,
        goals=goals,
        intensity=intensity,
        benchmarks=benchmarks,
    )


def _volume_goal(*, status: str = "active") -> Goal:
    return Goal(
        id=7,
        event="Weekly volume",
        goal_type="volume",
        status=status,
        metric="run_distance",
        unit="m",
        period="calendar_week",
        target_min=10_000.0,
    )


# ---------------------------------------------------------------------------
# Current period and category-specific metrics
# ---------------------------------------------------------------------------


def test_reports_category_specific_distance_without_mixed_sport_total() -> None:
    activities = [
        _activity(WEEK_START, distance=10_000.0),
        _activity(WEEK_START, distance=20_000.0, activity_type="ride"),
        _activity(
            WEEK_START,
            distance=None,
            duration=1800,
            ascent=None,
            activity_type="weighttraining",
        ),
    ]

    report = _report(activities)

    assert report.schema_version == SCHEMA_VERSION == "1.0"
    assert report.method == METHOD
    assert report.requested_start == WEEK_START
    assert report.requested_end == WEEK_END
    assert report.as_of == WEEK_END
    running = report.current.by_category["running"]
    cycling = report.current.by_category["cycling"]
    strength = report.current.by_category["strength"]
    assert running.distance_m == 10_000.0
    assert cycling.distance_m == 20_000.0
    assert running.elevation_gain_m == 100.0
    assert cycling.elevation_gain_m == 100.0
    assert strength.activity_count == 1
    assert strength.distance_m is None
    assert report.current.coverage_status == "complete"


def test_duplicate_activity_identity_counts_once() -> None:
    first = _activity(WEEK_START, distance=10_000.0)
    duplicate = Activity(
        source=first.source,
        external_id=first.external_id,
        activity_type=first.activity_type,
        start_time=first.start_time,
        distance=20_000.0,
        duration=first.duration,
        elevation_gain=first.elevation_gain,
    )

    report = _report([first, duplicate])

    running = report.current.by_category["running"]
    assert running.activity_count == 1
    assert running.distance_m == 10_000.0


def test_missing_distance_stays_none_and_is_not_zero() -> None:
    report = _report([_activity(WEEK_START, distance=None)])

    running = report.current.by_category["running"]
    assert running.activity_count == 1
    assert running.distance_m is None
    assert running.duration_s == 3600


def test_uncovered_period_does_not_report_zero_distance() -> None:
    report = _report([], coverage=[])

    assert report.current.coverage_status == "uncovered"
    assert report.current.by_category["running"].activity_count == 0
    assert report.current.by_category["running"].distance_m is None
    assert "current_coverage_incomplete" in report.warnings


# ---------------------------------------------------------------------------
# Comparison boundaries
# ---------------------------------------------------------------------------


def test_equal_length_comparison_is_comparable_when_fully_covered() -> None:
    comparison_start = date(2026, 2, 23)
    comparison_end = date(2026, 3, 1)
    coverage = _coverage((WEEK_START, WEEK_END), (comparison_start, comparison_end))
    activities = [
        _activity(WEEK_START, distance=10_000.0),
        _activity(comparison_start, distance=8_000.0),
    ]

    report = _report(
        activities,
        coverage=coverage,
        comparison_start=comparison_start,
        comparison_end=comparison_end,
    )

    assert report.comparison is not None
    assert report.comparison_status.requested is True
    assert report.comparison_status.comparable is True
    assert report.comparison_status.relationship == RELATION_EQUAL_LENGTH
    assert report.comparison_status.totals_comparable is True
    assert report.comparison_status.reasons == ()
    assert report.current.by_category["running"].distance_m == 10_000.0
    assert report.comparison.by_category["running"].distance_m == 8_000.0


def test_calendar_equivalent_months_compare_despite_different_day_counts() -> None:
    current_start = date(2026, 3, 1)
    current_end = date(2026, 3, 31)
    comparison_start = date(2026, 2, 1)
    comparison_end = date(2026, 2, 28)
    coverage = _coverage((current_start, current_end), (comparison_start, comparison_end))

    report = _report(
        [],
        start=current_start,
        end=current_end,
        coverage=coverage,
        as_of=current_end,
        comparison_start=comparison_start,
        comparison_end=comparison_end,
    )

    assert report.comparison_status.comparable is True
    assert report.comparison_status.relationship == RELATION_CALENDAR_EQUIVALENT
    assert report.comparison_status.totals_comparable is True


def test_unequal_non_calendar_periods_are_not_comparable() -> None:
    comparison_start = date(2026, 2, 20)
    comparison_end = date(2026, 2, 28)  # 9 days, not a whole month
    coverage = _coverage((WEEK_START, WEEK_END), (comparison_start, comparison_end))

    report = _report(
        [],
        coverage=coverage,
        comparison_start=comparison_start,
        comparison_end=comparison_end,
    )

    assert report.comparison_status.comparable is False
    assert report.comparison_status.totals_comparable is False
    assert report.comparison_status.relationship is None
    assert REASON_PERIOD_LENGTHS_NOT_COMPARABLE in report.comparison_status.reasons


def test_overlapping_comparison_is_not_comparable() -> None:
    report = _report(
        [],
        coverage=_coverage((WEEK_START, WEEK_END)),
        comparison_start=date(2026, 3, 5),
        comparison_end=date(2026, 3, 11),
        as_of=date(2026, 3, 15),
    )

    assert report.comparison_status.comparable is False
    assert report.comparison_status.totals_comparable is False
    assert REASON_PERIODS_OVERLAP in report.comparison_status.reasons


def test_comparison_beyond_as_of_is_not_comparable() -> None:
    report = _report(
        [],
        coverage=_coverage((WEEK_START, WEEK_END)),
        comparison_start=date(2026, 3, 9),
        comparison_end=date(2026, 3, 15),
        as_of=WEEK_END,
    )

    assert report.comparison_status.comparable is False
    assert REASON_COMPARISON_EXCEEDS_AS_OF in report.comparison_status.reasons


def test_current_period_beyond_as_of_is_partial_and_blocks_totals_comparison() -> None:
    comparison_start = date(2026, 2, 23)
    comparison_end = date(2026, 3, 1)
    current_start = date(2026, 3, 2)
    current_end = date(2026, 3, 8)
    coverage = _coverage((current_start, current_end), (comparison_start, comparison_end))

    report = _report(
        [],
        start=current_start,
        end=current_end,
        coverage=coverage,
        as_of=date(2026, 3, 5),
        comparison_start=comparison_start,
        comparison_end=comparison_end,
    )

    assert report.comparison_status.comparable is True
    assert report.comparison_status.totals_comparable is False
    assert REASON_CURRENT_EXCEEDS_AS_OF in report.comparison_status.warnings
    assert REASON_CURRENT_EXCEEDS_AS_OF in report.warnings


def test_current_summary_excludes_activities_after_as_of() -> None:
    report = _report(
        [
            _activity(WEEK_START, distance=10_000.0),
            _activity(date(2026, 3, 7), distance=99_000.0),
        ],
        as_of=date(2026, 3, 5),
        coverage=_coverage((WEEK_START, WEEK_END)),
    )

    assert report.current.observed_start == WEEK_START
    assert report.current.observed_end == date(2026, 3, 5)
    assert report.current.is_partial is True
    assert report.current.summary is not None
    assert report.current.summary.end_date == date(2026, 3, 5)
    assert report.current.by_category["running"].distance_m == 10_000.0


def test_comparison_summary_excludes_activities_after_as_of() -> None:
    comparison_start = date(2026, 3, 9)
    comparison_end = date(2026, 3, 15)
    as_of = date(2026, 3, 12)
    report = _report(
        [
            _activity(WEEK_START, distance=10_000.0),
            _activity(comparison_start, distance=5_000.0),
            _activity(date(2026, 3, 14), distance=99_000.0),
        ],
        coverage=_coverage((WEEK_START, WEEK_END), (comparison_start, comparison_end)),
        as_of=as_of,
        comparison_start=comparison_start,
        comparison_end=comparison_end,
    )

    assert report.comparison is not None
    assert report.comparison.observed_end == as_of
    assert report.comparison.is_partial is True
    assert report.comparison.summary is not None
    assert report.comparison.summary.end_date == as_of
    assert report.comparison.by_category["running"].distance_m == 5_000.0
    assert report.comparison_status.comparable is False
    assert REASON_COMPARISON_EXCEEDS_AS_OF in report.comparison_status.reasons


def test_comparison_wholly_after_as_of_is_not_observed_without_fabricated_totals() -> None:
    comparison_start = date(2026, 3, 9)
    comparison_end = date(2026, 3, 15)
    report = _report(
        [_activity(WEEK_START, distance=10_000.0)],
        coverage=_coverage((WEEK_START, WEEK_END), (comparison_start, comparison_end)),
        as_of=WEEK_END,
        comparison_start=comparison_start,
        comparison_end=comparison_end,
    )

    assert report.comparison is not None
    assert report.comparison.summary is None
    assert report.comparison.is_observed is False
    assert report.comparison.observed_start is None
    assert report.comparison.observed_end is None
    assert report.comparison.is_partial is True
    assert report.comparison.by_category == {}
    assert report.comparison.coverage_status is None
    assert REASON_COMPARISON_NOT_OBSERVED in report.comparison_status.reasons
    assert REASON_COMPARISON_NOT_OBSERVED in report.warnings


def test_partial_comparison_coverage_blocks_totals_comparison() -> None:
    comparison_start = date(2026, 2, 23)
    comparison_end = date(2026, 3, 1)
    coverage = _coverage(
        (WEEK_START, WEEK_END),
        (date(2026, 2, 25), comparison_end),
    )

    report = _report(
        [],
        coverage=coverage,
        comparison_start=comparison_start,
        comparison_end=comparison_end,
    )

    assert report.comparison is not None
    assert report.comparison.coverage_status == "partial"
    assert report.comparison_status.comparable is True
    assert report.comparison_status.totals_comparable is False
    assert REASON_COMPARISON_COVERAGE_INCOMPLETE in report.comparison_status.warnings


def test_comparison_pair_must_be_supplied_together() -> None:
    with pytest.raises(ValueError, match="supplied together"):
        _report([], comparison_start=date(2026, 2, 23))


def test_as_of_before_start_reports_unobserved_current_period() -> None:
    report = _report([], as_of=date(2026, 3, 1))

    assert report.current.summary is None
    assert report.current.is_observed is False
    assert report.current.observed_start is None
    assert report.current.coverage_status is None
    assert report.comparison is None
    assert report.comparison_status.requested is False
    assert REASON_CURRENT_NOT_OBSERVED in report.warnings


def test_as_of_before_start_does_not_claim_incomplete_current_coverage() -> None:
    report = _report([], as_of=date(2026, 3, 1))

    # An unstarted period has no observed coverage; it is not "incomplete".
    assert REASON_CURRENT_COVERAGE_INCOMPLETE not in report.warnings
    assert report.intensity.available is False
    assert report.intensity.reason == REASON_CURRENT_NOT_OBSERVED
    assert report.benchmarks.available is False
    assert report.benchmarks.reason == REASON_CURRENT_NOT_OBSERVED


def test_as_of_before_start_still_classifies_an_observed_comparison() -> None:
    comparison_start = date(2026, 2, 23)
    comparison_end = date(2026, 3, 1)
    report = _report(
        [],
        coverage=_coverage((comparison_start, comparison_end)),
        as_of=date(2026, 3, 1),
        comparison_start=comparison_start,
        comparison_end=comparison_end,
    )

    assert report.current.summary is None
    assert report.comparison is not None and report.comparison.summary is not None
    status = report.comparison_status
    assert status.requested is True
    assert status.comparable is True
    assert status.relationship == RELATION_EQUAL_LENGTH
    # No totals comparison without an observed current period.
    assert status.totals_comparable is False
    assert status.reasons == ()
    assert REASON_CURRENT_EXCEEDS_AS_OF in status.warnings


# ---------------------------------------------------------------------------
# Optional sections and reused contracts
# ---------------------------------------------------------------------------


def test_unavailable_optional_sections_are_explicit() -> None:
    report = _report([])

    assert report.adherence.available is False
    assert report.adherence.reason == REASON_ADHERENCE_INPUT_NOT_SUPPLIED
    assert report.adherence.payload is None
    assert report.intensity.available is False
    assert report.intensity.reason == REASON_INTENSITY_INPUT_NOT_SUPPLIED
    assert report.benchmarks.available is False
    assert report.benchmarks.reason == REASON_BENCHMARK_INPUT_NOT_SUPPLIED
    assert report.goals.available is False
    assert report.goals.reason == REASON_GOALS_INPUT_NOT_SUPPLIED
    assert report.goals.goals == ()


def test_adherence_composition_reuses_plan_adherence_payload() -> None:
    workout = PlannedWorkout(
        scheduled_date=WEEK_START,
        sport="running",
        workout_type="easy",
        distance_min_m=10_000.0,
        distance_max_m=10_000.0,
    )
    plan = TrainingPlan(
        id=1,
        title="Test plan",
        weeks=[PlanWeek(week_start=WEEK_START, workouts=[workout])],
        current_revision=1,
    )
    report = _report(
        [_activity(WEEK_START, distance=10_000.0)],
        adherence=AdherenceInput(plan=plan, current_revision=1),
    )

    assert report.adherence.available is True
    assert report.adherence.reason is None
    payload = report.adherence.payload
    assert payload is not None
    assert payload["totals"]["actual"]["distance_m"] == 10_000.0
    assert payload["totals"]["planned_to_date"]["distance_m"] == 10_000.0
    assert payload["provider_coverage"]["status"] == "complete"


def test_adherence_coverage_is_partial_when_period_extends_beyond_as_of() -> None:
    workout = PlannedWorkout(
        scheduled_date=WEEK_START,
        sport="running",
        workout_type="easy",
        distance_min_m=10_000.0,
        distance_max_m=10_000.0,
    )
    plan = TrainingPlan(
        id=1,
        title="Test plan",
        weeks=[PlanWeek(week_start=WEEK_START, workouts=[workout])],
        current_revision=1,
    )

    report = _report(
        [_activity(WEEK_START, distance=10_000.0)],
        as_of=date(2026, 3, 5),
        adherence=AdherenceInput(plan=plan, current_revision=1),
    )

    payload = report.adherence.payload
    assert payload is not None
    assert payload["provider_coverage"]["status"] == "partial"
    assert payload["provider_coverage"]["is_complete"] is False
    assert payload["provider_coverage"]["observed_start"] == "2026-03-02"
    assert payload["provider_coverage"]["observed_end"] == "2026-03-05"
    assert payload["provider_coverage"]["total_days"] == 7
    assert payload["provider_coverage"]["observed_total_days"] == 4


def test_goal_progress_is_composed_for_active_goals_only() -> None:
    activities = [_activity(WEEK_START, distance=12_000.0)]
    report = _report(
        activities,
        goals=[_volume_goal(), _volume_goal(status="completed")],
    )

    assert report.goals.available is True
    assert report.goals.excluded_inactive_count == 1
    assert len(report.goals.goals) == 1
    result = report.goals.goals[0]
    assert result.actual == 12_000.0
    assert result.target_met is True
    assert result.progress_status == "period_complete"


def test_recurring_goal_uses_report_window_not_later_as_of() -> None:
    goal = Goal(
        id=8,
        event="Monthly volume",
        goal_type="volume",
        status="active",
        metric="run_distance",
        unit="m",
        period="calendar_month",
        target_min=10_000.0,
    )
    report = _report(
        [
            _activity(date(2026, 3, 10), distance=12_000.0),
            _activity(date(2026, 6, 1), distance=1_000.0),
        ],
        start=date(2026, 3, 1),
        end=date(2026, 3, 31),
        as_of=date(2026, 6, 30),
        goals=[goal],
    )

    assert len(report.goals.goals) == 1
    result = report.goals.goals[0]
    assert result.period_start == date(2026, 3, 1)
    assert result.period_end == date(2026, 3, 31)
    assert result.actual == 12_000.0
    assert result.target_met is True


def test_recurring_goal_anchor_after_deadline_reports_after_deadline() -> None:
    goal = Goal(
        id=11,
        event="Past monthly volume",
        goal_type="volume",
        status="active",
        metric="run_distance",
        unit="m",
        period="calendar_month",
        target_min=10_000.0,
        target_date=date(2026, 3, 31),
    )
    report = _report(
        [],
        start=date(2026, 4, 1),
        end=date(2026, 4, 30),
        as_of=date(2026, 5, 15),
        goals=[goal],
    )

    assert len(report.goals.goals) == 1
    result = report.goals.goals[0]
    assert result.progress_status == PROGRESS_AFTER_DEADLINE
    assert "goal_deadline_passed" in result.reasons
    assert result.actual is None


def test_goal_progress_is_unavailable_without_timezone() -> None:
    report = build_progress_report(
        [],
        start=WEEK_START,
        end=WEEK_END,
        coverage=_coverage((WEEK_START, WEEK_END)),
        goals=[_volume_goal(), _volume_goal(status="completed")],
    )

    assert report.goals.available is False
    assert report.goals.reason == REASON_GOALS_TIMEZONE_REQUIRED
    assert report.goals.goals == ()
    assert report.goals.excluded_inactive_count == 1
    assert REASON_GOALS_TIMEZONE_REQUIRED in report.warnings


def test_seasonal_report_discloses_anchor_only_goal_coverage() -> None:
    report = _report(
        [],
        start=WEEK_START,
        end=date(2026, 5, 31),
        as_of=date(2026, 5, 31),
        goals=[_volume_goal()],
    )

    assert report.goals.available is True
    assert REASON_GOALS_ANCHOR_ONLY in report.warnings


def test_anchor_only_warning_detects_calendar_week_boundary_crossing() -> None:
    report = _report(
        [],
        start=date(2026, 3, 1),  # Sunday, previous anchor week
        end=date(2026, 3, 7),  # six-day window still crosses two weeks
        as_of=date(2026, 3, 7),
        goals=[_volume_goal()],
    )

    assert REASON_GOALS_ANCHOR_ONLY in report.warnings


def test_anchor_only_warning_absent_when_report_matches_anchor_week() -> None:
    report = _report(
        [],
        start=WEEK_START,
        end=WEEK_END,
        as_of=WEEK_END,
        goals=[_volume_goal()],
    )

    assert REASON_GOALS_ANCHOR_ONLY not in report.warnings


def test_late_month_anchor_after_deadline_day_still_evaluates_goal_period() -> None:
    goal = Goal(
        id=12,
        event="Deadline month",
        goal_type="volume",
        status="active",
        metric="run_distance",
        unit="m",
        period="calendar_month",
        target_min=10_000.0,
        target_date=date(2026, 3, 30),
    )
    report = _report(
        [_activity(date(2026, 3, 10), distance=12_000.0)],
        start=date(2026, 3, 31),  # anchor day after deadline, same month
        end=date(2026, 3, 31),
        as_of=date(2026, 3, 31),
        coverage=_coverage((date(2026, 3, 1), date(2026, 3, 31))),
        goals=[goal],
    )

    result = report.goals.goals[0]
    assert result.progress_status != PROGRESS_AFTER_DEADLINE
    assert result.period_start == date(2026, 3, 1)
    assert result.period_end == date(2026, 3, 30)
    assert result.actual == 12_000.0
    assert result.target_met is True


def test_late_week_anchor_after_deadline_day_still_evaluates_goal_period() -> None:
    goal = Goal(
        id=13,
        event="Deadline week",
        goal_type="volume",
        status="active",
        metric="run_distance",
        unit="m",
        period="calendar_week",
        target_min=10_000.0,
        target_date=date(2026, 3, 7),  # Saturday
    )
    report = _report(
        [_activity(date(2026, 3, 3), distance=12_000.0)],
        start=date(2026, 3, 8),  # Sunday, after deadline but same anchor week
        end=date(2026, 3, 8),
        as_of=date(2026, 3, 8),
        coverage=_coverage((date(2026, 3, 2), date(2026, 3, 8))),
        goals=[goal],
    )

    result = report.goals.goals[0]
    assert result.progress_status != PROGRESS_AFTER_DEADLINE
    assert result.period_start == date(2026, 3, 2)
    assert result.period_end == date(2026, 3, 7)
    assert result.actual == 12_000.0
    assert result.target_met is True


def test_no_active_goals_is_a_known_empty_section() -> None:
    report = _report([], goals=[_volume_goal(status="completed")])

    assert report.goals.available is True
    assert report.goals.goals == ()
    assert report.goals.excluded_inactive_count == 1
    assert REASON_NO_ACTIVE_GOALS in report.warnings


def test_performance_goal_uses_only_in_window_activities() -> None:
    goal = Goal(
        id=9,
        event="10k benchmark",
        goal_type="performance",
        status="active",
        category="running",
        distance_m=10_000.0,
        target_time_s=3_000,
        period="once",
        effective_start=date(2026, 3, 1),
        target_date=date(2026, 3, 31),
    )
    report = _report(
        [
            _activity(date(2026, 3, 3), distance=10_000.0, duration=3_000),
            _activity(date(2026, 3, 20), distance=10_000.0, duration=2_000),
        ],
        goals=[goal],
    )

    assert report.goals.available is True
    assert len(report.goals.goals) == 1
    # The faster activity is after as_of and must not leak into the benchmark.
    assert report.goals.goals[0].actual == 3_000.0


def test_supplied_intensity_and_benchmark_payloads_are_forwarded() -> None:
    report = _report(
        [],
        intensity={"known_seconds": 120.0, "coverage": 0.5},
        benchmarks={"selected": ["10k"]},
    )

    assert report.intensity.available is True
    assert report.intensity.payload == {"known_seconds": 120.0, "coverage": 0.5}
    assert report.benchmarks.available is True
    assert report.benchmarks.payload == {"selected": ["10k"]}


def test_comparison_is_optional_and_not_requested_by_default() -> None:
    report = _report([])

    assert report.comparison is None
    assert report.comparison_status.requested is False
    assert report.comparison_status.comparable is False
    assert report.comparison_status.reasons == ()


def test_precomputed_adherence_payload_is_forwarded() -> None:
    report = build_progress_report(
        [],
        start=WEEK_START,
        end=WEEK_END,
        coverage=_coverage((WEEK_START, WEEK_END)),
        tz=UTC,
        adherence_payload={"totals": {"actual": {"distance_m": 1000.0}}},
    )

    assert report.adherence.available is True
    assert report.adherence.reason is None
    assert report.adherence.payload == {"totals": {"actual": {"distance_m": 1000.0}}}


def test_adherence_payload_and_input_are_mutually_exclusive() -> None:
    plan = TrainingPlan(id=1, title="Test plan", weeks=[])
    with pytest.raises(ValueError, match="not both"):
        build_progress_report(
            [],
            start=WEEK_START,
            end=WEEK_END,
            coverage=_coverage((WEEK_START, WEEK_END)),
            tz=UTC,
            adherence=AdherenceInput(plan=plan),
            adherence_payload={"totals": {}},
        )


def test_explicit_adherence_reason_reports_unavailability() -> None:
    report = build_progress_report(
        [],
        start=WEEK_START,
        end=WEEK_END,
        coverage=_coverage((WEEK_START, WEEK_END)),
        tz=UTC,
        adherence_reason="adherence_window_exceeds_limit",
    )

    assert report.adherence.available is False
    assert report.adherence.reason == "adherence_window_exceeds_limit"
    assert report.adherence.payload is None


def test_short_report_discloses_recurring_goal_period_mismatch() -> None:
    goal = Goal(
        id=14,
        event="Monthly volume",
        goal_type="volume",
        status="active",
        metric="run_distance",
        unit="m",
        period="calendar_month",
        target_min=10_000.0,
    )
    report = _report(
        [],
        start=date(2026, 3, 10),
        end=date(2026, 3, 12),
        as_of=date(2026, 3, 12),
        coverage=_coverage((date(2026, 3, 1), date(2026, 3, 31))),
        goals=[goal],
    )

    assert report.goals.available is True
    assert REASON_GOALS_ANCHOR_ONLY in report.warnings
