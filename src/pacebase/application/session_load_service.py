"""Application service — deterministic session-load projection composition.

Composes the Phase 1 query service (training context, comparables, actual
activity and coverage reads) with the Phase 2 planning service (active plan and
planned workout targets). It never writes, never infers physiological load from
distance, and never emits an injury score or fixed load ratio.
"""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import date, timedelta, tzinfo
from typing import Any, Protocol

from pacebase.analytics.session_load import (
    ProposedSession,
    build_session_load_projection,
    select_category_comparables,
)
from pacebase.analytics.trail_readiness import calculate_training_context
from pacebase.domain.activity_categories import category_for_activity_type
from pacebase.domain.entities import Activity, PlannedWorkout, TrainingPlan
from pacebase.domain.errors import NotFoundError

_INTENSITY_FIELDS = frozenset({"method", "scale", "unit", "min", "max"})
_INTENSITY_METHODS = frozenset(
    {
        "rpe",
        "heart_rate_zone",
        "pace_zone",
        "power_zone",
        "heart_rate",
        "pace",
        "power",
    }
)
_ZONE_INTENSITY_METHODS = frozenset(
    {"heart_rate_zone", "pace_zone", "power_zone", "heart_rate", "pace", "power"}
)
_RPE_SCALE_PATTERN = re.compile(r"^\s*(?P<low>\d+(?:\.\d+)?)\s*-\s*(?P<high>\d+(?:\.\d+)?)\s*$")


class _SessionLoadPlanner(Protocol):
    def local_today(self) -> date: ...

    async def get_active_training_plan(self) -> TrainingPlan | None: ...

    async def get_planned_workouts(
        self,
        *,
        start: date,
        end: date,
        plan_id: int | None = None,
        status: str | None = None,
        limit: int = 500,
    ) -> Sequence[PlannedWorkout]: ...


class _SessionLoadQuery(Protocol):
    async def period_activities(self, *, start: date, end: date) -> Sequence[Activity]: ...

    async def period_training_summary(self, *, start: date, end: date) -> Any: ...


@dataclass(frozen=True, kw_only=True)
class SessionLoadV2Result:
    """A fully materialized JSON-safe session-load projection payload."""

    payload: dict[str, Any] = field(default_factory=dict)


def _local_week_start(day: date) -> date:
    return day - timedelta(days=day.weekday())


def _local_date(activity: Activity, tz: tzinfo) -> date | None:
    start_time = activity.start_time
    if start_time is None or start_time.tzinfo is None:
        return None
    return start_time.astimezone(tz).date()


def _midpoint(low: float | None, high: float | None) -> float | None:
    if low is None and high is None:
        return None
    if low is None:
        return float(high)  # type: ignore[arg-type]
    if high is None:
        return float(low)
    return (float(low) + float(high)) / 2.0


