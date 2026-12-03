"""End-to-end MCP contract tests for the v2 training-plan surface.

These use the real ``create_server`` factory with a real ``PlanningService`` and
``SQLiteRepository`` on a migrated temporary database, so tool schemas,
validation, persistence and lifecycle transitions are exercised together.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, date, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio

from pacebase.adapters.mcp.server import create_server  # type: ignore[import-untyped]
from pacebase.adapters.sqlite.database import (  # type: ignore[import-untyped]
    open_database,
    run_migrations,
)
from pacebase.adapters.sqlite.repositories import SQLiteRepository  # type: ignore[import-untyped]
from pacebase.application.planning_service import PlanningService  # type: ignore[import-untyped]
from pacebase.application.query_service import QueryService  # type: ignore[import-untyped]

UTC_ZONE = ZoneInfo("UTC")


class _NoGpxParser:
    def parse(self, raw_xml: str) -> object:
        raise AssertionError("GPX parsing is not used by plan tests")


@pytest_asyncio.fixture
async def server(db_path) -> AsyncIterator[Any]:
    async with open_database(db_path) as db:
        await run_migrations(db)
        repository = SQLiteRepository(db)
        planning = PlanningService(
            repository=repository,
            gpx_parser=_NoGpxParser(),
            tz=UTC_ZONE,
        )
        query = QueryService(repository=repository, tz=UTC)
        yield create_server(query, planning)


async def _get_function_tool(server: Any, tool_name: str) -> Any:
    tools = await server._inner.list_tools()
    for tool in tools:
        if tool.name == tool_name:
            return tool
    raise AssertionError(f"Tool '{tool_name}' not registered")


async def _invoke_tool(server: Any, tool_name: str, **kwargs: Any) -> dict[str, Any]:
    tool = await _get_function_tool(server, tool_name)
    result = await tool.run(kwargs)
    assert result.structured_content is not None
    return result.structured_content


def _week_payload() -> dict[str, object]:
    return {
        "week_start": "2026-12-07",
        "purpose": "aerobic endurance",
        "targets": [
            {"metric": "run_distance", "unit": "m", "min": 30000, "max": 35000},
            {"metric": "run_session_count", "unit": "count", "target": 4},
        ],
        "workouts": [
            {
                "scheduled_date": "2026-12-08",
                "sport": "run",
                "workout_type": "easy",
                "duration_min_s": 2400,
                "duration_max_s": 3000,
                "intensity": {"method": "rpe", "scale": "0-10", "min": 3, "max": 4},
                "priority": "normal",
                "flexible": True,
                "description": "Comfortable conversational effort.",
            },
            {
                "scheduled_date": "2026-12-08",
                "sport": "strength",
                "workout_type": "strength",
                "duration_min_s": 1800,
            },
            {
                "sport": "running",
                "workout_type": "long",
                "flexible": True,
                "purpose": "flexible long run",
            },
        ],
    }


@pytest.mark.asyncio
async def test_v2_plan_end_to_end_creation_activation_and_range_read(server) -> None:
    created = await _invoke_tool(
        server,
        "create_training_plan_v2",
        title="Autumn build",
        description="Base and build",
        goal_ids=[],
        blocks=[
            {
                "title": "Base",
                "phase": "base",
                "start_date": "2026-12-07",
                "end_date": "2026-12-20",
            }
        ],
        weeks=[{**_week_payload(), "block_index": 0}],
    )

    assert created["schema_version"] == "2.0"
    assert created["status"] == "draft"
    assert created["version"] == 0
    assert created["structure_version"] == 2
    assert created["warnings"] == []
    assert len(created["weeks"]) == 1
    week = created["weeks"][0]
    assert week["block_id"] == created["blocks"][0]["id"]
    assert [target["metric"] for target in week["targets"]] == [
        "run_distance",
        "run_session_count",
    ]
    assert len(week["workouts"]) == 3
    assert all(workout["id"] is not None for workout in week["workouts"])

    activated = await _invoke_tool(
        server,
        "activate_training_plan",
        plan_id=created["id"],
        expected_version=0,
    )
    assert activated["status"] == "active"
    assert activated["version"] == 1

    active = await _invoke_tool(
        server,
        "get_active_training_plan",
        include_weeks=True,
    )
    assert active["schema_version"] == "2.0"
    assert active["as_of"] is not None
    assert active["plan"]["id"] == created["id"]
    assert active["plan"]["status"] == "active"
    assert active["plan"]["weeks"][0]["id"] == week["id"]

    scheduled = await _invoke_tool(
        server,
        "get_planned_workouts",
        start="2026-12-07",
        end="2026-12-13",
    )
    assert scheduled["schema_version"] == "2.0"
    assert len(scheduled["workouts"]) == 3
    flexible = [w for w in scheduled["workouts"] if w["scheduled_date"] is None]
    assert len(flexible) == 1
    assert flexible[0]["week_start"] == "2026-12-07"
    assert flexible[0]["flexible"] is True


@pytest.mark.asyncio
async def test_v2_update_preserves_ids_and_rejects_stale_version(server) -> None:
    created = await _invoke_tool(
        server,
        "create_training_plan_v2",
        title="Autumn build",
        blocks=[
            {
                "title": "Base",
                "start_date": "2026-12-07",
                "end_date": "2026-12-20",
            }
        ],
        weeks=[{**_week_payload(), "block_index": 0}],
    )
    week = created["weeks"][0]
    kept_workout_id = week["workouts"][0]["id"]

    updated = await _invoke_tool(
        server,
        "update_training_plan_v2",
        plan_id=created["id"],
        expected_version=0,
        patch={
            "blocks": [
                {
                    "id": created["blocks"][0]["id"],
                    "title": "Base",
                    "start_date": "2026-12-07",
                    "end_date": "2026-12-20",
                }
            ],
            "weeks": [
                {
                    "id": week["id"],
                    "week_start": "2026-12-07",
                    "block_id": created["blocks"][0]["id"],
                    "purpose": "updated purpose",
                    "targets": [
                        {
                            "id": week["targets"][0]["id"],
                            "metric": "run_distance",
                            "unit": "m",
                            "min": 31000,
                        },
                        {
                            "id": week["targets"][1]["id"],
                            "metric": "run_session_count",
                            "unit": "count",
                            "target": 4,
                        },
                    ],
                    "workouts": [
                        {
                            "id": kept_workout_id,
                            "scheduled_date": "2026-12-09",
                            "sport": "running",
                            "workout_type": "easy",
                            "flexible": True,
                        },
                        {
                            "id": week["workouts"][1]["id"],
                            "scheduled_date": "2026-12-08",
                            "sport": "strength",
                            "workout_type": "strength",
                        },
                        {
                            "id": week["workouts"][2]["id"],
                            "sport": "running",
                            "workout_type": "long",
                            "flexible": True,
                        },
                        {
                            "scheduled_date": "2026-12-10",
                            "sport": "cycling",
                            "workout_type": "cross_training",
                        },
                    ],
                }
            ],
        },
    )
    assert updated["version"] == 1
    assert updated["weeks"][0]["id"] == week["id"]
    assert updated["weeks"][0]["workouts"][0]["id"] == kept_workout_id
    assert updated["weeks"][0]["workouts"][0]["scheduled_date"] == "2026-12-09"
    assert len(updated["weeks"][0]["workouts"]) == 4

    tool = await _get_function_tool(server, "update_training_plan_v2")
    with pytest.raises(RuntimeError):
        await tool.run(
            {
                "plan_id": created["id"],
                "expected_version": 0,
                "patch": {"title": "stale"},
            }
        )


@pytest.mark.asyncio
async def test_second_active_plan_is_handled_explicitly(server) -> None:
    first = await _invoke_tool(
        server, "create_training_plan_v2", title="First", weeks=[_week_payload()]
    )
    second = await _invoke_tool(
        server, "create_training_plan_v2", title="Second", weeks=[_week_payload()]
    )
    await _invoke_tool(server, "activate_training_plan", plan_id=first["id"], expected_version=0)

    tool = await _get_function_tool(server, "activate_training_plan")
    with pytest.raises(RuntimeError):
        await tool.run({"plan_id": second["id"], "expected_version": 0})

    replaced = await _invoke_tool(
        server,
        "activate_training_plan",
        plan_id=second["id"],
        expected_version=0,
        replace_active=True,
    )
    assert replaced["status"] == "active"
    first_after = await _invoke_tool(server, "get_training_plan_v2", plan_id=first["id"])
    assert first_after["status"] == "archived"

    archived = await _invoke_tool(
        server,
        "archive_training_plan",
        plan_id=second["id"],
        expected_version=replaced["version"],
    )
    assert archived["status"] == "archived"
    active = await _invoke_tool(server, "get_active_training_plan")
    assert active["plan"] is None
    assert active["warnings"] == ["no_active_plan"]


@pytest.mark.asyncio
async def test_active_plan_as_of_is_not_misrepresented_and_weeks_are_bounded(server) -> None:
    # Use explicit Mondays rather than generated calendar dates.
    start = date(2026, 12, 7)
    weeks = [
        {
            "week_start": (start + timedelta(days=7 * index)).isoformat(),
            "targets": [{"metric": "run_session_count", "unit": "count", "target": 3}],
        }
        for index in range(13)
    ]
    created = await _invoke_tool(
        server, "create_training_plan_v2", title="Long active", weeks=weeks
    )
    await _invoke_tool(server, "activate_training_plan", plan_id=created["id"], expected_version=0)

    historical = await _invoke_tool(
        server, "get_active_training_plan", as_of="2020-01-01", include_weeks=True
    )
    assert historical["plan"] is None
    assert historical["warnings"] == ["historical_activation_unknown"]

    bounded = await _invoke_tool(
        server, "get_active_training_plan", include_weeks=True, week_limit=5
    )
    assert len(bounded["plan"]["weeks"]) == 5
    assert "active_plan_weeks_truncated" in bounded["warnings"]


@pytest.mark.asyncio
async def test_duplicate_goal_ids_rejected(server) -> None:
    tool = await _get_function_tool(server, "create_training_plan_v2")
    with pytest.raises(RuntimeError):
        await tool.run({"title": "Duplicate goals", "goal_ids": [1, 1]})


@pytest.mark.asyncio
async def test_legacy_plan_is_retained_and_legacy_mutation_is_rejected_for_v2(server) -> None:
    legacy = await _invoke_tool(
        server,
        "create_training_plan",
        title="Legacy plan",
        description=None,
        weeks=[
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
                    }
                ],
            }
        ],
        goal_ids=[],
    )

    fetched = await _invoke_tool(server, "get_training_plan_v2", plan_id=legacy["id"])
    assert fetched["status"] is None
    assert fetched["structure_version"] == 1
    assert fetched["blocks"] == []
    assert fetched["weeks"][0]["id"] is not None
    assert fetched["weeks"][0]["workouts"] == []
    assert fetched["weeks"][0]["targets"][0]["kind"] == "long_run"
    assert "legacy_plan_has_no_lifecycle_status" in fetched["warnings"]

    # Legacy full replacement still works on a legacy plan.
    updated_legacy = await _invoke_tool(
        server,
        "update_training_plan",
        plan_id=legacy["id"],
        title="Legacy revised",
        description="still legacy",
        weeks=[
            {
                "week_start": "2026-08-10",
                "outline": "Revised",
                "targets": [
                    {
                        "kind": "long_run",
                        "distance_m": 26000.0,
                        "duration_s": None,
                        "ascent_m": 320.0,
                        "description": None,
                    }
                ],
            }
        ],
        goal_ids=[],
    )
    assert updated_legacy["title"] == "Legacy revised"

    v2 = await _invoke_tool(
        server, "create_training_plan_v2", title="V2 plan", weeks=[_week_payload()]
    )
    legacy_update = await _get_function_tool(server, "update_training_plan")
    with pytest.raises(RuntimeError):
        await legacy_update.run(
            {
                "plan_id": v2["id"],
                "title": "Overwrite",
                "description": None,
                "weeks": [],
                "goal_ids": [],
            }
        )
    legacy_delete = await _get_function_tool(server, "delete_training_plan")
    with pytest.raises(RuntimeError):
        await legacy_delete.run({"plan_id": v2["id"]})

    unchanged = await _invoke_tool(server, "get_training_plan_v2", plan_id=v2["id"])
    assert unchanged["title"] == "V2 plan"
    assert len(unchanged["weeks"][0]["workouts"]) == 3


@pytest.mark.asyncio
async def test_v2_mcp_validation_errors(server) -> None:
    create = await _get_function_tool(server, "create_training_plan_v2")
    with pytest.raises(RuntimeError):
        await create.run(
            {
                "title": "Bad unit",
                "weeks": [
                    {
                        "week_start": "2026-12-07",
                        "targets": [{"metric": "run_distance", "unit": "count", "min": 1}],
                    }
                ],
            }
        )
    with pytest.raises(RuntimeError):
        await create.run(
            {
                "title": "Bad intensity",
                "weeks": [
                    {
                        "week_start": "2026-12-07",
                        "workouts": [
                            {
                                "sport": "running",
                                "workout_type": "easy",
                                "intensity": {"method": "rpe", "min": 3},
                            }
                        ],
                    }
                ],
            }
        )
    with pytest.raises(RuntimeError):
        await create.run(
            {
                "title": "Bad date",
                "weeks": [
                    {
                        "week_start": "2026-12-07",
                        "workouts": [
                            {
                                "scheduled_date": "2026-12-20",
                                "sport": "running",
                                "workout_type": "easy",
                            }
                        ],
                    }
                ],
            }
        )

    workouts = await _get_function_tool(server, "get_planned_workouts")
    with pytest.raises(RuntimeError):
        await workouts.run({"start": "2026-01-01", "end": "2027-12-31"})
