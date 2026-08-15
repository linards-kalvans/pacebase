"""FastMCP adapter — register the eight MVP read tools over stdio."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date

from fastmcp import FastMCP
from mcp.types import Tool as MCPTool

from pacebase.analytics.recovery import RecoveryResult
from pacebase.analytics.trail_readiness import (
    ComparableActivity,
    LoadWindow,
    SessionLoadContextResult,
    TrailRaceReadinessResult,
    TrainingContext,
)
from pacebase.application.query_service import QueryService
from pacebase.domain.errors import ConfigurationError, NotFoundError, SourcePayloadError

EXPECTED_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "get_recent_activities",
        "get_activity",
        "get_daily_wellness",
        "get_training_summary",
        "get_recovery_status",
        "get_trail_race_readiness",
        "get_training_readiness",
        "assess_session_load",
    }
)


def _server_error(message: str) -> Exception:
    """Translate a domain error into an MCP tool error."""
    return RuntimeError(message)


def _parse_iso_date_param(value: str, field: str) -> date:
    """Parse an ISO-8601 ``YYYY-MM-DD`` date from a tool argument."""
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise _server_error(f"invalid {field}: {exc}") from exc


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


def _serialize_comparable_activity(c: ComparableActivity) -> dict[str, object]:
    """Serialize one comparable activity."""
    return {
        "date": c.date.isoformat() if c.date else None,
        "distance_m": c.distance_m,
        "duration_s": c.duration_s,
        "elevation_gain_m": c.elevation_gain_m,
    }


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


def create_server(query_service: QueryService) -> PacebaseServer:
    """Create and configure the FastMCP server.

    Registers exactly the eight MVP read tools. Each tool validates
    inputs and delegates once to ``QueryService``. Tool errors
    translate domain validation/not-found into clear messages
    without database or traceback details.
    """
    mcp = FastMCP("pacebase")

    @mcp.tool
    async def get_recent_activities(days: int, sport: str | None = None) -> dict[str, object]:
        """Return recent activities within the last ``days`` days.

        ``days`` must be between 1 and 3650. ``sport`` filters by
        activity type (e.g. ``"run"``); omit for all sports.
        """
        try:
            result = await query_service.recent_activities(days=days, sport=sport)
        except ValueError as exc:
            raise _server_error(str(exc)) from exc
        return {
            "schema_version": result.schema_version,
            "period_days": result.period_days,
            "sport": result.sport,
            "activities": [
                {
                    "id": a.id,
                    "source": a.source,
                    "external_id": a.external_id,
                    "activity_type": a.activity_type,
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

        Set ``include_streams=True`` to include retained HR/pace
        samples (runs only). Raises an error when the activity
        does not exist.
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
        """Return 7-day and 28-day training volume for the period."""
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
                    "count": volume.days_7.count,
                    "distance_m": volume.days_7.distance_m,
                    "duration_s": volume.days_7.duration_s,
                },
                "days_28": {
                    "count": volume.days_28.count,
                    "distance_m": volume.days_28.distance_m,
                    "duration_s": volume.days_28.duration_s,
                },
            },
        }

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
    async def get_trail_race_readiness(
        race_date: str, distance_m: float, elevation_gain_m: float
    ) -> dict[str, object]:
        """Return deterministic evidence and training context for an upcoming trail race.

        Surfaces score components, probability band, and athlete-local
        training context derived from a 90-day non-calibrated heuristic.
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
        return {
            "schema_version": result.schema_version,
            "method": result.method,
            "suitability": result.suitability,
            "confidence": result.confidence,
            "evidence_score": result.evidence_score,
            "probability_lower_percent": result.probability_lower_percent,
            "probability_upper_percent": result.probability_upper_percent,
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

    return PacebaseServer(mcp)
