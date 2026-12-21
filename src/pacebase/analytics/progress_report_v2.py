"""Composed deterministic progress report for coaching-v2 section 2.4.

This module is a pure composition layer over the existing Phase 1 history and
Phase 2 adherence/goal-progress contracts. It never reads SQL, provider clients,
streams or an MCP transport, and it imports no adapters. The application service
loads activities, coverage, plans and goals once and receives one consistent
report instead of orchestrating several independent reads.

Call reduction
--------------
Without this composition a monthly/seasonal report needs separate calls for a
history summary, plan adherence and one goal-progress read per active goal,
followed by client-side assembly. The application service returns the same data
by calling ``build_progress_report`` once after a single activity/coverage load:

* the current observed :class:`PeriodSummary` (volume, frequency, per-category
  distance, duration and elevation, including strength);
* the optional comparison :class:`PeriodSummary` under an explicit
  comparability verdict;
* the existing ``build_plan_adherence`` payload when adherence inputs or an
  already-computed payload are supplied;
* progress for every supplied active goal using the existing
  ``plan_goal_progress`` / ``build_goal_progress`` contract.

The application service uses this composition. This module itself is pure and
performs no I/O.

Intensity and benchmark inputs are optional pass-through payloads supplied by
the integration layer from their own analytics. The caller is responsible for
computing them over the same requested windows and units; this module does not
revalidate their window semantics. They are reported as unavailable when absent
and are never invented here.

Adherence can be composed two ways. Supplying :class:`AdherenceInput` forwards
plan evidence to the existing ``build_plan_adherence`` contract. Supplying
``adherence_payload`` instead forwards an already-computed adherence payload
from that same contract; the two forms are mutually exclusive. An explicit
``adherence_reason`` reports why adherence is unavailable without fabricating a
payload. The integration layer prefers ``adherence_payload`` so the established
revision-aware plan adherence service remains the single adherence calculator.

Observed windows and as-of
--------------------------
Both the current and comparison periods expose the requested boundaries and the
observed slice actually aggregated. ``observed_start``/``observed_end`` are
as-of-clipped aggregation bounds, not proof that the source dataset covered
those days; proven coverage remains ``summary.coverage_status`` and
``summary.covered_days``. Activities after ``as_of`` never contribute to
totals. A period that extends beyond ``as_of`` is marked partial and its
summary ends at ``as_of``; a comparison wholly after ``as_of`` has no summary
rather than a fabricated zero. An ``as_of`` before ``start`` reports a wholly
unobserved current period with no summary and a
``current_period_not_observed`` warning; it does not also claim incomplete
current coverage. A supplied comparison is still classified independently, so
its relationship and comparison-specific reasons remain visible even though no
totals comparison is possible. ``as_of`` is an athlete-local calendar date, as
in the source history contract.

Comparability rules
-------------------
A comparison period must be either:

* equal length in days to the current period, or
* a whole-calendar-month range with the same month count (so January and
  February are calendar-equivalent even though they differ by three days).

Overlapping periods and a comparison that extends beyond the report ``as_of``
date are not comparable. A comparison wholly after ``as_of`` is additionally
reported as not observed with no summary. ``totals_comparable`` requires both
periods to be fully observed and both coverage statuses to be ``complete``.
Missing or partial coverage therefore suppresses a totals comparison instead of
being read as lower training.

Goal evaluation
---------------
Recurring goals (``calendar_week`` / ``calendar_month``) are evaluated for the
goal period anchored at ``goal_period_start``, which defaults to the report
``start``. This keeps a historical report tied to its own reporting window
rather than to whatever week or month contains ``as_of``. A multi-month or
seasonal report therefore covers only the anchor week/month for a recurring
goal, not the whole report window; the reverse also holds, so a report shorter
than the anchor week/month reports goal progress for days outside the report.
A warning names any mismatch between the report window and the applicable goal
period. ``once`` goals keep their existing ``effective_start`` semantics. Goal
progress requires an athlete timezone: with ``tz=None`` the goal section is
explicitly unavailable instead of silently using timestamp offsets. The existing
goal contract still decides completeness and suppresses verdicts without
complete coverage.

Category policy
---------------
All metrics stay per category. There is deliberately no mixed-sport distance
total: running, cycling, strength and the other approved categories are reported
separately. This mirrors the source :class:`PeriodSummary` contract.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta, tzinfo
from typing import Any

from pacebase.analytics.goals import (
    PROGRESS_AFTER_DEADLINE,
    GoalProgressPlan,
    GoalProgressResult,
    build_goal_progress,
    plan_goal_progress,
)
from pacebase.analytics.history import (
    COVERAGE_COMPLETE,
    CategorySummary,
    PeriodSummary,
    calculate_period_summary,
)
from pacebase.analytics.plan_adherence import (
    MAX_ADHERENCE_WINDOW_DAYS,
    build_plan_adherence,
)
from pacebase.domain.activity_categories import ActivityCategory
from pacebase.domain.entities import Activity, DatasetCoverage, Goal, TrainingPlan

SCHEMA_VERSION = "3.0"
METHOD = "progress_report_composition_v1"

RELATION_EQUAL_LENGTH = "equal_length"
RELATION_CALENDAR_EQUIVALENT = "calendar_equivalent"

REASON_PERIOD_LENGTHS_NOT_COMPARABLE = "period_lengths_not_comparable"
REASON_PERIODS_OVERLAP = "periods_overlap"
REASON_COMPARISON_EXCEEDS_AS_OF = "comparison_period_exceeds_as_of"
REASON_COMPARISON_NOT_OBSERVED = "comparison_period_not_observed"
REASON_CURRENT_NOT_OBSERVED = "current_period_not_observed"
REASON_CURRENT_EXCEEDS_AS_OF = "current_period_exceeds_as_of"
REASON_CURRENT_COVERAGE_INCOMPLETE = "current_coverage_incomplete"
REASON_COMPARISON_COVERAGE_INCOMPLETE = "comparison_coverage_incomplete"

REASON_ADHERENCE_INPUT_NOT_SUPPLIED = "adherence_input_not_supplied"
REASON_ADHERENCE_TIMEZONE_REQUIRED = "timezone_required_for_adherence"
REASON_ADHERENCE_WINDOW_EXCEEDS_LIMIT = "adherence_window_exceeds_limit"
REASON_ADHERENCE_NO_ACTIVE_PLAN = "no_active_plan_for_adherence"
REASON_ADHERENCE_SERVICE_UNAVAILABLE = "adherence_service_unavailable"
REASON_ADHERENCE_UNAVAILABLE = "adherence_unavailable"
REASON_INTENSITY_INPUT_NOT_SUPPLIED = "intensity_input_not_supplied"
REASON_BENCHMARK_INPUT_NOT_SUPPLIED = "benchmark_input_not_supplied"
REASON_GOALS_INPUT_NOT_SUPPLIED = "goals_not_supplied"
REASON_GOALS_TIMEZONE_REQUIRED = "timezone_required_for_goal_progress"
REASON_GOALS_ANCHOR_ONLY = "recurring_goals_cover_anchor_period_only"
REASON_NO_ACTIVE_GOALS = "no_active_goals"
REASON_GOAL_DEADLINE_PASSED = "goal_deadline_passed"

LIMITATIONS: tuple[str, ...] = (
    "metrics are category-specific; no mixed-sport distance total is produced",
    "comparison periods must be equal-length or whole-calendar-month equivalent",
    (
        "partial or missing coverage suppresses totals comparison; absent data is "
        "never interpreted as lower training"
    ),
    "adherence, intensity, benchmark and goal inputs are never fabricated when not supplied",
    (
        "intensity and benchmark pass-through payloads must be computed by the caller "
        "over matching windows and units"
    ),
    (
        "observed_start/observed_end are as-of-clipped aggregation bounds, not proven "
        "dataset coverage"
    ),
    (
        "recurring goal progress is anchored at goal_period_start (default report "
        "start); a report window that does not exactly match the anchor week/month "
        "(longer or shorter) reports goal progress for a different span, and one-off "
        "goals keep effective_start semantics"
    ),
    "goal progress is unavailable when no athlete timezone is supplied",
    "activities after as_of never contribute to observed period totals",
    "an as_of before the report start yields no current summary; future days are never observed",
    "the report is deterministic composition only; narrative interpretation remains external",
)


@dataclass(frozen=True, kw_only=True)
class PeriodComparison:
    """Explicit comparability verdict for two report periods.

    ``comparable`` covers boundary validity only. ``totals_comparable`` is the
    stronger flag that also requires both periods to be fully observed and both
    coverage statuses to be ``complete``. Consumers must use
    ``totals_comparable`` before presenting a numeric comparison.
    """

    requested: bool
    comparable: bool = False
    relationship: str | None = None
    totals_comparable: bool = False
    reasons: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True, kw_only=True)
class ObservedPeriod:
    """Requested calendar period plus the observed slice actually aggregated.

    ``summary`` is ``None`` only when the whole requested period lies after
    ``as_of``. In that case no metrics are fabricated. When ``is_partial`` is
    true the requested period extends beyond the observation cutoff and
    ``summary`` covers ``[requested_start, observed_end]`` only.

    ``observed_start``/``observed_end`` describe the aggregation window after
    clipping at ``as_of``. They are not evidence that the source dataset
    covered those dates. Use ``summary.coverage_status`` and
    ``summary.covered_days`` for proven coverage.
    """

    requested_start: date
    requested_end: date
    observed_start: date | None
    observed_end: date | None
    is_partial: bool
    summary: PeriodSummary | None

    @property
    def is_observed(self) -> bool:
        """Return ``True`` only when some part of the period was aggregated."""
        return self.summary is not None

    @property
    def coverage_status(self) -> str | None:
        """Proven coverage status, or ``None`` when nothing was observed.

        This is the source history coverage status for the clipped window, not
        a claim that ``observed_start``/``observed_end`` are themselves proven.
        """
        return None if self.summary is None else self.summary.coverage_status

    @property
    def by_category(self) -> Mapping[ActivityCategory, CategorySummary]:
        """Per-category metrics, empty when the period was wholly unobserved."""
        if self.summary is None:
            return {}
        return self.summary.by_category


@dataclass(frozen=True, kw_only=True)
class AdherenceSection:
    """Plan-versus-actual adherence, or an explicit reason it is unavailable."""

    available: bool
    reason: str | None = None
    payload: Mapping[str, Any] | None = None


@dataclass(frozen=True, kw_only=True)
class IntensitySection:
    """Optional intensity summary supplied by the intensity analytics layer."""

    available: bool
    reason: str | None = None
    payload: Mapping[str, Any] | None = None


@dataclass(frozen=True, kw_only=True)
class BenchmarkSection:
    """Optional benchmark/trend summary supplied by its own analytics layer."""

    available: bool
    reason: str | None = None
    payload: Mapping[str, Any] | None = None


@dataclass(frozen=True, kw_only=True)
class GoalsSection:
    """Progress for supplied active goals, using the existing goal contract."""

    available: bool
    reason: str | None = None
    goals: tuple[GoalProgressResult, ...] = ()
    excluded_inactive_count: int = 0


@dataclass(frozen=True, kw_only=True)
class AdherenceInput:
    """Inputs forwarded to ``build_plan_adherence`` for the current period.

    ``activities``, ``start``, ``end`` and ``as_of`` come from the outer report.
    Only the plan-specific fields belong here. ``provider_coverage`` defaults to
    a payload derived from the reported current-period coverage; supplying one
    overrides that derivation.
    """

    plan: TrainingPlan
    original_plan: TrainingPlan | None = None
    current_basis: str = "current"
    current_revision: int | None = None
    original_revision: int | None = None
    warnings: tuple[str, ...] = ()
    current_snapshot_available: bool = True
    provider_coverage: Mapping[str, Any] | None = None
    week_coverage: Mapping[date, Mapping[str, Any]] | None = None
    proven_manual_untracked_ids: tuple[int, ...] = ()
    manual_untracked_uncertain: bool = False
    manual_untracked_history_differs: bool = False
    manual_untracked_affected_weeks: tuple[date, ...] = ()
    absent_activity_identities: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True, kw_only=True)
class ProgressReport:
    """Versioned, deterministic monthly/seasonal reporting composition."""

    schema_version: str = SCHEMA_VERSION
    method: str = METHOD
    requested_start: date
    requested_end: date
    as_of: date
    timezone: str | None
    current: ObservedPeriod
    comparison: ObservedPeriod | None
    comparison_status: PeriodComparison
    adherence: AdherenceSection
    intensity: IntensitySection
    benchmarks: BenchmarkSection
    goals: GoalsSection
    warnings: tuple[str, ...] = ()
    limitations: tuple[str, ...] = LIMITATIONS


def _require_date(value: object, label: str) -> date:
    if type(value) is not date:
        raise TypeError(f"{label} must be a date, got {type(value).__name__}")
    return value


def _timezone_name(tz: tzinfo | None) -> str | None:
    if tz is None:
        return None
    return getattr(tz, "key", str(tz))


def _is_whole_calendar_month_range(start: date, end: date) -> bool:
    """Return ``True`` when the range runs from a month start to its last day."""
    return start.day == 1 and (end + timedelta(days=1)).day == 1


def _month_count(start: date, end: date) -> int:
    return (end.year - start.year) * 12 + end.month - start.month + 1


def _goal_anchor_bucket(period: str, day: date) -> tuple[date, date]:
    """Return the calendar week/month containing ``day``.

    Mirrors the recurring-period boundaries used by the goal contract so the
    report evaluates the same bucket that ``plan_goal_progress`` selects.
    """
    if period == "calendar_week":
        start = day - timedelta(days=day.weekday())
        return start, start + timedelta(days=6)
    if period == "calendar_month":
        start = day.replace(day=1)
        if start.month == 12:
            next_start = date(start.year + 1, 1, 1)
        else:
            next_start = date(start.year, start.month + 1, 1)
        return start, next_start - timedelta(days=1)
    raise ValueError(f"period must be calendar_week or calendar_month, got {period!r}")


def _relationship(
    current_start: date,
    current_end: date,
    comparison_start: date,
    comparison_end: date,
) -> str | None:
    if (current_end - current_start).days == (comparison_end - comparison_start).days:
        return RELATION_EQUAL_LENGTH
    if (
        _is_whole_calendar_month_range(current_start, current_end)
        and _is_whole_calendar_month_range(comparison_start, comparison_end)
        and _month_count(current_start, current_end)
        == _month_count(comparison_start, comparison_end)
    ):
        return RELATION_CALENDAR_EQUIVALENT
    return None


def _comparison_verdict(
    *,
    current_start: date,
    current_end: date,
    comparison_start: date,
    comparison_end: date,
    as_of: date,
    current_coverage_status: str | None,
    comparison_coverage_status: str | None,
) -> PeriodComparison:
    """Classify a well-formed comparison without requiring an observed current period.

    Boundary validation belongs to the caller. This helper also supports a
    wholly unobserved current period (``as_of < current_start``): the
    comparison is still classified on its own evidence, but ``totals_comparable``
    stays false because the current period itself was not observed.
    """
    reasons: set[str] = set()
    warnings: set[str] = set()
    relationship = _relationship(
        current_start,
        current_end,
        comparison_start,
        comparison_end,
    )
    if relationship is None:
        reasons.add(REASON_PERIOD_LENGTHS_NOT_COMPARABLE)
    if comparison_start <= current_end and current_start <= comparison_end:
        reasons.add(REASON_PERIODS_OVERLAP)
    if comparison_end > as_of:
        reasons.add(REASON_COMPARISON_EXCEEDS_AS_OF)
    if comparison_start > as_of:
        reasons.add(REASON_COMPARISON_NOT_OBSERVED)
    if current_end > as_of:
        warnings.add(REASON_CURRENT_EXCEEDS_AS_OF)
    if current_coverage_status is not None and current_coverage_status != COVERAGE_COMPLETE:
        warnings.add(REASON_CURRENT_COVERAGE_INCOMPLETE)
    if comparison_coverage_status is not None and comparison_coverage_status != COVERAGE_COMPLETE:
        warnings.add(REASON_COMPARISON_COVERAGE_INCOMPLETE)

    comparable = relationship is not None and not reasons
    coverage_complete = (
        current_coverage_status == COVERAGE_COMPLETE
        and comparison_coverage_status == COVERAGE_COMPLETE
    )
    totals_comparable = (
        comparable
        and current_start <= as_of
        and current_end <= as_of
        and comparison_end <= as_of
        and coverage_complete
    )
    return PeriodComparison(
        requested=True,
        comparable=comparable,
        relationship=relationship,
        totals_comparable=totals_comparable,
        reasons=tuple(sorted(reasons)),
        warnings=tuple(sorted(warnings)),
    )


def check_comparison_periods(
    *,
    current_start: date,
    current_end: date,
    comparison_start: date | None,
    comparison_end: date | None,
    as_of: date,
    current_coverage_status: str | None = None,
    comparison_coverage_status: str | None = None,
) -> PeriodComparison:
    """Validate and classify a comparison period against the current period.

    A malformed pair (only one bound supplied) or an inverted range raises
    ``ValueError``. A well-formed but non-comparable pair returns an explicit
    verdict instead of raising, so the rest of the report remains usable.
    Coverage statuses are required for ``totals_comparable``: an unassessed
    status is treated as unknown and suppresses a totals comparison. This helper
    requires ``as_of`` on or after ``current_start``; ``build_progress_report``
    handles an ``as_of`` before the current start as a wholly unobserved current
    period and classifies any comparison independently.
    """
    current_start = _require_date(current_start, "current_start")
    current_end = _require_date(current_end, "current_end")
    as_of = _require_date(as_of, "as_of")
    if current_start > current_end:
        raise ValueError("current_start must be on or before current_end")
    if as_of < current_start:
        raise ValueError("as_of must be on or after current_start")
    if comparison_start is None and comparison_end is None:
        return PeriodComparison(requested=False)
    if comparison_start is None or comparison_end is None:
        raise ValueError("comparison_start and comparison_end must be supplied together")
    comparison_start = _require_date(comparison_start, "comparison_start")
    comparison_end = _require_date(comparison_end, "comparison_end")
    if comparison_start > comparison_end:
        raise ValueError("comparison_start must be on or before comparison_end")

    return _comparison_verdict(
        current_start=current_start,
        current_end=current_end,
        comparison_start=comparison_start,
        comparison_end=comparison_end,
        as_of=as_of,
        current_coverage_status=current_coverage_status,
        comparison_coverage_status=comparison_coverage_status,
    )


def _history_row(activity: Activity) -> dict[str, Any]:
    """Map a domain activity to the row shape expected by history analytics."""
    return {
        "start_time": activity.start_time,
        "activity_type": activity.activity_type,
        "distance": activity.distance,
        "duration": activity.duration,
        "elevation_gain": activity.elevation_gain,
        "training_load": activity.metrics.get("garmin_training_load"),
    }


def _activity_local_date(activity: Activity, tz: tzinfo | None) -> date | None:
    start = activity.start_time
    if start is None:
        return None
    if not isinstance(start, datetime):
        raise TypeError(f"activity start_time must be a datetime, got {type(start).__name__}")
    if start.tzinfo is None:
        raise ValueError("activity start_time is naive (no tzinfo); tz-aware datetime required")
    return start.date() if tz is None else start.astimezone(tz).date()


def _unique_activities(activities: Sequence[Activity]) -> list[Activity]:
    """Keep the first row per stable ``(source, external_id)`` identity.

    Repository reads already return unique rows. Deduplicating here keeps the
    composition consistent with the platform identity rule and with the
    adherence contract, which counts an activity exactly once by identity.
    """
    by_identity: dict[tuple[str, str], Activity] = {}
    for activity in activities:
        by_identity.setdefault(activity.identity, activity)
    return list(by_identity.values())


def _observed_period(
    history_rows: list[dict[str, Any]],
    *,
    requested_start: date,
    requested_end: date,
    as_of: date,
    coverage: Sequence[DatasetCoverage],
    tz: tzinfo | None,
) -> ObservedPeriod:
    """Aggregate only the requested days on or before ``as_of``.

    The requested boundaries remain on the wrapper. A wholly future period has
    no summary and therefore no fabricated zero totals.
    """
    observed_end = min(requested_end, as_of)
    if observed_end < requested_start:
        return ObservedPeriod(
            requested_start=requested_start,
            requested_end=requested_end,
            observed_start=None,
            observed_end=None,
            is_partial=True,
            summary=None,
        )
    summary = calculate_period_summary(
        history_rows,
        start=requested_start,
        end=observed_end,
        coverage=coverage,
        tz=tz,
    )
    return ObservedPeriod(
        requested_start=requested_start,
        requested_end=requested_end,
        observed_start=requested_start,
        observed_end=observed_end,
        is_partial=observed_end < requested_end,
        summary=summary,
    )


def _provider_coverage_payload(
    current: ObservedPeriod,
    *,
    start: date,
    end: date,
    as_of: date,
) -> dict[str, Any]:
    summary = current.summary
    if summary is None:
        status = "uncovered"
        covered_days = 0
        observed_total_days = 0
    elif summary.coverage_status != COVERAGE_COMPLETE:
        status = summary.coverage_status
        covered_days = summary.covered_days
        observed_total_days = summary.total_days
    elif current.is_partial:
        # The requested period extends beyond observed data. Do not let the
        # adherence payload inherit a "complete" claim for future days.
        status = "partial"
        covered_days = summary.covered_days
        observed_total_days = summary.total_days
    else:
        status = summary.coverage_status
        covered_days = summary.covered_days
        observed_total_days = summary.total_days
    complete = status == COVERAGE_COMPLETE
    return {
        "dataset": "activities",
        "start": start.isoformat(),
        "end": end.isoformat(),
        "observed_start": (current.observed_start.isoformat() if current.observed_start else None),
        "observed_end": current.observed_end.isoformat() if current.observed_end else None,
        "as_of": as_of.isoformat(),
        "status": status,
        "covered_days": covered_days,
        "total_days": (end - start).days + 1,
        "observed_total_days": observed_total_days,
        "is_partial": not complete,
        "is_complete": complete,
    }


def _adherence_section(
    adherence: AdherenceInput | None,
    *,
    activities: Sequence[Activity],
    start: date,
    end: date,
    as_of: date,
    tz: tzinfo | None,
    current: ObservedPeriod,
) -> AdherenceSection:
    if adherence is None:
        return AdherenceSection(
            available=False,
            reason=REASON_ADHERENCE_INPUT_NOT_SUPPLIED,
        )
    if tz is None:
        return AdherenceSection(
            available=False,
            reason=REASON_ADHERENCE_TIMEZONE_REQUIRED,
        )
    if (end - start).days + 1 > MAX_ADHERENCE_WINDOW_DAYS:
        return AdherenceSection(
            available=False,
            reason=REASON_ADHERENCE_WINDOW_EXCEEDS_LIMIT,
        )

    provider_coverage = (
        dict(adherence.provider_coverage)
        if adherence.provider_coverage is not None
        else _provider_coverage_payload(current, start=start, end=end, as_of=as_of)
    )
    week_coverage = (
        {week: dict(payload) for week, payload in adherence.week_coverage.items()}
        if adherence.week_coverage is not None
        else None
    )
    payload = build_plan_adherence(
        plan=adherence.plan,
        original_plan=adherence.original_plan,
        activities=activities,
        start=start,
        end=end,
        as_of=as_of,
        tz=tz,
        current_basis=adherence.current_basis,
        current_revision=adherence.current_revision,
        original_revision=adherence.original_revision,
        warnings=adherence.warnings,
        current_snapshot_available=adherence.current_snapshot_available,
        provider_coverage=provider_coverage,
        week_coverage=week_coverage,
        proven_manual_untracked_ids=adherence.proven_manual_untracked_ids,
        manual_untracked_uncertain=adherence.manual_untracked_uncertain,
        manual_untracked_history_differs=adherence.manual_untracked_history_differs,
        manual_untracked_affected_weeks=adherence.manual_untracked_affected_weeks,
        absent_activity_identities=adherence.absent_activity_identities,
    )
    return AdherenceSection(available=True, payload=payload)


def _goal_progress(
    goal: Goal,
    *,
    activities: Sequence[Activity],
    coverage: Sequence[DatasetCoverage],
    history_rows: list[dict[str, Any]],
    as_of: date,
    tz: tzinfo | None,
    goal_period_start: date,
) -> GoalProgressResult:
    # Recurring goals belong to a calendar week/month. Anchor that period to
    # the report window instead of letting a later as_of select a different
    # week or month. One-off goals keep their existing effective_start rule.
    is_recurring = goal.period in {"calendar_week", "calendar_month"}
    anchor_start: date | None = None
    if is_recurring:
        assert goal.period is not None
        anchor_start, _ = _goal_anchor_bucket(goal.period, goal_period_start)
    if (
        is_recurring
        and goal.target_date is not None
        and anchor_start is not None
        and (anchor_start > goal.target_date)
    ):
        # Passing an anchor after the deadline would make the goal contract
        # report not_measurable (target before period). Compare the actual
        # anchored calendar period, not the raw anchor day, so a day late in
        # the deadline's own week/month still evaluates normally.
        plan = GoalProgressPlan(
            status=PROGRESS_AFTER_DEADLINE,
            reasons=(REASON_GOAL_DEADLINE_PASSED,),
        )
    else:
        period_start = goal_period_start if is_recurring else None
        plan = plan_goal_progress(goal, as_of=as_of, period_start=period_start)
    window = plan.window
    summary: PeriodSummary | None = None
    window_activities: list[Activity] | None = None
    if window is not None and window.data_end is not None:
        data_end = window.data_end
        summary = calculate_period_summary(
            history_rows,
            start=window.start,
            end=data_end,
            coverage=coverage,
            tz=tz,
        )
        if goal.goal_type == "performance":
            window_activities = []
            for activity in activities:
                local_day = _activity_local_date(activity, tz)
                if local_day is not None and window.start <= local_day <= data_end:
                    window_activities.append(activity)
    return build_goal_progress(
        goal,
        as_of=as_of,
        plan=plan,
        summary=summary,
        timezone_name=_timezone_name(tz),
        activities=window_activities,
    )


def _goals_section(
    goals: Sequence[Goal] | None,
    *,
    activities: Sequence[Activity],
    coverage: Sequence[DatasetCoverage],
    history_rows: list[dict[str, Any]],
    as_of: date,
    tz: tzinfo | None,
    goal_period_start: date,
) -> GoalsSection:
    if goals is None:
        return GoalsSection(
            available=False,
            reason=REASON_GOALS_INPUT_NOT_SUPPLIED,
        )
    active = [goal for goal in goals if goal.status == "active" and goal.deleted_at is None]
    excluded_inactive_count = len(goals) - len(active)
    if tz is None:
        # Goal periods are athlete-local calendar boundaries. Without a
        # timezone the history contract would use raw timestamp offsets, which
        # can shift a date across the goal boundary.
        return GoalsSection(
            available=False,
            reason=REASON_GOALS_TIMEZONE_REQUIRED,
            excluded_inactive_count=excluded_inactive_count,
        )
    results = tuple(
        _goal_progress(
            goal,
            activities=activities,
            coverage=coverage,
            history_rows=history_rows,
            as_of=as_of,
            tz=tz,
            goal_period_start=goal_period_start,
        )
        for goal in active
    )
    return GoalsSection(
        available=True,
        goals=results,
        excluded_inactive_count=excluded_inactive_count,
    )


def _recurring_goal_period_differs(
    active_goals: Sequence[Goal],
    *,
    anchor_day: date,
    report_start: date,
    report_end: date,
) -> bool:
    """Return ``True`` when the report window is not exactly a goal's anchor bucket.

    A recurring goal always covers the whole calendar week/month containing the
    anchor day. A report that is only part of that bucket therefore shows goal
    progress for days outside the report window, while a report that spans
    beyond the bucket shows goal progress for only the anchor period. Both
    mismatches are disclosed rather than left implicit.
    """
    for goal in active_goals:
        if goal.period not in {"calendar_week", "calendar_month"}:
            continue
        anchor_start, anchor_end = _goal_anchor_bucket(goal.period, anchor_day)
        if report_start != anchor_start or report_end != anchor_end:
            return True
    return False


def build_progress_report(
    activities: Sequence[Activity],
    *,
    start: date,
    end: date,
    coverage: Sequence[DatasetCoverage],
    tz: tzinfo | None = None,
    as_of: date | None = None,
    comparison_start: date | None = None,
    comparison_end: date | None = None,
    adherence: AdherenceInput | None = None,
    adherence_payload: Mapping[str, Any] | None = None,
    adherence_reason: str | None = None,
    goals: Sequence[Goal] | None = None,
    goal_period_start: date | None = None,
    intensity: Mapping[str, Any] | None = None,
    benchmarks: Mapping[str, Any] | None = None,
) -> ProgressReport:
    """Compose one deterministic progress report for ``[start, end]``.

    ``as_of`` defaults to ``end``. Activities after ``as_of`` never contribute:
    a requested period extending beyond ``as_of`` is clipped to the observed
    slice and marked partial. An ``as_of`` before ``start`` yields a wholly
    unobserved current period (``summary`` is ``None``) with
    ``current_period_not_observed``; it does not raise and no comparison totals
    are claimed. ``coverage`` is the clean dataset coverage used by the source
    history contract; it applies to both the current and comparison windows.

    Recurring goals are anchored at ``goal_period_start`` (default ``start``) so
    a historical report evaluates its own week/month, not the week/month that
    happens to contain ``as_of``. One-off goals keep ``effective_start``.

    ``adherence``, ``intensity`` and ``benchmarks`` are optional. Supplying
    ``intensity``/``benchmarks`` forwards an already-computed mapping from the
    corresponding analytics; the caller must use matching windows and units.
    Omitting them yields an explicit unavailable section. ``goals=None`` means
    goals were not requested; an empty sequence means goals were requested but
    none were supplied.

    ``adherence`` forwards plan inputs to ``build_plan_adherence``.
    ``adherence_payload`` forwards an already-computed payload from that same
    contract and is mutually exclusive with ``adherence``. ``adherence_reason``
    names why adherence is unavailable; it applies only when neither
    ``adherence`` nor ``adherence_payload`` is supplied.

    Activities are deduplicated by stable ``(source, external_id)`` identity,
    matching the adherence contract. A missing or naive ``start_time`` follows
    the history contract: missing start times cannot be aggregated and raise,
    while a present but unimportant metric stays ``None``.
    """
    start = _require_date(start, "start")
    end = _require_date(end, "end")
    if start > end:
        raise ValueError("start must be on or before end")
    if adherence is not None and adherence_payload is not None:
        raise ValueError("supply adherence or adherence_payload, not both")
    if as_of is None:
        as_of = end
    as_of = _require_date(as_of, "as_of")
    if goal_period_start is None:
        goal_period_start = start
    else:
        goal_period_start = _require_date(goal_period_start, "goal_period_start")

    unique_activities = _unique_activities(activities)
    history_rows = [_history_row(activity) for activity in unique_activities]
    current = _observed_period(
        history_rows,
        requested_start=start,
        requested_end=end,
        as_of=as_of,
        coverage=coverage,
        tz=tz,
    )

    comparison: ObservedPeriod | None = None
    if comparison_start is not None or comparison_end is not None:
        if comparison_start is None or comparison_end is None:
            raise ValueError("comparison_start and comparison_end must be supplied together")
        comparison_start = _require_date(comparison_start, "comparison_start")
        comparison_end = _require_date(comparison_end, "comparison_end")
        if comparison_start > comparison_end:
            raise ValueError("comparison_start must be on or before comparison_end")
        comparison = _observed_period(
            history_rows,
            requested_start=comparison_start,
            requested_end=comparison_end,
            as_of=as_of,
            coverage=coverage,
            tz=tz,
        )

    if as_of < start:
        # The current period has not started relative to the observation
        # cutoff. ``current.summary`` is already ``None``. Classify a requested
        # comparison independently so its relationship, coverage and
        # beyond-as-of reasons remain visible even though no totals comparison
        # can be claimed without an observed current period.
        if comparison_start is None:
            comparison_status = PeriodComparison(requested=False)
        else:
            assert comparison_end is not None
            comparison_status = _comparison_verdict(
                current_start=start,
                current_end=end,
                comparison_start=comparison_start,
                comparison_end=comparison_end,
                as_of=as_of,
                current_coverage_status=current.coverage_status,
                comparison_coverage_status=(
                    comparison.coverage_status if comparison is not None else None
                ),
            )
    else:
        comparison_status = check_comparison_periods(
            current_start=start,
            current_end=end,
            comparison_start=comparison_start,
            comparison_end=comparison_end,
            as_of=as_of,
            current_coverage_status=current.coverage_status,
            comparison_coverage_status=(
                comparison.coverage_status if comparison is not None else None
            ),
        )

    warnings: set[str] = set()
    if as_of < start:
        warnings.add(REASON_CURRENT_NOT_OBSERVED)
    if current.summary is not None and current.coverage_status != COVERAGE_COMPLETE:
        warnings.add(REASON_CURRENT_COVERAGE_INCOMPLETE)
    if end > as_of:
        warnings.add(REASON_CURRENT_EXCEEDS_AS_OF)
    if comparison is not None and comparison.summary is None:
        warnings.add(REASON_COMPARISON_NOT_OBSERVED)
    warnings.update(comparison_status.reasons)
    warnings.update(comparison_status.warnings)

    adherence_section = _adherence_section(
        adherence,
        activities=unique_activities,
        start=start,
        end=end,
        as_of=as_of,
        tz=tz,
        current=current,
    )
    if adherence_payload is not None:
        adherence_section = AdherenceSection(
            available=True,
            payload=dict(adherence_payload),
        )
    elif adherence is None and adherence_reason is not None:
        adherence_section = AdherenceSection(
            available=False,
            reason=adherence_reason,
        )
    goals_section = _goals_section(
        goals,
        activities=unique_activities,
        coverage=coverage,
        history_rows=history_rows,
        as_of=as_of,
        tz=tz,
        goal_period_start=goal_period_start,
    )
    if goals is not None and not goals_section.available and goals_section.reason:
        warnings.add(goals_section.reason)
    elif goals is not None and goals_section.available and not goals_section.goals:
        warnings.add(REASON_NO_ACTIVE_GOALS)
    if goals is not None and goals_section.available:
        active_recurring = [
            goal
            for goal in goals
            if goal.status == "active"
            and goal.deleted_at is None
            and goal.period in {"calendar_week", "calendar_month"}
        ]
        if _recurring_goal_period_differs(
            active_recurring,
            anchor_day=goal_period_start,
            report_start=start,
            report_end=end,
        ):
            warnings.add(REASON_GOALS_ANCHOR_ONLY)

    if intensity is None:
        intensity_section = IntensitySection(
            available=False,
            reason=(
                REASON_CURRENT_NOT_OBSERVED
                if current.summary is None
                else REASON_INTENSITY_INPUT_NOT_SUPPLIED
            ),
        )
    else:
        intensity_section = IntensitySection(available=True, payload=dict(intensity))

    if benchmarks is None:
        benchmark_section = BenchmarkSection(
            available=False,
            reason=(
                REASON_CURRENT_NOT_OBSERVED
                if current.summary is None
                else REASON_BENCHMARK_INPUT_NOT_SUPPLIED
            ),
        )
    else:
        benchmark_section = BenchmarkSection(available=True, payload=dict(benchmarks))

    return ProgressReport(
        requested_start=start,
        requested_end=end,
        as_of=as_of,
        timezone=_timezone_name(tz),
        current=current,
        comparison=comparison,
        comparison_status=comparison_status,
        adherence=adherence_section,
        intensity=intensity_section,
        benchmarks=benchmark_section,
        goals=goals_section,
        warnings=tuple(sorted(warnings)),
    )
