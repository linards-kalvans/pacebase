"""MCP contract tests for the explicit plan completion lifecycle transition.

Exercises the real FastMCP registration, optimistic version check, audited
lifecycle revision and rollback safety against a real ``PlanningService`` and
SQLite repository. The create → activate → validate → revise → complete →
review flow is driven entirely through MCP tools.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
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
from pacebase.domain.errors import ConflictError  # type: ignore[import-untyped]

UTC = ZoneInfo("UTC")


class _NoGpxParser:
    def parse(self, raw_xml: str) -> object:
        raise AssertionError("GPX parsing is not used by completion tests")


@dataclass(frozen=True)
class _Harness:
    server: Any
    repository: SQLiteRepository


@pytest_asyncio.fixture
async def harness(db_path) -> AsyncIterator[_Harness]:
    async with open_database(db_path) as db:
        await run_migrations(db)
        repository = SQLiteRepository(db)
        planning = PlanningService(repository=repository, gpx_parser=_NoGpxParser(), tz=UTC)
        query = QueryService(repository=repository, tz=UTC)
        yield _Harness(server=create_server(query, planning), repository=repository)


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


async def _expect_error(server: Any, name: str, **kwargs: Any) -> str:
    tool = await _function_tool(server, name)
    with pytest.raises(RuntimeError) as excinfo:
        await tool.run(kwargs)
    return str(excinfo.value)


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


async def _create_plan(server: Any, title: str = "Completion plan") -> dict[str, Any]:
    return await _invoke(server, "create_training_plan_v2", title=title, weeks=[_week_payload()])


async def _create_active_revised(
    server: Any,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    created = await _create_plan(server)
    activated = await _invoke(
        server,
        "activate_training_plan",
        plan_id=created["id"],
        expected_version=created["version"],
    )
    revised = await _invoke(
        server,
        "revise_training_plan",
        plan_id=created["id"],
        expected_version=activated["version"],
        changes={"description": "Revised before completion"},
        reason="Adjust plan before completing",
        actor="coach",
        source="completion-test",
        idempotency_key="revise-before-complete",
    )
    return created, activated, revised


@pytest.mark.asyncio
async def test_complete_tool_is_registered_with_schemas(harness: _Harness) -> None:
    names = {tool.name for tool in await harness.server.list_tools()}
    assert "complete_training_plan" in names
    tool = await _function_tool(harness.server, "complete_training_plan")
    assert tool.parameters is not None
    assert tool.output_schema is not None


@pytest.mark.asyncio
async def test_create_activate_validate_revise_complete_and_review_over_mcp(
    harness: _Harness,
) -> None:
    created = await _create_plan(harness.server)
    assert created["status"] == "draft"
    assert created["version"] == 0

    activated = await _invoke(
        harness.server,
        "activate_training_plan",
        plan_id=created["id"],
        expected_version=created["version"],
    )
    assert activated["status"] == "active"

    validation = await _invoke(
        harness.server,
        "validate_plan_revision",
        plan_id=created["id"],
        expected_version=activated["version"],
        changes={"description": "Revised before completion"},
    )
    assert validation["valid"] is True
    assert validation["current_version"] == activated["version"]
    assert validation["proposed_version"] == activated["version"] + 1

    revised = await _invoke(
        harness.server,
        "revise_training_plan",
        plan_id=created["id"],
        expected_version=activated["version"],
        changes={"description": "Revised before completion"},
        reason="Adjust plan before completing",
        actor="coach",
        source="completion-test",
        idempotency_key="revise-before-complete",
    )
    assert revised["plan"]["status"] == "active"
    assert revised["plan"]["audited"] is True
    pre_completion_revision = revised["plan"]["current_revision"]

    completed = await _invoke(
        harness.server,
        "complete_training_plan",
        plan_id=created["id"],
        expected_version=revised["plan"]["version"],
    )
    assert completed["schema_version"] == "2.0"
    assert completed["status"] == "completed"
    assert completed["version"] == revised["plan"]["version"] + 1
    assert completed["audited"] is True
    assert completed["current_revision"] == pre_completion_revision + 1

    reviewed = await _invoke(harness.server, "get_training_plan_v2", plan_id=created["id"])
    assert reviewed["status"] == "completed"
    assert reviewed["version"] == completed["version"]
    assert reviewed["current_revision"] == completed["current_revision"]

    active = await _invoke(harness.server, "get_active_training_plan")
    assert active["plan"] is None
    assert active["warnings"] == ["no_active_plan"]

    listed = await _invoke(
        harness.server, "list_plan_revisions", plan_id=created["id"], limit=10, offset=0
    )
    latest = listed["revisions"][0]
    assert latest["revision"] == completed["current_revision"]
    assert latest["reason"] == "plan status changed to completed"
    assert latest["base_version"] == revised["plan"]["version"]
    assert latest["version"] == completed["version"]
    assert "snapshot" not in latest
    status_changes = [
        change
        for change in latest["diff"]["changes"]
        if change["entity"] == "plan" and "status" in change["fields"]
    ]
    assert len(status_changes) == 1
    assert status_changes[0]["before"]["status"] == "active"
    assert status_changes[0]["after"]["status"] == "completed"

    snapshot = await _invoke(
        harness.server,
        "get_plan_revision",
        plan_id=created["id"],
        revision=completed["current_revision"],
    )
    assert snapshot["snapshot"]["status"] == "completed"
    assert snapshot["snapshot"]["version"] == completed["version"]
    assert snapshot["snapshot"]["current_revision"] == completed["current_revision"]


@pytest.mark.asyncio
async def test_stale_completion_is_rejected_without_mutation(harness: _Harness) -> None:
    created, activated, revised = await _create_active_revised(harness.server)
    before = await _invoke(harness.server, "get_training_plan_v2", plan_id=created["id"])
    revisions_before = await _invoke(
        harness.server, "list_plan_revisions", plan_id=created["id"], limit=10, offset=0
    )

    message = await _expect_error(
        harness.server,
        "complete_training_plan",
        plan_id=created["id"],
        expected_version=activated["version"],
    )
    assert "stale" in message

    after = await _invoke(harness.server, "get_training_plan_v2", plan_id=created["id"])
    assert after["status"] == "active"
    assert after["version"] == before["version"]
    assert after["current_revision"] == before["current_revision"]
    revisions_after = await _invoke(
        harness.server, "list_plan_revisions", plan_id=created["id"], limit=10, offset=0
    )
    assert revisions_after["revisions"] == revisions_before["revisions"]

    completed = await _invoke(
        harness.server,
        "complete_training_plan",
        plan_id=created["id"],
        expected_version=revised["plan"]["version"],
    )
    assert completed["status"] == "completed"

    revisions_at_completion = await _invoke(
        harness.server, "list_plan_revisions", plan_id=created["id"], limit=10, offset=0
    )
    repeat_message = await _expect_error(
        harness.server,
        "complete_training_plan",
        plan_id=created["id"],
        expected_version=revised["plan"]["version"],
    )
    assert "invalid plan status transition" in repeat_message

    unchanged = await _invoke(harness.server, "get_training_plan_v2", plan_id=created["id"])
    assert unchanged["status"] == "completed"
    assert unchanged["version"] == completed["version"]
    assert unchanged["current_revision"] == completed["current_revision"]
    revisions_unchanged = await _invoke(
        harness.server, "list_plan_revisions", plan_id=created["id"], limit=10, offset=0
    )
    assert revisions_unchanged["revisions"] == revisions_at_completion["revisions"]


@pytest.mark.asyncio
async def test_completion_is_distinct_from_archive_and_supersession(harness: _Harness) -> None:
    draft = await _create_plan(harness.server, title="Draft plan")
    draft_message = await _expect_error(
        harness.server,
        "complete_training_plan",
        plan_id=draft["id"],
        expected_version=draft["version"],
    )
    assert "invalid plan status transition" in draft_message
    draft_after = await _invoke(harness.server, "get_training_plan_v2", plan_id=draft["id"])
    assert draft_after["status"] == "draft"
    assert draft_after["version"] == draft["version"]

    created, _, revised = await _create_active_revised(harness.server)
    completed = await _invoke(
        harness.server,
        "complete_training_plan",
        plan_id=created["id"],
        expected_version=revised["plan"]["version"],
    )
    assert completed["status"] == "completed"

    second = await _create_plan(harness.server, title="Second plan")
    activated = await _invoke(
        harness.server,
        "activate_training_plan",
        plan_id=second["id"],
        expected_version=second["version"],
        replace_active=False,
    )
    assert activated["status"] == "active"

    archived = await _invoke(
        harness.server,
        "archive_training_plan",
        plan_id=second["id"],
        expected_version=activated["version"],
    )
    assert archived["status"] == "archived"

    archived_message = await _expect_error(
        harness.server,
        "complete_training_plan",
        plan_id=second["id"],
        expected_version=archived["version"],
    )
    assert "invalid plan status transition" in archived_message
    archived_after = await _invoke(harness.server, "get_training_plan_v2", plan_id=second["id"])
    assert archived_after["status"] == "archived"

    archived_validation = await _invoke(
        harness.server,
        "validate_plan_revision",
        plan_id=second["id"],
        expected_version=archived["version"],
        changes={"description": "Archived plans stay immutable"},
    )
    assert archived_validation["valid"] is False
    assert any("cannot be revised" in error for error in archived_validation["errors"])

    third = await _create_plan(harness.server, title="Third plan")
    fourth = await _create_plan(harness.server, title="Fourth plan")
    third_active = await _invoke(
        harness.server,
        "activate_training_plan",
        plan_id=third["id"],
        expected_version=third["version"],
    )
    await _invoke(
        harness.server,
        "activate_training_plan",
        plan_id=fourth["id"],
        expected_version=fourth["version"],
        replace_active=True,
    )
    third_after = await _invoke(harness.server, "get_training_plan_v2", plan_id=third["id"])
    assert third_after["status"] == "archived"
    superseded_message = await _expect_error(
        harness.server,
        "complete_training_plan",
        plan_id=third["id"],
        expected_version=third_active["version"],
    )
    assert "invalid plan status transition" in superseded_message
    assert (await _invoke(harness.server, "get_active_training_plan"))["plan"]["id"] == fourth["id"]


@pytest.mark.asyncio
async def test_completed_plan_validation_reports_not_revisable_without_editing(
    harness: _Harness,
) -> None:
    created, _, revised = await _create_active_revised(harness.server)
    completed = await _invoke(
        harness.server,
        "complete_training_plan",
        plan_id=created["id"],
        expected_version=revised["plan"]["version"],
    )
    before = await _invoke(harness.server, "get_training_plan_v2", plan_id=created["id"])
    revisions_before = await _invoke(
        harness.server, "list_plan_revisions", plan_id=created["id"], limit=10, offset=0
    )

    validation = await _invoke(
        harness.server,
        "validate_plan_revision",
        plan_id=created["id"],
        expected_version=completed["version"],
        changes={"description": "Post-completion edit"},
    )
    assert validation["valid"] is False
    assert any("cannot be revised" in error for error in validation["errors"])
    assert validation["proposed_version"] is None
    assert validation["diff"] == {}

    message = await _expect_error(
        harness.server,
        "revise_training_plan",
        plan_id=created["id"],
        expected_version=completed["version"],
        changes={"description": "Post-completion edit"},
        reason="Attempt to edit a completed plan",
    )
    assert "cannot be revised" in message

    after = await _invoke(harness.server, "get_training_plan_v2", plan_id=created["id"])
    assert after["status"] == "completed"
    assert after["version"] == before["version"]
    assert after["description"] == before["description"]
    revisions_after = await _invoke(
        harness.server, "list_plan_revisions", plan_id=created["id"], limit=10, offset=0
    )
    assert revisions_after["revisions"] == revisions_before["revisions"]


@pytest.mark.asyncio
async def test_legacy_unaudited_plan_completion_is_rejected_without_mutation(
    harness: _Harness,
) -> None:
    legacy = await _invoke(
        harness.server,
        "create_training_plan",
        title="Legacy plan",
        description=None,
        weeks=[
            {
                "week_start": "2026-08-10",
                "outline": "Base week",
                "targets": [],
            }
        ],
        goal_ids=[],
    )
    activated = await _invoke(
        harness.server,
        "activate_training_plan",
        plan_id=legacy["id"],
        expected_version=0,
    )
    assert activated["status"] == "active"
    assert activated["audited"] is False
    assert activated["current_revision"] == 0

    message = await _expect_error(
        harness.server,
        "complete_training_plan",
        plan_id=legacy["id"],
        expected_version=activated["version"],
    )
    assert "unaudited" in message
    assert "audited plan" in message

    after = await _invoke(harness.server, "get_training_plan_v2", plan_id=legacy["id"])
    assert after["status"] == "active"
    assert after["structure_version"] == 1
    assert after["audited"] is False
    assert after["current_revision"] == 0
    assert after["version"] == activated["version"]

    revisions = await _invoke(
        harness.server, "list_plan_revisions", plan_id=legacy["id"], limit=10, offset=0
    )
    assert revisions["revisions"] == []


@pytest.mark.asyncio
async def test_completion_rolls_back_when_audit_write_fails(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    created, _, revised = await _create_active_revised(harness.server)
    before = await _invoke(harness.server, "get_training_plan_v2", plan_id=created["id"])
    revisions_before = await _invoke(
        harness.server, "list_plan_revisions", plan_id=created["id"], limit=10, offset=0
    )

    async def _fail_audit(*args: object, **kwargs: object) -> None:
        raise ConflictError("forced lifecycle audit failure")

    monkeypatch.setattr(harness.repository, "_record_lifecycle_revision_locked", _fail_audit)

    message = await _expect_error(
        harness.server,
        "complete_training_plan",
        plan_id=created["id"],
        expected_version=revised["plan"]["version"],
    )
    assert "forced lifecycle audit failure" in message

    after = await _invoke(harness.server, "get_training_plan_v2", plan_id=created["id"])
    assert after["status"] == "active"
    assert after["version"] == before["version"]
    assert after["current_revision"] == before["current_revision"]
    revisions_after = await _invoke(
        harness.server, "list_plan_revisions", plan_id=created["id"], limit=10, offset=0
    )
    assert revisions_after["revisions"] == revisions_before["revisions"]
