"""Trail race readiness analytics — pure functions over domain data only.

Computes:
- ``calculate_training_context``: 7-day and 28-day athlete-local training
  context (distance, duration, elevation, non-run training load).
- ``calculate_trail_race_readiness``: trail-race readiness score with
  evidence, confidence, and probability band from a 90-day athlete-local
  window of qualifying runs.
- ``calculate_session_load_context``: weekly projection and comparables for
  a proposed session.

All functions accept ``list[dict[str, Any]]`` and operate only on values
already present in the input. Provider-derived timestamps must be tz-aware;
naive datetimes are rejected with ``ValueError`` consistent with
``analytics/volume.py``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, tzinfo
from typing import Any

from pacebase.domain.activity_categories import (
    ActivityCategory,
    category_for_activity_type,
    is_running_activity_type,
)

RACE_METHOD = "trail_readiness_v1_90d_non_calibrated"
TRAINING_CONTEXT_METHOD = "training_readiness_v1_7d_28d_athlete_local"
SESSION_METHOD = "session_load_v1_context_only"

# Confidence bucket boundaries (qualifying run counts)
_CONFIDENCE_LOW_MAX = 5
_CONFIDENCE_MEDIUM_MAX = 11

# Probability band half-widths by confidence level
_PROB_BAND_LOW = 30
_PROB_BAND_MEDIUM = 20
_PROB_BAND_HIGH = 10

# Score component weights (sum to 100)
_DISTANCE_WEIGHT = 45.0
_ELEVATION_WEIGHT = 35.0
_RECENT_WEIGHT = 20.0

# Suitability threshold
_SUITABLE_THRESHOLD = 75.0

# Trailing window sizes in days
_DAYS_7 = 7
_DAYS_28 = 28
_DAYS_90 = 90

# Activity-type sentinel for running category membership. Trail reads
# use the classifier so trailrun (and treadmill) count as runs.
_RUNNING_CATEGORY: ActivityCategory = "running"

# Minimum qualifying-run count to produce a score
_MIN_QUALIFYING_RUNS = 3


@dataclass(frozen=True, kw_only=True)
class LoadWindow:
    """Aggregated run metrics for one trailing window."""

    days: int
    run_count: int = 0
    run_distance_m: float | None = None
    run_duration_s: int | None = None
    run_elevation_gain_m: float | None = None


@dataclass(frozen=True, kw_only=True)
class TrainingContext:
    """7-day and 28-day athlete-local training context."""

    schema_version: str = "1.2"
    method: str = TRAINING_CONTEXT_METHOD
    days_7: LoadWindow
    days_28: LoadWindow
    non_run_training_load_28d: float | None = None
    non_run_training_load_sample_count: int = 0
    latest_activity_date: date | None = None
    latest_activity_type: str | None = None
    missing_data: tuple[str, ...] = ()


@dataclass(frozen=True, kw_only=True)
class TrailRaceReadinessResult:
    """Trail race readiness with score, confidence, and probability band."""

    schema_version: str = "1.2"
    method: str = RACE_METHOD
    suitability: str
    confidence: str
    evidence_score: float | None = None
    probability_lower_percent: int | None = None
    probability_upper_percent: int | None = None
    max_single_run_distance_m: float | None = None
    max_single_run_elevation_gain_m: float | None = None
    distance_ratio: float | None = None
    elevation_ratio: float | None = None
    recent_distance_ratio: float | None = None
    limiter: str
    qualifying_run_count: int = 0
    elevation_qualified_run_count: int = 0
    training_context: TrainingContext
    missing_data: tuple[str, ...] = ()


@dataclass(frozen=True, kw_only=True)
class ComparableActivity:
    """Summary of a comparable prior activity."""

    date: date
    distance_m: float | None
    duration_s: int | None
    elevation_gain_m: float | None


@dataclass(frozen=True, kw_only=True)
class SessionLoadContextResult:
    """Context for a proposed session — weekly projection and comparables."""

    schema_version: str = "1.2"
    method: str = SESSION_METHOD
    activity_type: str
    proposed_distance_m: float | None
    proposed_duration_s: int | None
    proposed_elevation_gain_m: float | None
    projected_week_run_distance_m: float | None = None
    training_context: TrainingContext
    comparable_activities: tuple[ComparableActivity, ...] = ()
    missing_data: tuple[str, ...] = ()


# ---------------------------------------------------------------------------
# Internal helpers — shared with volume.py semantics
# ---------------------------------------------------------------------------


def _athlete_local_date(start_time: Any, tz: tzinfo | None) -> date | None:
    """Return the athlete-local date or ``None`` when missing/non-datetime.

    Raises ``ValueError`` for naive datetimes, matching
    ``analytics/volume.py``.
    """
    if start_time is None or not isinstance(start_time, datetime):
        return None
    if start_time.tzinfo is None:
        raise ValueError("activity start_time is naive (no tzinfo); tz-aware datetime required")
    if tz is None:
        return start_time.date()
    return start_time.astimezone(tz).date()


def _within_window(local_date: date, end_day: date, days: int) -> bool:
    """True if ``local_date`` falls in the trailing ``days``-date window.

    The window is inclusive of ``end_day`` and exclusive of
    ``end_day - days``, so ``days == 7`` covers ``[end_day - 6, end_day]``.
    """
    cutoff = end_day - timedelta(days=days)
    return cutoff < local_date <= end_day


def _numeric_or_none(value: Any) -> float | None:
    """Return ``float(value)`` for numeric inputs, else ``None``."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _duration_or_none(value: Any) -> int | None:
    """Return ``int(value)`` for numeric inputs, else ``None``."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value)


def _positive_numeric(value: Any) -> float | None:
    """Return ``float(value)`` for strictly positive numeric inputs, else ``None``."""
    v = _numeric_or_none(value)
    if v is None or v <= 0:
        return None
    return v


# ---------------------------------------------------------------------------
# Training context
# ---------------------------------------------------------------------------


def _build_run_window(
    activities: list[dict[str, Any]],
    end_day: date,
    tz: tzinfo | None,
    window_days: int,
) -> tuple[LoadWindow, set[str]]:
    """Aggregate run metrics in the trailing window.

    ``run_count`` includes every in-window running activity (run, trailrun,
    treadmill — anything the classifier marks as running) regardless of
    missing metrics. Distance/duration/elevation aggregate only over
    runs that actually supplied that metric; the matching marker is
    added when at least one in-window run omits it.
    """
    count = 0
    distance_sum: float | None = None
    distance_seen = False
    duration_sum: int | None = None
    duration_seen = False
    elevation_sum: float | None = None
    elevation_seen = False
    missing: set[str] = set()

    for activity in activities:
        if not is_running_activity_type(activity.get("activity_type")):
            continue
        local_date = _athlete_local_date(activity.get("start_time"), tz)
        if local_date is None:
            continue
        if not _within_window(local_date, end_day, window_days):
            continue
        count += 1

        d = _numeric_or_none(activity.get("distance"))
        if d is not None:
            distance_sum = (distance_sum if distance_sum is not None else 0.0) + d
            distance_seen = True
        else:
            missing.add("distance")

        dur = _duration_or_none(activity.get("duration"))
        if dur is not None:
            duration_sum = (duration_sum if duration_sum is not None else 0) + dur
            duration_seen = True
        else:
            missing.add("duration")

        e = _numeric_or_none(activity.get("elevation_gain"))
        if e is not None:
            elevation_sum = (elevation_sum if elevation_sum is not None else 0.0) + e
            elevation_seen = True
        else:
            missing.add("elevation_gain")

    return (
        LoadWindow(
            days=window_days,
            run_count=count,
            run_distance_m=distance_sum if distance_seen else None,
            run_duration_s=duration_sum if duration_seen else None,
            run_elevation_gain_m=elevation_sum if elevation_seen else None,
        ),
        missing,
    )


def calculate_training_context(
    activities: list[dict[str, Any]],
    *,
    assessment_day: date,
    tz: tzinfo | None,
) -> TrainingContext:
    """Build the 7-day and 28-day athlete-local training context.

    Windows are inclusive trailing date ranges: 7-day covers
    ``[assessment_day - 6, assessment_day]`` and 28-day covers
    ``[assessment_day - 27, assessment_day]``. Running aggregates use
    the classifier (run, trailrun, treadmill count as runs). Non-run
    ``training_load`` is summed only inside the 28-day window.
    """
    days_7, missing_7 = _build_run_window(activities, assessment_day, tz, _DAYS_7)
    days_28, missing_28 = _build_run_window(activities, assessment_day, tz, _DAYS_28)

    non_run_load_sum: float | None = None
    non_run_load_count = 0
    for activity in activities:
        if is_running_activity_type(activity.get("activity_type")):
            continue
        local_date = _athlete_local_date(activity.get("start_time"), tz)
        if local_date is None:
            continue
        if not _within_window(local_date, assessment_day, _DAYS_28):
            continue
        tl = _numeric_or_none(activity.get("training_load"))
        if tl is None:
            continue
        non_run_load_sum = (non_run_load_sum if non_run_load_sum is not None else 0.0) + tl
        non_run_load_count += 1

    latest_date: date | None = None
    latest_type: str | None = None
    missing_start_time = False
    for activity in activities:
        local_date = _athlete_local_date(activity.get("start_time"), tz)
        if local_date is None:
            missing_start_time = True
            continue
        if latest_date is None or local_date > latest_date:
            latest_date = local_date
            latest_type = activity.get("activity_type")

    missing_combined = missing_7 | missing_28
    if missing_start_time:
        missing_combined.add("missing_activity_start_time")

    return TrainingContext(
        days_7=days_7,
        days_28=days_28,
        non_run_training_load_28d=non_run_load_sum,
        non_run_training_load_sample_count=non_run_load_count,
        latest_activity_date=latest_date,
        latest_activity_type=latest_type,
        missing_data=tuple(sorted(missing_combined)),
    )


# ---------------------------------------------------------------------------
# Trail race readiness
# ---------------------------------------------------------------------------


def _limiter_name(
    distance_component: float,
    elevation_component: float,
    recent_component: float,
) -> str:
    """Return the limiter name for the smallest weighted component."""
    components = {
        "distance_endurance": distance_component,
        "vertical_specificity": elevation_component,
        "recent_training_exposure": recent_component,
    }
    return min(components, key=lambda k: components[k])


def _confidence(qualifying_count: int) -> str:
    if qualifying_count <= _CONFIDENCE_LOW_MAX:
        return "low"
    if qualifying_count <= _CONFIDENCE_MEDIUM_MAX:
        return "medium"
    return "high"


def _prob_band(confidence: str) -> int:
    if confidence == "low":
        return _PROB_BAND_LOW
    if confidence == "medium":
        return _PROB_BAND_MEDIUM
    return _PROB_BAND_HIGH


def _insufficient_result(
    training_context: TrainingContext,
    *,
    qualifying_count: int,
    elevation_qualified_count: int,
    max_distance: float | None,
    max_elevation: float | None,
    missing_markers: set[str],
    distance_ratio: float | None = None,
    elevation_ratio: float | None = None,
    recent_distance_ratio: float | None = None,
) -> TrailRaceReadinessResult:
    return TrailRaceReadinessResult(
        suitability="insufficient_evidence",
        confidence="low",
        evidence_score=None,
        probability_lower_percent=None,
        probability_upper_percent=None,
        max_single_run_distance_m=max_distance,
        max_single_run_elevation_gain_m=max_elevation,
        distance_ratio=distance_ratio,
        elevation_ratio=elevation_ratio,
        recent_distance_ratio=recent_distance_ratio,
        limiter="data_gap",
        qualifying_run_count=qualifying_count,
        elevation_qualified_run_count=elevation_qualified_count,
        training_context=training_context,
        missing_data=tuple(sorted(missing_markers)),
    )


def calculate_trail_race_readiness(
    activities: list[dict[str, Any]],
    *,
    race_distance_m: float,
    race_elevation_gain_m: float,
    assessment_day: date,
    tz: tzinfo | None,
) -> TrailRaceReadinessResult:
    """Compute trail race readiness score and probability band.

    Qualifying runs are runs with a positive numeric distance that fall
    inside the latest 90 athlete-local dates. Score blends three
    weighted components (distance endurance, vertical specificity,
    recent training exposure). Confidence bands and probability width
    follow the run-count thresholds described in the contract.
    """
    if race_distance_m <= 0:
        raise ValueError(f"race_distance_m must be positive, got {race_distance_m}")
    if race_elevation_gain_m < 0:
        raise ValueError(f"race_elevation_gain_m must be non-negative, got {race_elevation_gain_m}")

    training_context = calculate_training_context(activities, assessment_day=assessment_day, tz=tz)

    qualifying_count = 0
    elevation_qualified_count = 0
    max_distance: float | None = None
    max_elevation: float | None = None
    missing_markers: set[str] = set()

    for activity in activities:
        if not is_running_activity_type(activity.get("activity_type")):
            continue
        local_date = _athlete_local_date(activity.get("start_time"), tz)
        if local_date is None:
            missing_markers.add("missing_activity_start_time")
            continue
        if not _within_window(local_date, assessment_day, _DAYS_90):
            continue
        d = _positive_numeric(activity.get("distance"))
        if d is None:
            continue
        qualifying_count += 1
        if max_distance is None or d > max_distance:
            max_distance = d
        e = _numeric_or_none(activity.get("elevation_gain"))
        if e is not None:
            if max_elevation is None or e > max_elevation:
                max_elevation = e
            elevation_qualified_count += 1

    if qualifying_count < _MIN_QUALIFYING_RUNS:
        missing_markers.add("insufficient_qualifying_runs")
        return _insufficient_result(
            training_context,
            qualifying_count=qualifying_count,
            elevation_qualified_count=elevation_qualified_count,
            max_distance=max_distance,
            max_elevation=max_elevation,
            missing_markers=missing_markers,
        )

    distance_ratio: float | None = (
        max_distance / race_distance_m if max_distance is not None else None
    )

    if race_elevation_gain_m == 0:
        elevation_ratio: float | None = 1.0
        elevation_qualified_count = qualifying_count
    elif max_elevation is None:
        elevation_ratio = None
    else:
        elevation_ratio = max_elevation / race_elevation_gain_m

    recent_28d_distance = training_context.days_28.run_distance_m
    recent_distance_ratio: float | None = (
        recent_28d_distance / race_distance_m if recent_28d_distance is not None else None
    )

    if race_elevation_gain_m > 0 and elevation_qualified_count < _MIN_QUALIFYING_RUNS:
        missing_markers.add("missing_run_elevation")
        return _insufficient_result(
            training_context,
            qualifying_count=qualifying_count,
            elevation_qualified_count=elevation_qualified_count,
            max_distance=max_distance,
            max_elevation=max_elevation,
            missing_markers=missing_markers,
            distance_ratio=distance_ratio,
            elevation_ratio=elevation_ratio,
            recent_distance_ratio=recent_distance_ratio,
        )

    distance_component: float | None = (
        _DISTANCE_WEIGHT * min(distance_ratio, 1.0) if distance_ratio is not None else None
    )
    if race_elevation_gain_m == 0:
        elevation_component: float | None = _ELEVATION_WEIGHT
    elif elevation_ratio is None:
        elevation_component = None
    else:
        elevation_component = _ELEVATION_WEIGHT * min(elevation_ratio, 1.0)
    recent_component: float | None = (
        _RECENT_WEIGHT * min(recent_distance_ratio, 1.0)
        if recent_distance_ratio is not None
        else None
    )

    if distance_component is None or elevation_component is None or recent_component is None:
        score: float | None = None
        limiter = "data_gap"
    else:
        score = round(distance_component + elevation_component + recent_component, 1)
        limiter = _limiter_name(distance_component, elevation_component, recent_component)

    if score is None:
        suitability = "insufficient_evidence"
        confidence = "low"
        prob_lower: int | None = None
        prob_upper: int | None = None
    else:
        suitability = "suitable" if score >= _SUITABLE_THRESHOLD else "stretch"
        confidence = _confidence(qualifying_count)
        band = _prob_band(confidence)
        prob_lower = int(max(0, round(score) - band))
        prob_upper = int(min(100, round(score) + band))

    return TrailRaceReadinessResult(
        suitability=suitability,
        confidence=confidence,
        evidence_score=score,
        probability_lower_percent=prob_lower,
        probability_upper_percent=prob_upper,
        max_single_run_distance_m=max_distance,
        max_single_run_elevation_gain_m=max_elevation,
        distance_ratio=distance_ratio,
        elevation_ratio=elevation_ratio,
        recent_distance_ratio=recent_distance_ratio,
        limiter=limiter,
        qualifying_run_count=qualifying_count,
        elevation_qualified_run_count=elevation_qualified_count,
        training_context=training_context,
        missing_data=tuple(sorted(missing_markers)),
    )


# ---------------------------------------------------------------------------
# Session load context
# ---------------------------------------------------------------------------


def calculate_session_load_context(
    activities: list[dict[str, Any]],
    *,
    activity_type: str,
    distance_m: float | None,
    duration_s: int | None,
    elevation_gain_m: float | None,
    planned_week_run_distance_m: float | None,
    assessment_day: date,
    tz: tzinfo | None,
) -> SessionLoadContextResult:
    """Build the context for a proposed session — weekly projection and comparables."""
    if distance_m is None and duration_s is None and elevation_gain_m is None:
        raise ValueError("at least one of distance_m, duration_s, elevation_gain_m must be set")
    if distance_m is not None and distance_m < 0:
        raise ValueError(f"distance_m must be non-negative, got {distance_m}")
    if elevation_gain_m is not None and elevation_gain_m < 0:
        raise ValueError(f"elevation_gain_m must be non-negative, got {elevation_gain_m}")
    if planned_week_run_distance_m is not None and planned_week_run_distance_m < 0:
        raise ValueError(
            f"planned_week_run_distance_m must be non-negative, got {planned_week_run_distance_m}"
        )
    if duration_s is not None and duration_s <= 0:
        raise ValueError(f"duration_s must be positive, got {duration_s}")

    training_context = calculate_training_context(activities, assessment_day=assessment_day, tz=tz)

    # Weekly run projection: fire whenever the proposed session is
    # classified as running (run, trailrun, treadmill) — comparables
    # below still match the raw ``activity_type`` so a trailrun's
    # comparables exclude road runs and vice versa.
    if (
        category_for_activity_type(activity_type) == _RUNNING_CATEGORY
        and distance_m is not None
        and planned_week_run_distance_m is not None
    ):
        projected = distance_m + planned_week_run_distance_m
    else:
        projected = None

    same_type: list[tuple[date, dict[str, Any]]] = []
    for activity in activities:
        # Comparable selection stays exact raw type: trailrun comparables
        # exclude road runs and vice versa.
        if activity.get("activity_type") != activity_type:
            continue
        local_date = _athlete_local_date(activity.get("start_time"), tz)
        if local_date is None:
            continue
        if not _within_window(local_date, assessment_day, _DAYS_90):
            continue
        same_type.append((local_date, activity))
    same_type.sort(key=lambda pair: pair[0], reverse=True)

    comparables = tuple(
        ComparableActivity(
            date=local_date,
            distance_m=_numeric_or_none(activity.get("distance")),
            duration_s=_duration_or_none(activity.get("duration")),
            elevation_gain_m=_numeric_or_none(activity.get("elevation_gain")),
        )
        for local_date, activity in same_type[:3]
    )

    missing_markers: list[str] = []
    if distance_m is None:
        missing_markers.append("distance")
    if duration_s is None:
        missing_markers.append("duration")
    if elevation_gain_m is None:
        missing_markers.append("elevation_gain")

    return SessionLoadContextResult(
        activity_type=activity_type,
        proposed_distance_m=distance_m,
        proposed_duration_s=duration_s,
        proposed_elevation_gain_m=elevation_gain_m,
        projected_week_run_distance_m=projected,
        training_context=training_context,
        comparable_activities=comparables,
        missing_data=tuple(missing_markers),
    )
