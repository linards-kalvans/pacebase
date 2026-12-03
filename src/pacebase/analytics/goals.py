"""Deterministic progress for measurable goals.

The module is pure: it consumes the athlete-local calendar window, the
shared period summary (which already resolves activity categories and clean
coverage intervals) and the goal definition. It never queries SQL and never
turns an open, unknown or partially covered period into a failure.

Recurring goals use Monday–Sunday calendar weeks or calendar months in the
athlete timezone supplied by the caller. ``once`` goals use an explicit
effective start and an optional target date; an open one-off period reports
elapsed days with an unknown remaining count.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta

from pacebase.analytics.history import (
    COVERAGE_COMPLETE,
    CategorySummary,
    PeriodSummary,
)
from pacebase.domain.activity_categories import ActivityCategory
from pacebase.domain.entities import Activity, Goal

GOAL_PROGRESS_SCHEMA_VERSION = "1.0"

PROGRESS_NOT_MEASURABLE = "not_measurable"
PROGRESS_AFTER_DEADLINE = "after_deadline"
PROGRESS_NOT_STARTED = "not_started"
PROGRESS_IN_PROGRESS = "in_progress"
PROGRESS_PERIOD_COMPLETE = "period_complete"

_MEASURABLE_GOAL_TYPES = frozenset({"volume", "consistency"})
_RECURRING_PERIODS = frozenset({"calendar_week", "calendar_month"})
_COUNT_METRICS = frozenset({"run_session_count", "strength_session_count"})

_METRIC_ATTRIBUTES: dict[str, tuple[ActivityCategory, str]] = {
    "run_distance": ("running", "distance_m"),
    "run_duration": ("running", "duration_s"),
    "run_elevation_gain": ("running", "elevation_gain_m"),
    "run_session_count": ("running", "activity_count"),
    "strength_session_count": ("strength", "activity_count"),
}

TARGET_AT_LEAST = "at_least"
TARGET_AT_MOST = "at_most"
TARGET_RANGE = "range"


@dataclass(frozen=True, kw_only=True)
class GoalPeriodWindow:
    """The calendar period being evaluated and the data range observed."""

    start: date
    end: date | None
    data_end: date | None
    is_open: bool


@dataclass(frozen=True, kw_only=True)
class GoalProgressPlan:
    """Resolved period plus a status when no measurable summary applies."""

    window: GoalPeriodWindow | None = None
    status: str = PROGRESS_NOT_MEASURABLE
    reasons: tuple[str, ...] = ()


@dataclass(frozen=True, kw_only=True)
class GoalProgressCoverage:
    """Coverage proven for the observed part of the goal period."""

    status: str = "unknown"
    covered_days: int | None = None
    total_days: int | None = None


@dataclass(frozen=True, kw_only=True)
class GoalProgressResult:
    """One goal's progress for an athlete-local calendar period."""

    schema_version: str = GOAL_PROGRESS_SCHEMA_VERSION
    goal_id: int | None = None
    event: str = ""
    goal_type: str = "race"
    goal_status: str = "active"
    priority: str | None = None
    category: str | None = None
    terrain: str | None = None
    notes: str | None = None
    metric: str | None = None
    unit: str | None = None
    period: str | None = None
    target_min: float | None = None
    target_max: float | None = None
    target_comparison: str | None = None
    target_date: date | None = None
    days_until_target: int | None = None
    distance_m: float | None = None
    ascent_m: float | None = None
    target_time_s: int | None = None
    completion_objective: str | None = None
    event_url: str | None = None
    as_of: date | None = None
    timezone: str | None = None
    period_start: date | None = None
    period_end: date | None = None
    period_is_open: bool | None = None
    total_days: int | None = None
    elapsed_days: int | None = None
    remaining_days: int | None = None
    is_period_complete: bool | None = None
    actual: float | None = None
    actual_unit: str | None = None
    coverage: GoalProgressCoverage = field(default_factory=GoalProgressCoverage)
    target_met: bool | None = None
    progress_status: str = PROGRESS_NOT_MEASURABLE
    reasons: list[str] = field(default_factory=list)


