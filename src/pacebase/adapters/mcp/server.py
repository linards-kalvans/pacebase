"""FastMCP adapter — register read tools and optional planning tools over stdio.

With no optional services the factory registers exactly fifteen read tools:
the eight original MVP tools, recovery-quality, data-quality and
evidence-only trail-readiness reads, and four calendar-history reads. A
planning service adds 43 planning and durable-athlete-state tools: the 15
legacy tools (5 goals + 5 plans + 5 feelings), 5 versioned typed-goal tools,
6 athlete-state tools, 2 versioned partial-feedback tools, 9 versioned v2
plan-lifecycle tools, 4 auditable-revision tools and 2 completed/archived-plan
correction tools, for 58 tools. The optional activity-feedback (4),
workout-matching (4), plan-adherence (1), coaching-context (1), session-load (1)
and performance-analytics (11) services add 22 more, for 80 tools when every
service is supplied.

Tool errors translate domain validation and not-found into a clear
``RuntimeError`` message — never database or traceback details.
"""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime
from typing import Any, Protocol, cast

from fastmcp import FastMCP
from mcp.types import Tool as MCPTool

from pacebase.analytics.goals import GoalProgressResult
from pacebase.analytics.history import (
    AthleteSummaryResult,
    CategorySummary,
    CoverageSummary,
    LongestRunWindow,
    PeriodSummary,
    SustainedFourWeekSummary,
    WeeklyCategorySummary,
)
from pacebase.analytics.recovery import RecoveryResult
from pacebase.analytics.recovery_quality import (
    BaselineQuality,
    MetricQuality,
    RecoveryQualityResult,
)
from pacebase.analytics.trail_readiness import (
    ComparableActivity,
    LoadWindow,
    SessionLoadContextResult,
    TrailRaceReadinessResult,
    TrainingContext,
)
from pacebase.application.query_service import (
    DataQualityResult,
    DatasetOperationalQuality,
    ObservationQuality,
    QueryService,
)
from pacebase.domain.entities import (
    AthleteProfile,
    DatasetCoverage,
    DatasetSyncAttempt,
    Goal,
    PlannedWorkout,
    PlanTarget,
    PlanWeek,
    SubjectiveFeeling,
    TrainingBlock,
    TrainingConstraint,
    TrainingPlan,
)
from pacebase.domain.errors import (
    ConfigurationError,
    ConflictError,
    NotFoundError,
    SourcePayloadError,
)
from pacebase.domain.measurements import ACTIVITY_METRICS, WELLNESS_METRICS

EXPECTED_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "get_recent_activities",
        "get_activity",
        "get_daily_wellness",
        "get_training_summary",
        "get_period_training_summary",
        "get_rolling_training_summary",
        "get_training_history",
        "get_athlete_summary",
        "get_recovery_status",
        "get_recovery_quality",
        "get_data_quality",
        "get_trail_race_readiness",
        "get_trail_race_evidence",
        "get_training_readiness",
        "assess_session_load",
    }
)

PLANNING_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "create_goal",
        "update_goal",
        "delete_goal",
        "get_goal",
        "list_goals",
        "create_training_plan",
        "update_training_plan",
        "delete_training_plan",
        "get_training_plan",
        "list_training_plans",
        "record_subjective_feeling",
        "update_subjective_feeling",
        "delete_subjective_feeling",
        "get_subjective_feeling",
        "list_subjective_feelings",
        "record_subjective_feeling_v2",
        "update_subjective_feeling_v2",
        "create_goal_v2",
        "update_goal_v2",
        "get_goal_v2",
        "list_goals_v2",
        "get_goal_progress",
        "get_athlete_profile",
        "update_athlete_profile",
        "set_training_constraint",
        "list_training_constraints",
        "update_training_constraint",
        "archive_training_constraint",
        "create_training_plan_v2",
        "get_training_plan_v2",
        "list_training_plans_v2",
        "update_training_plan_v2",
        "activate_training_plan",
        "archive_training_plan",
        "complete_training_plan",
        "get_active_training_plan",
        "get_planned_workouts",
        "validate_plan_revision",
        "revise_training_plan",
        "list_plan_revisions",
        "get_plan_revision",
    }
)

GOAL_SCHEMA_VERSION = "1.0"
GOAL_V2_SCHEMA_VERSION = "2.0"
GOAL_PROGRESS_SCHEMA_VERSION = "1.0"
COACHING_CONFIG_SCHEMA_VERSION = "1.0"
SUBJECTIVE_FEEDBACK_V2_SCHEMA_VERSION = "2.0"
PLAN_V2_SCHEMA_VERSION = "2.0"
PLAN_REVISION_SCHEMA_VERSION = "1.0"
ACTIVITY_FEEDBACK_SCHEMA_VERSION = "3.0"
WORKOUT_MATCH_SCHEMA_VERSION = "1.0"
PLAN_ADHERENCE_SCHEMA_VERSION = "1.0"
COACHING_CONTEXT_SCHEMA_VERSION = "1.0"


