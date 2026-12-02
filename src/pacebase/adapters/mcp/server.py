"""FastMCP adapter — register read tools and optional planning tools over stdio.

With ``planning_service=None`` the factory registers exactly the eight
original MVP read tools. When a planning service is provided, the
factory additionally registers the 15 planning tools (5 goals +
5 plans + 5 feelings) and the combined server exposes 23 tools.

Tool errors translate domain validation and not-found into a clear
``RuntimeError`` message — never database or traceback details.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime
from typing import Any, Protocol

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
from pacebase.domain.entities import (
    Goal,
    PlanTarget,
    PlanWeek,
    SubjectiveFeeling,
    TrainingPlan,
)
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
    }
)

GOAL_SCHEMA_VERSION = "1.0"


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
        target_date: date,
        distance_m: float | None,
        ascent_m: float | None,
        status: str,
        gpx_xml: str | None,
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
        limit: int = 50,
        offset: int = 0,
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
        energy: int,
        sleep_quality: int,
        soreness: int,
        stress: int,
        motivation: int,
        note: str | None,
        timestamp: datetime | None = None,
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


def _serialize_feeling(result: Any) -> dict[str, object]:
    if isinstance(result, SubjectiveFeeling):
        return {
            "schema_version": GOAL_SCHEMA_VERSION,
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
    payload.setdefault("schema_version", GOAL_SCHEMA_VERSION)
    return payload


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
    """Register the original eight MVP read tools."""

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
        """Return 7-day and 28-day category-aggregate training volume.

        ``activity_type`` is the raw provider value; ``category`` is the
        derived sport category. Each window exposes a category breakdown
        with per-category counts and metric aggregates. Numeric metrics
        sum only reported values; aggregates without any contributing
        sample report ``null`` (never ``0``).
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


def _register_planning_tools(mcp: FastMCP, planning_service: _PlanningServiceLike) -> None:
    """Register the 15 planning tools over a planning service."""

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


def create_server(
    query_service: QueryService,
    planning_service: _PlanningServiceLike | None = None,
) -> PacebaseServer:
    """Create and configure the FastMCP server.

    Registers the eight MVP read tools. When ``planning_service`` is
    provided, additionally registers the 15 planning tools. Each tool
    validates inputs and delegates once to its service. Tool errors
    translate domain validation/not-found into clear messages
    without database or traceback details.
    """
    mcp = FastMCP("pacebase")
    _register_query_tools(mcp, query_service)
    if planning_service is not None:
        _register_planning_tools(mcp, planning_service)
    return PacebaseServer(mcp)
