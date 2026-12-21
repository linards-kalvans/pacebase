"""Calendar history analytics — exact, rolling and bucketed training summaries.

This module is pure: it receives normalized activities and inclusive
coverage intervals and never touches SQL, streams or an MCP transport.
Coverage comes from clean completed dataset requests, so an activity-free
period reports zero provider-recorded activities only when the whole
period is covered by clean source history. Outside coverage, missing
totals stay ``None`` and are never fabricated as zero.

Calendar weeks are Monday–Sunday and months are the first–last day of the
calendar month in the athlete-local timezone. Activity dates are derived
from timezone-aware timestamps converted to that timezone, so DST changes
follow the local calendar rather than a fixed UTC offset.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, tzinfo
from statistics import median
from typing import Any

from pacebase.analytics.recovery_quality import RecoveryQualityResult
from pacebase.domain.activity_categories import (
    CATEGORY_ORDER,
    ActivityCategory,
    category_for_activity_type,
)
from pacebase.domain.entities import DatasetCoverage

GROUP_BY_CALENDAR_WEEK = "calendar_week"
GROUP_BY_CALENDAR_MONTH = "calendar_month"
VALID_GROUP_BY = frozenset({GROUP_BY_CALENDAR_WEEK, GROUP_BY_CALENDAR_MONTH})

COVERAGE_COMPLETE = "complete"
COVERAGE_PARTIAL = "partial"
COVERAGE_UNCOVERED = "uncovered"

SUSTAINED_FOUR_WEEK_METHOD = "max_total_distance_over_4_consecutive_complete_covered_weeks"


@dataclass(frozen=True, kw_only=True)
class CategorySummary:
    """Per-category aggregates for one period.

    ``activity_count`` and ``active_days`` are observed counts. Numeric
    totals are sums of reported values. When a period is fully covered
    but has no provider-recorded activities of the category, totals are
    zero for that clean covered source window; otherwise a missing
    aggregate is ``None`` (unknown), not zero.
    """

    activity_count: int = 0
    active_days: int = 0
    distance_m: float | None = None
    duration_s: int | None = None
    elevation_gain_m: float | None = None
    garmin_training_load: float | None = None
    garmin_training_load_sample_count: int = 0
    max_session_distance_m: float | None = None
    max_session_duration_s: int | None = None
    max_session_elevation_gain_m: float | None = None


@dataclass(frozen=True, kw_only=True)
class PeriodSummary:
    """One exact, rolling or calendar-aligned training period.

    ``start_date``/``end_date`` are the calendar boundaries (Monday–Sunday
    or first–last day of month). ``included_start``/``included_end`` are
    the requested overlap actually aggregated; they differ only when a
    history query clips the first or last bucket.
    """

    start_date: date
    end_date: date
    included_start: date
    included_end: date
    is_partial: bool
    is_complete: bool
    coverage_status: str
    covered_days: int
    total_days: int
    by_category: dict[ActivityCategory, CategorySummary] = field(default_factory=dict)


@dataclass(frozen=True, kw_only=True)
class PeriodTrainingSummaryResult:
    """Exact inclusive calendar-date training summary."""

    schema_version: str = "3.0"
    summary: PeriodSummary | None = None


@dataclass(frozen=True, kw_only=True)
class RollingTrainingSummaryResult:
    """Full trailing windows ending at ``as_of``."""

    schema_version: str = "3.0"
    as_of: date | None = None
    windows: list[PeriodSummary] = field(default_factory=list)


@dataclass(frozen=True, kw_only=True)
class TrainingHistoryResult:
    """Time series grouped by calendar week or month."""

    schema_version: str = "3.0"
    start: date | None = None
    end: date | None = None
    group_by: str = GROUP_BY_CALENDAR_WEEK
    periods: list[PeriodSummary] = field(default_factory=list)


@dataclass(frozen=True, kw_only=True)
class CoverageSummary:
    """Coverage proven by clean completed activity requests."""

    status: str
    start_date: date
    end_date: date
    covered_start: date | None = None
    covered_end: date | None = None
    covered_days: int = 0
    total_days: int = 0


@dataclass(frozen=True, kw_only=True)
class WeeklyCategorySummary:
    """Weekly statistics over complete covered calendar weeks only.

    Complete covered weeks with zero provider-recorded activities of a
    category contribute zero sessions and zero to metrics that are fully
    reported for the week. Unknown metric weeks are excluded from that
    metric's mean/median and counted separately.
    """

    complete_week_count: int = 0
    distance_week_count: int = 0
    mean_distance_m: float | None = None
    median_distance_m: float | None = None
    duration_week_count: int = 0
    mean_duration_s: float | None = None
    median_duration_s: float | None = None
    elevation_week_count: int = 0
    mean_elevation_gain_m: float | None = None
    median_elevation_gain_m: float | None = None
    mean_session_count: float | None = None
    median_session_count: float | None = None


@dataclass(frozen=True, kw_only=True)
class AthleteCategorySummary:
    """Lookback totals plus weekly statistics for one category."""

    totals: CategorySummary = field(default_factory=CategorySummary)
    weekly: WeeklyCategorySummary = field(default_factory=WeeklyCategorySummary)


@dataclass(frozen=True, kw_only=True)
class SustainedFourWeekSummary:
    """Highest sustained four consecutive complete covered weeks.

    This deliberately does not select the four highest weeks overall;
    the four weeks must be adjacent calendar weeks.
    """

    method: str = SUSTAINED_FOUR_WEEK_METHOD
    distance_m: float | None = None
    start_date: date | None = None
    end_date: date | None = None
    weeks_used: int = 0


@dataclass(frozen=True, kw_only=True)
class LongestRunWindow:
    """Longest running session metrics, only when the whole window is covered."""

    window_days: int
    start_date: date
    end_date: date
    coverage_status: str
    qualified: bool
    reason: str | None = None
    longest_distance_m: float | None = None
    longest_duration_s: int | None = None
    longest_elevation_gain_m: float | None = None


@dataclass(frozen=True, kw_only=True)
class AthleteSummaryResult:
    """Compact deterministic athlete history summary."""

    schema_version: str = "3.0"
    as_of: date | None = None
    lookback_days: int = 365
    requested_start: date | None = None
    requested_end: date | None = None
    coverage: CoverageSummary | None = None
    complete_week_count: int = 0
    by_category: dict[ActivityCategory, AthleteCategorySummary] = field(default_factory=dict)
    sustained_four_week_running: SustainedFourWeekSummary = field(
        default_factory=SustainedFourWeekSummary
    )
    longest_run_windows: list[LongestRunWindow] = field(default_factory=list)
    recovery: RecoveryQualityResult | None = None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _require_aware(start_time: Any) -> datetime:
    if not isinstance(start_time, datetime):
        raise TypeError(f"activity start_time must be a datetime, got {type(start_time).__name__}")
    if start_time.tzinfo is None:
        raise ValueError("activity start_time is naive (no tzinfo); tz-aware datetime required")
    return start_time


def _local_date(start_time: datetime, tz: tzinfo | None) -> date:
    if tz is None:
        return start_time.date()
    return start_time.astimezone(tz).date()


def _coerce_numeric(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _coerce_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value)


def _merge_intervals(
    coverage: Sequence[DatasetCoverage],
) -> list[tuple[date, date]]:
    intervals: list[tuple[date, date]] = []
    for item in coverage:
        if item.start is None or item.end is None:
            continue
        intervals.append((item.start, item.end))
    intervals.sort()
    merged: list[tuple[date, date]] = []
    for start, end in intervals:
        if merged and start <= merged[-1][1] + timedelta(days=1):
            previous_start, previous_end = merged[-1]
            merged[-1] = (previous_start, max(previous_end, end))
        else:
            merged.append((start, end))
    return merged


def _intersections(
    start: date, end: date, intervals: list[tuple[date, date]]
) -> list[tuple[date, date]]:
    out: list[tuple[date, date]] = []
    for interval_start, interval_end in intervals:
        overlap_start = max(start, interval_start)
        overlap_end = min(end, interval_end)
        if overlap_start <= overlap_end:
            out.append((overlap_start, overlap_end))
    return out


def _covered_days(start: date, end: date, intervals: list[tuple[date, date]]) -> int:
    return sum(
        (overlap_end - overlap_start).days + 1
        for overlap_start, overlap_end in _intersections(start, end, intervals)
    )


def _coverage_status(start: date, end: date, intervals: list[tuple[date, date]]) -> str:
    overlaps = _intersections(start, end, intervals)
    if not overlaps:
        return COVERAGE_UNCOVERED
    total_days = (end - start).days + 1
    if sum((overlap_end - overlap_start).days + 1 for overlap_start, overlap_end in overlaps) >= (
        total_days
    ):
        return COVERAGE_COMPLETE
    return COVERAGE_PARTIAL


def _numeric_total(values: list[float], *, activity_count: int, complete: bool) -> float | None:
    if values:
        return float(sum(values))
    if activity_count == 0 and complete:
        return 0.0
    return None


def _int_total(values: list[int], *, activity_count: int, complete: bool) -> int | None:
    if values:
        return int(sum(values))
    if activity_count == 0 and complete:
        return 0
    return None


def _max_float(values: Sequence[float | int]) -> float | None:
    present = [float(value) for value in values if value is not None]
    if not present:
        return None
    return max(present)


def _max_int(values: Sequence[float | int]) -> int | None:
    present = [int(value) for value in values if value is not None]
    if not present:
        return None
    return max(present)


@dataclass(frozen=True, kw_only=True)
class _PreparedActivity:
    """Activity facts resolved once to athlete-local day and category."""

    local_date: date
    category: ActivityCategory
    distance: float | None
    duration: int | None
    elevation: float | None
    load: float | None


@dataclass
class _CategoryAccumulator:
    """Mutable per-category accumulator reused across periods."""

    count: int = 0
    active_days: set[date] = field(default_factory=set)
    distances: list[float] = field(default_factory=list)
    durations: list[int] = field(default_factory=list)
    elevations: list[float] = field(default_factory=list)
    loads: list[float] = field(default_factory=list)


def _prepare_activities(
    activities: list[dict[str, Any]], tz: tzinfo | None
) -> list[_PreparedActivity]:
    prepared: list[_PreparedActivity] = []
    for activity in activities:
        start_time = _require_aware(activity.get("start_time"))
        prepared.append(
            _PreparedActivity(
                local_date=_local_date(start_time, tz),
                category=category_for_activity_type(activity.get("activity_type")),
                distance=_coerce_numeric(activity.get("distance")),
                duration=_coerce_int(activity.get("duration")),
                elevation=_coerce_numeric(activity.get("elevation_gain")),
                load=_coerce_numeric(activity.get("training_load")),
            )
        )
    return prepared


def _new_accumulators() -> dict[ActivityCategory, _CategoryAccumulator]:
    return {category: _CategoryAccumulator() for category in CATEGORY_ORDER}


def _accumulate(
    accumulators: dict[ActivityCategory, _CategoryAccumulator],
    activity: _PreparedActivity,
) -> None:
    slot = accumulators[activity.category]
    slot.count += 1
    slot.active_days.add(activity.local_date)
    if activity.distance is not None:
        slot.distances.append(activity.distance)
    if activity.duration is not None:
        slot.durations.append(activity.duration)
    if activity.elevation is not None:
        slot.elevations.append(activity.elevation)
    if activity.load is not None:
        slot.loads.append(activity.load)


def _materialize_categories(
    accumulators: dict[ActivityCategory, _CategoryAccumulator],
    *,
    complete: bool,
) -> dict[ActivityCategory, CategorySummary]:
    result: dict[ActivityCategory, CategorySummary] = {}
    for category in CATEGORY_ORDER:
        slot = accumulators[category]
        count = slot.count
        result[category] = CategorySummary(
            activity_count=count,
            active_days=len(slot.active_days),
            distance_m=_numeric_total(slot.distances, activity_count=count, complete=complete),
            duration_s=_int_total(slot.durations, activity_count=count, complete=complete),
            elevation_gain_m=_numeric_total(
                slot.elevations, activity_count=count, complete=complete
            ),
            garmin_training_load=_numeric_total(
                slot.loads, activity_count=count, complete=complete
            ),
            garmin_training_load_sample_count=len(slot.loads),
            max_session_distance_m=_max_float(slot.distances),
            max_session_duration_s=_max_int(slot.durations),
            max_session_elevation_gain_m=_max_float(slot.elevations),
        )
    return result


def _category_stats(
    activities: list[_PreparedActivity],
    *,
    start: date,
    end: date,
    complete: bool,
) -> dict[ActivityCategory, CategorySummary]:
    accumulators = _new_accumulators()
    for activity in activities:
        if start <= activity.local_date <= end:
            _accumulate(accumulators, activity)
    return _materialize_categories(accumulators, complete=complete)


def _period_summary_from_accumulators(
    accumulators: dict[ActivityCategory, _CategoryAccumulator],
    *,
    start_date: date,
    end_date: date,
    included_start: date,
    included_end: date,
    intervals: list[tuple[date, date]],
) -> PeriodSummary:
    is_partial = included_start != start_date or included_end != end_date
    status = _coverage_status(included_start, included_end, intervals)
    return PeriodSummary(
        start_date=start_date,
        end_date=end_date,
        included_start=included_start,
        included_end=included_end,
        is_partial=is_partial,
        is_complete=not is_partial and status == COVERAGE_COMPLETE,
        coverage_status=status,
        covered_days=_covered_days(included_start, included_end, intervals),
        total_days=(included_end - included_start).days + 1,
        by_category=_materialize_categories(accumulators, complete=status == COVERAGE_COMPLETE),
    )


def _period_summary(
    activities: list[_PreparedActivity],
    *,
    start_date: date,
    end_date: date,
    included_start: date,
    included_end: date,
    intervals: list[tuple[date, date]],
) -> PeriodSummary:
    return _period_summary_from_accumulators(
        _category_accumulators(activities, start=included_start, end=included_end),
        start_date=start_date,
        end_date=end_date,
        included_start=included_start,
        included_end=included_end,
        intervals=intervals,
    )


def _category_accumulators(
    activities: list[_PreparedActivity],
    *,
    start: date,
    end: date,
) -> dict[ActivityCategory, _CategoryAccumulator]:
    accumulators = _new_accumulators()
    for activity in activities:
        if start <= activity.local_date <= end:
            _accumulate(accumulators, activity)
    return accumulators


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


def _bucket_periods(
    activities: list[_PreparedActivity],
    *,
    start: date,
    end: date,
    group_by: str,
    intervals: list[tuple[date, date]],
) -> list[PeriodSummary]:
    specs: list[tuple[date, date, date, date]] = []
    cursor = start
    while cursor <= end:
        if group_by == GROUP_BY_CALENDAR_WEEK:
            bucket_start, bucket_end = _week_bounds(cursor)
            next_cursor = bucket_start + timedelta(days=7)
        else:
            bucket_start, bucket_end = _month_bounds(cursor)
            next_cursor = bucket_end + timedelta(days=1)
        specs.append((bucket_start, bucket_end, max(bucket_start, start), min(bucket_end, end)))
        cursor = next_cursor

    accumulators = [_new_accumulators() for _ in specs]
    first_bucket_start = specs[0][0]
    for activity in activities:
        local_date = activity.local_date
        if not (start <= local_date <= end):
            continue
        if group_by == GROUP_BY_CALENDAR_WEEK:
            index = (local_date - first_bucket_start).days // 7
        else:
            index = (local_date.year - first_bucket_start.year) * 12 + (
                local_date.month - first_bucket_start.month
            )
        if 0 <= index < len(accumulators):
            _accumulate(accumulators[index], activity)

    return [
        _period_summary_from_accumulators(
            accumulators[index],
            start_date=bucket_start,
            end_date=bucket_end,
            included_start=included_start,
            included_end=included_end,
            intervals=intervals,
        )
        for index, (bucket_start, bucket_end, included_start, included_end) in enumerate(specs)
    ]


def _mean(values: Sequence[float | int]) -> float | None:
    if not values:
        return None
    return float(sum(values)) / len(values)


def _median(values: Sequence[float | int]) -> float | None:
    if not values:
        return None
    return float(median(values))


def _weekly_stats(
    periods: list[PeriodSummary], category: ActivityCategory
) -> WeeklyCategorySummary:
    distances = [p.by_category[category].distance_m for p in periods]
    durations = [p.by_category[category].duration_s for p in periods]
    elevations = [p.by_category[category].elevation_gain_m for p in periods]
    sessions = [p.by_category[category].activity_count for p in periods]

    known_distances = [value for value in distances if value is not None]
    known_durations = [value for value in durations if value is not None]
    known_elevations = [value for value in elevations if value is not None]
    return WeeklyCategorySummary(
        complete_week_count=len(periods),
        distance_week_count=len(known_distances),
        mean_distance_m=_mean(known_distances),
        median_distance_m=_median(known_distances),
        duration_week_count=len(known_durations),
        mean_duration_s=_mean(known_durations),
        median_duration_s=_median(known_durations),
        elevation_week_count=len(known_elevations),
        mean_elevation_gain_m=_mean(known_elevations),
        median_elevation_gain_m=_median(known_elevations),
        mean_session_count=_mean(sessions),
        median_session_count=_median(sessions),
    )


def _sustained_four_weeks(
    complete_weeks: list[PeriodSummary],
) -> SustainedFourWeekSummary:
    best: SustainedFourWeekSummary | None = None
    ordered = sorted(complete_weeks, key=lambda period: period.start_date)
    for index in range(len(ordered) - 3):
        window = ordered[index : index + 4]
        if any(
            window[offset].start_date != window[0].start_date + timedelta(weeks=offset)
            for offset in range(1, 4)
        ):
            continue
        distances = [period.by_category["running"].distance_m for period in window]
        if any(distance is None for distance in distances):
            continue
        total = float(sum(value for value in distances if value is not None))
        if best is None or total > (best.distance_m or 0.0):
            best = SustainedFourWeekSummary(
                distance_m=total,
                start_date=window[0].start_date,
                end_date=window[-1].end_date,
                weeks_used=4,
            )
    return best if best is not None else SustainedFourWeekSummary()


def _running_extrema(
    activities: list[_PreparedActivity],
    *,
    start: date,
    end: date,
) -> tuple[float | None, int | None, float | None]:
    distances: list[float] = []
    durations: list[int] = []
    elevations: list[float] = []
    for activity in activities:
        if activity.category != "running":
            continue
        if not (start <= activity.local_date <= end):
            continue
        if activity.distance is not None:
            distances.append(activity.distance)
        if activity.duration is not None:
            durations.append(activity.duration)
        if activity.elevation is not None:
            elevations.append(activity.elevation)
    return (
        max(distances) if distances else None,
        max(durations) if durations else None,
        max(elevations) if elevations else None,
    )


def _coverage_summary(
    start: date, end: date, intervals: list[tuple[date, date]]
) -> CoverageSummary:
    overlaps = _intersections(start, end, intervals)
    return CoverageSummary(
        status=_coverage_status(start, end, intervals),
        start_date=start,
        end_date=end,
        covered_start=min((overlap_start for overlap_start, _ in overlaps), default=None),
        covered_end=max((overlap_end for _, overlap_end in overlaps), default=None),
        covered_days=_covered_days(start, end, intervals),
        total_days=(end - start).days + 1,
    )


# ---------------------------------------------------------------------------
# Public calculations
# ---------------------------------------------------------------------------


def calculate_period_summary(
    activities: list[dict[str, Any]],
    *,
    start: date,
    end: date,
    coverage: Sequence[DatasetCoverage],
    tz: tzinfo | None = None,
) -> PeriodSummary:
    """Return exact inclusive aggregates for ``[start, end]``."""
    intervals = _merge_intervals(coverage)
    return _period_summary(
        _prepare_activities(activities, tz),
        start_date=start,
        end_date=end,
        included_start=start,
        included_end=end,
        intervals=intervals,
    )


def calculate_rolling_summaries(
    activities: list[dict[str, Any]],
    *,
    as_of: date,
    windows: list[int],
    coverage: Sequence[DatasetCoverage],
    tz: tzinfo | None = None,
) -> list[PeriodSummary]:
    """Return full trailing windows ending at ``as_of`` (inclusive)."""
    intervals = _merge_intervals(coverage)
    prepared = _prepare_activities(activities, tz)
    periods: list[PeriodSummary] = []
    for window_days in windows:
        window_start = as_of - timedelta(days=window_days - 1)
        periods.append(
            _period_summary(
                prepared,
                start_date=window_start,
                end_date=as_of,
                included_start=window_start,
                included_end=as_of,
                intervals=intervals,
            )
        )
    return periods


def calculate_training_history(
    activities: list[dict[str, Any]],
    *,
    start: date,
    end: date,
    group_by: str,
    coverage: Sequence[DatasetCoverage],
    tz: tzinfo | None = None,
) -> list[PeriodSummary]:
    """Return Monday/week or calendar-month buckets intersecting the range."""
    intervals = _merge_intervals(coverage)
    return _bucket_periods(
        _prepare_activities(activities, tz),
        start=start,
        end=end,
        group_by=group_by,
        intervals=intervals,
    )


def calculate_athlete_summary(
    activities: list[dict[str, Any]],
    *,
    as_of: date,
    lookback_days: int,
    coverage: Sequence[DatasetCoverage],
    recovery: RecoveryQualityResult,
    tz: tzinfo | None = None,
) -> AthleteSummaryResult:
    """Build a compact deterministic history summary over ``lookback_days``."""
    intervals = _merge_intervals(coverage)
    prepared = _prepare_activities(activities, tz)
    requested_start = as_of - timedelta(days=lookback_days - 1)
    periods = _bucket_periods(
        prepared,
        start=requested_start,
        end=as_of,
        group_by=GROUP_BY_CALENDAR_WEEK,
        intervals=intervals,
    )
    complete_weeks = [period for period in periods if period.is_complete]

    totals_by_category = _category_stats(
        prepared,
        start=requested_start,
        end=as_of,
        complete=_coverage_status(requested_start, as_of, intervals) == COVERAGE_COMPLETE,
    )
    by_category = {
        category: AthleteCategorySummary(
            totals=totals_by_category[category],
            weekly=_weekly_stats(complete_weeks, category),
        )
        for category in CATEGORY_ORDER
    }

    longest_run_windows: list[LongestRunWindow] = []
    for window_days in (90, 365):
        window_start = as_of - timedelta(days=window_days - 1)
        status = _coverage_status(window_start, as_of, intervals)
        if window_start < requested_start:
            longest_run_windows.append(
                LongestRunWindow(
                    window_days=window_days,
                    start_date=window_start,
                    end_date=as_of,
                    coverage_status=status,
                    qualified=False,
                    reason="window_exceeds_requested_range",
                )
            )
            continue
        qualified = status == COVERAGE_COMPLETE
        distance, duration, elevation = _running_extrema(prepared, start=window_start, end=as_of)
        longest_run_windows.append(
            LongestRunWindow(
                window_days=window_days,
                start_date=window_start,
                end_date=as_of,
                coverage_status=status,
                qualified=qualified,
                reason=None if qualified else "coverage_incomplete",
                longest_distance_m=distance if qualified else None,
                longest_duration_s=duration if qualified else None,
                longest_elevation_gain_m=elevation if qualified else None,
            )
        )

    return AthleteSummaryResult(
        as_of=as_of,
        lookback_days=lookback_days,
        requested_start=requested_start,
        requested_end=as_of,
        coverage=_coverage_summary(requested_start, as_of, intervals),
        complete_week_count=len(complete_weeks),
        by_category=by_category,
        sustained_four_week_running=_sustained_four_weeks(complete_weeks),
        longest_run_windows=longest_run_windows,
        recovery=recovery,
    )
