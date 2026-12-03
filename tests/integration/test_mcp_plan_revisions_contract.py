"""MCP contract tests for auditable plan revision tools.

Exercises the real FastMCP registration, input validation and the
validate → apply → list → get flow against a real PlanningService and SQLite
repository.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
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

UTC = ZoneInfo("UTC")


class _NoGpxParser:
    def parse(self, raw_xml: str) -> object:
        raise AssertionError("GPX parsing is not used by revision tests")


@pytest_asyncio.fixture
async def server(db_path) -> AsyncIterator[Any]:
    async with open_database(db_path) as db:
        await run_migrations(db)
        repository = SQLiteRepository(db)
        planning = PlanningService(repository=repository, gpx_parser=_NoGpxParser(), tz=UTC)
        query = QueryService(repository=repository, tz=UTC)
        yield create_server(query, planning)


async def _function_tool(server: Any, name: str) -> Any:
    for tool in await server._inner.list_tools():
        if tool.name == name:
            return tool
    raise AssertionError(f"Tool '{name}' not registered")


async def _invoke(server: Any, name: str, **kwargs: Any) -> dict[str, Any]:
    tool = await _function_tool(server, name)
    result = await tool.run(kwargs)
    assert result.structured_content is not None
    return result.structured_content


def _week_payload() -> dict[str, object]:
    return {
        "week_start": "2026-12-07",
        "targets": [{"metric": "run_distance", "unit": "m", "min": 30000, "max": 35000}],
        "workouts": [
            {
                "scheduled_date": "2026-12-08",
                "sport": "running",
                "workout_type": "easy",
                "duration_min_s": 2400,
            }
        ],
    }


async def _create_plan(server: Any) -> dict[str, Any]:
    return await _invoke(
        server, "create_training_plan_v2", title="Autumn build", weeks=[_week_payload()]
    )


def _reschedule_changes(workout_id: int, day: str = "2026-12-09") -> dict[str, object]:
    return {
        "operations": [
            {
                "op": "reschedule_workout",
                "workout_id": workout_id,
                "scheduled_date": day,
            }
        ]
    }


@pytest.mark.asyncio
async def test_revision_tools_are_registered_with_schemas(server) -> None:
    names = {tool.name for tool in await server.list_tools()}
    assert {
        "validate_plan_revision",
        "revise_training_plan",
        "list_plan_revisions",
        "get_plan_revision",
    } <= names
    for name in (
        "validate_plan_revision",
        "revise_training_plan",
        "list_plan_revisions",
        "get_plan_revision",
    ):
        tool = await _function_tool(server, name)
        assert tool.parameters is not None
        assert tool.output_schema is not None


@pytest.mark.asyncio
async def test_validate_apply_list_and_get_over_mcp(server) -> None:
    created = await _create_plan(server)
    workout_id = created["weeks"][0]["workouts"][0]["id"]

    validation = await _invoke(
        server,
        "validate_plan_revision",
        plan_id=created["id"],
        expected_version=0,
        changes=_reschedule_changes(workout_id),
    )
    assert validation["schema_version"] == "1.0"
    assert validation["valid"] is True
    assert validation["current_version"] == 0
    assert validation["proposed_version"] == 1
    assert validation["diff"]["summary"]["workout"]["reschedule"] == 1

    unchanged = await _invoke(server, "get_training_plan_v2", plan_id=created["id"])
    assert unchanged["version"] == 0

    applied = await _invoke(
        server,
        "revise_training_plan",
        plan_id=created["id"],
        expected_version=0,
        changes=_reschedule_changes(workout_id),
        reason="Move easy run",
        actor="coach",
        source="test",
        idempotency_key="mcp-1",
    )
    assert applied["schema_version"] == "1.0"
    assert applied["plan"]["version"] == 1
    assert applied["plan"]["current_revision"] == 2
    assert applied["plan"]["weeks"][0]["workouts"][0]["id"] == workout_id
    assert applied["plan"]["weeks"][0]["workouts"][0]["scheduled_date"] == "2026-12-09"
    assert applied["revision"]["revision"] == 2
    assert applied["revision"]["base_version"] == 0
    assert applied["revision"]["version"] == 1
    assert applied["revision"]["reason"] == "Move easy run"
    assert applied["revision"]["actor"] == "coach"
    assert applied["revision"]["source"] == "test"
    assert applied["idempotent_replay"] is False

    listed = await _invoke(server, "list_plan_revisions", plan_id=created["id"], limit=10, offset=0)
    assert listed["plan_id"] == created["id"]
    assert [item["revision"] for item in listed["revisions"]] == [2, 1]
    assert "snapshot" not in listed["revisions"][0]

    fetched = await _invoke(server, "get_plan_revision", plan_id=created["id"], revision=2)
    assert fetched["revision"] == 2
    assert fetched["snapshot"]["weeks"][0]["workouts"][0]["id"] == workout_id
    assert fetched["snapshot"]["weeks"][0]["workouts"][0]["scheduled_date"] == "2026-12-09"
    assert fetched["snapshot"]["current_revision"] == 2


@pytest.mark.asyncio
async def test_dry_run_reports_invalid_and_stale_without_writes(server) -> None:
    created = await _create_plan(server)
    workout_id = created["weeks"][0]["workouts"][0]["id"]
    await _invoke(
        server,
        "revise_training_plan",
        plan_id=created["id"],
        expected_version=0,
        changes=_reschedule_changes(workout_id),
        reason="First",
    )

    stale = await _invoke(
        server,
        "validate_plan_revision",
        plan_id=created["id"],
        expected_version=0,
        changes=_reschedule_changes(workout_id, "2026-12-10"),
    )
    assert stale["valid"] is False
    assert any("stale_expected_version" in item for item in stale["errors"])

    invalid = await _invoke(
        server,
        "validate_plan_revision",
        plan_id=created["id"],
        expected_version=1,
        changes={
            "operations": [
                {
                    "op": "reschedule_workout",
                    "workout_id": 999999,
                    "scheduled_date": "2026-12-10",
                }
            ]
        },
    )
    assert invalid["valid"] is False
    assert invalid["proposed_version"] is None

    tool = await _function_tool(server, "revise_training_plan")
    with pytest.raises(RuntimeError):
        await tool.run(
            {
                "plan_id": created["id"],
                "expected_version": 1,
                "changes": invalid["operations"],
                "reason": "Invalid",
            }
        )

    current = await _invoke(server, "get_training_plan_v2", plan_id=created["id"])
    assert current["version"] == 1
    assert current["weeks"][0]["workouts"][0]["scheduled_date"] == "2026-12-09"
    revisions = await _invoke(server, "list_plan_revisions", plan_id=created["id"])
    assert len(revisions["revisions"]) == 2


@pytest.mark.asyncio
async def test_idempotent_replay_and_conflicting_reuse_over_mcp(server) -> None:
    created = await _create_plan(server)
    workout_id = created["weeks"][0]["workouts"][0]["id"]
    arguments = {
        "plan_id": created["id"],
        "expected_version": 0,
        "changes": _reschedule_changes(workout_id),
        "reason": "Move run",
        "actor": "coach",
        "idempotency_key": "same",
    }
    first = await _invoke(server, "revise_training_plan", **arguments)
    replay = await _invoke(server, "revise_training_plan", **arguments)
    assert replay["idempotent_replay"] is True
    assert replay["plan"]["version"] == first["plan"]["version"] == 1
    assert replay["revision"]["revision"] == 2
    assert (
        len((await _invoke(server, "list_plan_revisions", plan_id=created["id"]))["revisions"]) == 2
    )

    tool = await _function_tool(server, "revise_training_plan")
    with pytest.raises(RuntimeError):
        await tool.run(
            {
                **arguments,
                "changes": _reschedule_changes(workout_id, "2026-12-11"),
            }
        )

    current = await _invoke(server, "get_training_plan_v2", plan_id=created["id"])
    assert current["version"] == 1
    assert current["weeks"][0]["workouts"][0]["scheduled_date"] == "2026-12-09"
