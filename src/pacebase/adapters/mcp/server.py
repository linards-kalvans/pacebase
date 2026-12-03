"""FastMCP adapter — register read tools and optional planning tools over stdio.

With ``planning_service=None`` the factory registers exactly fifteen
read tools: the eight original MVP tools, recovery-quality,
data-quality and evidence-only trail-readiness reads, and four
calendar-history reads. When a planning service is provided, the
factory additionally registers the 15 legacy planning tools (5 goals +
5 plans + 5 feelings), 6 durable-athlete-state tools, 5 versioned
typed-goal tools and 2 versioned partial-feedback tools, so the combined
server exposes 43 tools.

Tool errors translate domain validation and not-found into a clear
``RuntimeError`` message — never database or traceback details.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime
from typing import Any, Protocol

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
    PlanTarget,
    PlanWeek,
    SubjectiveFeeling,
    TrainingConstraint,
    TrainingPlan,
)
from pacebase.domain.errors import (
    ConfigurationError,
    ConflictError,
    NotFoundError,
    SourcePayloadError,
)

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
    }
)

GOAL_SCHEMA_VERSION = "1.0"
GOAL_V2_SCHEMA_VERSION = "2.0"
GOAL_PROGRESS_SCHEMA_VERSION = "1.0"
COACHING_CONFIG_SCHEMA_VERSION = "1.0"
SUBJECTIVE_FEEDBACK_V2_SCHEMA_VERSION = "2.0"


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
    ) -> Any: ...

    async def delete_training_plan(self, plan_id: int) -> Any: ...

    async def get_training_plan(self, plan_id: int) -> Any: ...

    async def list_training_plans(self, *, limit: int = 50, offset: int = 0) -> Any: ...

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
    """Parse an ISO-8601 timezone-aware datetime from a tool argument."""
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
        "non_run_training_load_28d": ctx.non_run_training_load_28d,
        "non_run_training_load_sample_count": ctx.non_run_training_load_sample_count,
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
        "insufficient_data": rec.insufficient_data,
        "sample_count": rec.sample_count,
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
        "training_load": summary.training_load,
        "training_load_sample_count": summary.training_load_sample_count,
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

    @mcp.tool
    async def get_recent_activities(
        days: int,
        sport: str | None = None,
        category: str | None = None,
    ) -> dict[str, object]:
        """Return recent activities within the last ``days`` days.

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
                    "training_load": a.training_load,
                    "perceived_effort": a.perceived_effort,
                }
                for a in result.activities
            ],
        }

    @mcp.tool
    async def get_activity(activity_id: int, include_streams: bool = False) -> dict[str, object]:
        """Return a single activity by internal id.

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
                "training_load": activity.training_load,
                "perceived_effort": activity.perceived_effort,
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
    async def get_daily_wellness(start: str, end: str) -> dict[str, object]:
        """Return daily wellness records within ``[start, end]`` inclusive."""
        start_date = _parse_iso_date_param(start, "start")
        end_date = _parse_iso_date_param(end, "end")
        try:
            result = await query_service.daily_wellness(start=start_date, end=end_date)
        except ValueError as exc:
            raise _server_error(str(exc)) from exc
        return {
            "schema_version": result.schema_version,
            "start": result.start.isoformat() if result.start else None,
            "end": result.end.isoformat() if result.end else None,
            "wellness": [
                {
                    "date": w.date.isoformat() if w.date else None,
                    "source_updated_at": (
                        w.source_updated_at.isoformat() if w.source_updated_at else None
                    ),
                    "resting_hr": w.resting_hr,
                    "hrv": w.hrv,
                    "sleep_duration": w.sleep_duration,
                    "sleep_score": w.sleep_score,
                    "stress": w.stress,
                    "readiness": w.readiness,
                    "weight": w.weight,
                    "vo2max": w.vo2max,
                }
                for w in result.wellness
            ],
        }

    @mcp.tool
    async def get_training_summary(start: str, end: str) -> dict[str, object]:
        """Return legacy 7-day and 28-day category-aggregate volume.

        Legacy behavior is unchanged: both windows are clipped to the
        requested ``[start, end]`` range before calculation, so a short
        request yields truncated rolling totals. The response fields are
        unchanged. Use ``get_rolling_training_summary`` for full trailing
        windows. ``activity_type`` is the raw provider value; ``category``
        is the derived sport category. Each window exposes a category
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
                    "all_activity_count": volume.days_7.all_activity_count,
                    "all_training_load": volume.days_7.all_training_load,
                    "all_training_load_sample_count": (
                        volume.days_7.all_training_load_sample_count
                    ),
                    "by_category": {
                        cat: {
                            "activity_count": entry.activity_count,
                            "distance_m": entry.distance_m,
                            "duration_s": entry.duration_s,
                            "elevation_gain_m": entry.elevation_gain_m,
                            "training_load": entry.training_load,
                            "training_load_sample_count": entry.training_load_sample_count,
                        }
                        for cat, entry in volume.days_7.by_category.items()
                    },
                },
                "days_28": {
                    "all_activity_count": volume.days_28.all_activity_count,
                    "all_training_load": volume.days_28.all_training_load,
                    "all_training_load_sample_count": (
                        volume.days_28.all_training_load_sample_count
                    ),
                    "by_category": {
                        cat: {
                            "activity_count": entry.activity_count,
                            "distance_m": entry.distance_m,
                            "duration_s": entry.duration_s,
                            "elevation_gain_m": entry.elevation_gain_m,
                            "training_load": entry.training_load,
                            "training_load_sample_count": entry.training_load_sample_count,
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
        """Return recovery measurements, baselines, deviations, method."""
        if target_date is None:
            day: date | None = None
        else:
            day = _parse_iso_date_param(target_date, "date")
        try:
            result = await query_service.recovery_status(day=day)
        except (ConfigurationError, NotFoundError, SourcePayloadError) as exc:
            raise _server_error(str(exc)) from exc
        return {
            "schema_version": result.schema_version,
            "method": result.method,
            "insufficient_data": result.insufficient_data,
            "sample_count": result.sample_count,
            "hrv_latest": result.hrv_latest,
            "hrv_baseline_mean": result.hrv_baseline_mean,
            "hrv_deviation": result.hrv_deviation,
            "hrv_sample_count": result.hrv_sample_count,
            "resting_hr_latest": result.resting_hr_latest,
            "resting_hr_baseline_mean": result.resting_hr_baseline_mean,
            "resting_hr_deviation": result.resting_hr_deviation,
            "resting_hr_sample_count": result.resting_hr_sample_count,
            "sleep_latest": result.sleep_latest,
            "sleep_baseline_mean": result.sleep_baseline_mean,
            "sleep_deviation": result.sleep_deviation,
            "sleep_sample_count": result.sleep_sample_count,
        }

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
            schema_version="1.0",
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
    ) -> dict[str, object]:
        """Replace a plan's nested structure. Missing plan or soft-deleted goal → error."""
        try:
            plan_weeks = _coerce_plan_weeks(weeks)
        except (KeyError, ValueError, NotFoundError) as exc:
            raise _server_error(str(exc)) from exc
        try:
            result = await planning_service.update_training_plan(
                plan_id,
                title=title,
                description=description,
                weeks=plan_weeks,
                goal_ids=goal_ids,
            )
        except (ValueError, NotFoundError) as exc:
            raise _server_error(str(exc)) from exc
        return _serialize_plan(result)

    @mcp.tool
    async def delete_training_plan(plan_id: int) -> dict[str, object]:
        """Hard-delete a training plan. Returns ``{"id": X, "deleted": True}``."""
        try:
            await planning_service.delete_training_plan(plan_id)
        except (ValueError, NotFoundError) as exc:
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


def create_server(
    query_service: QueryService,
    planning_service: _PlanningServiceLike | None = None,
) -> PacebaseServer:
    """Create and configure the FastMCP server.

    Registers the fifteen read tools. When ``planning_service`` is
    provided, additionally registers the legacy planning, versioned typed-goal
    and athlete-state tools. Each tool
    validates inputs and delegates once to its service. Tool errors
    translate domain validation/not-found into clear messages
    without database or traceback details.
    """
    mcp = FastMCP("pacebase")
    _register_query_tools(mcp, query_service)
    if planning_service is not None:
        _register_planning_tools(mcp, planning_service)
    return PacebaseServer(mcp)
