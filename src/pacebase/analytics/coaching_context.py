"""Deterministic payload shaping for the aggregated coaching context.

This module is a pure read model. It receives already-fetched domain and
analytics values from the application layer and returns a compact,
JSON-safe payload. It never writes, never calls a repository and never
produces advice, diagnosis, injury risk or a training prescription.

Every collection is bounded here so a context call cannot grow into an
unbounded plan dump, raw stream or full-year activity list. Missing data
stays ``None``/empty with explicit warning, limitation and missing codes.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, tzinfo
from typing import Any

from pacebase.analytics.history import PeriodSummary
from pacebase.domain.entities import (
    Activity,
    AthleteProfile,
    Goal,
    PlannedWorkout,
    PlanWeek,
    SubjectiveFeeling,
    TrainingBlock,
    TrainingConstraint,
    TrainingPlan,
)

COACHING_CONTEXT_SCHEMA_VERSION = "1.0"
SCOPE_DAILY = "daily"
SCOPE_WEEKLY = "weekly"
SCOPE_SEASON = "season"
SCOPE_RACE = "race"
SCOPES: tuple[str, ...] = (SCOPE_DAILY, SCOPE_WEEKLY, SCOPE_SEASON, SCOPE_RACE)

MAX_RECENT_SESSIONS = 10
MAX_RECENT_FEELINGS = 7
MAX_ACTIVE_GOALS = 20
MAX_UPCOMING_RACES = 10
MAX_CONSTRAINTS = 20
MAX_TODAY_WORKOUTS = 10
MAX_UPCOMING_KEY_SESSIONS = 5
MAX_WEEK_WORKOUTS = 20
MAX_PLAN_BLOCKS = 12
MAX_PLAN_WEEKS = 16
MAX_PLAN_TARGETS = 10
MAX_HISTORY_PERIODS = 12
MAX_ADHERENCE_WEEKS = 6
MAX_LONGEST_RUN_WINDOWS = 4
MAX_PROFILE_AVAILABILITY = 7

UNITS: dict[str, str] = {
    "distance_m": "m",
    "duration_s": "s",
    "ascent_m": "m",
    "session_count": "count",
}


def iso_date(value: date | None) -> str | None:
    return value.isoformat() if value is not None else None


def _iso_datetime(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _int_or_none(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _float_or_none(value: Any) -> float | None:
    if value is None or isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


def _activity_local_day(activity: Activity, tz: tzinfo) -> date | None:
    if activity.start_time is None:
        return None
    return activity.start_time.astimezone(tz).date()


def serialize_profile(profile: AthleteProfile) -> dict[str, Any]:
    """Serialize a compact profile; detailed zones/HRV stay drill-down only."""
    prefs = profile.coaching_preferences
    return {
        "version": profile.version,
        "primary_sport": profile.primary_sport,
        "secondary_sports": list(profile.secondary_sports),
        "terrain_preferences": list(profile.terrain_preferences),
        "preferred_long_run_days": list(profile.preferred_long_run_days),
        "available_days": list(profile.available_days),
        "availability": [
            {
                "day": window.day,
                "min_duration_s": window.min_duration_s,
                "max_duration_s": window.max_duration_s,
            }
            for window in profile.availability[:MAX_PROFILE_AVAILABILITY]
        ],
        "strength_equipment": list(profile.strength_equipment),
        "coaching_preferences": {
            "conservative_progression": prefs.conservative_progression,
            "planning_detail": prefs.planning_detail,
        },
        "zone_count": len(profile.zones),
        "hrv_reference_count": len(profile.hrv_references),
    }


def serialize_constraint(constraint: TrainingConstraint) -> dict[str, Any]:
    return {
        "id": constraint.id,
        "constraint_type": constraint.constraint_type,
        "scope": constraint.scope,
        "notes": constraint.notes,
        "start_date": iso_date(constraint.start_date),
        "end_date": iso_date(constraint.end_date),
    }


def serialize_recovery(recovery: Any) -> dict[str, Any]:
    """Serialize the existing recovery result without adding interpretation."""
    return {
        "schema_version": recovery.schema_version,
        "method": recovery.method,
        "insufficient_data": recovery.insufficient_data,
        "sample_count": recovery.sample_count,
        "hrv_latest": recovery.hrv_latest,
        "hrv_baseline_mean": recovery.hrv_baseline_mean,
        "hrv_deviation": recovery.hrv_deviation,
        "hrv_sample_count": recovery.hrv_sample_count,
        "resting_hr_latest": recovery.resting_hr_latest,
        "resting_hr_baseline_mean": recovery.resting_hr_baseline_mean,
        "resting_hr_deviation": recovery.resting_hr_deviation,
        "resting_hr_sample_count": recovery.resting_hr_sample_count,
        "sleep_latest": recovery.sleep_latest,
        "sleep_baseline_mean": recovery.sleep_baseline_mean,
        "sleep_deviation": recovery.sleep_deviation,
        "sleep_sample_count": recovery.sleep_sample_count,
    }


def serialize_feeling(feeling: SubjectiveFeeling) -> dict[str, Any]:
    return {
        "id": feeling.id,
        "timestamp": _iso_datetime(feeling.timestamp),
        "energy": feeling.energy,
        "sleep_quality": feeling.sleep_quality,
        "soreness": feeling.soreness,
        "stress": feeling.stress,
        "motivation": feeling.motivation,
        "note": feeling.note,
    }


def serialize_goal(goal: Goal, *, as_of: date) -> dict[str, Any]:
    days_until = (goal.target_date - as_of).days if goal.target_date is not None else None
    return {
        "id": goal.id,
        "event": goal.event,
        "goal_type": goal.goal_type,
        "status": goal.status,
        "priority": goal.priority,
        "target_date": iso_date(goal.target_date),
        "days_until_target": days_until,
        "distance_m": goal.distance_m,
        "ascent_m": goal.ascent_m,
        "category": goal.category,
        "terrain": goal.terrain,
        "metric": goal.metric,
        "unit": goal.unit,
        "period": goal.period,
        "target_min": goal.target_min,
        "target_max": goal.target_max,
        "target_time_s": goal.target_time_s,
        "completion_objective": goal.completion_objective,
        "notes": goal.notes,
    }


def serialize_goal_progress(result: Any) -> dict[str, Any]:
    """Serialize deterministic goal progress evidence, never a verdict claim."""
    return {
        "goal_id": result.goal_id,
        "event": result.event,
        "goal_type": result.goal_type,
        "progress_status": result.progress_status,
        "target_comparison": result.target_comparison,
        "target_date": iso_date(result.target_date),
        "days_until_target": result.days_until_target,
        "period_start": iso_date(result.period_start),
        "period_end": iso_date(result.period_end),
        "period_is_open": result.period_is_open,
        "elapsed_days": result.elapsed_days,
        "remaining_days": result.remaining_days,
        "actual": result.actual,
        "actual_unit": result.actual_unit,
        "target_met": result.target_met,
        "reasons": list(result.reasons),
    }


def serialize_target(target: Any) -> dict[str, Any]:
    return {
        "id": target.id,
        "kind": target.kind,
        "metric": target.metric,
        "unit": target.unit,
        "min": target.min_value,
        "max": target.max_value,
        "target": target.target_value,
        "distance_m": target.distance_m,
        "duration_s": target.duration_s,
        "ascent_m": target.ascent_m,
        "description": target.description,
    }


def serialize_workout(workout: PlannedWorkout) -> dict[str, Any]:
    return {
        "id": workout.id,
        "week_id": workout.week_id,
        "week_start": iso_date(workout.week_start),
        "scheduled_date": iso_date(workout.scheduled_date),
        "assignment": "scheduled" if workout.scheduled_date is not None else "flexible_week",
        "sport": workout.sport,
        "workout_type": workout.workout_type,
        "purpose": workout.purpose,
        "description": workout.description,
        "priority": workout.priority,
        "flexible": workout.flexible,
        "status": workout.status,
        "planned": {
            "distance_min_m": workout.distance_min_m,
            "distance_max_m": workout.distance_max_m,
            "duration_min_s": workout.duration_min_s,
            "duration_max_s": workout.duration_max_s,
            "ascent_min_m": workout.ascent_min_m,
            "ascent_max_m": workout.ascent_max_m,
            "intensity_method": workout.intensity_method,
            "intensity_scale": workout.intensity_scale,
            "intensity_unit": workout.intensity_unit,
            "intensity_min": workout.intensity_min,
            "intensity_max": workout.intensity_max,
        },
        "link": {
            "activity_source": workout.activity_source,
            "external_activity_id": workout.external_activity_id,
            "link_method": workout.link_method,
            "completion_method": workout.completion_method,
        },
    }


def serialize_week(week: PlanWeek, *, include_workouts: bool) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": week.id,
        "week_start": iso_date(week.week_start),
        "block_id": week.block_id,
        "purpose": week.purpose,
        "outline": week.outline,
        "recovery_week": week.recovery_week,
        "targets": [serialize_target(target) for target in week.targets[:MAX_PLAN_TARGETS]],
        "warnings": (["week_targets_truncated"] if len(week.targets) > MAX_PLAN_TARGETS else []),
    }
    if include_workouts:
        payload["workouts"] = [
            serialize_workout(workout) for workout in week.workouts[:MAX_WEEK_WORKOUTS]
        ]
        payload["workout_count"] = len(week.workouts)
    return payload


def serialize_block(block: TrainingBlock) -> dict[str, Any]:
    return {
        "id": block.id,
        "title": block.title,
        "phase": block.phase,
        "purpose": block.purpose,
        "start_date": iso_date(block.start_date),
        "end_date": iso_date(block.end_date),
    }


def _serialize_category_summary(summary: Any) -> dict[str, Any]:
    return {
        "activity_count": summary.activity_count,
        "active_days": summary.active_days,
        "distance_m": summary.distance_m,
        "duration_s": summary.duration_s,
        "elevation_gain_m": summary.elevation_gain_m,
        "training_load": summary.training_load,
        "training_load_sample_count": summary.training_load_sample_count,
        "max_session_distance_m": summary.max_session_distance_m,
        "max_session_duration_s": summary.max_session_duration_s,
        "max_session_elevation_gain_m": summary.max_session_elevation_gain_m,
    }


def serialize_period(period: PeriodSummary) -> dict[str, Any]:
    return {
        "start_date": iso_date(period.start_date),
        "end_date": iso_date(period.end_date),
        "included_start": iso_date(period.included_start),
        "included_end": iso_date(period.included_end),
        "is_partial": period.is_partial,
        "is_complete": period.is_complete,
        "coverage_status": period.coverage_status,
        "covered_days": period.covered_days,
        "total_days": period.total_days,
        "by_category": {
            category: _serialize_category_summary(summary)
            for category, summary in period.by_category.items()
        },
    }


def serialize_session(activity: Activity, *, tz: tzinfo) -> dict[str, Any]:
    return {
        "source": activity.source,
        "external_id": activity.external_id,
        "local_date": iso_date(_activity_local_day(activity, tz)),
        "category": activity.category,
        "activity_type": activity.activity_type,
        "duration_s": activity.duration,
        "distance_m": activity.distance,
        "elevation_gain_m": activity.elevation_gain,
        "training_load": activity.training_load,
    }


def serialize_athlete_summary(result: Any) -> dict[str, Any]:
    """Serialize a compact long-term history summary for the season scope."""
    coverage = result.coverage
    return {
        "as_of": iso_date(result.as_of),
        "lookback_days": result.lookback_days,
        "coverage": {
            "status": coverage.status,
            "start_date": iso_date(coverage.start_date),
            "end_date": iso_date(coverage.end_date),
            "covered_days": coverage.covered_days,
            "total_days": coverage.total_days,
        },
        "complete_week_count": result.complete_week_count,
        "by_category": {
            category: {
                "totals": _serialize_category_summary(entry.totals),
                "weekly": {
                    "complete_week_count": entry.weekly.complete_week_count,
                    "mean_distance_m": entry.weekly.mean_distance_m,
                    "median_distance_m": entry.weekly.median_distance_m,
                    "mean_duration_s": entry.weekly.mean_duration_s,
                    "median_duration_s": entry.weekly.median_duration_s,
                    "mean_elevation_gain_m": entry.weekly.mean_elevation_gain_m,
                    "median_elevation_gain_m": entry.weekly.median_elevation_gain_m,
                    "mean_session_count": entry.weekly.mean_session_count,
                    "median_session_count": entry.weekly.median_session_count,
                },
            }
            for category, entry in result.by_category.items()
        },
        "sustained_four_week_running": {
            "method": result.sustained_four_week_running.method,
            "distance_m": result.sustained_four_week_running.distance_m,
            "start_date": iso_date(result.sustained_four_week_running.start_date),
            "end_date": iso_date(result.sustained_four_week_running.end_date),
            "weeks_used": result.sustained_four_week_running.weeks_used,
        },
        "longest_run_windows": [
            {
                "window_days": window.window_days,
                "start_date": iso_date(window.start_date),
                "end_date": iso_date(window.end_date),
                "coverage_status": window.coverage_status,
                "qualified": window.qualified,
                "longest_distance_m": window.longest_distance_m,
                "longest_duration_s": window.longest_duration_s,
                "longest_elevation_gain_m": window.longest_elevation_gain_m,
            }
            for window in result.longest_run_windows[:MAX_LONGEST_RUN_WINDOWS]
        ],
    }


def serialize_adherence(payload: dict[str, Any]) -> dict[str, Any]:
    """Compact an adherence payload; per-workout rows stay in the drill-down tool."""
    return {
        "available": True,
        "plan_id": payload["plan"]["id"],
        "window": payload["window"],
        "comparison": payload["comparison"],
        "totals": payload["totals"],
        "coverage": payload["coverage"],
        "provider_coverage": payload["provider_coverage"],
        "by_category": payload["by_category"],
        "weeks": payload["weeks"][:MAX_ADHERENCE_WEEKS],
        "warnings": payload["warnings"],
    }


def _bounded(items: Sequence[Any], limit: int) -> list[Any]:
    return list(items[:limit])


@dataclass(frozen=True, kw_only=True)
class CoachingContextSections:
    """Fetched sections supplied by the application service."""

    athlete: AthleteProfile | None = None
    constraints: Sequence[TrainingConstraint] = ()
    recovery: Any | None = None
    feelings: Sequence[SubjectiveFeeling] = ()
    rolling_windows: Sequence[PeriodSummary] = ()
    calendar_week: PeriodSummary | None = None
    recent_sessions: Sequence[Activity] = ()
    history_periods: Sequence[PeriodSummary] = ()
    athlete_summary: Any | None = None
    active_goals: Sequence[Goal] = ()
    upcoming_races: Sequence[Goal] = ()
    selected_goal: Goal | None = None
    selected_goal_progress: Any | None = None
    plan: TrainingPlan | None = None
    plan_weeks: Sequence[PlanWeek] = ()
    plan_blocks: Sequence[TrainingBlock] = ()
    historical_as_of: bool = False
    todays_workouts: Sequence[PlannedWorkout] = ()
    upcoming_key_sessions: Sequence[PlannedWorkout] = ()
    current_week: PlanWeek | None = None
    next_week: PlanWeek | None = None
    adherence_payload: dict[str, Any] | None = None
    readiness: dict[str, Any] | None = None
    warnings: Iterable[str] = ()
    limitations: Iterable[str] = ()
    missing: Iterable[str] = ()


def _training_section(
    *,
    sections: CoachingContextSections,
    scope: str,
    tz: tzinfo,
) -> dict[str, Any]:
    windows = {period.total_days: period for period in sections.rolling_windows}
    training: dict[str, Any] = {
        "rolling_7d": serialize_period(windows[7]) if 7 in windows else None,
        "rolling_28d": serialize_period(windows[28]) if 28 in windows else None,
        "calendar_week_to_date": (
            serialize_period(sections.calendar_week) if sections.calendar_week is not None else None
        ),
    }
    if scope in {SCOPE_DAILY, SCOPE_WEEKLY}:
        training["recent_sessions"] = [
            serialize_session(activity, tz=tz)
            for activity in _bounded(sections.recent_sessions, MAX_RECENT_SESSIONS)
        ]
        training["recent_sessions_truncated"] = len(sections.recent_sessions) > MAX_RECENT_SESSIONS
    if scope in {SCOPE_WEEKLY, SCOPE_SEASON}:
        periods = _bounded(sections.history_periods, MAX_HISTORY_PERIODS)
        training["weekly_history"] = [serialize_period(period) for period in periods]
        training["weekly_history_truncated"] = len(sections.history_periods) > MAX_HISTORY_PERIODS
    if scope == SCOPE_SEASON and sections.athlete_summary is not None:
        training["athlete_summary"] = serialize_athlete_summary(sections.athlete_summary)
    return training


def _goals_section(*, sections: CoachingContextSections, as_of: date, scope: str) -> dict[str, Any]:
    goals: dict[str, Any] = {
        "active": [
            serialize_goal(goal, as_of=as_of)
            for goal in _bounded(sections.active_goals, MAX_ACTIVE_GOALS)
        ],
        "active_truncated": len(sections.active_goals) > MAX_ACTIVE_GOALS,
        "upcoming_races": [
            serialize_goal(goal, as_of=as_of)
            for goal in _bounded(sections.upcoming_races, MAX_UPCOMING_RACES)
        ],
        "upcoming_races_truncated": len(sections.upcoming_races) > MAX_UPCOMING_RACES,
    }
    if sections.selected_goal is not None:
        goals["selected"] = serialize_goal(sections.selected_goal, as_of=as_of)
    return goals


def _plan_section(*, sections: CoachingContextSections, scope: str) -> dict[str, Any]:
    plan = sections.plan
    historical = sections.historical_as_of
    if plan is None:
        return {
            "active_plan_id": None,
            "version": None,
            "status": None,
            "current_revision": None,
            "goal_ids": [],
            "basis": "current_known_plan",
            "historical_date_requested": historical,
            "todays_workouts": [],
            "upcoming_key_sessions": [],
            "current_week": None,
            "next_week": None,
            "weekly_targets": [],
        }

    plan_payload: dict[str, Any] = {
        "active_plan_id": plan.id,
        "title": plan.title,
        "version": plan.version,
        "status": plan.status,
        "current_revision": plan.current_revision,
        "goal_ids": list(plan.goal_ids),
        "basis": "current_known_plan",
        "historical_date_requested": historical,
    }
    if scope in {SCOPE_DAILY, SCOPE_WEEKLY}:
        plan_payload["todays_workouts"] = [
            serialize_workout(workout)
            for workout in _bounded(sections.todays_workouts, MAX_TODAY_WORKOUTS)
        ]
        plan_payload["todays_workouts_truncated"] = (
            len(sections.todays_workouts) > MAX_TODAY_WORKOUTS
        )
        plan_payload["upcoming_key_sessions"] = [
            serialize_workout(workout)
            for workout in _bounded(sections.upcoming_key_sessions, MAX_UPCOMING_KEY_SESSIONS)
        ]
        plan_payload["upcoming_key_sessions_truncated"] = (
            len(sections.upcoming_key_sessions) > MAX_UPCOMING_KEY_SESSIONS
        )
        targets = list(sections.current_week.targets) if sections.current_week is not None else []
        plan_payload["weekly_targets"] = [
            serialize_target(target) for target in _bounded(targets, MAX_PLAN_TARGETS)
        ]
        plan_payload["weekly_targets_truncated"] = len(targets) > MAX_PLAN_TARGETS
    if scope == SCOPE_DAILY:
        plan_payload["current_week"] = (
            serialize_week(sections.current_week, include_workouts=False)
            if sections.current_week is not None
            else None
        )
    elif scope == SCOPE_WEEKLY:
        plan_payload["current_week"] = (
            serialize_week(sections.current_week, include_workouts=True)
            if sections.current_week is not None
            else None
        )
        plan_payload["next_week"] = (
            serialize_week(sections.next_week, include_workouts=True)
            if sections.next_week is not None
            else None
        )
    elif scope == SCOPE_SEASON:
        blocks = list(sections.plan_blocks) or list(plan.blocks)
        weeks = list(sections.plan_weeks) or list(plan.weeks)
        plan_payload["blocks"] = [
            serialize_block(block) for block in _bounded(blocks, MAX_PLAN_BLOCKS)
        ]
        plan_payload["blocks_truncated"] = len(blocks) > MAX_PLAN_BLOCKS
        plan_payload["weeks"] = [
            serialize_week(week, include_workouts=False) for week in _bounded(weeks, MAX_PLAN_WEEKS)
        ]
        plan_payload["weeks_truncated"] = len(plan.weeks) > len(weeks)
    elif scope == SCOPE_RACE:
        weeks = list(sections.plan_weeks) or list(plan.weeks)
        plan_payload["weeks"] = [
            serialize_week(week, include_workouts=False) for week in _bounded(weeks, MAX_PLAN_WEEKS)
        ]
        plan_payload["weeks_truncated"] = len(plan.weeks) > len(weeks)
    return plan_payload


def build_coaching_context(
    *,
    scope: str,
    as_of: date,
    timezone_name: str,
    tz: tzinfo,
    sections: CoachingContextSections,
) -> dict[str, Any]:
    """Assemble one bounded, scope-specific coaching-context payload."""
    if scope not in SCOPES:
        raise ValueError(f"scope must be one of {sorted(SCOPES)}, got {scope!r}")

    warning_set = set(sections.warnings)
    missing_set = set(sections.missing)
    if sections.plan is None:
        warning_set.add("no_active_plan")
        missing_set.add("active_plan")
    if sections.athlete is None:
        missing_set.add("athlete_profile")
    if sections.todays_workouts and len(sections.todays_workouts) > MAX_TODAY_WORKOUTS:
        warning_set.add("todays_workouts_truncated")
    if len(sections.active_goals) > MAX_ACTIVE_GOALS:
        warning_set.add("active_goals_truncated")
    if len(sections.upcoming_races) > MAX_UPCOMING_RACES:
        warning_set.add("upcoming_races_truncated")
    if len(sections.recent_sessions) > MAX_RECENT_SESSIONS:
        warning_set.add("recent_sessions_truncated")
    if len(sections.history_periods) > MAX_HISTORY_PERIODS:
        warning_set.add("weekly_history_truncated")
    if not sections.upcoming_races:
        warning_set.add("no_upcoming_races")
    if scope == SCOPE_RACE and sections.selected_goal is None:
        warning_set.add("no_selected_race")

    payload: dict[str, Any] = {
        "schema_version": COACHING_CONTEXT_SCHEMA_VERSION,
        "scope": scope,
        "as_of": as_of.isoformat(),
        "timezone": timezone_name,
        "units": dict(UNITS),
        "athlete": {
            "profile": (
                serialize_profile(sections.athlete) if sections.athlete is not None else None
            ),
            "active_constraints": [
                serialize_constraint(constraint)
                for constraint in _bounded(sections.constraints, MAX_CONSTRAINTS)
            ],
            "constraints_truncated": len(sections.constraints) > MAX_CONSTRAINTS,
        },
        "recovery": (
            serialize_recovery(sections.recovery) if sections.recovery is not None else None
        ),
        "subjective_feedback": {
            "latest": (serialize_feeling(sections.feelings[0]) if sections.feelings else None),
            "recent": [
                serialize_feeling(feeling)
                for feeling in _bounded(sections.feelings, MAX_RECENT_FEELINGS)
            ],
            "recent_truncated": len(sections.feelings) > MAX_RECENT_FEELINGS,
        },
        "training": _training_section(sections=sections, scope=scope, tz=tz),
        "goals": _goals_section(sections=sections, as_of=as_of, scope=scope),
        "plan": _plan_section(sections=sections, scope=scope),
    }

    if scope in {SCOPE_WEEKLY, SCOPE_RACE}:
        payload["adherence"] = (
            serialize_adherence(sections.adherence_payload)
            if sections.adherence_payload is not None
            else {"available": False, "reason": "adherence_unavailable"}
        )
    if scope == SCOPE_RACE:
        payload["preparation"] = {
            "goal_progress": (
                serialize_goal_progress(sections.selected_goal_progress)
                if sections.selected_goal_progress is not None
                else None
            ),
            "readiness": sections.readiness,
        }

    payload["warnings"] = sorted(warning_set)
    payload["limitations"] = sorted(set(sections.limitations))
    payload["missing"] = sorted(missing_set)
    return payload
