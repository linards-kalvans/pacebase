"""Deterministic evidence for planned-workout / recorded-activity candidates.

Matching is advisory only. This module never links an activity, changes a
workout status or fabricates a probability. It exposes the objective
comparisons a client can show before an explicit link: athlete-local date
relationship, derived sport category, and distance/duration range checks.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, tzinfo
from typing import Any

from pacebase.domain.entities import Activity, PlannedWorkout


@dataclass(frozen=True, kw_only=True)
class ActivityMatchEvidence:
    """Objective evidence for one planned-workout/activity pair."""

    activity_local_date: date
    activity_start_time: datetime
    same_local_day: bool
    local_date_delta_days: int
    within_assigned_week: bool
    category_match: bool
    duration_within_target: bool | None
    duration_delta_s: int | None
    distance_within_target: bool | None
    distance_delta_m: float | None
    activity_linked_workout_id: int | None
    activity_linked_plan_id: int | None
    available_for_link: bool
    evidence: list[str]


@dataclass(frozen=True, kw_only=True)
class WorkoutActivityCandidate:
    """One deterministic candidate, carrying no score or probability."""

    workout: PlannedWorkout
    activity: Activity
    evidence: ActivityMatchEvidence


def _range_check(
    value: float | None,
    low: float | None,
    high: float | None,
) -> tuple[bool | None, float | None]:
    if value is None or (low is None and high is None):
        return None, None
    if low is not None and value < low:
        return False, low - value
    if high is not None and value > high:
        return False, value - high
    return True, 0


def activity_local_date(activity: Activity, tz: tzinfo) -> date:
    """Return the athlete-local calendar date for a recorded activity."""
    if activity.start_time is None:
        raise ValueError("activity has no start_time")
    start = activity.start_time
    if start.tzinfo is None:
        raise ValueError("activity start_time must be timezone-aware")
    return start.astimezone(tz).date()


def evaluate_activity_match(
    workout: PlannedWorkout,
    activity: Activity,
    *,
    tz: tzinfo,
    linked_workout_id: int | None = None,
    linked_plan_id: int | None = None,
) -> WorkoutActivityCandidate:
    """Build objective candidate evidence without ranking or probabilities."""
    if activity.start_time is None:
        raise ValueError("activity has no start_time")
    local_day = activity_local_date(activity, tz)
    evidence: list[str] = []

    if workout.scheduled_date is not None:
        delta = (local_day - workout.scheduled_date).days
        same_local_day = delta == 0
        within_week = False
        if same_local_day:
            evidence.append("same_local_date")
        elif abs(delta) == 1:
            evidence.append("adjacent_local_date")
        else:
            evidence.append("outside_scheduled_date_window")
    else:
        assert workout.week_start is not None
        week_end = workout.week_start + timedelta(days=6)
        delta = (local_day - workout.week_start).days
        same_local_day = False
        within_week = workout.week_start <= local_day <= week_end
        evidence.append("within_assigned_week" if within_week else "outside_assigned_week")

    category_match = activity.category == workout.sport
    evidence.append("category_match" if category_match else "category_mismatch")

    duration_within, duration_delta = _range_check(
        activity.duration,
        workout.duration_min_s,
        workout.duration_max_s,
    )
    if workout.duration_min_s is None and workout.duration_max_s is None:
        evidence.append("no_duration_target")
    elif activity.duration is None:
        evidence.append("activity_duration_missing")
    elif duration_within:
        evidence.append("duration_within_planned_range")
    else:
        evidence.append(
            "duration_below_planned_range"
            if workout.duration_min_s is not None and activity.duration < workout.duration_min_s
            else "duration_above_planned_range"
        )

    distance_within, distance_delta = _range_check(
        activity.distance,
        workout.distance_min_m,
        workout.distance_max_m,
    )
    if workout.distance_min_m is None and workout.distance_max_m is None:
        evidence.append("no_distance_target")
    elif activity.distance is None:
        evidence.append("activity_distance_missing")
    elif distance_within:
        evidence.append("distance_within_planned_range")
    else:
        evidence.append(
            "distance_below_planned_range"
            if workout.distance_min_m is not None and activity.distance < workout.distance_min_m
            else "distance_above_planned_range"
        )

    if linked_workout_id is None:
        evidence.append("activity_unlinked")
    elif linked_workout_id == workout.id:
        evidence.append("activity_already_linked_here")
    else:
        evidence.append("activity_linked_elsewhere")

    return WorkoutActivityCandidate(
        workout=workout,
        activity=activity,
        evidence=ActivityMatchEvidence(
            activity_local_date=local_day,
            activity_start_time=activity.start_time,
            same_local_day=same_local_day,
            local_date_delta_days=delta,
            within_assigned_week=within_week,
            category_match=category_match,
            duration_within_target=duration_within,
            duration_delta_s=(int(duration_delta) if duration_delta is not None else None),
            distance_within_target=distance_within,
            distance_delta_m=(float(distance_delta) if distance_delta is not None else None),
            activity_linked_workout_id=linked_workout_id,
            activity_linked_plan_id=linked_plan_id,
            available_for_link=linked_workout_id is None,
            evidence=evidence,
        ),
    )


def candidate_sort_key(candidate: WorkoutActivityCandidate) -> tuple[Any, ...]:
    """Stable ordering by objective evidence, never a synthetic score."""
    evidence = candidate.evidence
    return (
        0 if evidence.available_for_link else 1,
        0 if evidence.category_match else 1,
        abs(evidence.local_date_delta_days),
        0 if evidence.same_local_day else 1,
        0 if evidence.duration_within_target else 1,
        evidence.duration_delta_s if evidence.duration_delta_s is not None else 0,
        0 if evidence.distance_within_target else 1,
        evidence.distance_delta_m if evidence.distance_delta_m is not None else 0.0,
        candidate.workout.id or 0,
        candidate.activity.source,
        candidate.activity.external_id,
    )