def _week_bounds(day: date) -> tuple[date, date]:
    start = day - timedelta(days=day.weekday())
    return start, start + timedelta(days=6)


def _month_bounds(day: date) -> tuple[date, date]:
    start = day.replace(day=1)
    if start.month == 12:
        next_start = date(start.year + 1, 1, 1)
    else:
        next_start = date(start.year, start.month + 1, 1)
    return start, next_start - timedelta(days=1)


def _period_bounds(period: str, day: date) -> tuple[date, date]:
    if period == "calendar_week":
        return _week_bounds(day)
    return _month_bounds(day)


def plan_goal_progress(
    goal: Goal,
    *,
    as_of: date,
    period_start: date | None = None,
) -> GoalProgressPlan:
    """Resolve the period and status without fetching activities.

    Race progress stays limited to event details. Performance goals use an
    explicit whole-activity distance/time benchmark. A period that has not
    reached ``effective_start`` is ``not_started``, distinct from a passed
    deadline. An open one-off period is valid and reports unknown remaining
    days.
    """
    if goal.goal_type == "performance":
        missing_reason = _performance_missing_reason(goal)
        if missing_reason is not None:
            return GoalProgressPlan(
                status=PROGRESS_NOT_MEASURABLE,
                reasons=(missing_reason,),
            )
        return _plan_goal_window(goal, as_of=as_of, period_start=period_start)

    if goal.goal_type not in _MEASURABLE_GOAL_TYPES:
        return GoalProgressPlan(
            status=PROGRESS_NOT_MEASURABLE,
            reasons=("race_progress_limited_to_event_details",),
        )

    if goal.metric is None or goal.period is None:
        return GoalProgressPlan(
            status=PROGRESS_NOT_MEASURABLE,
            reasons=("metric_and_period_required",),
        )

    return _plan_goal_window(goal, as_of=as_of, period_start=period_start)


def _performance_missing_reason(goal: Goal) -> str | None:
    if goal.distance_m is None or goal.distance_m <= 0:
        return "performance_benchmark_requires_positive_distance"
    if goal.category is None:
        return "performance_benchmark_requires_category"
    if goal.target_time_s is None:
        return "performance_benchmark_requires_target_time"
    if goal.period is None:
        return "performance_benchmark_requires_period"
    return None


def _plan_goal_window(
    goal: Goal,
    *,
    as_of: date,
    period_start: date | None,
) -> GoalProgressPlan:
    if (
        goal.effective_start is not None
        and goal.target_date is not None
        and goal.target_date < goal.effective_start
    ):
        return GoalProgressPlan(
            status=PROGRESS_NOT_MEASURABLE,
            reasons=("target_date_before_effective_start",),
        )

    if goal.period == "once":
        start = period_start or goal.effective_start
        if start is None:
            return GoalProgressPlan(
                status=PROGRESS_NOT_MEASURABLE,
                reasons=("effective_start_required",),
            )
        if goal.effective_start is not None and start < goal.effective_start:
            start = goal.effective_start
        end = goal.target_date
        if end is not None and end < start:
            return GoalProgressPlan(
                status=PROGRESS_NOT_MEASURABLE,
                reasons=("target_date_before_effective_start",),
            )
        if as_of < start:
            return GoalProgressPlan(
                window=GoalPeriodWindow(
                    start=start,
                    end=end,
                    data_end=None,
                    is_open=end is None,
                ),
                status=PROGRESS_NOT_STARTED,
            )
        candidate_end: date = end if end is not None and end <= as_of else as_of
        data_end: date | None = candidate_end if candidate_end >= start else None
        return GoalProgressPlan(
            window=GoalPeriodWindow(
                start=start,
                end=end,
                data_end=data_end,
                is_open=end is None,
            ),
            status=PROGRESS_IN_PROGRESS,
        )

    if goal.period not in _RECURRING_PERIODS:
        return GoalProgressPlan(
            status=PROGRESS_NOT_MEASURABLE,
            reasons=("unsupported_period",),
        )

    if goal.effective_start is not None and as_of < goal.effective_start:
        reference = period_start or goal.effective_start
        start, end = _period_bounds(goal.period, reference)
        start = max(start, goal.effective_start)
        if goal.target_date is not None and end > goal.target_date:
            end = goal.target_date
        if end < start:
            return GoalProgressPlan(
                status=PROGRESS_NOT_MEASURABLE,
                reasons=("target_date_before_effective_start",),
            )
        return GoalProgressPlan(
            window=GoalPeriodWindow(
                start=start,
                end=end,
                data_end=None,
                is_open=False,
            ),
            status=PROGRESS_NOT_STARTED,
        )

    if period_start is None and goal.target_date is not None and as_of > goal.target_date:
        return GoalProgressPlan(
            status=PROGRESS_AFTER_DEADLINE,
            reasons=("goal_deadline_passed",),
        )

    reference = period_start if period_start is not None else as_of
    start, end = _period_bounds(goal.period, reference)
    if goal.effective_start is not None and start < goal.effective_start:
        start = goal.effective_start
    if goal.target_date is not None and end > goal.target_date:
        end = goal.target_date
    if end < start:
        return GoalProgressPlan(
            status=PROGRESS_NOT_MEASURABLE,
            reasons=("target_date_before_effective_start",),
        )
    if not _goal_window_allowed(goal, start):
        return GoalProgressPlan(
            status=PROGRESS_AFTER_DEADLINE,
            reasons=("goal_deadline_passed",),
        )
    data_end = min(end, as_of)
    return GoalProgressPlan(
        window=GoalPeriodWindow(
            start=start,
            end=end,
            data_end=data_end if data_end >= start else None,
            is_open=False,
        ),
        status=PROGRESS_IN_PROGRESS,
    )


