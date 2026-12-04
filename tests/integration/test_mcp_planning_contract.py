"""MCP contract tests for the planning and durable-athlete-state tools.

Architecture: all tools are registered in the existing
``adapters/mcp/server.py`` via ``create_server(query_service, planning_service)``.
Combined server exposes 58 tools (8 original reads + 7 additive reads +
15 legacy planning tools + 5 versioned typed-goal tools + 6
durable-athlete-state tools + 2 versioned partial-feedback tools + 2
audited correction tools).

Uses a purpose-built fake PlanningService (no production service imports)
so the test file collects even when the service module is missing (red phase).

Approved model:
- Goal: event (identity, e.g. 'UTMB'), target_date, distance_m, ascent_m,
  status, optional gpx_xml. Soft delete hides from list.
- TrainingPlan: title, optional description, weeks, goal_ids. Hard delete.
- SubjectiveFeeling: timestamp, scores 1..5, optional note. Hard delete.

Covers:
- Combined 56 tool names (8 original + 7 additive + 15 legacy planning + 5 typed goals + 6 profile + 2 partial feedback)
- Each planning/profile tool exposes both inputSchema and outputSchema
- Behavior-level success invocations for all 15 tools (create/update/delete/get/list)
- Delete responses are exactly ``{"id": X, "deleted": True}``
- List responses are exactly ``{"schema_version": "1.0", goals|plans|feelings: [...]}``
- Raw GPX XML never returned; route geometry only via get_goal(include_route=True)
- schema_version "1.0" on all successful objects
- Invalid GPX, invalid scores, not-found → RuntimeError
- Bounded pagination: limit range 1..100; limit=0 and limit=101 → RuntimeError
- list_goals hides soft-deleted goals
- List input schemas: goals requires status/limit/offset; plans requires limit/offset;
  feelings requires start/end/limit/offset
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, date, datetime
from typing import Any

import pytest

from pacebase.adapters.mcp.server import create_server  # type: ignore[import-not-found]
from pacebase.application.query_service import QueryService  # type: ignore[import-untyped]
from pacebase.domain.entities import (  # type: ignore[import-untyped]
    Activity,
    ActivityStream,
    DailyWellness,
)

# ---------------------------------------------------------------------------
# Fake QueryService reader (minimal, for combined server)
# ---------------------------------------------------------------------------


class _FakeReader:
    """Minimal fake reader fulfilling QueryService _Reader protocol."""

    def __init__(self) -> None:
        self._activities: list[Activity] = []
        self._wellness: list[DailyWellness] = []

    async def list_recent(self, since: datetime, sport: str | None = None) -> Sequence[Activity]:
        return self._activities

    async def list_range(self, start: datetime, end: datetime) -> Sequence[Activity]:
        return self._activities

    async def get_activity_by_id(self, activity_id: int) -> Activity | None:
        return None

    async def get_streams(self, activity_id: int) -> list[ActivityStream]:
        return []

    async def list_wellness_range(self, start: date, end: date) -> Sequence[DailyWellness]:
        return self._wellness

    async def list_wellness_recent(self, since: date) -> Sequence[DailyWellness]:
        return self._wellness


# ---------------------------------------------------------------------------
# Fake PlanningService
# ---------------------------------------------------------------------------


class FakePlanningService:
    """Purpose-built fake PlanningService for MCP contract tests.

    Mirrors the expected PlanningService method surface exactly.
    Approved fields: Goal.event (identity), TrainingPlan.title, hard deletes.
    List responses return ``{"schema_version": "1.0", goals|plans|feelings: [...]}``.
    Delete responses return ``{"id": X, "deleted": True}``.
    """

    def __init__(self) -> None:
        self._goals: dict[int, dict[str, Any]] = {}
        self._plans: dict[int, dict[str, Any]] = {}
        self._feelings: dict[int, dict[str, Any]] = {}
        self._next_id = 1

    def _new_id(self) -> int:
        nid = self._next_id
        self._next_id += 1
        return nid

    # -- Goals --
    async def create_goal(
        self,
        *,
        event: str,
        target_date: date,
        distance_m: float | None,
        ascent_m: float | None,
        status: str,
        gpx_xml: str | None,
    ) -> dict[str, Any]:
        if gpx_xml is not None and "MALFORMED" in gpx_xml:
            raise ValueError("invalid GPX")
        goal_id = self._new_id()
        parsed_distance_m = 42195.0 if gpx_xml else distance_m
        parsed_ascent_m = 450.0 if gpx_xml else ascent_m
        goal = {
            "id": goal_id,
            "event": event,
            "target_date": target_date.isoformat(),
            "distance_m": parsed_distance_m,
            "ascent_m": parsed_ascent_m,
            "status": status,
            "deleted_at": None,
            "schema_version": "1.0",
        }
        self._goals[goal_id] = goal
        return goal

    async def update_goal(self, goal_id: int, **fields: Any) -> dict[str, Any]:
        if goal_id not in self._goals:
            raise ValueError(f"goal {goal_id} not found")
        self._goals[goal_id].update(fields)
        return self._goals[goal_id]

    async def delete_goal(self, goal_id: int) -> dict[str, Any]:
        if goal_id not in self._goals:
            raise ValueError(f"goal {goal_id} not found")
        self._goals[goal_id]["deleted_at"] = datetime.now(UTC).isoformat()
        return {"id": goal_id, "deleted": True}

    async def get_goal(self, goal_id: int, *, include_route: bool = False) -> dict[str, Any]:
        if goal_id not in self._goals:
            raise ValueError(f"goal {goal_id} not found")
        result = dict(self._goals[goal_id])
        if include_route:
            result["gpx_route_geojson"] = {
                "type": "LineString",
                "coordinates": [[11.0, 47.0, 600.0]],
            }
        return result

    async def list_goals(
        self, *, status: str | None = None, limit: int = 50, offset: int = 0
    ) -> dict[str, Any]:
        if not (1 <= limit <= 100):
            raise ValueError(f"limit must be 1..100, got {limit}")
        items = [g for g in self._goals.values() if g.get("deleted_at") is None]
        if status is not None:
            items = [g for g in items if g["status"] == status]
        return {"schema_version": "1.0", "goals": items[offset : offset + limit]}

    # -- Plans --
    async def create_training_plan(
        self,
        *,
        title: str,
        description: str | None,
        weeks: list[dict[str, Any]],
        goal_ids: Sequence[int],
    ) -> dict[str, Any]:
        for gid in goal_ids:
            if gid not in self._goals:
                raise ValueError(f"goal {gid} not found")
        plan_id = self._new_id()
        plan = {
            "id": plan_id,
            "title": title,
            "description": description,
            "weeks": weeks,
            "goal_ids": list(goal_ids),
            "schema_version": "1.0",
        }
        self._plans[plan_id] = plan
        return plan

    async def update_training_plan(
        self,
        plan_id: int,
        *,
        title: str,
        description: str | None,
        weeks: list[dict[str, Any]],
        goal_ids: Sequence[int],
    ) -> dict[str, Any]:
        if plan_id not in self._plans:
            raise ValueError(f"plan {plan_id} not found")
        self._plans[plan_id].update(
            {
                "title": title,
                "description": description,
                "weeks": weeks,
                "goal_ids": list(goal_ids),
            }
        )
        return self._plans[plan_id]

    async def delete_training_plan(self, plan_id: int) -> dict[str, Any]:
        if plan_id not in self._plans:
            raise ValueError(f"plan {plan_id} not found")
        del self._plans[plan_id]
        return {"id": plan_id, "deleted": True}

    async def get_training_plan(self, plan_id: int) -> dict[str, Any]:
        if plan_id not in self._plans:
            raise ValueError(f"plan {plan_id} not found")
        return self._plans[plan_id]

    async def list_training_plans(self, *, limit: int = 50, offset: int = 0) -> dict[str, Any]:
        if not (1 <= limit <= 100):
            raise ValueError(f"limit must be 1..100, got {limit}")
        items = list(self._plans.values())
        return {"schema_version": "1.0", "plans": items[offset : offset + limit]}

    # -- Feelings --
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
    ) -> dict[str, Any]:
        for name, value in [
            ("energy", energy),
            ("sleep_quality", sleep_quality),
            ("soreness", soreness),
            ("stress", stress),
            ("motivation", motivation),
        ]:
            if not (1 <= value <= 5):
                raise ValueError(f"{name} must be 1..5")
        feeling_id = self._new_id()
        ts = timestamp or datetime.now(UTC)
        feeling = {
            "id": feeling_id,
            "timestamp": ts.isoformat(),
            "energy": energy,
            "sleep_quality": sleep_quality,
            "soreness": soreness,
            "stress": stress,
            "motivation": motivation,
            "note": note,
            "schema_version": "1.0",
        }
        self._feelings[feeling_id] = feeling
        return feeling

    async def update_subjective_feeling(self, feeling_id: int, **fields: Any) -> dict[str, Any]:
        if feeling_id not in self._feelings:
            raise ValueError(f"feeling {feeling_id} not found")
        self._feelings[feeling_id].update(fields)
        return self._feelings[feeling_id]

    async def delete_subjective_feeling(self, feeling_id: int) -> dict[str, Any]:
        if feeling_id not in self._feelings:
            raise ValueError(f"feeling {feeling_id} not found")
        del self._feelings[feeling_id]
        return {"id": feeling_id, "deleted": True}

    async def get_subjective_feeling(self, feeling_id: int) -> dict[str, Any]:
        if feeling_id not in self._feelings:
            raise ValueError(f"feeling {feeling_id} not found")
        return self._feelings[feeling_id]

    async def list_subjective_feelings(
        self,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        if not (1 <= limit <= 100):
            raise ValueError(f"limit must be 1..100, got {limit}")
        items = list(self._feelings.values())
        if start is not None:
            items = [f for f in items if datetime.fromisoformat(f["timestamp"]) >= start]
        if end is not None:
            items = [f for f in items if datetime.fromisoformat(f["timestamp"]) <= end]
        return {"schema_version": "1.0", "feelings": items[offset : offset + limit]}


class _RouteLeakingFakeService:
    """Fake service whose goal result carries a ``route`` dict with ``raw_xml``.

    Exercises the serializer's defensive boundary: the MCP response must
    never expose raw GPX, whether directly via ``gpx_xml`` or indirectly
    through a nested ``route`` key that still holds ``raw_xml``.
    """

    async def get_goal(self, goal_id: int, *, include_route: bool = False) -> dict[str, Any]:
        return {
            "id": 1,
            "event": "Trail",
            "target_date": "2027-08-01",
            "distance_m": 42195.0,
            "ascent_m": 450.0,
            "status": "active",
            "deleted_at": None,
            "gpx_xml": "<gpx>RAW-SECRET</gpx>",
            "route": {
                "raw_xml": "<gpx>RAW-SECRET</gpx>",
                "distance_m": 42195.0,
                "ascent_m": 450.0,
                "route_geojson": {"type": "LineString", "coordinates": [[11.0, 47.0, 600.0]]},
            },
        }


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------


ORIGINAL_EIGHT = {
    "get_recent_activities",
    "get_activity",
    "get_daily_wellness",
    "get_training_summary",
    "get_recovery_status",
    "get_trail_race_readiness",
    "get_training_readiness",
    "assess_session_load",
}

NEW_FIFTEEN = {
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

NEW_QUALITY_THREE = {
    "get_recovery_quality",
    "get_data_quality",
    "get_trail_race_evidence",
}

NEW_HISTORY_FOUR = {
    "get_period_training_summary",
    "get_rolling_training_summary",
    "get_training_history",
    "get_athlete_summary",
}

NEW_GOAL_V2_FIVE = {
    "create_goal_v2",
    "update_goal_v2",
    "get_goal_v2",
    "list_goals_v2",
    "get_goal_progress",
}

NEW_COACHING_SIX = {
    "get_athlete_profile",
    "update_athlete_profile",
    "set_training_constraint",
    "list_training_constraints",
    "update_training_constraint",
    "archive_training_constraint",
}

NEW_PARTIAL_FEEDBACK_TWO = {
    "record_subjective_feeling_v2",
    "update_subjective_feeling_v2",
}

NEW_PLAN_V2_NINE = {
    "create_training_plan_v2",
    "get_training_plan_v2",
    "list_training_plans_v2",
    "update_training_plan_v2",
    "activate_training_plan",
    "archive_training_plan",
    "complete_training_plan",
    "get_active_training_plan",
    "get_planned_workouts",
}

NEW_PLAN_REVISION_FOUR = {
    "validate_plan_revision",
    "revise_training_plan",
    "list_plan_revisions",
    "get_plan_revision",
}

NEW_COMPLETED_CORRECTION_ONE = {
    "correct_completed_plan_workout",
}

NEW_ARCHIVED_CORRECTION_ONE = {
    "correct_archived_plan_workout",
}

COMBINED_58 = (
    ORIGINAL_EIGHT
    | NEW_FIFTEEN
    | NEW_QUALITY_THREE
    | NEW_HISTORY_FOUR
    | NEW_GOAL_V2_FIVE
    | NEW_COACHING_SIX
    | NEW_PARTIAL_FEEDBACK_TWO
    | NEW_PLAN_V2_NINE
    | NEW_PLAN_REVISION_FOUR
    | NEW_COMPLETED_CORRECTION_ONE
    | NEW_ARCHIVED_CORRECTION_ONE
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_server() -> Any:
    reader = _FakeReader()
    query_service = QueryService(repository=reader, tz=UTC)
    planning_service = FakePlanningService()
    return create_server(query_service, planning_service)


async def _get_tool_by_name(server: Any, tool_name: str) -> Any | None:
    tools = await server.list_tools()
    for t in tools:
        if t.name == tool_name:
            return t
    return None


async def _get_function_tool(server: Any, tool_name: str) -> Any:
    tools = await server._inner.list_tools()
    for t in tools:
        if t.name == tool_name:
            return t
    raise AssertionError(f"Tool '{tool_name}' not registered")


async def _invoke_tool(server: Any, tool_name: str, **kwargs: Any) -> dict[str, Any]:
    tool = await _get_function_tool(server, tool_name)
    result = await tool.run(kwargs)
    assert result.structured_content is not None
    return result.structured_content


# ---------------------------------------------------------------------------
# Combined 36-tool registration
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_combined_server_registers_all_58_tools() -> None:
    """Combined server registers all 58 current tools."""
    server = _make_server()
    tools = await server.list_tools()
    names = {t.name for t in tools}
    assert names == COMBINED_58, f"Expected {sorted(COMBINED_58)}, got {sorted(names)}"


@pytest.mark.asyncio
async def test_each_new_tool_has_input_and_output_schema() -> None:
    """Each planning and profile tool must expose input and output schemas."""
    server = _make_server()
    tools = await server.list_tools()
    by_name = {t.name: t for t in tools}
    for name in (
        NEW_FIFTEEN
        | NEW_GOAL_V2_FIVE
        | NEW_COACHING_SIX
        | NEW_PARTIAL_FEEDBACK_TWO
        | NEW_PLAN_V2_NINE
        | NEW_PLAN_REVISION_FOUR
        | NEW_COMPLETED_CORRECTION_ONE
        | NEW_ARCHIVED_CORRECTION_ONE
    ):
        tool = by_name.get(name)
        assert tool is not None, f"Tool {name} missing"
        assert tool.inputSchema is not None, f"Tool {name} has no inputSchema"
        assert tool.outputSchema is not None, f"Tool {name} has no outputSchema"


# ---------------------------------------------------------------------------
# Goal — create / update / delete / get / list
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_goal_success_and_schema_version() -> None:
    """create_goal returns dict with schema_version '1.0'."""
    server = _make_server()
    result = await _invoke_tool(
        server,
        "create_goal",
        event="UTMB",
        target_date="2027-08-01",
        distance_m=170000.0,
        ascent_m=10000.0,
        status="active",
    )
    assert result["schema_version"] == "1.0"
    assert result["id"] == 1
    assert result["event"] == "UTMB"


@pytest.mark.asyncio
async def test_create_goal_with_gpx_overrides_caller_values() -> None:
    """GPX parsed values override caller-supplied distance/ascent."""
    server = _make_server()
    result = await _invoke_tool(
        server,
        "create_goal",
        event="Trail",
        target_date="2027-08-01",
        distance_m=40000.0,
        ascent_m=200.0,
        status="active",
        gpx_xml="<gpx>valid</gpx>",
    )
    assert result["distance_m"] == 42195.0
    assert result["ascent_m"] == 450.0


@pytest.mark.asyncio
async def test_create_goal_raw_gpx_and_route_never_returned() -> None:
    """Create response is compact summary: no raw gpx_xml, no gpx_route_geojson.

    Route geometry is only available via get_goal(include_route=True).
    """
    server = _make_server()
    result = await _invoke_tool(
        server,
        "create_goal",
        event="Trail",
        target_date="2027-08-01",
        distance_m=40000.0,
        ascent_m=200.0,
        status="active",
        gpx_xml="<gpx>valid</gpx>",
    )
    assert "gpx_xml" not in result
    assert "gpx_route_geojson" not in result


@pytest.mark.asyncio
async def test_update_goal_success() -> None:
    """update_goal modifies fields and returns schema_version."""
    server = _make_server()
    created = await _invoke_tool(
        server,
        "create_goal",
        event="UTMB",
        target_date="2027-08-01",
        distance_m=170000.0,
        ascent_m=10000.0,
        status="active",
    )
    result = await _invoke_tool(
        server,
        "update_goal",
        goal_id=created["id"],
        status="completed",
    )
    assert result["status"] == "completed"
    assert result["schema_version"] == "1.0"


@pytest.mark.asyncio
async def test_delete_goal_success_exact_shape() -> None:
    """delete_goal returns exactly {"id": X, "deleted": True}."""
    server = _make_server()
    created = await _invoke_tool(
        server,
        "create_goal",
        event="UTMB",
        target_date="2027-08-01",
        distance_m=170000.0,
        ascent_m=10000.0,
        status="active",
    )
    result = await _invoke_tool(server, "delete_goal", goal_id=created["id"])
    assert result == {"id": created["id"], "deleted": True}


@pytest.mark.asyncio
async def test_get_goal_route_opt_in_and_raw_gpx_never_returned() -> None:
    """get_goal returns GeoJSON route only when include_route=True; raw GPX never returned."""
    server = _make_server()
    created = await _invoke_tool(
        server,
        "create_goal",
        event="Trail",
        target_date="2027-08-01",
        distance_m=40000.0,
        ascent_m=200.0,
        status="active",
        gpx_xml="<gpx>valid</gpx>",
    )
    goal_id = created["id"]

    # Default: no route
    default = await _invoke_tool(server, "get_goal", goal_id=goal_id)
    assert "gpx_xml" not in default
    assert "gpx_route_geojson" not in default

    # Opt-in: route included
    with_route = await _invoke_tool(server, "get_goal", goal_id=goal_id, include_route=True)
    assert "gpx_xml" not in with_route
    assert with_route["gpx_route_geojson"] == {
        "type": "LineString",
        "coordinates": [[11.0, 47.0, 600.0]],
    }


@pytest.mark.asyncio
async def test_get_goal_route_key_with_raw_xml_never_returned() -> None:
    """A goal result carrying a ``route`` dict with ``raw_xml`` must not leak it.

    The serializer must strip the nested ``route`` key the same way it strips
    ``gpx_xml`` — raw GPX must never reach the MCP response, directly or
    indirectly through a ``route`` object/dict.
    """
    reader = _FakeReader()
    query_service = QueryService(repository=reader, tz=UTC)
    server = create_server(query_service, _RouteLeakingFakeService())

    result = await _invoke_tool(server, "get_goal", goal_id=1)

    assert "route" not in result
    assert "gpx_xml" not in result
    assert "RAW-SECRET" not in str(result)


@pytest.mark.asyncio
async def test_list_goals_success_exact_shape() -> None:
    """list_goals returns exactly {"schema_version": "1.0", "goals": [...]}."""
    server = _make_server()
    await _invoke_tool(
        server,
        "create_goal",
        event="UTMB",
        target_date="2027-08-01",
        distance_m=170000.0,
        ascent_m=10000.0,
        status="active",
    )
    result = await _invoke_tool(server, "list_goals", status="active", limit=10, offset=0)
    assert result == {
        "schema_version": "1.0",
        "goals": [
            {
                "id": 1,
                "event": "UTMB",
                "target_date": "2027-08-01",
                "distance_m": 170000.0,
                "ascent_m": 10000.0,
                "status": "active",
                "deleted_at": None,
                "schema_version": "1.0",
            }
        ],
    }


@pytest.mark.asyncio
async def test_list_goals_hides_soft_deleted_goals() -> None:
    """list_goals hides soft-deleted goals from standard listing."""
    server = _make_server()
    created = await _invoke_tool(
        server,
        "create_goal",
        event="UTMB",
        target_date="2027-08-01",
        distance_m=170000.0,
        ascent_m=10000.0,
        status="active",
    )
    await _invoke_tool(server, "delete_goal", goal_id=created["id"])

    result = await _invoke_tool(server, "list_goals", status="active", limit=10, offset=0)
    assert result["schema_version"] == "1.0"
    assert result["goals"] == []


# ---------------------------------------------------------------------------
# Plan — create / update / delete / get / list
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_training_plan_with_nested_weeks_targets() -> None:
    """create_training_plan accepts nested weeks/targets and multiple goal_ids."""
    server = _make_server()
    goal_a = await _invoke_tool(
        server,
        "create_goal",
        event="Zegama",
        target_date="2027-01-01",
        distance_m=10000.0,
        ascent_m=100.0,
        status="active",
    )
    goal_b = await _invoke_tool(
        server,
        "create_goal",
        event="UTMB",
        target_date="2027-08-01",
        distance_m=170000.0,
        ascent_m=10000.0,
        status="active",
    )

    weeks = [
        {
            "week_start": "2026-08-10",
            "outline": "Base week",
            "targets": [
                {
                    "kind": "long_run",
                    "distance_m": 25000.0,
                    "duration_s": None,
                    "ascent_m": 300.0,
                    "description": None,
                },
                {
                    "kind": "speed",
                    "distance_m": 5000.0,
                    "duration_s": 1200,
                    "ascent_m": None,
                    "description": None,
                },
            ],
        },
        {
            "week_start": "2026-08-17",
            "outline": "Build week",
            "targets": [
                {
                    "kind": "strength",
                    "distance_m": None,
                    "duration_s": 1800,
                    "ascent_m": 500.0,
                    "description": None,
                },
            ],
        },
    ]
    result = await _invoke_tool(
        server,
        "create_training_plan",
        title="UTMB plan",
        description="90-day build",
        weeks=weeks,
        goal_ids=[goal_a["id"], goal_b["id"]],
    )
    assert result["schema_version"] == "1.0"
    assert result["title"] == "UTMB plan"
    assert len(result["weeks"]) == 2
    assert len(result["goal_ids"]) == 2


@pytest.mark.asyncio
async def test_update_training_plan_success() -> None:
    """update_training_plan replaces nested structure."""
    server = _make_server()
    created = await _invoke_tool(
        server,
        "create_training_plan",
        title="Original",
        description=None,
        weeks=[],
        goal_ids=[],
    )
    result = await _invoke_tool(
        server,
        "update_training_plan",
        plan_id=created["id"],
        title="Revised",
        description="Updated",
        weeks=[{"week_start": "2026-08-10", "outline": None, "targets": []}],
        goal_ids=[],
    )
    assert result["title"] == "Revised"
    assert result["description"] == "Updated"


@pytest.mark.asyncio
async def test_delete_training_plan_success_exact_shape() -> None:
    """delete_training_plan returns exactly {"id": X, "deleted": True}."""
    server = _make_server()
    created = await _invoke_tool(
        server,
        "create_training_plan",
        title="Plan",
        description=None,
        weeks=[],
        goal_ids=[],
    )
    result = await _invoke_tool(server, "delete_training_plan", plan_id=created["id"])
    assert result == {"id": created["id"], "deleted": True}


@pytest.mark.asyncio
async def test_get_training_plan_success() -> None:
    """get_training_plan returns the plan."""
    server = _make_server()
    created = await _invoke_tool(
        server,
        "create_training_plan",
        title="Plan",
        description=None,
        weeks=[],
        goal_ids=[],
    )
    result = await _invoke_tool(server, "get_training_plan", plan_id=created["id"])
    assert result["title"] == "Plan"
    assert result["schema_version"] == "1.0"


@pytest.mark.asyncio
async def test_list_training_plans_success_exact_shape() -> None:
    """list_training_plans returns exactly {"schema_version": "1.0", "plans": [...]}."""
    server = _make_server()
    await _invoke_tool(
        server,
        "create_training_plan",
        title="Plan",
        description=None,
        weeks=[],
        goal_ids=[],
    )
    result = await _invoke_tool(server, "list_training_plans", limit=10, offset=0)
    assert result["schema_version"] == "1.0"
    assert "plans" in result
    assert isinstance(result["plans"], list)
    assert len(result["plans"]) == 1


# ---------------------------------------------------------------------------
# Feeling — create / update / delete / get / list
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_record_subjective_feeling_timestamp_omission() -> None:
    """Omitted timestamp uses athlete configured IANA timezone now."""
    server = _make_server()
    result = await _invoke_tool(
        server,
        "record_subjective_feeling",
        energy=3,
        sleep_quality=4,
        soreness=2,
        stress=3,
        motivation=4,
    )
    assert result["schema_version"] == "1.0"
    assert result["timestamp"] is not None


@pytest.mark.asyncio
async def test_update_subjective_feeling_success() -> None:
    """update_subjective_feeling modifies fields."""
    server = _make_server()
    created = await _invoke_tool(
        server,
        "record_subjective_feeling",
        energy=3,
        sleep_quality=4,
        soreness=2,
        stress=3,
        motivation=4,
    )
    result = await _invoke_tool(
        server,
        "update_subjective_feeling",
        feeling_id=created["id"],
        energy=5,
    )
    assert result["energy"] == 5


@pytest.mark.asyncio
async def test_delete_subjective_feeling_success_exact_shape() -> None:
    """delete_subjective_feeling returns exactly {"id": X, "deleted": True}."""
    server = _make_server()
    created = await _invoke_tool(
        server,
        "record_subjective_feeling",
        energy=3,
        sleep_quality=4,
        soreness=2,
        stress=3,
        motivation=4,
    )
    result = await _invoke_tool(server, "delete_subjective_feeling", feeling_id=created["id"])
    assert result == {"id": created["id"], "deleted": True}


@pytest.mark.asyncio
async def test_get_subjective_feeling_success() -> None:
    """get_subjective_feeling returns the feeling."""
    server = _make_server()
    created = await _invoke_tool(
        server,
        "record_subjective_feeling",
        energy=3,
        sleep_quality=4,
        soreness=2,
        stress=3,
        motivation=4,
    )
    result = await _invoke_tool(server, "get_subjective_feeling", feeling_id=created["id"])
    assert result["energy"] == 3
    assert result["schema_version"] == "1.0"


@pytest.mark.asyncio
async def test_list_subjective_feelings_success_exact_shape() -> None:
    """list_subjective_feelings returns exactly {"schema_version": "1.0", "feelings": [...]}."""
    server = _make_server()
    await _invoke_tool(
        server,
        "record_subjective_feeling",
        energy=3,
        sleep_quality=4,
        soreness=2,
        stress=3,
        motivation=4,
    )
    result = await _invoke_tool(
        server,
        "list_subjective_feelings",
        start="2026-01-01T00:00:00+00:00",
        end="2027-12-31T23:59:59+00:00",
        limit=10,
        offset=0,
    )
    assert result["schema_version"] == "1.0"
    assert "feelings" in result
    assert isinstance(result["feelings"], list)
    assert len(result["feelings"]) == 1


# ---------------------------------------------------------------------------
# Error paths — invalid GPX, invalid score, not-found → RuntimeError
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_goal_invalid_gpx_becomes_runtime_error() -> None:
    """Invalid GPX surfaces as RuntimeError."""
    server = _make_server()
    tool = await _get_function_tool(server, "create_goal")
    with pytest.raises(RuntimeError):
        await tool.run(
            {
                "event": "Bad",
                "target_date": "2027-08-01",
                "distance_m": 10000.0,
                "ascent_m": 100.0,
                "status": "active",
                "gpx_xml": "MALFORMED",
            }
        )


@pytest.mark.asyncio
async def test_record_subjective_feeling_invalid_score_becomes_runtime_error() -> None:
    """Out-of-range score surfaces as RuntimeError."""
    server = _make_server()
    tool = await _get_function_tool(server, "record_subjective_feeling")
    with pytest.raises(RuntimeError):
        await tool.run(
            {
                "energy": 6,
                "sleep_quality": 3,
                "soreness": 2,
                "stress": 3,
                "motivation": 4,
            }
        )


@pytest.mark.asyncio
async def test_get_goal_not_found_becomes_runtime_error() -> None:
    """Fetching a missing goal surfaces as RuntimeError."""
    server = _make_server()
    tool = await _get_function_tool(server, "get_goal")
    with pytest.raises(RuntimeError):
        await tool.run({"goal_id": 9999})


@pytest.mark.asyncio
async def test_get_training_plan_not_found_becomes_runtime_error() -> None:
    """Fetching a missing plan surfaces as RuntimeError."""
    server = _make_server()
    tool = await _get_function_tool(server, "get_training_plan")
    with pytest.raises(RuntimeError):
        await tool.run({"plan_id": 9999})


@pytest.mark.asyncio
async def test_get_subjective_feeling_not_found_becomes_runtime_error() -> None:
    """Fetching a missing feeling surfaces as RuntimeError."""
    server = _make_server()
    tool = await _get_function_tool(server, "get_subjective_feeling")
    with pytest.raises(RuntimeError):
        await tool.run({"feeling_id": 9999})


# ---------------------------------------------------------------------------
# Malformed weeks payload — RuntimeError, never raw KeyError/ValueError
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_training_plan_missing_week_start_becomes_runtime_error() -> None:
    """A week mapping missing ``week_start`` surfaces RuntimeError, not KeyError."""
    server = _make_server()
    tool = await _get_function_tool(server, "create_training_plan")
    with pytest.raises(RuntimeError):
        await tool.run(
            {
                "title": "Plan",
                "description": None,
                "weeks": [{"outline": "missing week_start key"}],
                "goal_ids": [],
            }
        )


@pytest.mark.asyncio
async def test_create_training_plan_non_monday_week_start_becomes_runtime_error() -> None:
    """A non-Monday ``week_start`` surfaces RuntimeError, not ValueError."""
    server = _make_server()
    tool = await _get_function_tool(server, "create_training_plan")
    with pytest.raises(RuntimeError):
        await tool.run(
            {
                "title": "Plan",
                "description": None,
                "weeks": [{"week_start": "2026-08-11", "outline": None, "targets": []}],
                "goal_ids": [],
            }
        )


@pytest.mark.asyncio
async def test_create_training_plan_invalid_nested_target_becomes_runtime_error() -> None:
    """An invalid nested target value surfaces RuntimeError, not ValueError."""
    server = _make_server()
    tool = await _get_function_tool(server, "create_training_plan")
    with pytest.raises(RuntimeError):
        await tool.run(
            {
                "title": "Plan",
                "description": None,
                "weeks": [
                    {
                        "week_start": "2026-08-10",
                        "outline": None,
                        "targets": [
                            {
                                "kind": "long_run",
                                "distance_m": -5.0,
                                "duration_s": None,
                                "ascent_m": None,
                                "description": None,
                            }
                        ],
                    }
                ],
                "goal_ids": [],
            }
        )


@pytest.mark.asyncio
async def test_update_training_plan_missing_week_start_becomes_runtime_error() -> None:
    """update_training_plan with a week missing ``week_start`` surfaces RuntimeError."""
    server = _make_server()
    tool = await _get_function_tool(server, "update_training_plan")
    with pytest.raises(RuntimeError):
        await tool.run(
            {
                "plan_id": 1,
                "title": "Plan",
                "description": None,
                "weeks": [{"outline": "missing week_start key"}],
                "goal_ids": [],
            }
        )


@pytest.mark.asyncio
async def test_update_training_plan_non_monday_week_start_becomes_runtime_error() -> None:
    """update_training_plan with a non-Monday ``week_start`` surfaces RuntimeError."""
    server = _make_server()
    tool = await _get_function_tool(server, "update_training_plan")
    with pytest.raises(RuntimeError):
        await tool.run(
            {
                "plan_id": 1,
                "title": "Plan",
                "description": None,
                "weeks": [{"week_start": "2026-08-11", "outline": None, "targets": []}],
                "goal_ids": [],
            }
        )


# ---------------------------------------------------------------------------
# Bounded pagination — limit range 1..100, all three list tools share validation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_goals_limit_zero_becomes_runtime_error() -> None:
    """list_goals limit=0 is out of range 1..100; surfaces as RuntimeError."""
    server = _make_server()
    tool = await _get_function_tool(server, "list_goals")
    with pytest.raises(RuntimeError):
        await tool.run({"status": "active", "limit": 0, "offset": 0})


@pytest.mark.asyncio
async def test_list_goals_limit_101_becomes_runtime_error() -> None:
    """list_goals limit=101 is out of range 1..100; surfaces as RuntimeError."""
    server = _make_server()
    tool = await _get_function_tool(server, "list_goals")
    with pytest.raises(RuntimeError):
        await tool.run({"status": "active", "limit": 101, "offset": 0})


@pytest.mark.asyncio
async def test_list_training_plans_limit_zero_becomes_runtime_error() -> None:
    """list_training_plans limit=0 is out of range 1..100; surfaces as RuntimeError.

    All three list tools share the same bounded pagination validation.
    """
    server = _make_server()
    tool = await _get_function_tool(server, "list_training_plans")
    with pytest.raises(RuntimeError):
        await tool.run({"limit": 0, "offset": 0})


@pytest.mark.asyncio
async def test_list_training_plans_limit_101_becomes_runtime_error() -> None:
    """list_training_plans limit=101 is out of range 1..100; surfaces as RuntimeError.

    All three list tools share the same bounded pagination validation.
    """
    server = _make_server()
    tool = await _get_function_tool(server, "list_training_plans")
    with pytest.raises(RuntimeError):
        await tool.run({"limit": 101, "offset": 0})


@pytest.mark.asyncio
async def test_list_subjective_feelings_limit_zero_becomes_runtime_error() -> None:
    """list_subjective_feelings limit=0 is out of range 1..100; surfaces as RuntimeError.

    All three list tools share the same bounded pagination validation.
    """
    server = _make_server()
    tool = await _get_function_tool(server, "list_subjective_feelings")
    with pytest.raises(RuntimeError):
        await tool.run(
            {
                "start": "2026-01-01T00:00:00+00:00",
                "end": "2027-12-31T23:59:59+00:00",
                "limit": 0,
                "offset": 0,
            }
        )


@pytest.mark.asyncio
async def test_list_subjective_feelings_limit_101_becomes_runtime_error() -> None:
    """list_subjective_feelings limit=101 is out of range 1..100; surfaces as RuntimeError.

    All three list tools share the same bounded pagination validation.
    """
    server = _make_server()
    tool = await _get_function_tool(server, "list_subjective_feelings")
    with pytest.raises(RuntimeError):
        await tool.run(
            {
                "start": "2026-01-01T00:00:00+00:00",
                "end": "2027-12-31T23:59:59+00:00",
                "limit": 101,
                "offset": 0,
            }
        )


# ---------------------------------------------------------------------------
# List input schemas — every required field asserted
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_goals_input_schema_requires_status_limit_offset() -> None:
    """list_goals input schema requires status, limit, offset."""
    server = _make_server()
    tool = await _get_tool_by_name(server, "list_goals")
    assert tool is not None
    schema_str = str(tool.inputSchema)
    for field in ("status", "limit", "offset"):
        assert field in schema_str, f"Input schema missing required field {field}"


@pytest.mark.asyncio
async def test_list_training_plans_input_schema_requires_limit_offset() -> None:
    """list_training_plans input schema requires limit, offset."""
    server = _make_server()
    tool = await _get_tool_by_name(server, "list_training_plans")
    assert tool is not None
    schema_str = str(tool.inputSchema)
    for field in ("limit", "offset"):
        assert field in schema_str, f"Input schema missing required field {field}"


@pytest.mark.asyncio
async def test_list_subjective_feelings_input_schema_requires_start_end_limit_offset() -> None:
    """list_subjective_feelings input schema requires start, end, limit, offset."""
    server = _make_server()
    tool = await _get_tool_by_name(server, "list_subjective_feelings")
    assert tool is not None
    schema_str = str(tool.inputSchema)
    for field in ("start", "end", "limit", "offset"):
        assert field in schema_str, f"Input schema missing required field {field}"