class _PlanningServiceLike(Protocol):
    """Protocol matching both the real ``PlanningService`` and test fakes.

    The fake uses ``**fields`` for update methods; the real service
    uses explicit kwargs. Both match this Protocol because ``**fields``
    accepts any explicit kwargs.
    """

    async def create_goal(
        self,
        *,
        event: str,
        target_date: date | None,
        distance_m: float | None,
        ascent_m: float | None,
        status: str,
        gpx_xml: str | None,
        goal_type: str = "race",
        priority: str | None = None,
        effective_start: date | None = None,
        notes: str | None = None,
        category: str | None = None,
        terrain: str | None = None,
        target_time_s: int | None = None,
        completion_objective: str | None = None,
        event_url: str | None = None,
        metric: str | None = None,
        unit: str | None = None,
        period: str | None = None,
        target_min: float | None = None,
        target_max: float | None = None,
    ) -> Any: ...

    async def update_goal(
        self,
        goal_id: int,
        *,
        event: str | None = None,
        target_date: date | None = None,
        distance_m: float | None = None,
        ascent_m: float | None = None,
        status: str | None = None,
        gpx_xml: str | None = None,
    ) -> Any: ...

    async def delete_goal(self, goal_id: int) -> Any: ...

    async def get_goal(self, goal_id: int, *, include_route: bool = False) -> Any: ...

    async def list_goals(
        self,
        *,
        status: str | None = None,
        goal_type: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> Any: ...

    async def update_goal_typed(
        self,
        goal_id: int,
        *,
        patch: dict[str, object],
    ) -> Any: ...

    async def get_goal_progress(
        self,
        goal_id: int,
        *,
        as_of: date | None = None,
        period_start: date | None = None,
    ) -> Any: ...

    async def create_training_plan(
        self,
        *,
        title: str,
        description: str | None,
        weeks: list[Any],
        goal_ids: Sequence[int],
    ) -> Any: ...

    async def update_training_plan(
        self,
        plan_id: int,
        *,
        title: str,
        description: str | None,
        weeks: list[Any],
        goal_ids: Sequence[int],
        expected_version: int | None = None,
    ) -> Any: ...

    async def delete_training_plan(
        self, plan_id: int, *, expected_version: int | None = None
    ) -> Any: ...

    async def get_training_plan(self, plan_id: int) -> Any: ...

    async def list_training_plans(self, *, limit: int = 50, offset: int = 0) -> Any: ...

    async def create_training_plan_v2(
        self,
        *,
        title: str,
        description: str | None = None,
        goal_ids: Sequence[int] = (),
        blocks: Sequence[dict[str, object]] = (),
        weeks: Sequence[dict[str, object]] = (),
    ) -> Any: ...

    async def update_training_plan_v2(
        self,
        plan_id: int,
        *,
        expected_version: int,
        patch: dict[str, object],
    ) -> Any: ...

    async def get_training_plan_v2(self, plan_id: int) -> Any: ...

    async def list_training_plans_v2(
        self, *, status: str | None = None, limit: int = 50, offset: int = 0
    ) -> Any: ...

    async def activate_training_plan(
        self,
        plan_id: int,
        *,
        expected_version: int,
        replace_active: bool = False,
    ) -> Any: ...

    async def archive_training_plan(self, plan_id: int, *, expected_version: int) -> Any: ...

    async def complete_training_plan(self, plan_id: int, *, expected_version: int) -> Any: ...

    async def get_active_training_plan(
        self, *, as_of: date | None = None, include_weeks: bool = False
    ) -> Any: ...

    def local_today(self) -> date: ...

    async def get_planned_workouts(
        self,
        *,
        start: date,
        end: date,
        plan_id: int | None = None,
        status: str | None = None,
        limit: int = 500,
    ) -> Any: ...

    async def validate_plan_revision(
        self,
        plan_id: int,
        *,
        expected_version: int,
        changes: dict[str, object] | list[dict[str, object]],
    ) -> Any: ...

    async def revise_training_plan(
        self,
        plan_id: int,
        *,
        expected_version: int,
        changes: dict[str, object] | list[dict[str, object]],
        reason: str,
        actor: str | None = None,
        source: str | None = None,
        idempotency_key: str | None = None,
    ) -> Any: ...

    async def correct_completed_plan_workout(
        self,
        plan_id: int,
        *,
        expected_version: int,
        operations: object,
        reason: str,
        actor: str | None = None,
        source: str | None = None,
        idempotency_key: str | None = None,
    ) -> Any: ...

    async def correct_archived_plan_workout(
        self,
        plan_id: int,
        *,
        workout_id: int,
        expected_version: int,
        reason: str,
        actor: str | None = None,
        source: str | None = None,
        idempotency_key: str | None = None,
    ) -> Any: ...

    async def list_plan_revisions(
        self, plan_id: int, *, limit: int = 50, offset: int = 0
    ) -> Any: ...

    async def get_plan_revision(self, plan_id: int, revision: int) -> Any: ...

    async def record_subjective_feeling(
        self,
        *,
        energy: int | None = None,
        sleep_quality: int | None = None,
        soreness: int | None = None,
        stress: int | None = None,
        motivation: int | None = None,
        note: str | None = None,
        timestamp: datetime | None = None,
        idempotency_key: str | None = None,
    ) -> Any: ...

    async def update_subjective_feeling(
        self,
        feeling_id: int,
        *,
        energy: int | None = None,
        sleep_quality: int | None = None,
        soreness: int | None = None,
        stress: int | None = None,
        motivation: int | None = None,
        note: str | None = None,
        timestamp: datetime | None = None,
    ) -> Any: ...

    async def update_subjective_feeling_patch(
        self,
        feeling_id: int,
        *,
        patch: dict[str, object],
    ) -> Any: ...

    async def delete_subjective_feeling(self, feeling_id: int) -> Any: ...

    async def get_subjective_feeling(self, feeling_id: int) -> Any: ...

    async def list_subjective_feelings(
        self,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> Any: ...

    async def get_athlete_profile(self) -> Any: ...

    async def update_athlete_profile(
        self,
        *,
        patch: dict[str, object],
        expected_version: int | None = None,
    ) -> Any: ...

    async def create_training_constraint(
        self,
        *,
        constraint_type: str,
        start_date: date,
        end_date: date,
        scope: str | None = None,
        notes: str | None = None,
    ) -> Any: ...

    async def list_training_constraints(
        self,
        *,
        as_of: date | None = None,
        include_archived: bool = False,
        limit: int = 50,
        offset: int = 0,
    ) -> Any: ...

    async def update_training_constraint(
        self,
        constraint_id: int,
        *,
        patch: dict[str, object],
        expected_version: int | None = None,
    ) -> Any: ...

    async def archive_training_constraint(
        self,
        constraint_id: int,
        *,
        expected_version: int | None = None,
    ) -> Any: ...


class _ActivityFeedbackServiceLike(Protocol):
    """Protocol matching ``ActivityFeedbackService`` and test fakes."""

    async def record_activity_feedback(
        self,
        *,
        activity_source: str | None = None,
        external_activity_id: str | None = None,
        planned_workout_id: int | None = None,
        untracked: bool = False,
        session_rpe: int | None = None,
        perceived_difficulty: int | None = None,
        enjoyment: int | None = None,
        discomfort_notes: str | None = None,
        notes: str | None = None,
        idempotency_key: str | None = None,
    ) -> Any: ...

    async def update_activity_feedback(
        self,
        feedback_id: int,
        *,
        patch: dict[str, object],
    ) -> Any: ...

    async def get_activity_feedback(self, feedback_id: int) -> Any: ...

    async def list_activity_feedback(
        self,
        *,
        activity_source: str | None = None,
        external_activity_id: str | None = None,
        planned_workout_id: int | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> Any: ...


class _WorkoutMatchingServiceLike(Protocol):
    """Protocol matching ``WorkoutMatchingService`` and test fakes."""

    async def find_workout_activity_matches(
        self,
        *,
        start: date,
        end: date,
        plan_id: int | None = None,
        limit: int = 200,
    ) -> Any: ...

    async def link_workout_activity(
        self,
        workout_id: int,
        *,
        activity_source: str,
        external_activity_id: str,
        expected_version: int,
        reason: str | None = None,
        link_method: str = "explicit",
        status: str = "completed",
        actor: str | None = None,
        source: str | None = None,
        idempotency_key: str | None = None,
    ) -> Any: ...

    async def unlink_workout_activity(
        self,
        workout_id: int,
        *,
        expected_version: int,
        reason: str | None = None,
        actor: str | None = None,
        source: str | None = None,
        idempotency_key: str | None = None,
    ) -> Any: ...

    async def update_workout_status(
        self,
        workout_id: int,
        *,
        status: str,
        expected_version: int,
        reason: str | None = None,
        untracked: bool = False,
        actor: str | None = None,
        source: str | None = None,
        idempotency_key: str | None = None,
    ) -> Any: ...


class _PlanAdherenceServiceLike(Protocol):
    """Protocol matching ``PlanAdherenceService`` and test fakes."""

    async def get_plan_adherence(
        self,
        plan_id: int,
        *,
        start: date,
        end: date,
        revision: int | None = None,
        as_of: date | None = None,
    ) -> Any: ...


class _CoachingContextServiceLike(Protocol):
    """Protocol matching ``CoachingContextService`` and test fakes."""

    async def get_coaching_context(
        self,
        *,
        target_date: date | None = None,
        scope: str = "daily",
        goal_id: int | None = None,
    ) -> Any: ...


class _SessionLoadServiceLike(Protocol):
    """Protocol matching ``SessionLoadService`` and test fakes."""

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
    ) -> Any: ...


class _PerformanceServiceLike(Protocol):
    """Protocol matching ``PerformanceService`` and test fakes."""

    async def activity_analysis(
        self,
        *,
        activity_id: int,
        include_segments: bool = False,
        decoupling_suitability: dict[str, object] | None = None,
    ) -> Any: ...

    async def intensity_distribution(
        self,
        *,
        start: date,
        end: date,
        sport: str | None = None,
        group_by: str = "calendar_week",
        method: str | None = None,
    ) -> Any: ...

    async def fitness_trends(
        self,
        *,
        start: date,
        end: date,
        category: str | None = None,
        activity_type: str | None = None,
        min_duration_s: int | None = None,
        max_duration_s: int | None = None,
    ) -> Any: ...

    async def personal_bests(
        self, *, start: date, end: date, activity_type: str | None = None
    ) -> Any: ...

    async def race_course_analysis(
        self, *, goal_id: int, include_segments: bool = False
    ) -> Any: ...

    async def race_preparation_evidence(self, *, goal_id: int) -> Any: ...

    async def link_race_result(
        self,
        *,
        goal_id: int,
        result_id: int | None = None,
        activity_id: int | None = None,
        completion_status: str | None = None,
        elapsed_time_s: int | None = None,
        official_result: str | None = None,
        notes: str | None = None,
        source: str | None = None,
        recorded_at: datetime | None = None,
        is_primary: bool | None = None,
        idempotency_key: str | None = None,
    ) -> Any: ...

    async def correct_race_result(
        self,
        *,
        goal_id: int,
        result_id: int,
        patch: Mapping[str, object],
        reason: str | None = None,
    ) -> Any: ...

    async def retract_race_result(
        self,
        *,
        goal_id: int,
        result_id: int,
        reason: str,
    ) -> Any: ...

    async def race_retrospective(self, *, goal_id: int) -> Any: ...

    async def progress_report(
        self,
        *,
        start: date,
        end: date,
        comparison_start: date | None = None,
        comparison_end: date | None = None,
        as_of: date | None = None,
    ) -> Any: ...


def _server_error(message: str) -> Exception:
    """Translate a domain error into an MCP tool error."""
    return RuntimeError(message)


def _parse_iso_date_param(value: str, field: str) -> date:
    """Parse an ISO-8601 ``YYYY-MM-DD`` date from a tool argument."""
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise _server_error(f"invalid {field}: {exc}") from exc


def _parse_iso_datetime_param(value: str, field: str) -> datetime:
    """Parse an ISO-8601 datetime from a tool argument.

    A value without an explicit offset is interpreted as UTC. This preserves
    the historical MCP acceptance behavior; the application service itself
    still requires a timezone-aware datetime, so the adapter normalizes rather
    than silently storing a naive value.
    """
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise _server_error(f"invalid {field}: {exc}") from exc
    if parsed.tzinfo is None:
        from datetime import UTC

        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def _optional_iso_datetime_param(value: str | None, field: str) -> datetime | None:
    """Parse an optional ISO-8601 datetime; ``None`` passes through."""
    if value is None:
        return None
    return _parse_iso_datetime_param(value, field)


def _optional_iso_date_param(value: str | None, field: str) -> date | None:
    """Parse an optional ISO-8601 date; ``None`` passes through."""
    if value is None:
        return None
    return _parse_iso_date_param(value, field)


def _race_result_patch_param(patch: dict[str, object]) -> dict[str, object]:
    """Normalize a race-result correction mapping for the application service.

    Only ``recorded_at`` needs adapter-level parsing; explicit ``None`` still
    means "clear" for nullable fields and must not be coerced to omission.
    """
    if not isinstance(patch, dict):
        raise TypeError(f"patch must be an object, got {patch!r}")
    normalized = dict(patch)
    if "recorded_at" in normalized:
        raw = normalized["recorded_at"]
        if raw is None:
            normalized["recorded_at"] = None
        elif isinstance(raw, str):
            normalized["recorded_at"] = _optional_iso_datetime_param(raw, "recorded_at")
        elif not isinstance(raw, datetime):
            raise TypeError("patch.recorded_at must be an ISO-8601 string or null")
    return normalized


def _validate_pagination(limit: int, offset: int) -> None:
    """Enforce bounded pagination shared by all list tools."""
    if not (1 <= limit <= 100):
        raise ValueError(f"limit must be 1..100, got {limit}")
    if offset < 0:
        raise ValueError(f"offset must be non-negative, got {offset}")


def _optional_non_negative_float(value: float | None, name: str) -> float | None:
    """Validate an optional non-negative float, preserving ``None`` as JSON null."""
    if value is None:
        return None
    if value < 0:
        raise ValueError(f"{name} must be non-negative, got {value}")
    return float(value)


def _optional_positive_int(value: int | None, name: str) -> int | None:
    """Validate an optional positive int, preserving ``None`` as JSON null."""
    if value is None:
        return None
    if value <= 0:
        raise ValueError(f"{name} must be positive, got {value}")
    return int(value)


def _serialize_load_window(window: LoadWindow) -> dict[str, object]:
    """Serialize a trailing-window aggregate."""
    return {
        "days": window.days,
        "run_count": window.run_count,
        "run_distance_m": window.run_distance_m,
        "run_duration_s": window.run_duration_s,
        "run_elevation_gain_m": window.run_elevation_gain_m,
    }


def _serialize_training_context(ctx: TrainingContext) -> dict[str, object]:
    """Serialize the athlete-local training context."""
    return {
        "schema_version": ctx.schema_version,
        "method": ctx.method,
        "days_7": _serialize_load_window(ctx.days_7),
        "days_28": _serialize_load_window(ctx.days_28),
        "non_run_garmin_training_load_28d": ctx.non_run_training_load_28d,
        "non_run_garmin_training_load_sample_count": ctx.non_run_training_load_sample_count,
        "latest_activity_date": ctx.latest_activity_date.isoformat()
        if ctx.latest_activity_date
        else None,
        "latest_activity_type": ctx.latest_activity_type,
        "missing_data": list(ctx.missing_data),
    }


def _serialize_trail_readiness(
    result: TrailRaceReadinessResult,
    *,
    schema_version: str,
    include_probability: bool,
) -> dict[str, object]:
    """Serialize trail evidence, optionally including deprecated probability fields."""
    payload: dict[str, object] = {
        "schema_version": schema_version,
        "method": result.method,
        "suitability": result.suitability,
        "confidence": result.confidence,
        "evidence_score": result.evidence_score,
        "max_single_run_distance_m": result.max_single_run_distance_m,
        "max_single_run_elevation_gain_m": result.max_single_run_elevation_gain_m,
        "distance_ratio": result.distance_ratio,
        "elevation_ratio": result.elevation_ratio,
        "recent_distance_ratio": result.recent_distance_ratio,
        "limiter": result.limiter,
        "qualifying_run_count": result.qualifying_run_count,
        "elevation_qualified_run_count": result.elevation_qualified_run_count,
        "training_context": _serialize_training_context(result.training_context),
        "missing_data": list(result.missing_data),
    }
    if include_probability:
        payload["probability_lower_percent"] = result.probability_lower_percent
        payload["probability_upper_percent"] = result.probability_upper_percent
    return payload


def _serialize_recovery(rec: RecoveryResult) -> dict[str, object]:
    """Serialize the recovery result, preserving nulls."""
    return {
        "schema_version": rec.schema_version,
        "method": rec.method,
        "garmin_metrics": rec.garmin_metrics,
        "insufficient_data": rec.insufficient_data,
        "sample_count": rec.sample_count,
        "hrv_type": rec.hrv_type,
        "hrv_latest": rec.hrv_latest,
        "hrv_baseline_mean": rec.hrv_baseline_mean,
        "hrv_deviation": rec.hrv_deviation,
        "hrv_sample_count": rec.hrv_sample_count,
        "resting_hr_latest": rec.resting_hr_latest,
        "resting_hr_baseline_mean": rec.resting_hr_baseline_mean,
        "resting_hr_deviation": rec.resting_hr_deviation,
        "resting_hr_sample_count": rec.resting_hr_sample_count,
        "sleep_latest": rec.sleep_latest,
        "sleep_baseline_mean": rec.sleep_baseline_mean,
        "sleep_deviation": rec.sleep_deviation,
        "sleep_sample_count": rec.sleep_sample_count,
    }


def _serialize_baseline(baseline: BaselineQuality) -> dict[str, object]:
    """Serialize a per-metric baseline interval and sufficiency."""
    return {
        "method": baseline.method,
        "start_date": _iso_date(baseline.start_date),
        "end_date": _iso_date(baseline.end_date),
        "sample_count": baseline.sample_count,
        "mean": baseline.mean,
        "sufficient": baseline.sufficient,
    }


def _serialize_metric_quality(
    metric: MetricQuality, *, include_measurement_type: bool = False
) -> dict[str, object]:
    """Serialize one metric's observation, provenance and baseline.

    ``metric_type``/``type_known`` are HRV-only and are omitted from
    resting-HR and sleep objects even though the shared dataclass can
    carry neutral defaults.
    """
    payload: dict[str, object] = {
        "value": metric.value,
        "unit": metric.unit,
        "observed_date": _iso_date(metric.observed_date),
        "age_days": metric.age_days,
        "baseline": _serialize_baseline(metric.baseline),
        "deviation": metric.deviation,
        "freshness": metric.freshness,
        "reasons": list(metric.reasons),
    }
    if include_measurement_type:
        payload["metric_type"] = metric.metric_type
        payload["type_known"] = metric.type_known
        if metric.reference is not None:
            reference = metric.reference
            payload["reference"] = {
                "source": reference.source,
                "unit": reference.unit,
                "measurement_type": reference.measurement_type,
                "reference_kind": reference.reference_kind,
                "lower_bound": reference.lower_bound,
                "upper_bound": reference.upper_bound,
                "effective_date": _iso_date(reference.effective_date),
                "status": reference.status,
                "description": reference.description,
            }
    return payload


def _serialize_recovery_quality(result: RecoveryQualityResult) -> dict[str, object]:
    """Serialize the additive recovery-quality contract."""
    return {
        "schema_version": result.schema_version,
        "as_of": _iso_date(result.as_of),
        "timezone": result.timezone,
        "method": result.method,
        "hrv": _serialize_metric_quality(result.hrv, include_measurement_type=True),
        "resting_hr": _serialize_metric_quality(result.resting_hr),
        "sleep": _serialize_metric_quality(result.sleep),
    }


def _serialize_dataset_attempt(attempt: DatasetSyncAttempt | None) -> dict[str, object] | None:
    """Serialize one persisted dataset attempt, preserving unknown outcome."""
    if attempt is None:
        return None
    return {
        "dataset": attempt.dataset,
        "request_kind": attempt.request_kind,
        "requested_start": _iso_date(attempt.requested_start),
        "requested_end": _iso_date(attempt.requested_end),
        "attempted_at": _iso_datetime(attempt.attempted_at),
        "completed_at": _iso_datetime(attempt.completed_at),
        "outcome": attempt.outcome,
        "error_reason": attempt.error_reason,
    }


def _serialize_coverage(coverage: DatasetCoverage) -> dict[str, object]:
    return {"start": _iso_date(coverage.start), "end": _iso_date(coverage.end)}


def _serialize_operational_quality(
    operational: DatasetOperationalQuality,
) -> dict[str, object]:
    """Serialize current (not as-of historical) sync metadata."""
    return {
        "dataset": operational.dataset,
        "status": operational.status,
        "last_attempt": _serialize_dataset_attempt(operational.last_attempt),
        "last_scheduled_attempt": _serialize_dataset_attempt(operational.last_scheduled_attempt),
        "last_clean": _serialize_dataset_attempt(operational.last_clean),
        "last_scheduled_clean": _serialize_dataset_attempt(operational.last_scheduled_clean),
        "coverage": [_serialize_coverage(c) for c in operational.coverage],
        "covered_through": _iso_date(operational.covered_through),
    }


def _serialize_observation_quality(observation: ObservationQuality) -> dict[str, object]:
    payload: dict[str, object] = {
        "dataset": observation.dataset,
        "window_days": observation.window_days,
        "observed_record_count": observation.observed_record_count,
        "last_observed_date": _iso_date(observation.last_observed_date),
        "age_days": observation.age_days,
        "freshness": observation.freshness,
        "missing_field_counts": dict(observation.missing_field_counts),
        "source": observation.source,
        "warnings": list(observation.warnings),
    }
    if observation.dataset == "wellness":
        payload["covered_days"] = observation.covered_days
        payload["observed_days_within_coverage"] = observation.observed_days_within_coverage
        payload["gap_days"] = observation.gap_days
    return payload


def _serialize_data_quality(result: DataQualityResult) -> dict[str, object]:
    """Serialize as-of observations separately from current operational metadata."""
    return {
        "schema_version": result.schema_version,
        "as_of": _iso_date(result.as_of),
        "timezone": result.timezone,
        "observations": {
            name: _serialize_observation_quality(value)
            for name, value in result.observations.items()
        },
        "operational": {
            name: _serialize_operational_quality(value)
            for name, value in result.operational.items()
        },
        "operational_metadata_is_current": result.operational_metadata_is_current,
    }


def _serialize_category_summary(summary: CategorySummary) -> dict[str, object]:
    """Serialize per-category aggregates, preserving unknown nulls."""
    return {
        "activity_count": summary.activity_count,
        "active_days": summary.active_days,
        "distance_m": summary.distance_m,
        "duration_s": summary.duration_s,
        "elevation_gain_m": summary.elevation_gain_m,
        "garmin_training_load": summary.garmin_training_load,
        "garmin_training_load_sample_count": summary.garmin_training_load_sample_count,
        "max_session_distance_m": summary.max_session_distance_m,
        "max_session_duration_s": summary.max_session_duration_s,
        "max_session_elevation_gain_m": summary.max_session_elevation_gain_m,
    }


def _serialize_period_summary(period: PeriodSummary) -> dict[str, object]:
    """Serialize one exact, rolling or calendar-aligned period."""
    return {
        "start_date": _iso_date(period.start_date),
        "end_date": _iso_date(period.end_date),
        "included_start": _iso_date(period.included_start),
        "included_end": _iso_date(period.included_end),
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


def _serialize_weekly_category(summary: WeeklyCategorySummary) -> dict[str, object]:
    """Serialize weekly statistics computed over complete covered weeks."""
    return {
        "complete_week_count": summary.complete_week_count,
        "distance_week_count": summary.distance_week_count,
        "mean_distance_m": summary.mean_distance_m,
        "median_distance_m": summary.median_distance_m,
        "duration_week_count": summary.duration_week_count,
        "mean_duration_s": summary.mean_duration_s,
        "median_duration_s": summary.median_duration_s,
        "elevation_week_count": summary.elevation_week_count,
        "mean_elevation_gain_m": summary.mean_elevation_gain_m,
        "median_elevation_gain_m": summary.median_elevation_gain_m,
        "mean_session_count": summary.mean_session_count,
        "median_session_count": summary.median_session_count,
    }


def _serialize_coverage_summary(coverage: CoverageSummary) -> dict[str, object]:
    """Serialize proven coverage; gaps remain visible through the status."""
    return {
        "status": coverage.status,
        "start_date": _iso_date(coverage.start_date),
        "end_date": _iso_date(coverage.end_date),
        "covered_start": _iso_date(coverage.covered_start),
        "covered_end": _iso_date(coverage.covered_end),
        "covered_days": coverage.covered_days,
        "total_days": coverage.total_days,
    }


def _serialize_sustained_four_week(summary: SustainedFourWeekSummary) -> dict[str, object]:
    """Serialize the highest sustained consecutive four-week block."""
    return {
        "method": summary.method,
        "distance_m": summary.distance_m,
        "start_date": _iso_date(summary.start_date),
        "end_date": _iso_date(summary.end_date),
        "weeks_used": summary.weeks_used,
    }


def _serialize_longest_run_window(window: LongestRunWindow) -> dict[str, object]:
    """Serialize longest-run evidence, null unless coverage qualifies."""
    return {
        "window_days": window.window_days,
        "start_date": _iso_date(window.start_date),
        "end_date": _iso_date(window.end_date),
        "coverage_status": window.coverage_status,
        "qualified": window.qualified,
        "reason": window.reason,
        "longest_distance_m": window.longest_distance_m,
        "longest_duration_s": window.longest_duration_s,
        "longest_elevation_gain_m": window.longest_elevation_gain_m,
    }


def _serialize_athlete_summary(result: AthleteSummaryResult) -> dict[str, object]:
    """Serialize the compact athlete summary, reusing recovery-quality shape."""
    coverage = result.coverage
    assert coverage is not None  # calculate_athlete_summary always sets it
    recovery = result.recovery
    assert recovery is not None  # QueryService always supplies it
    return {
        "schema_version": result.schema_version,
        "as_of": _iso_date(result.as_of),
        "lookback_days": result.lookback_days,
        "requested_start": _iso_date(result.requested_start),
        "requested_end": _iso_date(result.requested_end),
        "coverage": _serialize_coverage_summary(coverage),
        "complete_week_count": result.complete_week_count,
        "by_category": {
            category: {
                "totals": _serialize_category_summary(entry.totals),
                "weekly": _serialize_weekly_category(entry.weekly),
            }
            for category, entry in result.by_category.items()
        },
        "sustained_four_week_running": _serialize_sustained_four_week(
            result.sustained_four_week_running
        ),
        "longest_run_windows": [
            _serialize_longest_run_window(window) for window in result.longest_run_windows
        ],
        "recovery": _serialize_recovery_quality(recovery),
    }


def _serialize_comparable_activity(c: ComparableActivity) -> dict[str, object]:
    """Serialize one comparable activity."""
    return {
        "date": c.date.isoformat() if c.date else None,
        "distance_m": c.distance_m,
        "duration_s": c.duration_s,
        "elevation_gain_m": c.elevation_gain_m,
    }


# ---------------------------------------------------------------------------
# Planning serializers
# ---------------------------------------------------------------------------


def _iso_date(value: date | None) -> str | None:
    return value.isoformat() if value is not None else None


def _iso_datetime(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _serialize_goal(result: Any, *, include_route: bool = False) -> dict[str, object]:
    """Serialize a goal to the compact MCP response shape.

    Handles both real ``Goal`` dataclasses and test dictionaries.
    Strips ``gpx_xml`` and ``route`` fields; opt-in ``gpx_route_geojson``
    only when ``include_route=True``.
    """
    if isinstance(result, Goal):
        payload: dict[str, object] = {
            "schema_version": GOAL_SCHEMA_VERSION,
            "id": result.id,
            "event": result.event,
            "target_date": _iso_date(result.target_date),
            "distance_m": result.distance_m,
            "ascent_m": result.ascent_m,
            "status": result.status,
            "deleted_at": _iso_datetime(result.deleted_at),
        }
        if include_route and result.route is not None:
            payload["gpx_route_geojson"] = result.route.route_geojson
        return payload
    # Dict (test fake or already-serialized)
    payload = {k: v for k, v in result.items() if k not in ("gpx_xml", "route")}
    if not include_route:
        payload.pop("gpx_route_geojson", None)
    elif "gpx_route_geojson" not in payload and "route" in result:
        route_obj = result["route"]
        if route_obj is not None and getattr(route_obj, "route_geojson", None) is not None:
            payload["gpx_route_geojson"] = route_obj.route_geojson
    payload.setdefault("schema_version", GOAL_SCHEMA_VERSION)
    return payload


def _serialize_goal_v2(result: Any, *, include_route: bool = False) -> dict[str, object]:
    """Serialize the versioned typed-goal contract.

    Legacy race fields remain present. Raw GPX is always stripped; route
    geometry is opt-in. ``schema_version`` is ``2.0`` so legacy clients
    keep consuming the unchanged ``1.0`` goal payloads.
    """
    if isinstance(result, Goal):
        payload: dict[str, object] = {
            "schema_version": GOAL_V2_SCHEMA_VERSION,
            "id": result.id,
            "event": result.event,
            "goal_type": result.goal_type,
            "status": result.status,
            "priority": result.priority,
            "target_date": _iso_date(result.target_date),
            "effective_start": _iso_date(result.effective_start),
            "distance_m": result.distance_m,
            "ascent_m": result.ascent_m,
            "category": result.category,
            "terrain": result.terrain,
            "target_time_s": result.target_time_s,
            "completion_objective": result.completion_objective,
            "event_url": result.event_url,
            "notes": result.notes,
            "metric": result.metric,
            "unit": result.unit,
            "period": result.period,
            "target_min": result.target_min,
            "target_max": result.target_max,
            "created_at": _iso_datetime(result.created_at),
            "updated_at": _iso_datetime(result.updated_at),
            "deleted_at": _iso_datetime(result.deleted_at),
        }
        if include_route and result.route is not None:
            payload["gpx_route_geojson"] = result.route.route_geojson
        return payload
    payload = {k: v for k, v in result.items() if k not in ("gpx_xml", "route")}
    if not include_route:
        payload.pop("gpx_route_geojson", None)
    payload.setdefault("schema_version", GOAL_V2_SCHEMA_VERSION)
    return payload


def _serialize_goal_progress(result: GoalProgressResult) -> dict[str, object]:
    return {
        "schema_version": GOAL_PROGRESS_SCHEMA_VERSION,
        "goal_id": result.goal_id,
        "event": result.event,
        "goal_type": result.goal_type,
        "goal_status": result.goal_status,
        "priority": result.priority,
        "category": result.category,
        "terrain": result.terrain,
        "notes": result.notes,
        "metric": result.metric,
        "unit": result.unit,
        "period": result.period,
        "target_min": result.target_min,
        "target_max": result.target_max,
        "target_comparison": result.target_comparison,
        "target_date": _iso_date(result.target_date),
        "days_until_target": result.days_until_target,
        "distance_m": result.distance_m,
        "ascent_m": result.ascent_m,
        "target_time_s": result.target_time_s,
        "completion_objective": result.completion_objective,
        "event_url": result.event_url,
        "as_of": _iso_date(result.as_of),
        "timezone": result.timezone,
        "period_start": _iso_date(result.period_start),
        "period_end": _iso_date(result.period_end),
        "period_is_open": result.period_is_open,
        "total_days": result.total_days,
        "elapsed_days": result.elapsed_days,
        "remaining_days": result.remaining_days,
        "is_period_complete": result.is_period_complete,
        "actual": result.actual,
        "actual_unit": result.actual_unit,
        "coverage": {
            "status": result.coverage.status,
            "covered_days": result.coverage.covered_days,
            "total_days": result.coverage.total_days,
        },
        "target_met": result.target_met,
        "progress_status": result.progress_status,
        "reasons": list(result.reasons),
    }


def _serialize_plan_target(target: Any) -> dict[str, object]:
    if isinstance(target, PlanTarget):
        return {
            "kind": target.kind,
            "distance_m": target.distance_m,
            "duration_s": target.duration_s,
            "ascent_m": target.ascent_m,
            "description": target.description,
        }
    return {
        "kind": target.get("kind", ""),
        "distance_m": target.get("distance_m"),
        "duration_s": target.get("duration_s"),
        "ascent_m": target.get("ascent_m"),
        "description": target.get("description"),
    }


def _serialize_plan_week(week: Any) -> dict[str, object]:
    if isinstance(week, PlanWeek):
        return {
            "week_start": _iso_date(week.week_start),
            "outline": week.outline,
            "targets": [_serialize_plan_target(t) for t in week.targets],
        }
    targets = week.get("targets", []) if isinstance(week, dict) else []
    return {
        "week_start": week.get("week_start") if isinstance(week, dict) else None,
        "outline": week.get("outline") if isinstance(week, dict) else None,
        "targets": [_serialize_plan_target(t) for t in targets],
    }


def _serialize_plan(result: Any) -> dict[str, object]:
    if isinstance(result, TrainingPlan):
        return {
            "schema_version": GOAL_SCHEMA_VERSION,
            "id": result.id,
            "title": result.title,
            "description": result.description,
            "weeks": [_serialize_plan_week(w) for w in result.weeks],
            "goal_ids": list(result.goal_ids),
        }
    payload = dict(result)
    weeks = payload.get("weeks", [])
    payload["weeks"] = [_serialize_plan_week(w) for w in weeks]
    payload.setdefault("schema_version", GOAL_SCHEMA_VERSION)
    return payload


def _serialize_plan_target_v2(target: PlanTarget) -> dict[str, object]:
    return {
        "id": target.id,
        "kind": target.kind,
        "distance_m": target.distance_m,
        "duration_s": target.duration_s,
        "ascent_m": target.ascent_m,
        "description": target.description,
        "metric": target.metric,
        "unit": target.unit,
        "min": target.min_value,
        "max": target.max_value,
        "target": target.target_value,
    }


def _serialize_workout(workout: PlannedWorkout) -> dict[str, object]:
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
        "id": workout.id,
        "week_id": workout.week_id,
        "plan_id": workout.plan_id,
        "week_start": _iso_date(workout.week_start),
        "scheduled_date": _iso_date(workout.scheduled_date),
        "sport": workout.sport,
        "workout_type": workout.workout_type,
        "purpose": workout.purpose,
        "description": workout.description,
        "priority": workout.priority,
        "flexible": workout.flexible,
        "status": workout.status,
        "activity_source": workout.activity_source,
        "external_activity_id": workout.external_activity_id,
        "link_method": workout.link_method,
        "linked_at": _iso_datetime(workout.linked_at),
        "completion_method": workout.completion_method,
        "distance_min_m": workout.distance_min_m,
        "distance_max_m": workout.distance_max_m,
        "duration_min_s": workout.duration_min_s,
        "duration_max_s": workout.duration_max_s,
        "ascent_min_m": workout.ascent_min_m,
        "ascent_max_m": workout.ascent_max_m,
        "intensity": intensity,
        "created_at": _iso_datetime(workout.created_at),
        "updated_at": _iso_datetime(workout.updated_at),
    }


def _serialize_workout_match_candidate(candidate: Any) -> dict[str, object]:
    workout = candidate.workout
    activity = candidate.activity
    evidence = candidate.evidence
    return {
        "workout": {
            "id": workout.id,
            "plan_id": workout.plan_id,
            "week_id": workout.week_id,
            "week_start": _iso_date(workout.week_start),
            "scheduled_date": _iso_date(workout.scheduled_date),
            "sport": workout.sport,
            "workout_type": workout.workout_type,
            "status": workout.status,
            "duration_min_s": workout.duration_min_s,
            "duration_max_s": workout.duration_max_s,
            "distance_min_m": workout.distance_min_m,
            "distance_max_m": workout.distance_max_m,
            "activity_source": workout.activity_source,
            "external_activity_id": workout.external_activity_id,
        },
        "activity": {
            "source": activity.source,
            "external_activity_id": activity.external_id,
            "activity_type": activity.activity_type,
            "category": activity.category,
            "start_time": _iso_datetime(activity.start_time),
            "local_date": _iso_date(evidence.activity_local_date),
            "duration_s": activity.duration,
            "distance_m": activity.distance,
            "elevation_gain_m": activity.elevation_gain,
        },
        "evidence": {
            "same_local_day": evidence.same_local_day,
            "local_date_delta_days": evidence.local_date_delta_days,
            "within_assigned_week": evidence.within_assigned_week,
            "category_match": evidence.category_match,
            "duration_within_target": evidence.duration_within_target,
            "duration_delta_s": evidence.duration_delta_s,
            "distance_within_target": evidence.distance_within_target,
            "distance_delta_m": evidence.distance_delta_m,
            "activity_linked_workout_id": evidence.activity_linked_workout_id,
            "activity_linked_plan_id": evidence.activity_linked_plan_id,
            "available_for_link": evidence.available_for_link,
            "codes": list(evidence.evidence),
        },
    }


def _serialize_workout_transition(result: Any) -> dict[str, object]:
    return {
        "schema_version": WORKOUT_MATCH_SCHEMA_VERSION,
        "plan_id": result.plan.id,
        "plan_version": result.plan.version,
        "workout": _serialize_workout(result.workout),
        "revision": _serialize_plan_revision(result.revision, include_snapshot=False),
        "diff": result.revision.diff,
        "warnings": list(result.warnings),
        "idempotent_replay": result.idempotent_replay,
    }


def _serialize_plan_adherence(result: Any) -> dict[str, object]:
    payload = dict(result.payload)
    return {"schema_version": PLAN_ADHERENCE_SCHEMA_VERSION, **payload}


def _serialize_plan_block(block: TrainingBlock) -> dict[str, object]:
    return {
        "id": block.id,
        "title": block.title,
        "phase": block.phase,
        "purpose": block.purpose,
        "start_date": _iso_date(block.start_date),
        "end_date": _iso_date(block.end_date),
        "created_at": _iso_datetime(block.created_at),
        "updated_at": _iso_datetime(block.updated_at),
    }


def _serialize_plan_week_v2(week: PlanWeek) -> dict[str, object]:
    return {
        "id": week.id,
        "week_start": _iso_date(week.week_start),
        "block_id": week.block_id,
        "purpose": week.purpose,
        "outline": week.outline,
        "recovery_week": week.recovery_week,
        "targets": [_serialize_plan_target_v2(target) for target in week.targets],
        "workouts": [_serialize_workout(workout) for workout in week.workouts],
    }


def _serialize_plan_v2(plan: TrainingPlan, *, weeks_limit: int | None = None) -> dict[str, object]:
    weeks = plan.weeks if weeks_limit is None else plan.weeks[:weeks_limit]
    return {
        "schema_version": PLAN_V2_SCHEMA_VERSION,
        "id": plan.id,
        "title": plan.title,
        "description": plan.description,
        "status": plan.status,
        "version": plan.version,
        "structure_version": plan.structure_version,
        "audited": plan.audited,
        "current_revision": plan.current_revision,
        "blocks": [_serialize_plan_block(block) for block in plan.blocks],
        "weeks": [_serialize_plan_week_v2(week) for week in weeks],
        "goal_ids": list(plan.goal_ids),
        "created_at": _iso_datetime(plan.created_at),
        "updated_at": _iso_datetime(plan.updated_at),
    }


def _serialize_plan_summary_v2(plan: TrainingPlan) -> dict[str, object]:
    return {
        "schema_version": PLAN_V2_SCHEMA_VERSION,
        "id": plan.id,
        "title": plan.title,
        "description": plan.description,
        "status": plan.status,
        "version": plan.version,
        "structure_version": plan.structure_version,
        "audited": plan.audited,
        "current_revision": plan.current_revision,
        "block_count": len(plan.blocks),
        "week_count": len(plan.weeks),
        "workout_count": sum(len(week.workouts) for week in plan.weeks),
        "created_at": _iso_datetime(plan.created_at),
        "updated_at": _iso_datetime(plan.updated_at),
    }


def _plan_v2_warnings(plan: TrainingPlan) -> list[str]:
    warnings: list[str] = []
    if not plan.weeks:
        warnings.append("plan_has_no_weeks")
    if plan.status is None:
        warnings.append("legacy_plan_has_no_lifecycle_status")
    return warnings


def _serialize_plan_revision(revision: Any, *, include_snapshot: bool) -> dict[str, object]:
    payload: dict[str, object] = {
        "schema_version": PLAN_REVISION_SCHEMA_VERSION,
        "id": revision.id,
        "plan_id": revision.plan_id,
        "revision": revision.revision,
        "base_version": revision.base_version,
        "version": revision.version,
        "reason": revision.reason,
        "actor": revision.actor,
        "source": revision.source,
        "created_at": _iso_datetime(revision.created_at),
        "idempotency_key": revision.idempotency_key,
        "diff": revision.diff,
        "warnings": list(revision.warnings),
    }
    if include_snapshot:
        payload["snapshot"] = revision.snapshot
    return payload


def _serialize_plan_revision_validation(result: Any) -> dict[str, object]:
    return {
        "schema_version": PLAN_REVISION_SCHEMA_VERSION,
        "plan_id": result.plan_id,
        "expected_version": result.expected_version,
        "current_version": result.current_version,
        "valid": result.valid,
        "errors": list(result.errors),
        "warnings": list(result.warnings),
        "operations": list(result.operations),
        "diff": result.diff,
        "proposed_version": (result.current_version + 1 if result.valid else None),
    }


def _serialize_plan_revision_result(result: Any) -> dict[str, object]:
    return {
        "schema_version": PLAN_REVISION_SCHEMA_VERSION,
        "plan": _serialize_plan_v2(result.plan),
        "revision": _serialize_plan_revision(result.revision, include_snapshot=False),
        "diff": result.revision.diff,
        "warnings": list(result.warnings),
        "idempotent_replay": result.idempotent_replay,
    }


def _serialize_feeling(
    result: Any,
    *,
    schema_version: str = GOAL_SCHEMA_VERSION,
) -> dict[str, object]:
    if isinstance(result, SubjectiveFeeling):
        return {
            "schema_version": schema_version,
            "id": result.id,
            "timestamp": _iso_datetime(result.timestamp),
            "energy": result.energy,
            "sleep_quality": result.sleep_quality,
            "soreness": result.soreness,
            "stress": result.stress,
            "motivation": result.motivation,
            "note": result.note,
        }
    payload = dict(result)
    ts = payload.get("timestamp")
    if isinstance(ts, datetime):
        payload["timestamp"] = ts.isoformat()
    payload["schema_version"] = schema_version
    return payload


def _serialize_activity_feedback(result: Any) -> dict[str, object]:
    """Serialize a feedback read model without merging provider exertion."""
    feedback = result.feedback
    return {
        "schema_version": ACTIVITY_FEEDBACK_SCHEMA_VERSION,
        "id": feedback.id,
        "activity_source": feedback.activity_source,
        "external_activity_id": feedback.external_activity_id,
        "planned_workout_id": feedback.planned_workout_id,
        "planned_workout_found": result.planned_workout_found,
        "recorded_activity_found": result.recorded_activity_found,
        "untracked": feedback.is_untracked,
        "session_rpe": feedback.session_rpe,
        "rpe_scale": "0-10",
        "perceived_difficulty": feedback.perceived_difficulty,
        "enjoyment": feedback.enjoyment,
        "discomfort_notes": feedback.discomfort_notes,
        "notes": feedback.notes,
        "created_at": _iso_datetime(feedback.created_at),
        "updated_at": _iso_datetime(feedback.updated_at),
    }


def _serialize_zone(zone: Any) -> dict[str, object]:
    return {
        "zone_type": zone.zone_type,
        "method": zone.method,
        "unit": zone.unit,
        "lower_bound": zone.lower_bound,
        "upper_bound": zone.upper_bound,
        "source": zone.source,
        "effective_date": _iso_date(zone.effective_date),
        "description": zone.description,
    }


def _serialize_hrv_reference(reference: Any) -> dict[str, object]:
    return {
        "source": reference.source,
        "unit": reference.unit,
        "measurement_type": reference.measurement_type,
        "reference_kind": reference.reference_kind,
        "lower_bound": reference.lower_bound,
        "upper_bound": reference.upper_bound,
        "effective_date": _iso_date(reference.effective_date),
        "description": reference.description,
    }


def _serialize_athlete_profile(profile: AthleteProfile) -> dict[str, object]:
    coaching = profile.coaching_preferences
    return {
        "schema_version": COACHING_CONFIG_SCHEMA_VERSION,
        "id": profile.id,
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
            for window in profile.availability
        ],
        "strength_equipment": list(profile.strength_equipment),
        "coaching_preferences": {
            "conservative_progression": coaching.conservative_progression,
            "planning_detail": coaching.planning_detail,
        },
        "zones": [_serialize_zone(zone) for zone in profile.zones],
        "hrv_references": [
            _serialize_hrv_reference(reference) for reference in profile.hrv_references
        ],
    }


def _serialize_training_constraint(constraint: TrainingConstraint) -> dict[str, object]:
    return {
        "schema_version": COACHING_CONFIG_SCHEMA_VERSION,
        "id": constraint.id,
        "constraint_type": constraint.constraint_type,
        "scope": constraint.scope,
        "notes": constraint.notes,
        "start_date": _iso_date(constraint.start_date),
        "end_date": _iso_date(constraint.end_date),
        "archived_at": _iso_datetime(constraint.archived_at),
        "version": constraint.version,
    }


def _wrap_list(key: str, items: list[dict[str, object]]) -> dict[str, object]:
    return {"schema_version": GOAL_SCHEMA_VERSION, key: items}


def _coerce_plan_weeks(weeks: list[Any]) -> list[PlanWeek]:
    """Convert incoming week dicts into ``PlanWeek`` dataclasses."""
    coerced: list[PlanWeek] = []
    for w in weeks:
        if isinstance(w, PlanWeek):
            coerced.append(w)
            continue
        targets_raw = w.get("targets", []) if isinstance(w, dict) else []
        targets: list[PlanTarget] = []
        for t in targets_raw:
            if isinstance(t, PlanTarget):
                targets.append(t)
                continue
            targets.append(
                PlanTarget(
                    kind=t.get("kind", ""),
                    distance_m=t.get("distance_m"),
                    duration_s=t.get("duration_s"),
                    ascent_m=t.get("ascent_m"),
                    description=t.get("description"),
                )
            )
        coerced.append(
            PlanWeek(
                week_start=_parse_iso_date_param(w["week_start"], "week_start"),
                outline=w.get("outline"),
                targets=targets,
            )
        )
    return coerced


def _goal_id(result: Any) -> int | None:
    if isinstance(result, Goal):
        return result.id
    return result.get("id")


def _plan_id(result: Any) -> int | None:
    if isinstance(result, TrainingPlan):
        return result.id
    return result.get("id")


def _feeling_id(result: Any) -> int | None:
    if isinstance(result, SubjectiveFeeling):
        return result.id
    return result.get("id")


class PacebaseServer:
    """Wraps FastMCP so ``list_tools()`` returns ``mcp.types.Tool`` objects.

    FastMCP's default ``list_tools`` returns its internal ``FunctionTool``
    objects, which use snake_case attribute names (``output_schema``).
    MCP contract tests assert on the wire-level ``mcp.types.Tool`` form
    (``outputSchema``); this adapter exposes that form while still
    delegating ``run()`` to the underlying FastMCP server.
    """

    def __init__(self, inner: FastMCP) -> None:
        self._inner = inner

    async def list_tools(self) -> Sequence[MCPTool]:
        tools = await self._inner.list_tools()
        out: list[MCPTool] = []
        for t in tools:
            to_mcp = getattr(t, "to_mcp_tool", None)
            if to_mcp is not None:
                converted = to_mcp()
                out.append(converted)
            else:
                out.append(t)  # type: ignore[arg-type]
        return out

    async def run(self, **kwargs: object) -> None:
        # FastMCP's run_async signature is wide; we deliberately pass no
        # transport kwargs so the server uses its stdio default.
        del kwargs
        await self._inner.run_async()


def _register_query_tools(mcp: FastMCP, query_service: QueryService) -> None:
    """Register the original eight MVP read tools plus additive read tools."""

    if query_service.supports_run_execution:

        @mcp.tool
        async def get_sport_detail(
            activity_id: int, offset: int = 0, limit: int = 200
        ) -> dict[str, object]:
            """Read up to 1000 cycling, hiking, strength or multisport FIT records and activity links."""
            try:
                return await query_service.sport_detail(activity_id, offset, limit)
            except (ValueError, NotFoundError) as exc:
                raise _server_error(str(exc)) from exc

        @mcp.tool
        async def get_sport_vo2max(start: str, end: str) -> dict[str, object]:
            """Read daily VO2 max observations by sport for up to 366 days inclusive (YYYY-MM-DD)."""
            try:
                return await query_service.sport_vo2max(
                    date.fromisoformat(start), date.fromisoformat(end)
                )
            except ValueError as exc:
                raise _server_error("Invalid VO2 date range") from exc

        @mcp.tool
        async def get_run_execution(
            activity_id: int, offset: int = 0, limit: int = 200
        ) -> dict[str, object]:
            """Read a recorded run's FIT laps, pauses, zone sources and workout execution.

            Sample pages contain 1–1000 records. Follow fit.next_offset until null.
            Distance and altitude are metres, speed m/s, cadence_spm steps/min,
            power watts, stance_time ms, vertical_oscillation mm and device
            temperature °C. Coordinates and raw files are excluded.
            """
            try:
                return await query_service.run_execution(activity_id, offset, limit)
            except (ValueError, NotFoundError) as exc:
                raise _server_error(str(exc)) from exc

    @mcp.tool
    async def get_recent_activities(
        days: int,
        sport: str | None = None,
        category: str | None = None,
    ) -> dict[str, object]:
        """Return recent activities with Garmin load, effects, power, cadence and running dynamics.

        ``days`` must be between 1 and 3650. ``sport`` filters by
        exact raw activity type (e.g. ``"run"``). ``category`` filters
        by derived sport category (one of ``running``, ``cycling``,
        ``swimming``, ``strength``, ``walking_hiking``, ``other``).
        Each activity response carries both the raw ``activity_type``
        and the derived ``category``; ``include_streams`` is not
        supported here — see ``get_activity`` to retrieve HR/pace
        streams (only retained for running activities).
        """
        try:
            result = await query_service.recent_activities(
                days=days, sport=sport, category=category
            )
        except ValueError as exc:
            raise _server_error(str(exc)) from exc
        return {
            "schema_version": result.schema_version,
            "period_days": result.period_days,
            "sport": result.sport,
            "category": result.category,
            "activities": [
                {
                    "id": a.id,
                    "source": a.source,
                    "external_id": a.external_id,
                    "activity_type": a.activity_type,
                    "category": a.category,
                    "start_time": a.start_time.isoformat() if a.start_time else None,
                    "source_updated_at": (
                        a.source_updated_at.isoformat() if a.source_updated_at else None
                    ),
                    "duration": a.duration,
                    "distance": a.distance,
                    "elevation_gain": a.elevation_gain,
                    "average_hr": a.average_hr,
                    "max_hr": a.max_hr,
                    "average_pace": a.average_pace,
                    "average_speed": a.average_speed,
                    **{key: a.metrics.get(key) for key in ACTIVITY_METRICS},
                }
                for a in result.activities
            ],
        }

    @mcp.tool
    async def get_activity(activity_id: int, include_streams: bool = False) -> dict[str, object]:
        """Return one activity with Garmin measurements, detail summary, split summaries and optional streams.

        The activity payload carries both the raw ``activity_type``
        and the derived ``category``. Set ``include_streams=True`` to
        include retained HR/pace samples (only running activities
        retain streams). Raises an error when the activity does not
        exist.
        """
        try:
            result = await query_service.activity(
                activity_id=activity_id, include_streams=include_streams
            )
        except NotFoundError as exc:
            raise _server_error(str(exc)) from exc
        activity = result.activity
        assert activity is not None  # QueryService raises when missing
        return {
            "schema_version": result.schema_version,
            "activity": {
                "id": activity.id,
                "source": activity.source,
                "external_id": activity.external_id,
                "activity_type": activity.activity_type,
                "category": activity.category,
                "start_time": activity.start_time.isoformat() if activity.start_time else None,
                "source_updated_at": (
                    activity.source_updated_at.isoformat() if activity.source_updated_at else None
                ),
                "duration": activity.duration,
                "distance": activity.distance,
                "elevation_gain": activity.elevation_gain,
                "average_hr": activity.average_hr,
                "max_hr": activity.max_hr,
                "average_pace": activity.average_pace,
                "average_speed": activity.average_speed,
                **{key: activity.metrics.get(key) for key in ACTIVITY_METRICS},
                "garmin_detail": result.garmin_detail,
            },
            "streams": [
                {
                    "type": s.type,
                    "timestamp": s.timestamp.isoformat() if s.timestamp else None,
                    "value": s.value,
                }
                for s in result.streams
            ],
        }

    @mcp.tool
    async def get_daily_wellness(
        start: str, end: str, include_intraday: bool = False
    ) -> dict[str, object]:
        """Return daily wellness including Body Battery, steps, sleep stages (seconds), HRV, respiration and SpO2 for the inclusive date range. Missing measurements are null.

        Set include_intraday for up to seven days of Garmin HRV readings, heart rate
        and Body Battery samples plus unweighted statistics. Missing dates have no
        detail record. Heart rate and Body Battery pairs use epoch milliseconds.
        """
        start_date = _parse_iso_date_param(start, "start")
        end_date = _parse_iso_date_param(end, "end")
        try:
            intraday = (
                await query_service.intraday(start=start_date, end=end_date)
                if include_intraday
                else None
            )
            result = await query_service.daily_wellness(start=start_date, end=end_date)
        except ValueError as exc:
            raise _server_error(str(exc)) from exc
        return {
            "schema_version": result.schema_version,
            "start": result.start.isoformat() if result.start else None,
            "end": result.end.isoformat() if result.end else None,
            **({"intraday": intraday} if include_intraday else {}),
            "wellness": [
                {
                    "date": w.date.isoformat() if w.date else None,
                    "source_updated_at": (
                        w.source_updated_at.isoformat() if w.source_updated_at else None
                    ),
                    "resting_hr": w.resting_hr,
                    "hrv": w.hrv,
                    "hrv_type": w.hrv_type if w.hrv is not None else None,
                    "sleep_duration": w.sleep_duration,
                    "sleep_score": w.sleep_score,
                    "stress": w.stress,
                    **{
                        key: w.metrics.get(key)
                        for key in WELLNESS_METRICS
                        if key != "weight_entries_json"
                    },
                    "weight_entries": json.loads(entries)
                    if isinstance(entries := w.metrics.get("weight_entries_json"), str)
                    else None,
                    "weight": w.weight,
                    "vo2max": w.vo2max,
                }
                for w in result.wellness
            ],
        }

    @mcp.tool
    async def get_training_summary(start: str, end: str) -> dict[str, object]:
        """Return Garmin load by category, mean training effects and daily intensity totals.

        Both 7-day and 28-day windows are clipped to the requested range.
        Use ``get_rolling_training_summary`` for full trailing load windows.
        Each window exposes a category
        breakdown with per-category counts and metric aggregates. Numeric
        metrics sum only reported values; aggregates without any
        contributing sample report ``null`` (never ``0``).
        """
        start_date = _parse_iso_date_param(start, "start")
        end_date = _parse_iso_date_param(end, "end")
        try:
            result = await query_service.training_summary(start=start_date, end=end_date)
        except ValueError as exc:
            raise _server_error(str(exc)) from exc
        volume = result.volume
        assert volume is not None  # QueryService always populates volume
        return {
            "schema_version": result.schema_version,
            "start": result.start.isoformat() if result.start else None,
            "end": result.end.isoformat() if result.end else None,
            "volume": {
                "method": volume.method,
                "days_7": {
                    **result.garmin["days_7"],
                    "all_activity_count": volume.days_7.all_activity_count,
                    "all_garmin_training_load": volume.days_7.all_training_load,
                    "all_garmin_training_load_sample_count": (
                        volume.days_7.all_training_load_sample_count
                    ),
                    "by_category": {
                        cat: {
                            "activity_count": entry.activity_count,
                            "distance_m": entry.distance_m,
                            "duration_s": entry.duration_s,
                            "elevation_gain_m": entry.elevation_gain_m,
                            "garmin_training_load": entry.training_load,
                            "garmin_training_load_sample_count": entry.training_load_sample_count,
                        }
                        for cat, entry in volume.days_7.by_category.items()
                    },
                },
                "days_28": {
                    **result.garmin["days_28"],
                    "all_activity_count": volume.days_28.all_activity_count,
                    "all_garmin_training_load": volume.days_28.all_training_load,
                    "all_garmin_training_load_sample_count": (
                        volume.days_28.all_training_load_sample_count
                    ),
                    "by_category": {
                        cat: {
                            "activity_count": entry.activity_count,
                            "distance_m": entry.distance_m,
                            "duration_s": entry.duration_s,
                            "elevation_gain_m": entry.elevation_gain_m,
                            "garmin_training_load": entry.training_load,
                            "garmin_training_load_sample_count": entry.training_load_sample_count,
                        }
                        for cat, entry in volume.days_28.by_category.items()
                    },
                },
            },
        }

    @mcp.tool
    async def get_period_training_summary(start: str, end: str) -> dict[str, object]:
        """Return exact inclusive category totals for ``[start, end]``.

        Unlike ``get_training_summary``, this does not return trailing
        7/28-day windows, so the response cannot imply a truncated
        rolling total. Coverage status distinguishes a covered zero from
        missing source history.
        """
        start_date = _parse_iso_date_param(start, "start")
        end_date = _parse_iso_date_param(end, "end")
        try:
            result = await query_service.period_training_summary(start=start_date, end=end_date)
        except ValueError as exc:
            raise _server_error(str(exc)) from exc
        assert result.summary is not None
        return {
            "schema_version": result.schema_version,
            **_serialize_period_summary(result.summary),
        }

    @mcp.tool
    async def get_rolling_training_summary(
        as_of: str | None = None,
        windows: list[int] | None = None,
    ) -> dict[str, object]:
        """Return full trailing windows ending at ``as_of``.

        ``windows`` defaults to ``[7, 28]``. Each window always contains
        exactly that many athlete-local calendar days; no caller range
        can truncate it. At most 10 distinct windows are accepted;
        duplicate values and longer lists are rejected. Unknown source
        coverage remains visible.
        """
        as_of_date = _optional_iso_date_param(as_of, "as_of")
        try:
            result = await query_service.rolling_training_summary(as_of=as_of_date, windows=windows)
        except ValueError as exc:
            raise _server_error(str(exc)) from exc
        return {
            "schema_version": result.schema_version,
            "as_of": _iso_date(result.as_of),
            "windows": [_serialize_period_summary(period) for period in result.windows],
        }

    @mcp.tool
    async def get_training_history(
        start: str,
        end: str,
        group_by: str = "calendar_week",
    ) -> dict[str, object]:
        """Return a Monday/week or calendar-month training time series.

        Empty buckets are included. Boundary buckets carry
        ``is_partial=True``; ``coverage_status`` separates zero
        provider-recorded activities in clean covered source windows from
        unknown or partially covered history.
        """
        start_date = _parse_iso_date_param(start, "start")
        end_date = _parse_iso_date_param(end, "end")
        try:
            result = await query_service.training_history(
                start=start_date, end=end_date, group_by=group_by
            )
        except ValueError as exc:
            raise _server_error(str(exc)) from exc
        return {
            "schema_version": result.schema_version,
            "start": _iso_date(result.start),
            "end": _iso_date(result.end),
            "group_by": result.group_by,
            "periods": [_serialize_period_summary(period) for period in result.periods],
        }

    @mcp.tool
    async def get_athlete_summary(
        as_of: str | None = None,
        lookback_days: int = 365,
    ) -> dict[str, object]:
        """Return a compact deterministic history summary.

        Weekly statistics use only complete covered calendar weeks. The
        sustained four-week value is the highest *consecutive* block, not
        four separated best weeks. Longest-run windows are reported only
        when fully covered. Recovery quality is reused without clinical
        interpretation. No streams or raw activity lists are returned.
        """
        as_of_date = _optional_iso_date_param(as_of, "as_of")
        try:
            result = await query_service.athlete_summary(
                as_of=as_of_date, lookback_days=lookback_days
            )
        except ValueError as exc:
            raise _server_error(str(exc)) from exc
        return _serialize_athlete_summary(result)

    @mcp.tool
    async def get_recovery_status(target_date: str | None = None) -> dict[str, object]:
        """Return recovery measurements and Garmin metrics with 28-day sample counts, earlier-day baselines and latest deviations."""
        if target_date is None:
            day: date | None = None
        else:
            day = _parse_iso_date_param(target_date, "date")
        try:
            result = await query_service.recovery_status(day=day)
        except (ConfigurationError, NotFoundError, SourcePayloadError) as exc:
            raise _server_error(str(exc)) from exc
        return _serialize_recovery(result)

    @mcp.tool
    async def get_recovery_quality(target_date: str | None = None) -> dict[str, object]:
        """Return per-metric recovery evidence with explicit measurement provenance.

        HRV values whose provider type is unknown are reported without a
        baseline or deviation. Typed HRV baselines compare like types only.
        Provides measurements and missingness, not medical interpretation.
        Omit ``target_date`` to use the athlete-local assessment day.
        """
        if target_date is None:
            day: date | None = None
        else:
            day = _parse_iso_date_param(target_date, "target_date")
        try:
            result = await query_service.recovery_quality(day=day)
        except (ConfigurationError, NotFoundError, SourcePayloadError) as exc:
            raise _server_error(str(exc)) from exc
        return _serialize_recovery_quality(result)

    @mcp.tool
    async def get_data_quality(as_of: str | None = None) -> dict[str, object]:
        """Return as-of observation quality plus current sync metadata.

        Observations are limited to the requested athlete-local day and
        never use future records. Operational sync metadata is clearly
        separated and always describes the current state, even when
        ``as_of`` is historical. Missing values are reported, not zero.
        """
        if as_of is None:
            day: date | None = None
        else:
            day = _parse_iso_date_param(as_of, "as_of")
        try:
            result = await query_service.data_quality(as_of=day)
        except (ConfigurationError, NotFoundError, SourcePayloadError) as exc:
            raise _server_error(str(exc)) from exc
        return _serialize_data_quality(result)

    @mcp.tool
    async def get_trail_race_readiness(
        race_date: str, distance_m: float, elevation_gain_m: float
    ) -> dict[str, object]:
        """Return deterministic evidence and training context for an upcoming trail race.

        Surfaces score components and athlete-local training context derived
        from a 90-day non-calibrated heuristic. The race must be 1–62 local
        days ahead. Legacy probability fields are not finish probabilities.
        Provides evidence, not medical advice or training prescription.
        """
        race_day = _parse_iso_date_param(race_date, "race_date")
        try:
            result: TrailRaceReadinessResult = await query_service.trail_race_readiness(
                race_date=race_day,
                distance_m=distance_m,
                elevation_gain_m=elevation_gain_m,
            )
        except ValueError as exc:
            raise _server_error(str(exc)) from exc
        return _serialize_trail_readiness(
            result,
            schema_version=result.schema_version,
            include_probability=True,
        )

    @mcp.tool
    async def get_trail_race_evidence(
        race_date: str, distance_m: float, elevation_gain_m: float
    ) -> dict[str, object]:
        """Return evidence-only trail race context for an upcoming race.

        Same inputs and evidence as ``get_trail_race_readiness`` without
        the deprecated probability fields. Use this versioned 1.0
        contract for new consumers. Provides evidence, not medical advice
        or training prescription.
        """
        race_day = _parse_iso_date_param(race_date, "race_date")
        try:
            result: TrailRaceReadinessResult = await query_service.trail_race_readiness(
                race_date=race_day,
                distance_m=distance_m,
                elevation_gain_m=elevation_gain_m,
            )
        except ValueError as exc:
            raise _server_error(str(exc)) from exc
        return _serialize_trail_readiness(
            result,
            schema_version="3.0",
            include_probability=False,
        )

    @mcp.tool
    async def get_training_readiness(target_date: str | None = None) -> dict[str, object]:
        """Return deterministic recovery and training context for a target date.

        Combines 28-day recovery measurements with 7-day/28-day
        athlete-local training context. Provides context, not medical
        advice or training prescription. Omit ``target_date`` to use
        the athlete-local assessment day.
        """
        if target_date is None:
            day: date | None = None
        else:
            day = _parse_iso_date_param(target_date, "target_date")
        try:
            result = await query_service.training_readiness(day=day)
        except ValueError as exc:
            raise _server_error(str(exc)) from exc
        return {
            "schema_version": result.schema_version,
            "recovery": _serialize_recovery(result.recovery),
            "training_context": _serialize_training_context(result.training_context),
            "insufficient_data": result.insufficient_data,
        }

    @mcp.tool
    async def assess_session_load(
        activity_type: str,
        distance_m: float | None = None,
        duration_s: int | None = None,
        elevation_gain_m: float | None = None,
        planned_week_run_distance_m: float | None = None,
    ) -> dict[str, object]:
        """Return deterministic weekly projection and comparables for a proposed session.

        Surfaces 7-day/28-day training context and prior same-type
        activities to give context, not training prescription.
        Optional inputs may be omitted to describe a session by
        whichever metrics are known.
        """
        d_m = _optional_non_negative_float(distance_m, "distance_m")
        d_s = _optional_positive_int(duration_s, "duration_s")
        e_m = _optional_non_negative_float(elevation_gain_m, "elevation_gain_m")
        p_m = _optional_non_negative_float(
            planned_week_run_distance_m, "planned_week_run_distance_m"
        )
        try:
            result: SessionLoadContextResult = await query_service.assess_session_load(
                activity_type=activity_type,
                distance_m=d_m,
                duration_s=d_s,
                elevation_gain_m=e_m,
                planned_week_run_distance_m=p_m,
            )
        except ValueError as exc:
            raise _server_error(str(exc)) from exc
        return {
            "schema_version": result.schema_version,
            "method": result.method,
            "activity_type": result.activity_type,
            "proposed_distance_m": result.proposed_distance_m,
            "proposed_duration_s": result.proposed_duration_s,
            "proposed_elevation_gain_m": result.proposed_elevation_gain_m,
            "projected_week_run_distance_m": result.projected_week_run_distance_m,
            "training_context": _serialize_training_context(result.training_context),
            "comparable_activities": [
                _serialize_comparable_activity(c) for c in result.comparable_activities
            ],
            "missing_data": list(result.missing_data),
        }


def _register_planning_tools(mcp: FastMCP, planning_service: _PlanningServiceLike) -> None:
    """Register the planning, typed-goal and athlete-state tools."""

    @mcp.tool
    async def create_goal(
        event: str,
        target_date: str,
        distance_m: float | None,
        ascent_m: float | None,
        status: str,
        gpx_xml: str | None = None,
    ) -> dict[str, object]:
        """Create a goal (target race). GPX values override caller values when supplied."""
        parsed_date = _parse_iso_date_param(target_date, "target_date")
        try:
            result = await planning_service.create_goal(
                event=event,
                target_date=parsed_date,
                distance_m=distance_m,
                ascent_m=ascent_m,
                status=status,
                gpx_xml=gpx_xml,
            )
        except (ValueError, NotFoundError) as exc:
            raise _server_error(str(exc)) from exc
        return _serialize_goal(result)

    @mcp.tool
    async def update_goal(
        goal_id: int,
        event: str | None = None,
        target_date: str | None = None,
        distance_m: float | None = None,
        ascent_m: float | None = None,
        status: str | None = None,
        gpx_xml: str | None = None,
    ) -> dict[str, object]:
        """Update an existing goal. Missing goals surface as ``RuntimeError``."""
        parsed_date = _optional_iso_date_param(target_date, "target_date")
        try:
            result = await planning_service.update_goal(
                goal_id,
                event=event,
                target_date=parsed_date,
                distance_m=distance_m,
                ascent_m=ascent_m,
                status=status,
                gpx_xml=gpx_xml,
            )
        except (ValueError, NotFoundError) as exc:
            raise _server_error(str(exc)) from exc
        return _serialize_goal(result)

    @mcp.tool
    async def delete_goal(goal_id: int) -> dict[str, object]:
        """Soft-delete a goal. Returns ``{"id": X, "deleted": True}``."""
        try:
            await planning_service.delete_goal(goal_id)
        except (ValueError, NotFoundError) as exc:
            raise _server_error(str(exc)) from exc
        return {"id": goal_id, "deleted": True}

    @mcp.tool
    async def get_goal(goal_id: int, include_route: bool = False) -> dict[str, object]:
        """Fetch a goal. Raw GPX never returned; set ``include_route=True`` for GeoJSON.

        Default response is the compact summary. Opt-in ``include_route``
        adds ``gpx_route_geojson`` for client rendering. The raw
        ``gpx_xml`` is never exposed.
        """
        try:
            result = await planning_service.get_goal(goal_id, include_route=include_route)
        except (ValueError, NotFoundError) as exc:
            raise _server_error(str(exc)) from exc
        return _serialize_goal(result, include_route=include_route)

    @mcp.tool
    async def list_goals(
        status: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, object]:
        """List active goals. Soft-deleted goals are hidden. Limit 1..100."""
        try:
            _validate_pagination(limit, offset)
        except ValueError as exc:
            raise _server_error(str(exc)) from exc
        try:
            result = await planning_service.list_goals(status=status, limit=limit, offset=offset)
        except (ValueError, NotFoundError) as exc:
            raise _server_error(str(exc)) from exc
        if isinstance(result, dict):
            items = [_serialize_goal(item) for item in result.get("goals", [])]
            return _wrap_list("goals", items)
        items = [_serialize_goal(g) for g in result]
        return _wrap_list("goals", items)

    @mcp.tool
    async def create_goal_v2(
        event: str,
        goal_type: str = "race",
        target_date: str | None = None,
        distance_m: float | None = None,
        ascent_m: float | None = None,
        status: str = "active",
        gpx_xml: str | None = None,
        priority: str | None = None,
        effective_start: str | None = None,
        notes: str | None = None,
        category: str | None = None,
        terrain: str | None = None,
        target_time_s: int | None = None,
        completion_objective: str | None = None,
        event_url: str | None = None,
        metric: str | None = None,
        unit: str | None = None,
        period: str | None = None,
        target_min: float | None = None,
        target_max: float | None = None,
    ) -> dict[str, object]:
        """Create a typed goal (schema 2.0) on the existing goal identity.

        Race goals keep the legacy fields. Volume/consistency goals add a
        metric, unit, calendar period and target range. GPX values override
        caller distance/ascent when supplied. Raw GPX is never returned.
        """
        parsed_date = _optional_iso_date_param(target_date, "target_date")
        parsed_start = _optional_iso_date_param(effective_start, "effective_start")
        try:
            result = await planning_service.create_goal(
                event=event,
                target_date=parsed_date,
                distance_m=distance_m,
                ascent_m=ascent_m,
                status=status,
                gpx_xml=gpx_xml,
                goal_type=goal_type,
                priority=priority,
                effective_start=parsed_start,
                notes=notes,
                category=category,
                terrain=terrain,
                target_time_s=target_time_s,
                completion_objective=completion_objective,
                event_url=event_url,
                metric=metric,
                unit=unit,
                period=period,
                target_min=target_min,
                target_max=target_max,
            )
        except (TypeError, ValueError, NotFoundError) as exc:
            raise _server_error(str(exc)) from exc
        return _serialize_goal_v2(result)

    @mcp.tool
    async def update_goal_v2(
        goal_id: int,
        patch: dict[str, object],
    ) -> dict[str, object]:
        """Patch typed goal fields; omitted keys stay, explicit null clears."""
        try:
            result = await planning_service.update_goal_typed(goal_id, patch=patch)
        except (TypeError, ValueError, NotFoundError) as exc:
            raise _server_error(str(exc)) from exc
        return _serialize_goal_v2(result)

    @mcp.tool
    async def get_goal_v2(goal_id: int, include_route: bool = False) -> dict[str, object]:
        """Fetch a typed goal. Raw GPX never returned; GeoJSON is opt-in."""
        try:
            result = await planning_service.get_goal(goal_id, include_route=include_route)
        except (TypeError, ValueError, NotFoundError) as exc:
            raise _server_error(str(exc)) from exc
        return _serialize_goal_v2(result, include_route=include_route)

    @mcp.tool
    async def list_goals_v2(
        status: str | None = None,
        goal_type: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, object]:
        """List typed goals with optional status/type filters. Limit 1..100."""
        try:
            _validate_pagination(limit, offset)
        except ValueError as exc:
            raise _server_error(str(exc)) from exc
        try:
            result = await planning_service.list_goals(
                status=status,
                goal_type=goal_type,
                limit=limit,
                offset=offset,
            )
        except (TypeError, ValueError, NotFoundError) as exc:
            raise _server_error(str(exc)) from exc
        if isinstance(result, dict):
            items = [_serialize_goal_v2(item) for item in result.get("goals", [])]
        else:
            items = [_serialize_goal_v2(item) for item in result]
        return {"schema_version": GOAL_V2_SCHEMA_VERSION, "goals": items}

    @mcp.tool
    async def get_goal_progress(
        goal_id: int,
        as_of: str | None = None,
        period_start: str | None = None,
    ) -> dict[str, object]:
        """Return deterministic progress for one athlete-local period.

        Recursively covered periods expose elapsed/remaining days and a
        target verdict only after the period and source coverage complete.
        Open or unknown periods are not failures.
        """
        parsed_as_of = _optional_iso_date_param(as_of, "as_of")
        parsed_period_start = _optional_iso_date_param(period_start, "period_start")
        try:
            result = await planning_service.get_goal_progress(
                goal_id,
                as_of=parsed_as_of,
                period_start=parsed_period_start,
            )
        except (TypeError, ValueError, NotFoundError) as exc:
            raise _server_error(str(exc)) from exc
        return _serialize_goal_progress(result)

    @mcp.tool
    async def create_training_plan(
        title: str,
        description: str | None,
        weeks: list[dict[str, object]],
        goal_ids: list[int],
    ) -> dict[str, object]:
        """Create a training plan with nested weeks and optional goal links."""
        try:
            plan_weeks = _coerce_plan_weeks(weeks)
        except (KeyError, ValueError, NotFoundError) as exc:
            raise _server_error(str(exc)) from exc
        try:
            result = await planning_service.create_training_plan(
                title=title,
                description=description,
                weeks=plan_weeks,
                goal_ids=goal_ids,
            )
        except (ValueError, NotFoundError) as exc:
            raise _server_error(str(exc)) from exc
        return _serialize_plan(result)

    @mcp.tool
    async def update_training_plan(
        plan_id: int,
        title: str,
        description: str | None,
        weeks: list[dict[str, object]],
        goal_ids: list[int],
        expected_version: int | None = None,
    ) -> dict[str, object]:
        """Replace a legacy plan's nested structure. Missing plan → error.

        ``expected_version`` is optional for legacy compatibility but guards
        against concurrent writes when supplied.
        """
        try:
            plan_weeks = _coerce_plan_weeks(weeks)
        except (KeyError, ValueError, NotFoundError) as exc:
            raise _server_error(str(exc)) from exc
        kwargs: dict[str, object] = {
            "plan_id": plan_id,
            "title": title,
            "description": description,
            "weeks": plan_weeks,
            "goal_ids": goal_ids,
        }
        if expected_version is not None:
            kwargs["expected_version"] = expected_version
        try:
            result = await planning_service.update_training_plan(**kwargs)  # type: ignore[arg-type]
        except (ValueError, NotFoundError, ConflictError) as exc:
            raise _server_error(str(exc)) from exc
        return _serialize_plan(result)

    @mcp.tool
    async def delete_training_plan(
        plan_id: int,
        expected_version: int | None = None,
    ) -> dict[str, object]:
        """Hard-delete a legacy plan. Optional ``expected_version`` guards races."""
        try:
            if expected_version is None:
                await planning_service.delete_training_plan(plan_id)
            else:
                await planning_service.delete_training_plan(
                    plan_id, expected_version=expected_version
                )
        except (ValueError, NotFoundError, ConflictError) as exc:
            raise _server_error(str(exc)) from exc
        return {"id": plan_id, "deleted": True}

    @mcp.tool
    async def get_training_plan(plan_id: int) -> dict[str, object]:
        """Fetch a training plan. Returns ``RuntimeError`` when missing."""
        try:
            result = await planning_service.get_training_plan(plan_id)
        except (ValueError, NotFoundError) as exc:
            raise _server_error(str(exc)) from exc
        return _serialize_plan(result)

    @mcp.tool
    async def list_training_plans(
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, object]:
        """List all training plans. Limit 1..100."""
        try:
            _validate_pagination(limit, offset)
        except ValueError as exc:
            raise _server_error(str(exc)) from exc
        try:
            result = await planning_service.list_training_plans(limit=limit, offset=offset)
        except (ValueError, NotFoundError) as exc:
            raise _server_error(str(exc)) from exc
        if isinstance(result, dict):
            items = [_serialize_plan(p) for p in result.get("plans", [])]
            return _wrap_list("plans", items)
        items = [_serialize_plan(p) for p in result]
        return _wrap_list("plans", items)

    @mcp.tool
    async def create_training_plan_v2(
        title: str,
        description: str | None = None,
        goal_ids: list[int] | None = None,
        blocks: list[dict[str, object]] | None = None,
        weeks: list[dict[str, object]] | None = None,
    ) -> dict[str, object]:
        """Create a draft plan with blocks, structured weeks and planned workouts.

        Creation and activation are separate. Multiple workouts per day and
        flexible/undated weekly workouts are supported. The response includes
        stable ids, ``version`` and warnings. Missing targets stay null.
        """
        try:
            plan = await planning_service.create_training_plan_v2(
                title=title,
                description=description,
                goal_ids=goal_ids or [],
                blocks=blocks or [],
                weeks=weeks or [],
            )
        except (TypeError, ValueError, NotFoundError, ConflictError) as exc:
            raise _server_error(str(exc)) from exc
        payload = _serialize_plan_v2(plan)
        payload["warnings"] = _plan_v2_warnings(plan)
        return payload

    @mcp.tool
    async def get_training_plan_v2(plan_id: int) -> dict[str, object]:
        """Fetch a plan with its v2 blocks, weeks, objectives and workouts."""
        try:
            plan = await planning_service.get_training_plan_v2(plan_id)
        except (TypeError, ValueError, NotFoundError, ConflictError) as exc:
            raise _server_error(str(exc)) from exc
        payload = _serialize_plan_v2(plan)
        payload["warnings"] = _plan_v2_warnings(plan)
        return payload

    @mcp.tool
    async def list_training_plans_v2(
        status: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, object]:
        """List plan summaries with optional lifecycle filter. Limit 1..100."""
        try:
            _validate_pagination(limit, offset)
        except ValueError as exc:
            raise _server_error(str(exc)) from exc
        try:
            plans = await planning_service.list_training_plans_v2(
                status=status, limit=limit, offset=offset
            )
        except (TypeError, ValueError, NotFoundError, ConflictError) as exc:
            raise _server_error(str(exc)) from exc
        return {
            "schema_version": PLAN_V2_SCHEMA_VERSION,
            "plans": [_serialize_plan_summary_v2(plan) for plan in plans],
        }

    @mcp.tool
    async def update_training_plan_v2(
        plan_id: int,
        expected_version: int,
        patch: dict[str, object],
    ) -> dict[str, object]:
        """Update a plan with optimistic concurrency.

        Omitted patch keys keep their current value; an explicit null clears an
        optional field. Stable ids supplied on blocks/weeks/targets/workouts are
        preserved. Lifecycle status is changed only by activate/complete/archive.
        """
        try:
            plan = await planning_service.update_training_plan_v2(
                plan_id, expected_version=expected_version, patch=patch
            )
        except (TypeError, ValueError, NotFoundError, ConflictError) as exc:
            raise _server_error(str(exc)) from exc
        payload = _serialize_plan_v2(plan)
        payload["warnings"] = _plan_v2_warnings(plan)
        return payload

    @mcp.tool
    async def activate_training_plan(
        plan_id: int,
        expected_version: int,
        replace_active: bool = False,
    ) -> dict[str, object]:
        """Activate a plan atomically.

        If another plan is already active the call fails unless
        ``replace_active`` is true, in which case the existing active plan is
        archived in the same transaction. At most one plan is active.
        """
        try:
            plan = await planning_service.activate_training_plan(
                plan_id,
                expected_version=expected_version,
                replace_active=replace_active,
            )
        except (TypeError, ValueError, NotFoundError, ConflictError) as exc:
            raise _server_error(str(exc)) from exc
        payload = _serialize_plan_v2(plan)
        payload["warnings"] = _plan_v2_warnings(plan)
        return payload

    @mcp.tool
    async def archive_training_plan(plan_id: int, expected_version: int) -> dict[str, object]:
        """Archive a plan and preserve its structure and history."""
        try:
            plan = await planning_service.archive_training_plan(
                plan_id, expected_version=expected_version
            )
        except (TypeError, ValueError, NotFoundError, ConflictError) as exc:
            raise _server_error(str(exc)) from exc
        payload = _serialize_plan_v2(plan)
        payload["warnings"] = _plan_v2_warnings(plan)
        return payload

    @mcp.tool
    async def complete_training_plan(plan_id: int, expected_version: int) -> dict[str, object]:
        """Complete an active plan without archiving or superseding it.

        Completion is a distinct one-way lifecycle transition from archival.
        It requires an active, audited plan. Unaudited legacy plans are
        rejected rather than completed without an audit revision. A stale
        version, a non-active plan, or a repeated completion fails without
        partially mutating the plan; audited plans record the change as an
        immutable lifecycle revision.
        """
        try:
            plan = await planning_service.complete_training_plan(
                plan_id, expected_version=expected_version
            )
        except (TypeError, ValueError, NotFoundError, ConflictError) as exc:
            raise _server_error(str(exc)) from exc
        payload = _serialize_plan_v2(plan)
        payload["warnings"] = _plan_v2_warnings(plan)
        return payload

    @mcp.tool
    async def get_active_training_plan(
        as_of: str | None = None,
        include_weeks: bool = False,
        week_limit: int = 12,
    ) -> dict[str, object]:
        """Return the active primary plan, or an explicit null when absent.

        ``as_of`` defaults to the athlete-local current date. Phase 2A does not
        store activation history, so a non-current ``as_of`` returns an explicit
        null with ``historical_activation_unknown`` instead of misrepresenting
        the past. ``include_weeks`` returns at most ``week_limit`` weeks
        (1..52) and warns when the detail is truncated.
        """
        if not (1 <= week_limit <= 52):
            raise _server_error(f"week_limit must be 1..52, got {week_limit}")
        parsed_as_of = _optional_iso_date_param(as_of, "as_of")
        local_today = getattr(planning_service, "local_today", None)
        today = local_today() if callable(local_today) else datetime.now(UTC).date()
        effective_as_of = parsed_as_of or today
        if parsed_as_of is not None and parsed_as_of != today:
            return {
                "schema_version": PLAN_V2_SCHEMA_VERSION,
                "as_of": _iso_date(effective_as_of),
                "plan": None,
                "warnings": ["historical_activation_unknown"],
            }
        try:
            plan = await planning_service.get_active_training_plan(
                as_of=effective_as_of, include_weeks=include_weeks
            )
        except (TypeError, ValueError, NotFoundError, ConflictError) as exc:
            raise _server_error(str(exc)) from exc
        if plan is None:
            return {
                "schema_version": PLAN_V2_SCHEMA_VERSION,
                "as_of": _iso_date(effective_as_of),
                "plan": None,
                "warnings": ["no_active_plan"],
            }
        serialized = (
            _serialize_plan_v2(plan, weeks_limit=week_limit)
            if include_weeks
            else _serialize_plan_summary_v2(plan)
        )
        warnings = _plan_v2_warnings(plan)
        if include_weeks and len(plan.weeks) > week_limit:
            warnings.append("active_plan_weeks_truncated")
        return {
            "schema_version": PLAN_V2_SCHEMA_VERSION,
            "as_of": _iso_date(effective_as_of),
            "plan": serialized,
            "warnings": warnings,
        }

    @mcp.tool
    async def get_planned_workouts(
        start: str,
        end: str,
        plan_id: int | None = None,
        status: str | None = None,
        limit: int = 500,
    ) -> dict[str, object]:
        """Return planned workouts in an athlete-local date range.

        Dated workouts fall inside the range. Undated flexible workouts are
        returned when their assigned week overlaps the range and carry
        ``scheduled_date: null`` plus their ``week_start``.
        """
        start_date = _parse_iso_date_param(start, "start")
        end_date = _parse_iso_date_param(end, "end")
        try:
            workouts = await planning_service.get_planned_workouts(
                start=start_date,
                end=end_date,
                plan_id=plan_id,
                status=status,
                limit=limit,
            )
        except (TypeError, ValueError, NotFoundError, ConflictError) as exc:
            raise _server_error(str(exc)) from exc
        return {
            "schema_version": PLAN_V2_SCHEMA_VERSION,
            "start": _iso_date(start_date),
            "end": _iso_date(end_date),
            "workouts": [_serialize_workout(workout) for workout in workouts],
        }

    @mcp.tool
    async def validate_plan_revision(
        plan_id: int,
        expected_version: int,
        changes: dict[str, object] | list[dict[str, object]],
    ) -> dict[str, object]:
        """Dry-run a plan revision. Never persists or bumps the plan version.

        Returns the proposed before/after diff plus validation errors and
        advisory warnings. A stale ``expected_version`` is reported in
        ``errors`` with ``valid: false``.
        """
        try:
            result = await planning_service.validate_plan_revision(
                plan_id,
                expected_version=expected_version,
                changes=changes,
            )
        except (TypeError, ValueError, NotFoundError, ConflictError) as exc:
            raise _server_error(str(exc)) from exc
        return _serialize_plan_revision_validation(result)

    @mcp.tool
    async def revise_training_plan(
        plan_id: int,
        expected_version: int,
        changes: dict[str, object] | list[dict[str, object]],
        reason: str,
        actor: str | None = None,
        source: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, object]:
        """Atomically apply an audited plan revision.

        Stale versions and invalid changes never partially mutate the plan.
        Reusing ``idempotency_key`` with the same payload returns the original
        revision; conflicting reuse is rejected.
        """
        try:
            result = await planning_service.revise_training_plan(
                plan_id,
                expected_version=expected_version,
                changes=changes,
                reason=reason,
                actor=actor,
                source=source,
                idempotency_key=idempotency_key,
            )
        except (TypeError, ValueError, NotFoundError, ConflictError) as exc:
            raise _server_error(str(exc)) from exc
        return _serialize_plan_revision_result(result)

    @mcp.tool
    async def correct_completed_plan_workout(
        plan_id: int,
        expected_version: int,
        operations: list[dict[str, object]],
        reason: str,
        actor: str | None = None,
        source: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, object]:
        """Audited history correction for a completed plan.

        Permitted operations are ``link_workout_activity``,
        ``unlink_workout_activity`` and ``update_workout_status``. A late
        activity import can be linked, a mistaken link can be unlinked or moved
        to the correct workout in one revision, and historical workout status
        can be corrected. Structural edits, lifecycle changes, archived plans
        and draft/active plans remain rejected. The plan stays ``completed``
        and prior revision snapshots are never rewritten.
        """
        try:
            result = await planning_service.correct_completed_plan_workout(
                plan_id,
                expected_version=expected_version,
                operations=operations,
                reason=reason,
                actor=actor,
                source=source,
                idempotency_key=idempotency_key,
            )
        except (TypeError, ValueError, NotFoundError, ConflictError) as exc:
            raise _server_error(str(exc)) from exc
        return _serialize_plan_revision_result(result)

    @mcp.tool
    async def correct_archived_plan_workout(
        plan_id: int,
        workout_id: int,
        expected_version: int,
        reason: str,
        actor: str | None = None,
        source: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, object]:
        """Free a mistaken activity link on an archived plan, audited.

        This is the only mutation allowed on an archived plan. It removes the
        workout's activity link so the activity can be linked to the correct
        workout elsewhere. The plan stays ``archived``; no status correction,
        link-to-another-activity, structural or lifecycle change is possible
        through this tool.
        """
        try:
            result = await planning_service.correct_archived_plan_workout(
                plan_id,
                workout_id=workout_id,
                expected_version=expected_version,
                reason=reason,
                actor=actor,
                source=source,
                idempotency_key=idempotency_key,
            )
        except (TypeError, ValueError, NotFoundError, ConflictError) as exc:
            raise _server_error(str(exc)) from exc
        return _serialize_plan_revision_result(result)

    @mcp.tool
    async def list_plan_revisions(
        plan_id: int,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, object]:
        """List compact plan revision metadata, newest first. Limit 1..100."""
        try:
            _validate_pagination(limit, offset)
        except ValueError as exc:
            raise _server_error(str(exc)) from exc
        try:
            revisions = await planning_service.list_plan_revisions(
                plan_id, limit=limit, offset=offset
            )
        except (TypeError, ValueError, NotFoundError, ConflictError) as exc:
            raise _server_error(str(exc)) from exc
        return {
            "schema_version": PLAN_REVISION_SCHEMA_VERSION,
            "plan_id": plan_id,
            "revisions": [
                _serialize_plan_revision(revision, include_snapshot=False) for revision in revisions
            ],
        }

    @mcp.tool
    async def get_plan_revision(
        plan_id: int,
        revision: int,
    ) -> dict[str, object]:
        """Return one historical revision including its complete snapshot."""
        try:
            result = await planning_service.get_plan_revision(plan_id, revision)
        except (TypeError, ValueError, NotFoundError, ConflictError) as exc:
            raise _server_error(str(exc)) from exc
        return _serialize_plan_revision(result, include_snapshot=True)

    @mcp.tool
    async def record_subjective_feeling(
        energy: int,
        sleep_quality: int,
        soreness: int,
        stress: int,
        motivation: int,
        note: str | None = None,
        timestamp: str | None = None,
    ) -> dict[str, object]:
        """Record a subjective feeling. Omitted timestamp uses athlete-zone now."""
        parsed_ts = _optional_iso_datetime_param(timestamp, "timestamp")
        try:
            result = await planning_service.record_subjective_feeling(
                energy=energy,
                sleep_quality=sleep_quality,
                soreness=soreness,
                stress=stress,
                motivation=motivation,
                note=note,
                timestamp=parsed_ts,
            )
        except (ValueError, NotFoundError) as exc:
            raise _server_error(str(exc)) from exc
        return _serialize_feeling(result)

    @mcp.tool
    async def update_subjective_feeling(
        feeling_id: int,
        energy: int | None = None,
        sleep_quality: int | None = None,
        soreness: int | None = None,
        stress: int | None = None,
        motivation: int | None = None,
        note: str | None = None,
        timestamp: str | None = None,
    ) -> dict[str, object]:
        """Update an existing feeling. Missing feeling → ``RuntimeError``."""
        parsed_ts = _optional_iso_datetime_param(timestamp, "timestamp")
        try:
            result = await planning_service.update_subjective_feeling(
                feeling_id,
                energy=energy,
                sleep_quality=sleep_quality,
                soreness=soreness,
                stress=stress,
                motivation=motivation,
                note=note,
                timestamp=parsed_ts,
            )
        except (ValueError, NotFoundError) as exc:
            raise _server_error(str(exc)) from exc
        return _serialize_feeling(result)

    @mcp.tool
    async def delete_subjective_feeling(feeling_id: int) -> dict[str, object]:
        """Hard-delete a feeling. Returns ``{"id": X, "deleted": True}``."""
        try:
            await planning_service.delete_subjective_feeling(feeling_id)
        except (ValueError, NotFoundError) as exc:
            raise _server_error(str(exc)) from exc
        return {"id": feeling_id, "deleted": True}

    @mcp.tool
    async def get_subjective_feeling(feeling_id: int) -> dict[str, object]:
        """Fetch a feeling. Returns ``RuntimeError`` when missing."""
        try:
            result = await planning_service.get_subjective_feeling(feeling_id)
        except (ValueError, NotFoundError) as exc:
            raise _server_error(str(exc)) from exc
        return _serialize_feeling(result)

    @mcp.tool
    async def list_subjective_feelings(
        start: str | None = None,
        end: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, object]:
        """List feelings within an optional time window. Limit 1..100."""
        try:
            _validate_pagination(limit, offset)
        except ValueError as exc:
            raise _server_error(str(exc)) from exc
        parsed_start = _optional_iso_datetime_param(start, "start")
        parsed_end = _optional_iso_datetime_param(end, "end")
        try:
            result = await planning_service.list_subjective_feelings(
                start=parsed_start, end=parsed_end, limit=limit, offset=offset
            )
        except (ValueError, NotFoundError) as exc:
            raise _server_error(str(exc)) from exc
        if isinstance(result, dict):
            items = [_serialize_feeling(f) for f in result.get("feelings", [])]
            return _wrap_list("feelings", items)
        items = [_serialize_feeling(f) for f in result]
        return _wrap_list("feelings", items)

    @mcp.tool
    async def record_subjective_feeling_v2(
        energy: int | None = None,
        sleep_quality: int | None = None,
        soreness: int | None = None,
        stress: int | None = None,
        motivation: int | None = None,
        note: str | None = None,
        timestamp: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, object]:
        """Record partial or complete subjective feedback.

        Ratings are optional 1..5 integers and omitted/unknown values stay
        null. At least one rating or a non-blank note is required. Higher
        energy, sleep_quality and motivation mean more/better; higher
        soreness and stress mean more/worse. Omitted timestamp uses
        athlete-zone now. Reusing an idempotency_key with the same request
        returns the original row and timestamp; a different request is a
        conflict.
        """
        parsed_ts = _optional_iso_datetime_param(timestamp, "timestamp")
        try:
            result = await planning_service.record_subjective_feeling(
                energy=energy,
                sleep_quality=sleep_quality,
                soreness=soreness,
                stress=stress,
                motivation=motivation,
                note=note,
                timestamp=parsed_ts,
                idempotency_key=idempotency_key,
            )
        except (TypeError, ValueError, NotFoundError, ConflictError) as exc:
            raise _server_error(str(exc)) from exc
        return _serialize_feeling(result, schema_version=SUBJECTIVE_FEEDBACK_V2_SCHEMA_VERSION)

    @mcp.tool
    async def update_subjective_feeling_v2(
        feeling_id: int,
        patch: dict[str, object],
    ) -> dict[str, object]:
        """Patch a feeling with explicit null clears.

        Omitted keys keep their value. A present null clears a rating or
        note; the timestamp cannot be cleared. The result must still have
        at least one rating or non-blank note.
        """
        parsed_patch = dict(patch)
        if "timestamp" in parsed_patch:
            raw_timestamp = parsed_patch["timestamp"]
            if raw_timestamp is None:
                raise _server_error("timestamp cannot be cleared")
            if isinstance(raw_timestamp, datetime):
                parsed_patch["timestamp"] = raw_timestamp
            elif isinstance(raw_timestamp, str):
                parsed_patch["timestamp"] = _parse_iso_datetime_param(raw_timestamp, "timestamp")
            else:
                raise _server_error(
                    f"timestamp must be an ISO-8601 datetime, got {raw_timestamp!r}"
                )
        try:
            result = await planning_service.update_subjective_feeling_patch(
                feeling_id, patch=parsed_patch
            )
        except (TypeError, ValueError, NotFoundError, ConflictError) as exc:
            raise _server_error(str(exc)) from exc
        return _serialize_feeling(result, schema_version=SUBJECTIVE_FEEDBACK_V2_SCHEMA_VERSION)

    @mcp.tool
    async def get_athlete_profile() -> dict[str, object]:
        """Return the singleton athlete configuration.

        The profile starts empty with ``version`` 0 and contains no
        invented athlete values.
        """
        try:
            result = await planning_service.get_athlete_profile()
        except (TypeError, ValueError, NotFoundError, ConflictError) as exc:
            raise _server_error(str(exc)) from exc
        return _serialize_athlete_profile(result)

    @mcp.tool
    async def update_athlete_profile(
        patch: dict[str, object],
        expected_version: int | None = None,
    ) -> dict[str, object]:
        """Apply a typed partial athlete-profile patch.

        Omitted keys keep their value. A present ``null`` explicitly
        clears an optional field or list. Unknown keys are rejected.
        Supplying ``expected_version`` rejects stale writes.
        """
        try:
            result = await planning_service.update_athlete_profile(
                patch=patch, expected_version=expected_version
            )
        except (TypeError, ValueError, NotFoundError, ConflictError) as exc:
            raise _server_error(str(exc)) from exc
        return _serialize_athlete_profile(result)

    @mcp.tool
    async def set_training_constraint(
        constraint_type: str,
        start_date: str,
        end_date: str,
        scope: str | None = None,
        notes: str | None = None,
    ) -> dict[str, object]:
        """Create an explicit temporary constraint.

        Dates are inclusive athlete-local calendar dates. Constraint
        types are ``travel``, ``time``, ``load_restriction`` and
        ``other``.
        """
        start = _parse_iso_date_param(start_date, "start_date")
        end = _parse_iso_date_param(end_date, "end_date")
        try:
            result = await planning_service.create_training_constraint(
                constraint_type=constraint_type,
                start_date=start,
                end_date=end,
                scope=scope,
                notes=notes,
            )
        except (TypeError, ValueError, NotFoundError, ConflictError) as exc:
            raise _server_error(str(exc)) from exc
        return _serialize_training_constraint(result)

    @mcp.tool
    async def list_training_constraints(
        as_of: str | None = None,
        include_archived: bool = False,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, object]:
        """List constraints covering an athlete-local ``as_of`` day.

        ``as_of`` defaults to the configured timezone's current date.
        Archived constraints are hidden unless requested.
        """
        try:
            _validate_pagination(limit, offset)
        except ValueError as exc:
            raise _server_error(str(exc)) from exc
        as_of_date = _optional_iso_date_param(as_of, "as_of")
        try:
            result = await planning_service.list_training_constraints(
                as_of=as_of_date,
                include_archived=include_archived,
                limit=limit,
                offset=offset,
            )
        except (TypeError, ValueError, NotFoundError, ConflictError) as exc:
            raise _server_error(str(exc)) from exc
        return _wrap_list("constraints", [_serialize_training_constraint(c) for c in result])

    @mcp.tool
    async def update_training_constraint(
        constraint_id: int,
        patch: dict[str, object],
        expected_version: int | None = None,
    ) -> dict[str, object]:
        """Patch an unarchived constraint with explicit null clears."""
        try:
            result = await planning_service.update_training_constraint(
                constraint_id, patch=patch, expected_version=expected_version
            )
        except (TypeError, ValueError, NotFoundError, ConflictError) as exc:
            raise _server_error(str(exc)) from exc
        return _serialize_training_constraint(result)

    @mcp.tool
    async def archive_training_constraint(
        constraint_id: int,
        expected_version: int | None = None,
    ) -> dict[str, object]:
        """Archive a constraint without deleting its history."""
        try:
            result = await planning_service.archive_training_constraint(
                constraint_id, expected_version=expected_version
            )
        except (TypeError, ValueError, NotFoundError, ConflictError) as exc:
            raise _server_error(str(exc)) from exc
        return _serialize_training_constraint(result)


def _register_activity_feedback_tools(
    mcp: FastMCP, feedback_service: _ActivityFeedbackServiceLike
) -> None:
    """Register additive locally authored activity feedback tools."""

    @mcp.tool
    async def record_activity_feedback(
        activity_source: str | None = None,
        external_activity_id: str | None = None,
        planned_workout_id: int | None = None,
        untracked: bool = False,
        session_rpe: int | None = None,
        perceived_difficulty: int | None = None,
        enjoyment: int | None = None,
        discomfort_notes: str | None = None,
        notes: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, object]:
        """Record local activity feedback.

        Provide the stable activity identity (``activity_source`` plus
        ``external_activity_id``) for a recorded activity, or ``untracked=True``
        with ``planned_workout_id`` for a planned workout that has no
        recording. ``session_rpe`` is a 0..10 local rating;
        ``perceived_difficulty`` and ``enjoyment`` are 1..5 scales;
        ``discomfort_notes`` and ``notes`` are free text. Any single
        observation or non-blank note is enough; notes-only is allowed.
        Provider-reported exertion is reported separately and is never
        overwritten. Reusing an ``idempotency_key`` with the same request
        returns the original row; a different request is a conflict.
        """
        try:
            result = await feedback_service.record_activity_feedback(
                activity_source=activity_source,
                external_activity_id=external_activity_id,
                planned_workout_id=planned_workout_id,
                untracked=untracked,
                session_rpe=session_rpe,
                perceived_difficulty=perceived_difficulty,
                enjoyment=enjoyment,
                discomfort_notes=discomfort_notes,
                notes=notes,
                idempotency_key=idempotency_key,
            )
        except (TypeError, ValueError, NotFoundError, ConflictError) as exc:
            raise _server_error(str(exc)) from exc
        return _serialize_activity_feedback(result)

    @mcp.tool
    async def update_activity_feedback(
        feedback_id: int,
        patch: dict[str, object],
    ) -> dict[str, object]:
        """Correct feedback with explicit null clears.

        Omitted keys keep their value. A present null clears ``session_rpe``,
        ``perceived_difficulty``, ``enjoyment``, ``discomfort_notes``,
        ``notes`` or ``planned_workout_id``; the result must still contain a
        rating or non-blank note. The stable activity identity cannot change.
        The planned-workout link may be changed to an existing workout even
        when the previous linked workout was deleted elsewhere; an unchanged
        dangling link does not block correction.
        """
        try:
            result = await feedback_service.update_activity_feedback(feedback_id, patch=patch)
        except (TypeError, ValueError, NotFoundError, ConflictError) as exc:
            raise _server_error(str(exc)) from exc
        return _serialize_activity_feedback(result)

    @mcp.tool
    async def get_activity_feedback(feedback_id: int) -> dict[str, object]:
        """Return one feedback record with link evidence.

        ``recorded_activity_found`` and ``planned_workout_found`` are false
        when the referenced row is absent; feedback itself is not deleted.
        """
        try:
            result = await feedback_service.get_activity_feedback(feedback_id)
        except (TypeError, ValueError, NotFoundError, ConflictError) as exc:
            raise _server_error(str(exc)) from exc
        return _serialize_activity_feedback(result)

    @mcp.tool
    async def list_activity_feedback(
        activity_source: str | None = None,
        external_activity_id: str | None = None,
        planned_workout_id: int | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, object]:
        """List feedback newest first with bounded pagination filters."""
        _validate_pagination(limit, offset)
        try:
            result = await feedback_service.list_activity_feedback(
                activity_source=activity_source,
                external_activity_id=external_activity_id,
                planned_workout_id=planned_workout_id,
                limit=limit,
                offset=offset,
            )
        except (TypeError, ValueError, NotFoundError, ConflictError) as exc:
            raise _server_error(str(exc)) from exc
        return {
            "schema_version": ACTIVITY_FEEDBACK_SCHEMA_VERSION,
            "feedback": [_serialize_activity_feedback(item) for item in result],
        }


def _register_workout_matching_tools(
    mcp: FastMCP, matching_service: _WorkoutMatchingServiceLike
) -> None:
    """Register evidence-only matching and explicit audited link tools."""

    @mcp.tool
    async def find_workout_activity_matches(
        start: str,
        end: str,
        plan_id: int | None = None,
        limit: int = 200,
    ) -> dict[str, object]:
        """Return deterministic activity candidates with objective evidence.

        No candidate is linked automatically and no probability or score is
        returned. ``available_for_link`` is false when the activity is already
        linked to a workout. ``workout_input_truncated`` is true when the
        workout window exceeded the bounded input cap, so an empty candidate
        list does not prove that no workout could match. The field is additive;
        the response schema version is unchanged.
        """
        start_date = _parse_iso_date_param(start, "start")
        end_date = _parse_iso_date_param(end, "end")
        try:
            result = await matching_service.find_workout_activity_matches(
                start=start_date,
                end=end_date,
                plan_id=plan_id,
                limit=limit,
            )
        except (TypeError, ValueError, NotFoundError, ConflictError) as exc:
            raise _server_error(str(exc)) from exc
        return {
            "schema_version": WORKOUT_MATCH_SCHEMA_VERSION,
            "start": _iso_date(result.start),
            "end": _iso_date(result.end),
            "candidates": [
                _serialize_workout_match_candidate(candidate) for candidate in result.candidates
            ],
            "truncated": result.truncated,
            "activity_truncated": result.activity_truncated,
            "workout_input_truncated": result.workout_input_truncated,
            "warnings": list(result.warnings),
        }

    @mcp.tool
    async def link_workout_activity(
        workout_id: int,
        activity_source: str,
        external_activity_id: str,
        expected_version: int,
        reason: str | None = None,
        link_method: str = "explicit",
        status: str = "completed",
        actor: str | None = None,
        source: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, object]:
        """Explicitly link a recorded activity and auditedly update the workout.

        The stable ``(activity_source, external_activity_id)`` identity is used,
        so reimports preserve the link. A workout can link at most one activity
        and an activity can belong to at most one workout globally. Only
        ``explicit`` or ``manual`` links may mark the workout completed;
        ``suggested`` links must remain planned.
        """
        try:
            result = await matching_service.link_workout_activity(
                workout_id,
                activity_source=activity_source,
                external_activity_id=external_activity_id,
                expected_version=expected_version,
                reason=reason,
                link_method=link_method,
                status=status,
                actor=actor,
                source=source,
                idempotency_key=idempotency_key,
            )
        except (TypeError, ValueError, NotFoundError, ConflictError) as exc:
            raise _server_error(str(exc)) from exc
        return _serialize_workout_transition(result)

    @mcp.tool
    async def unlink_workout_activity(
        workout_id: int,
        expected_version: int,
        reason: str | None = None,
        actor: str | None = None,
        source: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, object]:
        """Explicitly clear an activity link and return the workout to planned."""
        try:
            result = await matching_service.unlink_workout_activity(
                workout_id,
                expected_version=expected_version,
                reason=reason,
                actor=actor,
                source=source,
                idempotency_key=idempotency_key,
            )
        except (TypeError, ValueError, NotFoundError, ConflictError) as exc:
            raise _server_error(str(exc)) from exc
        return _serialize_workout_transition(result)

    @mcp.tool
    async def update_workout_status(
        workout_id: int,
        status: str,
        expected_version: int,
        reason: str | None = None,
        untracked: bool = False,
        actor: str | None = None,
        source: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, object]:
        """Explicitly set a workout status.

        ``completed`` or ``modified`` without a linked activity requires
        ``untracked=True`` for an explicit manual completion, which is how
        strength or other unrecorded sessions are represented.
        """
        try:
            result = await matching_service.update_workout_status(
                workout_id,
                status=status,
                expected_version=expected_version,
                reason=reason,
                untracked=untracked,
                actor=actor,
                source=source,
                idempotency_key=idempotency_key,
            )
        except (TypeError, ValueError, NotFoundError, ConflictError) as exc:
            raise _server_error(str(exc)) from exc
        return _serialize_workout_transition(result)


def _register_plan_adherence_tools(
    mcp: FastMCP, adherence_service: _PlanAdherenceServiceLike
) -> None:
    """Register the bounded deterministic plan-adherence read tool."""

    @mcp.tool
    async def get_plan_adherence(
        plan_id: int,
        start: str,
        end: str,
        revision: int | None = None,
        as_of: str | None = None,
    ) -> dict[str, object]:
        """Return planned-versus-actual evidence for an inclusive local-date window.

        ``revision`` selects an immutable plan snapshot as the current
        comparison basis; the earliest available revision remains the
        original-plan baseline. Without ``revision`` the live plan is current.
        Future sessions and today's unresolved sessions are pending, not
        missed. A due session without a recording is unknown, separate from an
        explicit skipped status. Manual untracked completions (for example
        strength work) are distinct from recorded activities. Planned and
        actual totals retain SI units and sport categories. No diagnosis,
        injury risk, advice or prescription is returned.
        """
        start_date = _parse_iso_date_param(start, "start")
        end_date = _parse_iso_date_param(end, "end")
        parsed_as_of = _optional_iso_date_param(as_of, "as_of")
        try:
            result = await adherence_service.get_plan_adherence(
                plan_id,
                start=start_date,
                end=end_date,
                revision=revision,
                as_of=parsed_as_of,
            )
        except (TypeError, ValueError, NotFoundError, ConflictError) as exc:
            raise _server_error(str(exc)) from exc
        return _serialize_plan_adherence(result)


def _register_coaching_context_tools(
    mcp: FastMCP, coaching_context_service: _CoachingContextServiceLike
) -> None:
    """Register one bounded deterministic aggregated-context read tool."""

    @mcp.tool
    async def get_coaching_context(
        target_date: str | None = None,
        scope: str = "daily",
        goal_id: int | None = None,
    ) -> dict[str, object]:
        """Return one compact coaching snapshot for a bounded scope.

        ``scope`` is one of ``daily``, ``weekly``, ``season`` or ``race``.
        Dates are athlete-local calendar dates; ``target_date`` defaults to the
        current local date. Historical dates are accepted only as far as
        current stored plan state and current plan structure allow, which the
        response states through limitation codes. Payloads exclude raw streams,
        GPX XML, unbounded activity lists and full nested plans; detailed
        drill-down stays in the dedicated read tools. Missing athlete profile,
        plan, recovery, feedback or adherence sections return null/empty with
        warning and missing codes instead of failing the whole call. The tool
        returns evidence only: no advice, diagnosis, injury risk or
        prescription and no autonomous write.
        """
        parsed_target_date = _optional_iso_date_param(target_date, "target_date")
        try:
            result = await coaching_context_service.get_coaching_context(
                target_date=parsed_target_date,
                scope=scope,
                goal_id=goal_id,
            )
        except (TypeError, ValueError, NotFoundError, ConflictError) as exc:
            raise _server_error(str(exc)) from exc
        return result.payload


def _jsonable_analytics(value: object) -> object:
    """Convert analytics dataclasses into JSON-safe MCP values.

    Dates and datetimes become ISO strings; tuples and sets become lists.
    Field names are preserved so versioned analytics contracts stay visible.
    """
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {
            field.name: _jsonable_analytics(getattr(value, field.name))
            for field in dataclasses.fields(value)
        }
    if isinstance(value, Mapping):
        return {str(key): _jsonable_analytics(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_jsonable_analytics(item) for item in value]
    return value


def _register_performance_tools(mcp: FastMCP, performance_service: _PerformanceServiceLike) -> None:
    """Register the additive Phase 3 workout, intensity, trend, course and progress reads."""

    @mcp.tool
    async def get_activity_analysis(
        activity_id: int,
        include_segments: bool = False,
        decoupling_suitability: dict[str, object] | None = None,
    ) -> dict[str, object]:
        """Return deterministic summary, streams, linked context and eligibility.

        Optional fields are independently nullable with stable reason codes.
        Streams must be persisted; nothing is interpolated. Time in zones is
        emitted only from persisted streams and effective athlete zones with
        sufficient coverage, never from average HR or pace. Comparable
        historical activities use a bounded lookback and descriptive criteria
        with an explicit sample size; they are not a best-performance list.
        The explicitly linked planned workout, planned-versus-actual values and
        local feedback are included with explicit not-linked/not-recorded
        status. No session is labelled successful. ``include_segments`` adds
        pace-derived splits.

        Aerobic decoupling is opt-in and never inferred from stored route data
        or a race goal GPX. Pass ``decoupling_suitability`` with exactly
        ``source`` (non-empty bounded string), ``steady_effort``,
        ``homogeneous_terrain`` and ``no_intervals`` all set to true to attest
        activity-specific evidence. The object is validated but remains a
        caller attestation, not verified terrain. Without it, decoupling stays
        null with explicit reasons; with it, stream variability and duration
        gates still apply.
        """
        try:
            result = await performance_service.activity_analysis(
                activity_id=activity_id,
                include_segments=include_segments,
                decoupling_suitability=decoupling_suitability,
            )
        except (NotFoundError, TypeError, ValueError) as exc:
            raise _server_error(str(exc)) from exc
        return cast(dict[str, object], _jsonable_analytics(result))

    @mcp.tool
    async def get_intensity_distribution(
        start: str,
        end: str,
        sport: str | None = None,
        group_by: str = "calendar_week",
        method: str | None = None,
    ) -> dict[str, object]:
        """Return time-weighted stream zone distributions for a date range.

        Requires persisted HR/pace streams and effective-dated athlete zones.
        Groups are calendar buckets; changing sports, metrics or zone families
        are reported separately and never merged. Time is not inferred from
        average heart rate alone. Unobserved and unclassified time stays
        explicit. ``method`` selects a compatible zone-method family. Stream
        reads are bounded; budget-unread runs are marked distinctly and any
        affected distribution suppresses coverage, with per-bucket counts.
        Observation stops at the athlete-local current day: requested and
        observed bounds are both returned, future-dated activities are counted
        and excluded, and a wholly future range safely returns no groups.
        """
        start_date = _parse_iso_date_param(start, "start")
        end_date = _parse_iso_date_param(end, "end")
        try:
            result = await performance_service.intensity_distribution(
                start=start_date,
                end=end_date,
                sport=sport,
                group_by=group_by,
                method=method,
            )
        except (ValueError, NotFoundError) as exc:
            raise _server_error(str(exc)) from exc
        return cast(dict[str, object], _jsonable_analytics(result))

    @mcp.tool
    async def get_fitness_trends(
        start: str,
        end: str,
        category: str | None = None,
        activity_type: str | None = None,
        min_duration_s: int | None = None,
        max_duration_s: int | None = None,
    ) -> dict[str, object]:
        """Return comparable-cohort pace-at-effort comparisons.

        Cohorts separate sport, raw activity type, reported terrain bucket and
        duration bucket. Steady intensity and HR coverage are evaluated from
        stored HR/pace streams with a documented bounded variability gate;
        activities without streams stay unverified rather than being inferred
        from average HR. Stream reads are bounded per earlier/later window and
        evenly sampled; sampled-out candidates remain in the population as
        unknown evidence, so any cohort containing one is conservatively
        insufficient with explicit counts and a `steady_evidence_sampled_subset`
        warning. Non-finite metrics are rejected before any read. Results
        label insufficient evidence and unavailable adjustments. The comparison
        remains observational and uncontrolled. Observation stops at the
        athlete-local current day: requested and observed bounds are returned,
        future activities never consume stream reads, and the split is the
        midpoint of the observed interval. Each cohort also carries a separate
        explicitly qualified `verified_steady_subset` with eligible, non-steady,
        unknown and coverage-ineligible counts per window; it never relaxes the
        full-population gates or claims to represent the complete cohort.
        """
        start_date = _parse_iso_date_param(start, "start")
        end_date = _parse_iso_date_param(end, "end")
        try:
            result = await performance_service.fitness_trends(
                start=start_date,
                end=end_date,
                category=category,
                activity_type=activity_type,
                min_duration_s=min_duration_s,
                max_duration_s=max_duration_s,
            )
        except (ValueError, TypeError) as exc:
            raise _server_error(str(exc)) from exc
        return cast(dict[str, object], _jsonable_analytics(result))

    @mcp.tool
    async def get_personal_bests(
        start: str, end: str, activity_type: str | None = None
    ) -> dict[str, object]:
        """Return inferred and explicitly confirmed running benchmarks in a range.

        Inferred benchmarks use standard nominal distance bands and provider
        activity totals. Separately, explicit race-result links for race goals
        dated inside the range return user-confirmed competition results when
        the result is ``finished`` and an elapsed time was reported. A confirmed
        distance is official only when the goal stores an official event
        distance; effective GPX or legacy-unknown distances are labelled as
        such. Nothing is auto-matched, no segment best is derived and no finish
        time is predicted. Under-distance efforts are excluded rather than
        relabelled. Observation stops at the athlete-local current day:
        requested and observed bounds are returned, and future-dated activities
        or race results are counted and excluded without inventing an as-of
        history.
        """
        start_date = _parse_iso_date_param(start, "start")
        end_date = _parse_iso_date_param(end, "end")
        try:
            result = await performance_service.personal_bests(
                start=start_date,
                end=end_date,
                activity_type=activity_type,
            )
        except (ValueError, TypeError) as exc:
            raise _server_error(str(exc)) from exc
        return cast(dict[str, object], _jsonable_analytics(result))

    @mcp.tool
    async def get_race_course_analysis(
        goal_id: int, include_segments: bool = False
    ) -> dict[str, object]:
        """Return bounded GPX course geometry and elevation analysis.

        The legacy effective distance/ascent remain compared with derived
        values under their compatibility label. Separately stored official
        distance/ascent are returned as official and compared with derived
        geometry without overwriting either; effective-value source and
        attribution distinguish current-GPX, retained-earlier-GPX,
        legacy-unknown and unverifiable values. Derived distance, elevation,
        profile, gradient and sustained-feature summaries identify their
        methods and missing data. Raw XML and coordinates are never returned.
        Per-track-segment summaries are omitted unless ``include_segments=True``.
        The existing GPX size and XML security checks apply; oversized input is
        reported as ``gpx_oversized``.
        """
        try:
            result = await performance_service.race_course_analysis(
                goal_id=goal_id,
                include_segments=include_segments,
            )
        except (NotFoundError, ValueError, TypeError) as exc:
            raise _server_error(str(exc)) from exc
        return cast(dict[str, object], _jsonable_analytics(result))

    @mcp.tool
    async def get_race_preparation_evidence(goal_id: int) -> dict[str, object]:
        """Return individual race-preparation evidence dimensions for a goal.

        Builds on stored activities and the goal's stored race facts. The
        analytics are running-specific: only a goal explicitly categorized as
        ``running`` receives preparation labels. A non-running category is
        reported as ``not_applicable`` and an unknown legacy category as
        ``unknown``; both retain measured values but emit no running label or
        limiter. Trail and road goals do not share terrain evidence. Dimensions
        are independently nullable, and a far-future race keeps measured
        context while every assessment is marked not assessed. Clean source
        interval coverage for 28/90/180-day windows is reported separately from
        metric coverage; negative or partial conclusions are withheld when
        missing days or metrics could reverse them. No combined score or finish
        probability is returned.
        """
        try:
            result = await performance_service.race_preparation_evidence(goal_id=goal_id)
        except (NotFoundError, ValueError, TypeError) as exc:
            raise _server_error(str(exc)) from exc
        return cast(dict[str, object], _jsonable_analytics(result))

    @mcp.tool
    async def link_race_result(
        goal_id: int,
        result_id: int | None = None,
        activity_id: int | None = None,
        completion_status: str | None = None,
        elapsed_time_s: int | None = None,
        official_result: str | None = None,
        notes: str | None = None,
        source: str | None = None,
        recorded_at: str | None = None,
        is_primary: bool | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, object]:
        """Link or correct an explicit actual result for an existing race goal.

        Provide a recorded ``activity_id``, an explicitly reported outcome, or
        both. Nothing is matched by date, distance or activity type, and the
        goal is never completed automatically. Re-linking the same activity is
        idempotent and preserves unspecified stored fields; pass
        ``is_primary=False`` to clear primary status. A reported-only result
        (no activity) is corrected by passing its ``result_id``; the id must
        belong to ``goal_id`` and unspecified fields are preserved, so no
        duplicate row is inserted. The write merges into the latest row in one
        transaction, so concurrent disjoint corrections are kept and a
        concurrently deleted goal is rejected. ``recorded_at`` is ISO-8601; a
        value without an explicit offset is interpreted as UTC for backward
        compatibility, while the application service stores only timezone-aware
        instants. Omission preserves an existing value or uses the current UTC
        instant for a new result. ``is_primary`` marks the single result used
        for retrospective aggregation. ``idempotency_key`` is accepted only for
        a new reported-only result: an identical retry returns that row in its
        current state, including later corrections or a retraction, instead of
        inserting a duplicate. Replay never resurrects a retracted result; the
        retracted row stays retracted. Reusing the key for a different request
        is rejected. Use ``correct_race_result`` for explicit null clears or
        activity attach/replace/unlink, and ``retract_race_result`` to
        invalidate a mistake.
        """
        parsed_recorded_at = _optional_iso_datetime_param(recorded_at, "recorded_at")
        try:
            result = await performance_service.link_race_result(
                goal_id=goal_id,
                result_id=result_id,
                activity_id=activity_id,
                completion_status=completion_status,
                elapsed_time_s=elapsed_time_s,
                official_result=official_result,
                notes=notes,
                source=source,
                recorded_at=parsed_recorded_at,
                is_primary=is_primary,
                idempotency_key=idempotency_key,
            )
        except (NotFoundError, ValueError, TypeError, ConflictError) as exc:
            raise _server_error(str(exc)) from exc
        return cast(dict[str, object], _jsonable_analytics(result))

    @mcp.tool
    async def correct_race_result(
        goal_id: int,
        result_id: int,
        patch: dict[str, object],
        reason: str | None = None,
    ) -> dict[str, object]:
        """Apply one narrow, atomic correction to an existing race result.

        ``patch`` is an explicit mapping: an omitted key keeps its stored value
        and a present ``null`` clears ``elapsed_time_s``, ``official_result`` or
        ``notes``. Supported keys are ``completion_status``, ``elapsed_time_s``,
        ``official_result``, ``notes``, ``source``, ``recorded_at``,
        ``is_primary`` and ``activity_id``. The raw
        ``activity_source``/``external_activity_id`` pair is rejected here and in
        the service, because it would bypass activity existence validation.
        ``activity_id`` attaches a later-imported activity to a reported-only
        result, replaces a mistaken link after validating that the activity
        exists, or unlinks it when ``null``; the result must still carry an
        activity reference or a reported outcome. ``recorded_at`` accepts ISO-8601, with the same
        backward-compatible UTC normalization as ``link_race_result``. A
        supplied ``reason`` is stored as the latest correction reason with the
        correction instant. A retracted result cannot be corrected. No source
        activity is deleted.
        """
        normalized_patch = _race_result_patch_param(patch)
        try:
            result = await performance_service.correct_race_result(
                goal_id=goal_id,
                result_id=result_id,
                patch=normalized_patch,
                reason=reason,
            )
        except (NotFoundError, ValueError, TypeError, ConflictError) as exc:
            raise _server_error(str(exc)) from exc
        return cast(dict[str, object], _jsonable_analytics(result))

    @mcp.tool
    async def retract_race_result(
        goal_id: int,
        result_id: int,
        reason: str,
    ) -> dict[str, object]:
        """Retract a mistaken or duplicate race result without deleting data.

        A non-blank ``reason`` is required and stored with the retraction
        instant. The result row and any linked source activity remain stored,
        but the result is cleared of primary status and excluded from
        retrospective selection, preparation-activity exclusion and benchmark
        consumers. Retracting an already retracted result keeps its original
        reason. Correction history and the retraction are returned.
        """
        try:
            result = await performance_service.retract_race_result(
                goal_id=goal_id,
                result_id=result_id,
                reason=reason,
            )
        except (NotFoundError, ValueError, TypeError, ConflictError) as exc:
            raise _server_error(str(exc)) from exc
        return cast(dict[str, object], _jsonable_analytics(result))

    @mcp.tool
    async def get_race_retrospective(goal_id: int) -> dict[str, object]:
        """Return goal, course, explicit result and race-date as-of evidence.

        Actual and expected values stay separate. Multiple recordings are
        returned as-is; none is selected unless exactly one exists or one is
        marked primary. Preparation evidence is recomputed as of the race date
        from stored activities, and linked plan adherence uses stored revisions
        on or before that date when available. Preparation is running-specific:
        a non-running goal retains goal, course and result retrieval while its
        preparation is reported not applicable, and an unknown legacy category
        yields unknown applicability without running labels. Clean source
        interval coverage is a current reconstruction and is disclosed as such;
        negative conclusions are withheld when missing observations could
        reverse them. Preparation and adherence read
        current activity rows, so later imports, edits or deletions can change
        the reported history, and linked plans come from current goal-plan links
        rather than a historical link record. Missing historical state is
        disclosed. No success probability or medical claim is produced.
        """
        try:
            result = await performance_service.race_retrospective(goal_id=goal_id)
        except (NotFoundError, ValueError, TypeError) as exc:
            raise _server_error(str(exc)) from exc
        return cast(dict[str, object], _jsonable_analytics(result))

    @mcp.tool
    async def get_progress_report(
        start: str,
        end: str,
        comparison_start: str | None = None,
        comparison_end: str | None = None,
        as_of: str | None = None,
    ) -> dict[str, object]:
        """Return one composed monthly or seasonal progress report.

        Current and optional comparison periods keep category-specific distance,
        duration and elevation; no mixed-sport total is produced. Comparison
        periods must be equal-length or whole-calendar-month equivalent, must
        not overlap, and must not extend beyond the observation cutoff. Partial
        or missing coverage suppresses a totals comparison instead of reading as
        lower training. Observation never extends past the athlete-local current
        day: a requested current period whose end is after today is capped at
        today, future-dated activities and coverage are excluded, and the
        response reports `report_period_not_yet_observed` plus, when rows dated
        after today were dropped, `future_dated_evidence_excluded`. An explicit
        future `as_of` is also capped, but a requested period already ending on
        or before today is fully observed. A future-only comparison is reported
        through `comparison_status` instead. A wholly future current period has
        no current summary (not fabricated zeros) and no totals comparison;
        intensity is unavailable with `current_period_not_observed`. Active
        goals use the existing goal-progress contract and plan adherence uses the
        existing plan-adherence contract when an active plan and athlete
        timezone are available; the report passes its own timezone to that
        reader. Intensity covers the observed current window; inferred
        benchmarks cover each observed window independently, including an
        observed comparison when the current period is wholly unobserved.
        Missing optional sections carry explicit reason codes; nothing is
        fabricated. ``as_of`` defaults to ``end`` but is capped at the
        athlete-local current day. The agent writes the narrative; this tool
        only returns deterministic evidence.
        """
        start_date = _parse_iso_date_param(start, "start")
        end_date = _parse_iso_date_param(end, "end")
        comparison_start_date = _optional_iso_date_param(comparison_start, "comparison_start")
        comparison_end_date = _optional_iso_date_param(comparison_end, "comparison_end")
        as_of_date = _optional_iso_date_param(as_of, "as_of")
        try:
            result = await performance_service.progress_report(
                start=start_date,
                end=end_date,
                comparison_start=comparison_start_date,
                comparison_end=comparison_end_date,
                as_of=as_of_date,
            )
        except (NotFoundError, ValueError, TypeError) as exc:
            raise _server_error(str(exc)) from exc
        return cast(dict[str, object], _jsonable_analytics(result))


def _register_session_load_tools(
    mcp: FastMCP, session_load_service: _SessionLoadServiceLike
) -> None:
    """Register the additive versioned session-load projection tool."""

    @mcp.tool
    async def assess_session_load_v2(
        activity_type: str | None = None,
        distance_m: float | None = None,
        duration_s: int | None = None,
        elevation_gain_m: float | None = None,
        scenario_date: str | None = None,
        planned_workout_id: int | None = None,
        intensity: dict[str, object] | None = None,
        purpose: str | None = None,
        include_remaining_planned: bool = True,
    ) -> dict[str, object]:
        """Return actual, proposed and optional remaining planned week evidence.

        ``assess_session_load`` remains unchanged; this additive tool adds an
        explicit ``scenario_date`` (defaults to the athlete-local current date),
        optional structured intensity/purpose and a planned workout ID.

        The response separates the actual calendar week through the scenario
        date, actual plus the proposed session, and an optional projection of
        remaining planned sessions from the active plan. Actual and planned
        totals retain a normalized sport-category breakdown so mixed sports are
        not merged into one comparable figure. A completed or otherwise linked
        planned workout whose recorded activity is already in the actual week is
        not counted again. Same-day unlinked rows, and undated flexible rows that
        could represent the same proposal or a recorded same-week session, are
        reported as ambiguous and excluded from the projection instead of being
        treated as a match.
        Planned targets use the ``min_max_midpoint`` method. Training load
        remains unknown when no load model applies; distance alone is never
        converted into physiological load, and no injury score, risk prediction,
        advice or prescription is returned. Historical scenario dates do not
        reconstruct historical plan state and report that limitation.
        """
        parsed_scenario = _optional_iso_date_param(scenario_date, "scenario_date")
        try:
            result = await session_load_service.assess_session_load_v2(
                activity_type=activity_type,
                distance_m=distance_m,
                duration_s=duration_s,
                elevation_gain_m=elevation_gain_m,
                scenario_date=parsed_scenario,
                planned_workout_id=planned_workout_id,
                intensity=intensity,
                purpose=purpose,
                include_remaining_planned=include_remaining_planned,
            )
        except (TypeError, ValueError, NotFoundError, ConflictError) as exc:
            raise _server_error(str(exc)) from exc
        return dict(result.payload)


def create_server(
    query_service: QueryService,
    planning_service: _PlanningServiceLike | None = None,
    activity_feedback_service: _ActivityFeedbackServiceLike | None = None,
    workout_matching_service: _WorkoutMatchingServiceLike | None = None,
    plan_adherence_service: _PlanAdherenceServiceLike | None = None,
    coaching_context_service: _CoachingContextServiceLike | None = None,
    session_load_service: _SessionLoadServiceLike | None = None,
    performance_service: _PerformanceServiceLike | None = None,
) -> PacebaseServer:
    """Create and configure the FastMCP server.

    Registers the fifteen read tools. When ``planning_service`` is
    provided, additionally registers the legacy planning, versioned typed-goal
    and athlete-state tools. When ``activity_feedback_service`` is provided,
    registers the additive activity feedback tools. When
    ``workout_matching_service`` is provided, registers deterministic matching
    and explicit activity-link tools. When ``coaching_context_service`` is
    provided, registers the bounded aggregated-context read tool. When
    ``session_load_service`` is provided, registers the additive versioned
    ``assess_session_load_v2`` projection tool without changing the legacy
    ``assess_session_load`` read. When ``performance_service`` is provided,
    registers eleven Phase 3 analytics and result tools for workout detail, time
    in zones, fitness trends, inferred benchmarks, race-course geometry,
    race-preparation evidence, explicit result linkage, explicit correction and
    retraction, retrospective evidence and the composed progress report. Each
    tool validates inputs and delegates once to its service. Tool errors
    translate domain validation/not-found/conflict into clear messages without
    database or traceback details.
    """
    mcp = FastMCP("pacebase")
    _register_query_tools(mcp, query_service)
    if planning_service is not None:
        _register_planning_tools(mcp, planning_service)
    if activity_feedback_service is not None:
        _register_activity_feedback_tools(mcp, activity_feedback_service)
    if workout_matching_service is not None:
        _register_workout_matching_tools(mcp, workout_matching_service)
    if plan_adherence_service is not None:
        _register_plan_adherence_tools(mcp, plan_adherence_service)
    if coaching_context_service is not None:
        _register_coaching_context_tools(mcp, coaching_context_service)
    if session_load_service is not None:
        _register_session_load_tools(mcp, session_load_service)
    if performance_service is not None:
        _register_performance_tools(mcp, performance_service)
    return PacebaseServer(mcp)
