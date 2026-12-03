"""Offline FastMCP contracts for the plan-adherence read tool."""

from __future__ import annotations

from typing import Any
from zoneinfo import ZoneInfo

import pytest

from pacebase.adapters.mcp.server import create_server  # type: ignore[import-untyped]
from pacebase.adapters.sqlite.repositories import SQLiteRepository  # type: ignore[import-untyped]
from pacebase.application.plan_adherence_service import (  # type: ignore[import-untyped]
    PlanAdherenceService,
)
from pacebase.application.planning_service import PlanningService  # type: ignore[import-untyped]
from pacebase.application.query_service import QueryService  # type: ignore[import-untyped]
from pacebase.application.workout_matching_service import (  # type: ignore[import-untyped]
    WorkoutMatchingService,
)
from tests.integration.test_plan_adherence import (  # type: ignore[import-untyped]
    AS_OF,
    _seed,
)

UTC = ZoneInfo("UTC")


class _NoGpxParser:
    def parse(self, raw_xml: str) -> object:
        raise AssertionError("GPX parsing is not used by adherence tests")


def _make_server(
    repository: SQLiteRepository,
) -> tuple[Any, PlanningService, WorkoutMatchingService]:
    query = QueryService(repository=repository, tz=UTC)
    planning = PlanningService(repository=repository, gpx_parser=_NoGpxParser(), tz=UTC)
    matching = WorkoutMatchingService(
        repository=repository,
        planning_service=planning,
        tz=UTC,
    )
    adherence = PlanAdherenceService(
        planning_service=planning,
        query_service=query,
        tz=UTC,
    )
    server = create_server(
        query,
        planning_service=planning,
        workout_matching_service=matching,
        plan_adherence_service=adherence,
    )
    return server, planning, matching


async def _tool(server: Any, name: str) -> Any:
    for tool in await server._inner.list_tools():
        if tool.name == name:
            return tool
    raise AssertionError(f"tool {name!r} not registered")


async def _invoke(server: Any, name: str, **kwargs: Any) -> dict[str, Any]:
    tool = await _tool(server, name)
    result = await tool.run(kwargs)
    assert result.structured_content is not None
    return result.structured_content


@pytest.mark.asyncio
async def test_plan_adherence_tool_is_registered_with_schema(
    migrated_db: SQLiteRepository,
) -> None:
    server, _planning, _matching = _make_server(migrated_db)
    names = {tool.name for tool in await server.list_tools()}
    assert "get_plan_adherence" in names
    tool = await _tool(server, "get_plan_adherence")
    assert tool.parameters is not None
    assert tool.output_schema is not None


@pytest.mark.asyncio
async def test_plan_adherence_over_mcp_reports_evidence(
    migrated_db: SQLiteRepository,
) -> None:
    server, planning, matching = _make_server(migrated_db)
    plan_id = await _seed(planning, matching, migrated_db)

    payload = await _invoke(
        server,
        "get_plan_adherence",
        plan_id=plan_id,
        start="2026-12-07",
        end="2026-12-13",
        as_of="2026-12-10",
    )

    assert payload["schema_version"] == "1.0"
    assert payload["plan"]["id"] == plan_id
    assert payload["window"] == {
        "start": "2026-12-07",
        "end": "2026-12-13",
        "as_of": "2026-12-10",
        "timezone": "UTC",
    }
    assert payload["comparison"]["current_basis"] == "live_plan"
    assert payload["comparison"]["original_revision"] == 1
    assert payload["totals"]["actual"]["distance_m"] == 66000.0
    assert payload["by_category"]["running"]["planned_to_date"]["distance_m"] == 44500.0
    assert payload["coverage"]["unknown"] == 1
    assert payload["coverage"]["skipped"] == 1
    assert payload["coverage"]["untracked_completed"] == 1
    assert payload["coverage"]["recorded_activities_unmatched"] == 1
    assert payload["unmatched_activities"][0]["external_activity_id"] == "ride-1"
    assert payload["weeks"][0]["state"] == "ongoing"
    assert payload["changes"]["workouts_rescheduled"][0]["workout_id"] == 2

    # A selected revision is the current baseline; revision 1 is also original.
    historical = await _invoke(
        server,
        "get_plan_adherence",
        plan_id=plan_id,
        start="2026-12-07",
        end="2026-12-13",
        revision=1,
        as_of="2026-12-10",
    )
    assert historical["comparison"]["current_basis"] == "revision"
    assert historical["comparison"]["current_revision"] == 1
    assert historical["coverage"]["completed"] == 0
    assert historical["coverage"]["unknown"] == 5
    assert historical["changes"]["workouts_rescheduled"] == []


@pytest.mark.asyncio
async def test_plan_adherence_bounds_and_missing_plan(
    migrated_db: SQLiteRepository,
) -> None:
    server, planning, _matching = _make_server(migrated_db)
    created = await planning.create_training_plan_v2(title="Bounded", weeks=[])

    tool = await _tool(server, "get_plan_adherence")
    with pytest.raises(RuntimeError, match="at most 366 days"):
        await tool.run(
            {
                "plan_id": created.id,
                "start": "2025-01-01",
                "end": "2026-12-31",
                "as_of": AS_OF.isoformat(),
            }
        )

    with pytest.raises(RuntimeError, match="positive integer"):
        await tool.run(
            {
                "plan_id": created.id,
                "start": "2026-12-07",
                "end": "2026-12-13",
                "revision": 0,
                "as_of": AS_OF.isoformat(),
            }
        )

    with pytest.raises(RuntimeError, match="not found"):
        await tool.run(
            {
                "plan_id": 99999,
                "start": "2026-12-07",
                "end": "2026-12-13",
                "as_of": AS_OF.isoformat(),
            }
        )

    empty = await _invoke(
        server,
        "get_plan_adherence",
        plan_id=created.id,
        start="2026-12-07",
        end="2026-12-13",
        as_of="2026-12-10",
    )
    assert empty["coverage"]["workouts_total"] == 0
    assert empty["comparison"]["original_revision"] == 1
    assert "plan_has_no_weeks" in empty["warnings"]
    assert "no_workouts_in_window" in empty["warnings"]
