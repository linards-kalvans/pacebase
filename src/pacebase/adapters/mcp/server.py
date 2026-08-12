"""FastMCP adapter — register the five MVP read tools over stdio."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date

from fastmcp import FastMCP
from mcp.types import Tool as MCPTool

from pacebase.application.query_service import QueryService
from pacebase.domain.errors import ConfigurationError, NotFoundError, SourcePayloadError

EXPECTED_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "get_recent_activities",
        "get_activity",
        "get_daily_wellness",
        "get_training_summary",
        "get_recovery_status",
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

    Registers exactly the five MVP read tools. Each tool validates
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

    return PacebaseServer(mcp)
