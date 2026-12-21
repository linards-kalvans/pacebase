"""Deterministic session-load projection over actual and planned sessions.

This module is a pure read model. It never invents a physiological load from
distance, never applies a fixed load ratio, and never produces an injury score
or risk prediction. Actual metrics come from recorded activities already
selected by the caller; planned targets use the documented ``min_max_midpoint``
method. Unsupported load stays ``None`` with an explicit reason.

Key semantics:

* The actual bucket is the athlete-local calendar week containing the scenario
  date, bounded through that date.
* ``actual_plus_proposed`` adds the proposed session exactly once. A proposed
  session that is already a completed (or otherwise linked) workout with a
  recorded activity in the actual window is excluded with evidence.
* Ambiguous same-day rows are excluded from projections instead of guessed:
  an unlinked planned workout on the same local date and in the same normalized
  category as the proposal or a recorded activity cannot be counted safely.
  Undated flexible rows of the proposal category, or of a category observed in
  the same week, are treated the same way because they could represent the same
  session. The exclusion is reported as uncertainty.
* ``remaining_planned`` is optional, uses the current active plan's same week,
  ignores completed/cancelled/skipped/rest and linked workouts, and excludes the
  proposed workout ID.
* Actual totals retain a per-category breakdown so mixed sports are not
  silently summed into one comparable figure.
* Missing metrics remain ``None``; they are never defaulted to zero.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta, tzinfo
from typing import Any

from pacebase.domain.activity_categories import CATEGORY_ORDER
from pacebase.domain.entities import Activity, PlannedWorkout

SESSION_LOAD_V2_METHOD = "session_load_v2_week_projection"
SESSION_LOAD_V2_SCHEMA_VERSION = "3.0"
PLANNED_TARGET_METHOD = "min_max_midpoint"

_REMAINING_REST_TYPE = "rest"
_CATEGORY_RANK: dict[str, int] = {category: index for index, category in enumerate(CATEGORY_ORDER)}


@dataclass(frozen=True, kw_only=True)
class ProposedSession:
    """Resolved proposed session, with each metric's evidence source."""

    activity_type: str
    category: str
    distance_m: float | None
    duration_s: int | None
    elevation_gain_m: float | None
    purpose: str | None = None
    intensity: dict[str, object] | None = None
    planned_workout: PlannedWorkout | None = None
    metric_sources: dict[str, str] = field(default_factory=dict)


def _iso(value: date | None) -> str | None:
    return value.isoformat() if value is not None else None


def _midpoint(low: Any, high: Any) -> float | None:
    if low is None and high is None:
        return None
    if low is None:
        return float(high)
    if high is None:
        return float(low)
    return (float(low) + float(high)) / 2.0


def _local_date(activity: Activity, tz: tzinfo) -> date | None:
    start_time = activity.start_time
    if start_time is None or start_time.tzinfo is None:
        return None
    return start_time.astimezone(tz).date()


def _sum_metric(
    values: Sequence[float | int | None],
) -> tuple[float | int | None, int]:
    """Sum available values, preserving unknown when sessions exist but no value."""
    known = [value for value in values if value is not None]
    missing = len(values) - len(known)
    if not values:
        return 0.0, 0
    if not known:
        return None, missing
    return sum(known), missing


def _garmin_load(activity: Activity) -> float | None:
    value = activity.metrics.get("garmin_training_load")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _training_load(
    values: Sequence[float | None],
    *,
    session_count: int,
    status: str,
    reason: str | None,
) -> dict[str, Any]:
    known = [value for value in values if value is not None]
    return {
        "garmin_training_load": float(sum(known)) if known else None,
        "garmin_training_load_sample_count": len(known),
        "garmin_training_load_status": status if known else "unknown",
        "garmin_training_load_reason": None if known else reason,
        "session_count": session_count,
    }