def _normalise_intensity(value: object) -> dict[str, object] | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise TypeError("intensity must be an object or null")
    unknown = set(value) - _INTENSITY_FIELDS
    if unknown:
        raise ValueError(f"intensity contains unsupported fields: {sorted(unknown)}")
    normalised: dict[str, object] = {}
    for key in ("method", "scale", "unit"):
        item = value.get(key)
        if item is not None:
            if not isinstance(item, str) or not item.strip():
                raise ValueError(f"intensity.{key} must be a non-empty string or null")
            normalised[key] = item
        else:
            normalised[key] = None
    low = value.get("min")
    high = value.get("max")
    for name, item in (("min", low), ("max", high)):
        if item is None:
            normalised[name] = None
            continue
        if isinstance(item, bool) or not isinstance(item, int | float):
            raise TypeError(f"intensity.{name} must be a finite number or null")
        if not math.isfinite(float(item)) or item < 0:
            raise ValueError(f"intensity.{name} must be finite and non-negative, got {item}")
        normalised[name] = float(item)

    method = normalised["method"]
    if method is None:
        if any(normalised[key] is not None for key in ("scale", "unit", "min", "max")):
            raise ValueError("intensity scale/unit/range require an intensity method")
        raise ValueError("intensity requires a method")
    if method not in _INTENSITY_METHODS:
        raise ValueError(
            f"intensity.method must be one of {sorted(_INTENSITY_METHODS)}, got {method!r}"
        )
    if normalised["min"] is None and normalised["max"] is None:
        raise ValueError("intensity target requires min and/or max")
    if (
        normalised["min"] is not None
        and normalised["max"] is not None
        and float(normalised["min"]) > float(normalised["max"])  # type: ignore[arg-type]
    ):
        raise ValueError("intensity.min must be <= intensity.max")
    if method == "rpe":
        scale = normalised["scale"]
        if not isinstance(scale, str):
            raise ValueError("RPE intensity requires an explicit scale such as '0-10'")
        match = _RPE_SCALE_PATTERN.match(scale)
        if match is None:
            raise ValueError(
                f"RPE intensity scale must be a numeric range such as '0-10', got {scale!r}"
            )
        low_bound = float(match.group("low"))
        high_bound = float(match.group("high"))
        if low_bound > high_bound:
            raise ValueError("RPE scale low bound must be <= high bound")
        for name in ("min", "max"):
            item = normalised[name]
            if item is not None and not (low_bound <= float(item) <= high_bound):  # type: ignore[arg-type]
                raise ValueError(
                    f"intensity.{name}={item} is outside the explicit RPE scale {scale!r}"
                )
    else:
        assert method in _ZONE_INTENSITY_METHODS
        if not normalised["unit"] and not normalised["scale"]:
            raise ValueError(
                "zone intensity requires an explicit scale or unit/reference "
                "(for example 'Z2' or 'bpm')"
            )
    return normalised


def _workout_intensity(workout: PlannedWorkout) -> dict[str, object] | None:
    if workout.intensity_method is None:
        return None
    return {
        "method": workout.intensity_method,
        "scale": workout.intensity_scale,
        "unit": workout.intensity_unit,
        "min": workout.intensity_min,
        "max": workout.intensity_max,
    }