def _goal_window_allowed(goal: Goal, start: date) -> bool:
    return goal.target_date is None or start <= goal.target_date


def _target_comparison(goal: Goal) -> str | None:
    if goal.target_min is not None and goal.target_max is not None:
        return TARGET_RANGE
    if goal.target_min is not None:
        return TARGET_AT_LEAST
    if goal.target_max is not None:
        return TARGET_AT_MOST
    return None


def _target_met(goal: Goal, actual: float) -> bool:
    if goal.target_min is not None and actual < goal.target_min:
        return False
    return not (goal.target_max is not None and actual > goal.target_max)


def _metric_value(summary: PeriodSummary, metric: str) -> float | None:
    category, attribute = _METRIC_ATTRIBUTES[metric]
    category_summary: CategorySummary = summary.by_category[category]
    value = getattr(category_summary, attribute)
    if value is None:
        return None
    if metric in _COUNT_METRICS and value == 0 and summary.coverage_status != COVERAGE_COMPLETE:
        # An empty observed count outside complete coverage is unknown, not
        # a proven zero-session period.
        return None
    return float(value)


def _benchmark_actual(goal: Goal, activities: Sequence[Activity] | None) -> float | None:
    """Return the fastest whole activity matching the exact benchmark.

    Only fully recorded activities with the exact benchmark distance and the
    explicit goal category qualify. No segment, personal-best or tolerance
    logic is applied.
    """
    if activities is None or goal.distance_m is None or goal.category is None:
        return None
    durations = [
        activity.duration
        for activity in activities
        if activity.category == goal.category
        and activity.distance == goal.distance_m
        and activity.duration is not None
    ]
    if not durations:
        return None
    return float(min(durations))