def _metrics(
    *,
    session_count: int,
    distances: Sequence[float | None],
    durations: Sequence[float | None],
    elevations: Sequence[float | None],
    training_loads: Sequence[float | None] = (),
    training_load_status: str = "unknown",
    training_load_reason: str | None = None,
) -> dict[str, Any]:
    distance, missing_distance = _sum_metric(distances)
    duration, missing_duration = _sum_metric(durations)
    elevation, missing_elevation = _sum_metric(elevations)
    payload = {
        "session_count": session_count,
        "distance_m": distance,
        "duration_s": duration,
        "elevation_gain_m": elevation,
        "missing": {
            "distance_m": missing_distance,
            "duration_s": missing_duration,
            "elevation_gain_m": missing_elevation,
        },
    }
    payload.update(
        _training_load(
            training_loads,
            session_count=session_count,
            status=training_load_status,
            reason=training_load_reason,
        )
    )
    return payload


def _copy_metrics(metrics: dict[str, Any]) -> dict[str, Any]:
    copied = dict(metrics)
    if isinstance(metrics.get("missing"), dict):
        copied["missing"] = dict(metrics["missing"])
    return copied


def _combine_metrics(
    left: dict[str, Any],
    right: dict[str, Any],
    *,
    training_load_status: str,
    training_load_reason: str | None,
) -> dict[str, Any]:
    """Add two metric buckets, keeping a metric unknown when either side is."""

    def add(metric: str) -> float | int | None:
        left_value = left.get(metric)
        right_value = right.get(metric)
        if left_value is None or right_value is None:
            return None
        return left_value + right_value

    left_missing_obj = left.get("missing")
    right_missing_obj = right.get("missing")
    left_missing: dict[str, Any] = left_missing_obj if isinstance(left_missing_obj, dict) else {}
    right_missing: dict[str, Any] = right_missing_obj if isinstance(right_missing_obj, dict) else {}
    metrics: dict[str, Any] = {
        "session_count": int(left["session_count"]) + int(right["session_count"]),
        "distance_m": add("distance_m"),
        "duration_s": add("duration_s"),
        "elevation_gain_m": add("elevation_gain_m"),
        "missing": {
            metric: int(left_missing.get(metric, 0)) + int(right_missing.get(metric, 0))
            for metric in ("distance_m", "duration_s", "elevation_gain_m")
        },
    }

    left_load = left.get("garmin_training_load")
    right_load = right.get("garmin_training_load")
    if left_load is None or right_load is None:
        known_load = None
    else:
        known_load = float(left_load) + float(right_load)
    metrics["garmin_training_load"] = known_load
    metrics["garmin_training_load_sample_count"] = int(
        left.get("garmin_training_load_sample_count", 0)
    ) + int(right.get("garmin_training_load_sample_count", 0))
    metrics["garmin_training_load_status"] = training_load_status if known_load is None else "known"
    metrics["garmin_training_load_reason"] = training_load_reason if known_load is None else None
    return metrics


def _category_metrics(activities: Sequence[Activity]) -> dict[str, dict[str, Any]]:
    grouped: dict[str, list[Activity]] = {}
    for activity in activities:
        grouped.setdefault(activity.category, []).append(activity)
    return {
        category: _metrics(
            session_count=len(category_activities),
            distances=[activity.distance for activity in category_activities],
            durations=[activity.duration for activity in category_activities],
            elevations=[activity.elevation_gain for activity in category_activities],
            training_loads=[_garmin_load(activity) for activity in category_activities],
            training_load_reason=(
                "no_activities_in_window"
                if not category_activities
                else "no_recorded_training_load"
            ),
        )
        for category, category_activities in grouped.items()
    }