class SessionLoadService:
    """Read-only deterministic session-load projection over stored data and plans."""

    def __init__(
        self,
        *,
        planning_service: _SessionLoadPlanner,
        query_service: _SessionLoadQuery,
        tz: tzinfo,
    ) -> None:
        self._planning = planning_service
        self._query = query_service
        self._tz = tz

    async def assess_session_load_v2(
        self,
        *,
        activity_type: str | None = None,
        distance_m: float | None = None,
        duration_s: int | None = None,
        elevation_gain_m: float | None = None,
        scenario_date: date | None = None,
        planned_workout_id: int | None = None,
        intensity: object = None,
        purpose: str | None = None,
        include_remaining_planned: bool = True,
    ) -> SessionLoadV2Result:
        """Return actual, proposed and optional remaining planned week evidence."""
        if scenario_date is not None and type(scenario_date) is not date:
            raise ValueError("scenario_date must be a date or None")
        if planned_workout_id is not None and (
            isinstance(planned_workout_id, bool)
            or not isinstance(planned_workout_id, int)
            or planned_workout_id <= 0
        ):
            raise ValueError(
                f"planned_workout_id must be a positive integer or None, got {planned_workout_id!r}"
            )
        if not isinstance(include_remaining_planned, bool):
            raise TypeError("include_remaining_planned must be a boolean")
        if purpose is not None and (not isinstance(purpose, str) or not purpose.strip()):
            raise ValueError("purpose must be a non-empty string or null")
        if activity_type is not None and (
            not isinstance(activity_type, str) or not activity_type.strip()
        ):
            raise ValueError("activity_type must be a non-empty string or null")
        if distance_m is not None and (
            isinstance(distance_m, bool)
            or not isinstance(distance_m, int | float)
            or not math.isfinite(float(distance_m))
            or distance_m < 0
        ):
            raise ValueError(f"distance_m must be finite and non-negative, got {distance_m!r}")
        if elevation_gain_m is not None and (
            isinstance(elevation_gain_m, bool)
            or not isinstance(elevation_gain_m, int | float)
            or not math.isfinite(float(elevation_gain_m))
            or elevation_gain_m < 0
        ):
            raise ValueError(
                f"elevation_gain_m must be finite and non-negative, got {elevation_gain_m!r}"
            )
        if duration_s is not None and (
            isinstance(duration_s, bool)
            or not isinstance(duration_s, int | float)
            or duration_s <= 0
        ):
            raise ValueError(f"duration_s must be positive, got {duration_s!r}")

        today = self._planning.local_today()
        scenario = scenario_date if scenario_date is not None else today
        week_start = _local_week_start(scenario)
        week_end = week_start + timedelta(days=6)
        warnings: set[str] = set()
        limitations: set[str] = set()
        if scenario < today:
            limitations.add("historical_plan_state_unavailable")
            warnings.add("historical_scenario_plan_not_reconstructed")
        elif scenario > today:
            warnings.add("future_scenario_date")

        plan = await self._planning.get_active_training_plan()
        plan_workouts = self._flatten_plan_workouts(plan)
        planned_workout = await self._resolve_planned_workout(
            planned_workout_id,
            plan_workouts=plan_workouts,
            week_start=week_start,
            week_end=week_end,
        )

        resolved_type = activity_type
        if planned_workout is not None:
            if resolved_type is None:
                resolved_type = planned_workout.sport
            elif resolved_type != planned_workout.sport:
                warnings.add("activity_type_differs_from_planned_workout")
            if (
                planned_workout.scheduled_date is not None
                and planned_workout.scheduled_date != scenario
            ):
                warnings.add("planned_workout_date_differs_from_scenario_date")
        if resolved_type is None:
            raise ValueError("activity_type or planned_workout_id is required")
        if planned_workout is not None and resolved_type == planned_workout.sport:
            category = planned_workout.sport
        else:
            category = category_for_activity_type(resolved_type)

        explicit_intensity = _normalise_intensity(intensity)
        resolved_intensity = (
            explicit_intensity
            if intensity is not None
            else _workout_intensity(planned_workout)
            if planned_workout is not None
            else None
        )
        resolved_purpose = (
            purpose
            if purpose is not None
            else (planned_workout.purpose if planned_workout is not None else None)
        )

        metric_sources: dict[str, str] = {}
        resolved_distance = self._resolve_metric(
            "distance_m",
            distance_m,
            planned_workout.distance_min_m if planned_workout is not None else None,
            planned_workout.distance_max_m if planned_workout is not None else None,
            metric_sources,
        )
        resolved_duration = self._resolve_metric(
            "duration_s",
            duration_s,
            planned_workout.duration_min_s if planned_workout is not None else None,
            planned_workout.duration_max_s if planned_workout is not None else None,
            metric_sources,
        )
        resolved_elevation = self._resolve_metric(
            "elevation_gain_m",
            elevation_gain_m,
            planned_workout.ascent_min_m if planned_workout is not None else None,
            planned_workout.ascent_max_m if planned_workout is not None else None,
            metric_sources,
        )

        activities = list(
            await self._query.period_activities(
                start=scenario - timedelta(days=89),
                end=scenario,
            )
        )
        actual_activities = [
            activity
            for activity in activities
            if (local_day := _local_date(activity, self._tz)) is not None
            and week_start <= local_day <= scenario
        ]
        summary = (
            await self._query.period_training_summary(start=week_start, end=scenario)
        ).summary
        coverage = self._coverage_payload(summary)
        training_context = calculate_training_context(
            [self._activity_to_dict(activity) for activity in activities],
            assessment_day=scenario,
            tz=self._tz,
        )
        comparables = select_category_comparables(
            activities,
            category=category,
            scenario_date=scenario,
            tz=self._tz,
        )

        missing_data: set[str] = set()
        if resolved_distance is None:
            missing_data.add("distance")
        if resolved_duration is None:
            missing_data.add("duration")
        if resolved_elevation is None:
            missing_data.add("elevation_gain")
        if coverage is not None and coverage["status"] != "complete" and not actual_activities:
            missing_data.add("actual_week")
        if not include_remaining_planned:
            missing_data.discard("remaining_planned")

        payload = build_session_load_projection(
            actual_activities=actual_activities,
            proposed=ProposedSession(
                activity_type=resolved_type,
                category=category,
                distance_m=resolved_distance,
                duration_s=(int(resolved_duration) if resolved_duration is not None else None),
                elevation_gain_m=resolved_elevation,
                purpose=resolved_purpose,
                intensity=resolved_intensity,
                planned_workout=planned_workout,
                metric_sources=metric_sources,
            ),
            active_plan_workouts=plan_workouts,
            scenario_date=scenario,
            week_start=week_start,
            tz=self._tz,
            include_remaining_planned=include_remaining_planned,
            remaining_plan_available=plan is not None and scenario >= today,
            remaining_unavailable_reason=(
                "historical_plan_state_unavailable" if scenario < today else "no_active_plan"
            ),
            coverage=coverage,
            limitations=limitations,
            warnings=warnings,
        )
        payload["timezone"] = self._timezone_name()
        payload["training_context"] = _serialize_training_context(training_context)
        payload["comparable_activities"] = comparables
        payload["missing_data"] = sorted(missing_data)
        return SessionLoadV2Result(payload=payload)

    # ------------------------------------------------------------------
    # Composition helpers
    # ------------------------------------------------------------------

    def _flatten_plan_workouts(self, plan: TrainingPlan | None) -> list[PlannedWorkout]:
        if plan is None:
            return []
        workouts: list[PlannedWorkout] = []
        for week in plan.weeks:
            if week.week_start is None:
                continue
            for workout in week.workouts:
                workouts.append(replace(workout, week_start=week.week_start, plan_id=plan.id))
        return workouts

    async def _resolve_planned_workout(
        self,
        planned_workout_id: int | None,
        *,
        plan_workouts: Sequence[PlannedWorkout],
        week_start: date,
        week_end: date,
    ) -> PlannedWorkout | None:
        if planned_workout_id is None:
            return None
        for workout in plan_workouts:
            if workout.id == planned_workout_id:
                return workout
        # A draft or otherwise non-active plan may still be explicitly named.
        candidates = list(
            await self._planning.get_planned_workouts(
                start=week_start,
                end=week_end,
                limit=1000,
            )
        )
        for workout in candidates:
            if workout.id == planned_workout_id:
                return workout
        raise NotFoundError(
            f"planned workout id={planned_workout_id} was not found in the "
            "active plan or scenario week"
        )

    @staticmethod
    def _resolve_metric(
        name: str,
        explicit: float | None,
        low: float | None,
        high: float | None,
        sources: dict[str, str],
    ) -> float | None:
        if explicit is not None:
            sources[name] = "explicit"
            return float(explicit)
        midpoint = _midpoint(low, high)
        if midpoint is not None:
            sources[name] = "planned_workout"
        return midpoint

    @staticmethod
    def _activity_to_dict(activity: Activity) -> dict[str, Any]:
        return {
            "start_time": activity.start_time,
            "activity_type": activity.activity_type,
            "distance": activity.distance,
            "duration": activity.duration,
            "elevation_gain": activity.elevation_gain,
            "training_load": activity.metrics.get("garmin_training_load"),
        }

    @staticmethod
    def _coverage_payload(summary: Any) -> dict[str, object] | None:
        if summary is None:
            return None
        return {
            "status": summary.coverage_status,
            "start": summary.included_start.isoformat(),
            "end": summary.included_end.isoformat(),
            "covered_days": summary.covered_days,
            "total_days": summary.total_days,
            "is_complete": summary.is_complete,
        }

    def _timezone_name(self) -> str:
        key = getattr(self._tz, "key", None)
        return key if isinstance(key, str) else str(self._tz)


def _serialize_training_context(context: Any) -> dict[str, object]:
    def window(value: Any) -> dict[str, object]:
        return {
            "days": value.days,
            "run_count": value.run_count,
            "run_distance_m": value.run_distance_m,
            "run_duration_s": value.run_duration_s,
            "run_elevation_gain_m": value.run_elevation_gain_m,
        }

    return {
        "schema_version": context.schema_version,
        "method": context.method,
        "days_7": window(context.days_7),
        "days_28": window(context.days_28),
        "non_run_garmin_training_load_28d": context.non_run_training_load_28d,
        "non_run_garmin_training_load_sample_count": context.non_run_training_load_sample_count,
        "latest_activity_date": (
            context.latest_activity_date.isoformat()
            if context.latest_activity_date is not None
            else None
        ),
        "latest_activity_type": context.latest_activity_type,
        "missing_data": list(context.missing_data),
    }