def build_goal_progress(
    goal: Goal,
    *,
    as_of: date,
    plan: GoalProgressPlan,
    summary: PeriodSummary | None,
    timezone_name: str | None,
    activities: Sequence[Activity] | None = None,
) -> GoalProgressResult:
    """Combine a resolved plan and its period summary into a result.

    ``activities`` are only consulted for a performance benchmark. They let
    the observed benchmark result stay available even when provider coverage
    is incomplete; the final verdict still requires a complete window and
    complete coverage.
    """
    reasons = list(plan.reasons)
    comparison: str | None
    if goal.goal_type == "performance" and goal.target_time_s is not None:
        comparison = TARGET_AT_MOST
    else:
        comparison = _target_comparison(goal)
    days_until_target = (goal.target_date - as_of).days if goal.target_date is not None else None

    if plan.window is None:
        return GoalProgressResult(
            goal_id=goal.id,
            event=goal.event,
            goal_type=goal.goal_type,
            goal_status=goal.status,
            priority=goal.priority,
            category=goal.category,
            terrain=goal.terrain,
            notes=goal.notes,
            metric=goal.metric,
            unit=goal.unit,
            period=goal.period,
            target_min=goal.target_min,
            target_max=goal.target_max,
            target_comparison=comparison,
            target_date=goal.target_date,
            days_until_target=days_until_target,
            distance_m=goal.distance_m,
            ascent_m=goal.ascent_m,
            target_time_s=goal.target_time_s,
            completion_objective=goal.completion_objective,
            event_url=goal.event_url,
            as_of=as_of,
            timezone=timezone_name,
            progress_status=plan.status,
            reasons=reasons,
        )

    window = plan.window
    total_days = (window.end - window.start).days + 1 if window.end is not None else None
    if as_of < window.start:
        elapsed_days = 0
        remaining_days = total_days
        is_complete = False
    elif window.end is None:
        elapsed_days = (as_of - window.start).days + 1
        remaining_days = None
        is_complete = False
    else:
        observed_end = min(as_of, window.end)
        elapsed_days = (observed_end - window.start).days + 1
        remaining_days = max(0, (window.end - as_of).days)
        is_complete = as_of >= window.end

    progress_status = plan.status
    if progress_status != PROGRESS_AFTER_DEADLINE:
        if as_of < window.start:
            progress_status = PROGRESS_NOT_STARTED
        elif is_complete:
            progress_status = PROGRESS_PERIOD_COMPLETE
        else:
            progress_status = PROGRESS_IN_PROGRESS

    coverage = GoalProgressCoverage()
    actual: float | None = None
    actual_unit = goal.unit
    target_met: bool | None = None

    if summary is None:
        if window.data_end is not None:
            reasons.append("period_summary_unavailable")
    else:
        coverage = GoalProgressCoverage(
            status=summary.coverage_status,
            covered_days=summary.covered_days,
            total_days=summary.total_days,
        )
        if summary.coverage_status != COVERAGE_COMPLETE and progress_status != PROGRESS_NOT_STARTED:
            reasons.append("coverage_incomplete")

    if goal.goal_type == "performance":
        actual_unit = "s"
        actual = _benchmark_actual(goal, activities)
        if actual is None and progress_status != PROGRESS_NOT_STARTED:
            reasons.append("no_comparable_benchmark_activity")
        if (
            is_complete
            and coverage.status == COVERAGE_COMPLETE
            and actual is not None
            and goal.target_time_s is not None
        ):
            target_met = actual <= goal.target_time_s
    elif summary is not None:
        if goal.metric is not None:
            actual = _metric_value(summary, goal.metric)
        if actual is None and progress_status != PROGRESS_NOT_STARTED:
            reasons.append("actual_unknown_without_complete_coverage")
        if is_complete and summary.coverage_status == COVERAGE_COMPLETE and actual is not None:
            target_met = _target_met(goal, actual)

    return GoalProgressResult(
        goal_id=goal.id,
        event=goal.event,
        goal_type=goal.goal_type,
        goal_status=goal.status,
        priority=goal.priority,
        category=goal.category,
        terrain=goal.terrain,
        notes=goal.notes,
        metric=goal.metric,
        unit=goal.unit,
        period=goal.period,
        target_min=goal.target_min,
        target_max=goal.target_max,
        target_comparison=comparison,
        target_date=goal.target_date,
        days_until_target=days_until_target,
        distance_m=goal.distance_m,
        ascent_m=goal.ascent_m,
        target_time_s=goal.target_time_s,
        completion_objective=goal.completion_objective,
        event_url=goal.event_url,
        as_of=as_of,
        timezone=timezone_name,
        period_start=window.start,
        period_end=window.end,
        period_is_open=window.is_open,
        total_days=total_days,
        elapsed_days=elapsed_days,
        remaining_days=remaining_days,
        is_period_complete=is_complete,
        actual=actual,
        actual_unit=actual_unit,
        coverage=coverage,
        target_met=target_met,
        progress_status=progress_status,
        reasons=reasons,
    )