def _combine_category_maps(
    left: dict[str, dict[str, Any]],
    right: dict[str, dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    categories = set(left) | set(right)
    combined: dict[str, dict[str, Any]] = {}
    for category in sorted(categories, key=lambda item: _CATEGORY_RANK.get(item, 99)):
        left_metrics = left.get(category) or _metrics(
            session_count=0, distances=(), durations=(), elevations=()
        )
        right_metrics = right.get(category) or _metrics(
            session_count=0, distances=(), durations=(), elevations=()
        )
        combined[category] = _combine_metrics(
            left_metrics,
            right_metrics,
            training_load_status="unknown",
            training_load_reason="no_training_load_model_for_projected_total",
        )
    return combined


def _apply_coverage(
    metrics: dict[str, Any],
    coverage: dict[str, object] | None,
) -> dict[str, Any]:
    if coverage is None:
        return metrics
    metrics["coverage"] = dict(coverage)
    if coverage.get("status") != "complete" and int(metrics["session_count"]) == 0:
        for metric in ("distance_m", "duration_s", "elevation_gain_m", "garmin_training_load"):
            metrics[metric] = None
        metrics["values_unknown_due_to_coverage"] = True
    return metrics


def _workout_summary(workout: PlannedWorkout) -> dict[str, object]:
    intensity: dict[str, object] | None = None
    if workout.intensity_method is not None:
        intensity = {
            "method": workout.intensity_method,
            "scale": workout.intensity_scale,
            "unit": workout.intensity_unit,
            "min": workout.intensity_min,
            "max": workout.intensity_max,
        }
    return {
        "planned_workout_id": workout.id,
        "plan_id": workout.plan_id,
        "week_id": workout.week_id,
        "week_start": _iso(workout.week_start),
        "scheduled_date": _iso(workout.scheduled_date),
        "sport": workout.sport,
        "category": workout.sport,
        "workout_type": workout.workout_type,
        "purpose": workout.purpose,
        "status": workout.status,
        "flexible": workout.flexible,
        "priority": workout.priority,
        "distance_min_m": workout.distance_min_m,
        "distance_max_m": workout.distance_max_m,
        "duration_min_s": workout.duration_min_s,
        "duration_max_s": workout.duration_max_s,
        "ascent_min_m": workout.ascent_min_m,
        "ascent_max_m": workout.ascent_max_m,
        "intensity": intensity,
        "activity_source": workout.activity_source,
        "external_activity_id": workout.external_activity_id,
        "link_method": workout.link_method,
        "completion_method": workout.completion_method,
    }


def _linked_activity_in_actual(
    workout: PlannedWorkout | None,
    activities: Sequence[Activity],
) -> Activity | None:
    if workout is None or workout.activity_source is None or workout.external_activity_id is None:
        return None
    identity = (workout.activity_source, workout.external_activity_id)
    for activity in activities:
        if activity.identity == identity:
            return activity
    return None


def _actual_category_dates(activities: Sequence[Activity], tz: tzinfo) -> set[tuple[date, str]]:
    pairs: set[tuple[date, str]] = set()
    for activity in activities:
        local_day = _local_date(activity, tz)
        if local_day is not None:
            pairs.add((local_day, activity.category))
    return pairs


def _proposed_state(
    *,
    proposed: ProposedSession,
    actual_activities: Sequence[Activity],
    actual_category_dates: set[tuple[date, str]],
    scenario_date: date,
) -> tuple[bool, str | None, list[str], list[str]]:
    """Resolve whether the proposal is safely countable.

    Returns ``(counted, exclusion_reason, uncertainty, warnings)``. Identity is
    only claimed through the stable linked activity identity; same-day
    similarity is never treated as a match.
    """
    workout = proposed.planned_workout
    linked_activity = _linked_activity_in_actual(workout, actual_activities)
    uncertainty: list[str] = []
    warnings: list[str] = []
    if workout is not None and workout.workout_type == _REMAINING_REST_TYPE:
        return False, "rest_workout", uncertainty, warnings
    if linked_activity is not None:
        return (
            False,
            "completed_linked_workout_already_in_actual_week",
            uncertainty,
            warnings,
        )
    if workout is not None and workout.status in {"completed", "modified"}:
        if workout.completion_method == "manual_untracked":
            warnings.append("manual_untracked_completion_not_recorded")
            return (
                False,
                "manual_untracked_completion_without_recorded_metrics",
                uncertainty,
                warnings,
            )
        if workout.scheduled_date is not None and workout.scheduled_date > scenario_date:
            warnings.append("future_completion_not_valid_at_scenario")
            return False, "completion_after_scenario_date", uncertainty, warnings
        warnings.append("completed_status_without_recorded_activity")
        return (
            False,
            "completed_status_without_recorded_activity",
            uncertainty,
            warnings,
        )
    if (
        workout is not None
        and workout.status == "planned"
        and (scenario_date, proposed.category) in actual_category_dates
    ):
        # The proposal may be the same session as an unlinked recording. Do not
        # guess identity or double count; exclude it and expose the ambiguity.
        uncertainty.append("ambiguous_unlinked_recorded_activity_same_day")
        warnings.append("ambiguous_projection_rows_excluded")
        return (
            False,
            "ambiguous_unlinked_recorded_activity_same_day",
            uncertainty,
            warnings,
        )
    if workout is None and (scenario_date, proposed.category) in actual_category_dates:
        uncertainty.append("proposed_session_overlaps_recorded_activity_same_day")
        warnings.append("proposed_session_overlap_not_resolved")
    return True, None, uncertainty, warnings


def _remaining_workouts(
    workouts: Sequence[PlannedWorkout],
    *,
    week_start: date,
    week_end: date,
    scenario_date: date,
    proposed_category: str,
    proposed_workout_id: int | None,
    actual_category_dates: set[tuple[date, str]],
) -> tuple[list[PlannedWorkout], list[dict[str, object]]]:
    remaining: list[PlannedWorkout] = []
    ambiguities: list[dict[str, object]] = []
    for workout in workouts:
        if proposed_workout_id is not None and workout.id == proposed_workout_id:
            continue
        if workout.status != "planned":
            continue
        if workout.workout_type == _REMAINING_REST_TYPE:
            continue
        if workout.external_activity_id is not None or workout.activity_source is not None:
            # A declared link or imported identity is already evidence of a
            # session; do not project it again as remaining.
            continue
        if workout.scheduled_date is not None:
            if not (scenario_date <= workout.scheduled_date <= week_end):
                continue
            if workout.scheduled_date == scenario_date and workout.sport == proposed_category:
                ambiguities.append(
                    {
                        "planned_workout_id": workout.id,
                        "scheduled_date": _iso(workout.scheduled_date),
                        "category": workout.sport,
                        "reason": "same_day_same_category_as_proposed",
                        "resolution": "excluded_from_remaining_projection",
                    }
                )
                continue
            if (workout.scheduled_date, workout.sport) in actual_category_dates:
                ambiguities.append(
                    {
                        "planned_workout_id": workout.id,
                        "scheduled_date": _iso(workout.scheduled_date),
                        "category": workout.sport,
                        "reason": "same_day_same_category_as_recorded_activity",
                        "resolution": "excluded_from_remaining_projection",
                    }
                )
                continue
        elif not (workout.flexible and workout.week_start == week_start):
            continue
        elif workout.sport == proposed_category:
            # Undated flexible rows can represent any day in the week. If the
            # proposal is the same category, identity cannot be resolved without
            # guessing. Exclude it from projection and report uncertainty.
            ambiguities.append(
                {
                    "planned_workout_id": workout.id,
                    "scheduled_date": None,
                    "category": workout.sport,
                    "flexible": True,
                    "reason": "flexible_same_category_as_proposed",
                    "resolution": "excluded_from_remaining_projection",
                }
            )
            continue
        elif any(category == workout.sport for _, category in actual_category_dates):
            # An observed same-week session of this category may be the same
            # flexible assignment. Do not claim a match or project it again.
            ambiguities.append(
                {
                    "planned_workout_id": workout.id,
                    "scheduled_date": None,
                    "category": workout.sport,
                    "flexible": True,
                    "reason": "flexible_same_category_as_recorded_activity",
                    "resolution": "excluded_from_remaining_projection",
                }
            )
            continue
        remaining.append(workout)
    remaining.sort(
        key=lambda workout: (
            workout.scheduled_date or scenario_date,
            workout.id or 0,
        )
    )
    return remaining, ambiguities


def _planned_metrics(workouts: Sequence[PlannedWorkout]) -> dict[str, Any]:
    return _metrics(
        session_count=len(workouts),
        distances=[
            _midpoint(workout.distance_min_m, workout.distance_max_m) for workout in workouts
        ],
        durations=[
            _midpoint(workout.duration_min_s, workout.duration_max_s) for workout in workouts
        ],
        elevations=[_midpoint(workout.ascent_min_m, workout.ascent_max_m) for workout in workouts],
        training_loads=(),
        training_load_status="unknown" if workouts else "not_applicable",
        training_load_reason=(
            "no_training_load_model_for_planned_sessions"
            if workouts
            else "no_remaining_planned_sessions"
        ),
    )


def _planned_category_metrics(
    workouts: Sequence[PlannedWorkout],
) -> dict[str, dict[str, Any]]:
    grouped: dict[str, list[PlannedWorkout]] = {}
    for workout in workouts:
        grouped.setdefault(workout.sport, []).append(workout)
    return {category: _planned_metrics(items) for category, items in grouped.items()}


def select_category_comparables(
    activities: Sequence[Activity],
    *,
    category: str,
    scenario_date: date,
    tz: tzinfo,
    limit: int = 3,
) -> list[dict[str, object]]:
    """Return recent comparable activities by normalized category, not raw type."""
    matched: list[tuple[date, Activity]] = []
    for activity in activities:
        if activity.category != category:
            continue
        local_day = _local_date(activity, tz)
        if local_day is None or local_day > scenario_date:
            continue
        matched.append((local_day, activity))
    matched.sort(key=lambda pair: pair[0], reverse=True)
    return [
        {
            "date": local_day.isoformat(),
            "activity_type": activity.activity_type,
            "category": activity.category,
            "distance_m": activity.distance,
            "duration_s": activity.duration,
            "elevation_gain_m": activity.elevation_gain,
        }
        for local_day, activity in matched[:limit]
    ]


def build_session_load_projection(
    *,
    actual_activities: Sequence[Activity],
    proposed: ProposedSession,
    active_plan_workouts: Sequence[PlannedWorkout],
    scenario_date: date,
    week_start: date,
    tz: tzinfo,
    include_remaining_planned: bool,
    remaining_plan_available: bool,
    remaining_unavailable_reason: str | None = None,
    coverage: dict[str, object] | None = None,
    limitations: Iterable[str] = (),
    warnings: Iterable[str] = (),
) -> dict[str, Any]:
    """Build a JSON-safe deterministic session-load projection payload."""
    week_end = week_start + timedelta(days=6)
    warning_set = set(warnings)
    limitation_set = set(limitations)
    evidence: list[str] = [
        "deterministic_session_load_projection",
        "calendar_week_monday_anchored",
        "actual_week_bounded_through_scenario_date",
        "proposed_training_load_not_inferred_from_distance",
        "identity_never_inferred_from_same_day_similarity",
    ]
    assumptions: list[str] = [
        "actual_week_uses_stored_activity_metrics",
        "planned_targets_use_min_max_midpoint",
        "missing_metrics_remain_unknown",
    ]

    # ------------------------------------------------------------------
    # Actual current calendar week
    # ------------------------------------------------------------------
    actual_metrics = _metrics(
        session_count=len(actual_activities),
        distances=[activity.distance for activity in actual_activities],
        durations=[activity.duration for activity in actual_activities],
        elevations=[activity.elevation_gain for activity in actual_activities],
        training_loads=[_garmin_load(activity) for activity in actual_activities],
        training_load_reason=(
            "no_activities_in_window" if not actual_activities else "no_recorded_training_load"
        ),
    )
    actual_metrics = _apply_coverage(actual_metrics, coverage)
    if coverage is not None and coverage.get("status") != "complete":
        warning_set.add("actual_week_coverage_incomplete")
    actual_week = {
        **actual_metrics,
        "by_category": _category_metrics(actual_activities),
    }

    # ------------------------------------------------------------------
    # Proposed session and double-count prevention
    # ------------------------------------------------------------------
    planned_workout = proposed.planned_workout
    actual_category_dates = _actual_category_dates(actual_activities, tz)
    proposed_counted, exclusion_reason, uncertainty, proposal_warnings = _proposed_state(
        proposed=proposed,
        actual_activities=actual_activities,
        actual_category_dates=actual_category_dates,
        scenario_date=scenario_date,
    )
    warning_set.update(proposal_warnings)
    if proposed_counted:
        evidence.append("proposed_session_counted_once")
    else:
        evidence.append("proposed_session_not_added")
        if exclusion_reason == "completed_linked_workout_already_in_actual_week":
            evidence.append("completed_linked_workout_excluded")
        elif exclusion_reason == "manual_untracked_completion_without_recorded_metrics":
            evidence.append("manual_untracked_completion_reported")
        elif exclusion_reason == "completion_after_scenario_date":
            evidence.append("future_completion_not_valid_at_scenario")
        elif exclusion_reason == "completed_status_without_recorded_activity":
            evidence.append("completed_status_without_recorded_activity")
        elif exclusion_reason == "rest_workout":
            evidence.append("rest_session_not_projected")
        elif exclusion_reason == "ambiguous_unlinked_recorded_activity_same_day":
            evidence.append("ambiguous_proposed_session_excluded")
    if uncertainty:
        evidence.append("ambiguous_proposed_session_reported")

    proposed_metrics = _metrics(
        session_count=1 if proposed_counted else 0,
        distances=[proposed.distance_m],
        durations=[proposed.duration_s],
        elevations=[proposed.elevation_gain_m],
        training_loads=(),
        training_load_status="unknown" if proposed_counted else "not_applicable",
        training_load_reason=(
            "no_training_load_model_for_proposed_session" if proposed_counted else exclusion_reason
        ),
    )
    if proposed.intensity is not None or planned_workout is not None:
        assumptions.append("structured_intensity_preserved_as_evidence_only")

    if proposed_counted:
        actual_plus_proposed = _combine_metrics(
            actual_metrics,
            proposed_metrics,
            training_load_status="unknown",
            training_load_reason="no_training_load_model_for_proposed_session",
        )
        actual_plus_categories = {
            category: _copy_metrics(metrics)
            for category, metrics in actual_week["by_category"].items()
        }
        proposed_category_metrics = _combine_metrics(
            actual_plus_categories.get(proposed.category)
            or _metrics(session_count=0, distances=(), durations=(), elevations=()),
            proposed_metrics,
            training_load_status="unknown",
            training_load_reason="no_training_load_model_for_proposed_session",
        )
        actual_plus_categories[proposed.category] = proposed_category_metrics
    else:
        actual_plus_proposed = _copy_metrics(actual_metrics)
        actual_plus_categories = {
            category: _copy_metrics(metrics)
            for category, metrics in actual_week["by_category"].items()
        }
    actual_plus_proposed["by_category"] = {
        category: actual_plus_categories[category]
        for category in sorted(
            actual_plus_categories, key=lambda item: _CATEGORY_RANK.get(item, 99)
        )
    }
    actual_plus_proposed["proposed_category"] = proposed.category
    actual_plus_proposed["proposed_category_metrics"] = _copy_metrics(
        actual_plus_categories.get(proposed.category)
        or _metrics(session_count=0, distances=(), durations=(), elevations=())
    )

    # ------------------------------------------------------------------
    # Optional remaining planned sessions in the same active-plan week
    # ------------------------------------------------------------------
    remaining_workouts: list[PlannedWorkout]
    ambiguities: list[dict[str, object]]
    if include_remaining_planned and remaining_plan_available:
        remaining_workouts, ambiguities = _remaining_workouts(
            active_plan_workouts,
            week_start=week_start,
            week_end=week_end,
            scenario_date=scenario_date,
            proposed_category=proposed.category,
            proposed_workout_id=planned_workout.id if planned_workout is not None else None,
            actual_category_dates=actual_category_dates,
        )
    else:
        remaining_workouts, ambiguities = [], []
    if ambiguities:
        warning_set.add("ambiguous_projection_rows_excluded")
    if not include_remaining_planned:
        remaining_planned: dict[str, Any] = {
            "included": False,
            "available": False,
            "reason": "not_requested",
            "session_count": 0,
            "distance_m": None,
            "duration_s": None,
            "elevation_gain_m": None,
            "garmin_training_load": None,
            "garmin_training_load_sample_count": 0,
            "garmin_training_load_status": "not_applicable",
            "garmin_training_load_reason": "not_requested",
            "missing": {
                "distance_m": 0,
                "duration_s": 0,
                "elevation_gain_m": 0,
            },
            "by_category": {},
            "workouts": [],
        }
    elif not remaining_plan_available:
        reason = remaining_unavailable_reason or "no_active_plan"
        remaining_planned = {
            "included": True,
            "available": False,
            "reason": reason,
            "session_count": 0,
            "distance_m": None,
            "duration_s": None,
            "elevation_gain_m": None,
            "garmin_training_load": None,
            "garmin_training_load_sample_count": 0,
            "garmin_training_load_status": "unknown",
            "garmin_training_load_reason": reason,
            "missing": {
                "distance_m": 0,
                "duration_s": 0,
                "elevation_gain_m": 0,
            },
            "by_category": {},
            "workouts": [],
        }
        warning_set.add(reason)
    else:
        remaining_metrics = _planned_metrics(remaining_workouts)
        remaining_planned = {
            "included": True,
            "available": True,
            "reason": None,
            **remaining_metrics,
            "by_category": _planned_category_metrics(remaining_workouts),
            "workouts": [_workout_summary(workout) for workout in remaining_workouts],
            "planned_target_method": PLANNED_TARGET_METHOD,
        }
        evidence.append("remaining_planned_from_active_plan")

    # ------------------------------------------------------------------
    # Projected week total
    # ------------------------------------------------------------------
    include_remaining_totals = bool(include_remaining_planned and remaining_planned["available"])
    if include_remaining_totals:
        projected_week_total = _combine_metrics(
            actual_plus_proposed,
            remaining_planned,
            training_load_status="unknown",
            training_load_reason="no_training_load_model_for_projected_total",
        )
        projected_week_total["by_category"] = _combine_category_maps(
            actual_plus_proposed["by_category"],
            remaining_planned["by_category"],
        )
        projected_week_total["proposed_category"] = proposed.category
        projected_week_total["proposed_category_metrics"] = _copy_metrics(
            projected_week_total["by_category"].get(proposed.category)
            or _metrics(session_count=0, distances=(), durations=(), elevations=())
        )
        projected_week_total["includes_remaining_planned"] = True
        projected_week_total["remaining_planned_status"] = "included"
    else:
        projected_week_total = _copy_metrics(actual_plus_proposed)
        projected_week_total["by_category"] = {
            category: _copy_metrics(metrics)
            for category, metrics in actual_plus_proposed["by_category"].items()
        }
        projected_week_total["proposed_category"] = proposed.category
        projected_week_total["proposed_category_metrics"] = _copy_metrics(
            projected_week_total["by_category"].get(proposed.category)
            or _metrics(session_count=0, distances=(), durations=(), elevations=())
        )
        projected_week_total["includes_remaining_planned"] = False
        projected_week_total["remaining_planned_status"] = (
            remaining_planned["reason"] or "not_included"
        )

    return {
        "schema_version": SESSION_LOAD_V2_SCHEMA_VERSION,
        "method": SESSION_LOAD_V2_METHOD,
        "scenario_date": scenario_date.isoformat(),
        "week": {
            "start": week_start.isoformat(),
            "end": week_end.isoformat(),
            "through": scenario_date.isoformat(),
            "is_complete": week_end <= scenario_date,
        },
        "activity_type": proposed.activity_type,
        "category": proposed.category,
        "purpose": proposed.purpose,
        "intensity": proposed.intensity,
        "planned_workout": (
            _workout_summary(planned_workout) if planned_workout is not None else None
        ),
        "planned_target_method": PLANNED_TARGET_METHOD,
        "metric_sources": dict(proposed.metric_sources),
        "actual_week": actual_week,
        "proposed_session": {
            "distance_m": proposed.distance_m,
            "duration_s": proposed.duration_s,
            "elevation_gain_m": proposed.elevation_gain_m,
            "category": proposed.category,
            "counted": proposed_counted,
            "exclusion_reason": exclusion_reason,
            "uncertainty": uncertainty,
            "metric_sources": dict(proposed.metric_sources),
            **proposed_metrics,
        },
        "actual_plus_proposed": actual_plus_proposed,
        "remaining_planned": remaining_planned,
        "projected_week_total": projected_week_total,
        "ambiguities": ambiguities,
        "assumptions": assumptions,
        "limitations": sorted(limitation_set),
        "warnings": sorted(warning_set),
        "evidence": evidence,
    }
