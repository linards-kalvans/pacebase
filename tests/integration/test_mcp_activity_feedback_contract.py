"""Offline FastMCP contracts for locally authored activity feedback.

Runs the real FastMCP tool surface against a throwaway migrated SQLite
database and the real application services. No provider credentials or live
network calls are used.
"""

from __future__ import annotations

from datetime import UTC
from typing import Any

import pytest

from pacebase.adapters.mcp.server import create_server  # type: ignore[import-untyped]
from pacebase.adapters.sqlite.repositories import SQLiteRepository  # type: ignore[import-untyped]
from pacebase.application.activity_feedback_service import (  # type: ignore[import-untyped]
    ActivityFeedbackService,
)
from pacebase.application.query_service import QueryService  # type: ignore[import-untyped]


def _make_server(repository: SQLiteRepository) -> Any:
    query_service = QueryService(repository=repository, tz=UTC)
    feedback_service = ActivityFeedbackService(repository=repository)
    return create_server(query_service, None, feedback_service)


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


async def _seed_workout(repository: SQLiteRepository) -> None:
    db = repository._db
    await db.execute(
        "INSERT INTO plans (id, title, description, created_at, updated_at) "
        "VALUES (21, 'Feedback base', NULL, '2026-08-01T11:00:00+00:00', "
        "'2026-08-02T11:00:00+00:00')"
    )
    await db.execute(
        "INSERT INTO plan_weeks (id, plan_id, week_start, outline, position) "
        "VALUES (31, 21, '2026-08-10', 'Base week', 0)"
    )
    await db.execute(
        "INSERT INTO planned_workouts (id, week_id, scheduled_date, sport, "
        "workout_type, purpose, description, priority, flexible, status, "
        "position, created_at, updated_at) "
        "VALUES (71, 31, '2026-08-11', 'strength', 'strength', 'strength', "
        "'gym', 'normal', 0, 'planned', 0, '2026-08-01T12:00:00+00:00', "
        "'2026-08-02T12:00:00+00:00')"
    )
    await db.execute(
        "INSERT INTO activities (source, external_id, type, start_time, duration, "
        "perceived_effort) VALUES ('intervals', 'act-1', 'Running', "
        "'2026-08-11T06:00:00+00:00', 3600, 8)"
    )
    await db.commit()


@pytest.mark.asyncio
async def test_feedback_tools_are_registered(migrated_db: SQLiteRepository) -> None:
    names = {tool.name for tool in await _make_server(migrated_db).list_tools()}
    assert {
        "record_activity_feedback",
        "update_activity_feedback",
        "get_activity_feedback",
        "list_activity_feedback",
    } <= names


@pytest.mark.asyncio
async def test_record_get_list_roundtrip_keeps_provider_effort_separate(
    migrated_db: SQLiteRepository,
) -> None:
    await _seed_workout(migrated_db)
    server = _make_server(migrated_db)
    created = await _invoke(
        server,
        "record_activity_feedback",
        activity_source="intervals",
        external_activity_id="act-1",
        planned_workout_id=71,
        session_rpe=5,
        notes="felt controlled",
    )
    assert created["schema_version"] == "1.0"
    assert created["session_rpe"] == 5
    assert created["rpe_scale"] == "0-10"
    assert created["provider_perceived_effort"] == 8
    assert created["recorded_activity_found"] is True
    assert created["planned_workout_found"] is True
    assert created["untracked"] is False

    fetched = await _invoke(server, "get_activity_feedback", feedback_id=created["id"])
    assert fetched["id"] == created["id"]
    assert fetched["provider_perceived_effort"] == 8

    listed = await _invoke(server, "list_activity_feedback", limit=10, offset=0)
    assert listed["schema_version"] == "1.0"
    assert [item["id"] for item in listed["feedback"]] == [created["id"]]


@pytest.mark.asyncio
async def test_notes_only_and_untracked_workout(migrated_db: SQLiteRepository) -> None:
    await _seed_workout(migrated_db)
    server = _make_server(migrated_db)
    notes_only = await _invoke(
        server,
        "record_activity_feedback",
        activity_source="intervals",
        external_activity_id="act-1",
        notes="no RPE available",
    )
    assert notes_only["session_rpe"] is None
    assert notes_only["notes"] == "no RPE available"

    untracked = await _invoke(
        server,
        "record_activity_feedback",
        planned_workout_id=71,
        untracked=True,
        notes="gym, no watch",
    )
    assert untracked["untracked"] is True
    assert untracked["recorded_activity_found"] is False
    assert untracked["provider_perceived_effort"] is None
    assert untracked["planned_workout_found"] is True


@pytest.mark.asyncio
async def test_patch_explicit_clear_and_guards(migrated_db: SQLiteRepository) -> None:
    await _seed_workout(migrated_db)
    server = _make_server(migrated_db)
    created = await _invoke(
        server,
        "record_activity_feedback",
        activity_source="intervals",
        external_activity_id="act-1",
        session_rpe=7,
        notes="hard",
    )
    cleared = await _invoke(
        server,
        "update_activity_feedback",
        feedback_id=created["id"],
        patch={"session_rpe": None},
    )
    assert cleared["session_rpe"] is None
    assert cleared["notes"] == "hard"

    tool = await _tool(server, "update_activity_feedback")
    with pytest.raises(RuntimeError, match="RPE, difficulty, enjoyment"):
        await tool.run({"feedback_id": created["id"], "patch": {"notes": None}})
    with pytest.raises(RuntimeError, match="unsupported activity feedback fields"):
        await tool.run({"feedback_id": created["id"], "patch": {"external_activity_id": "other"}})


@pytest.mark.asyncio
async def test_optional_scales_and_discomfort_over_tools(
    migrated_db: SQLiteRepository,
) -> None:
    server = _make_server(migrated_db)
    created = await _invoke(
        server,
        "record_activity_feedback",
        activity_source="intervals",
        external_activity_id="act-1",
        perceived_difficulty=3,
        enjoyment=4,
        discomfort_notes="tight calf",
    )
    assert created["perceived_difficulty"] == 3
    assert created["enjoyment"] == 4
    assert created["discomfort_notes"] == "tight calf"
    assert created["session_rpe"] is None

    cleared = await _invoke(
        server,
        "update_activity_feedback",
        feedback_id=created["id"],
        patch={"enjoyment": None},
    )
    assert cleared["enjoyment"] is None
    assert cleared["perceived_difficulty"] == 3

    tool = await _tool(server, "update_activity_feedback")
    with pytest.raises(RuntimeError, match="RPE, difficulty, enjoyment"):
        await tool.run(
            {
                "feedback_id": created["id"],
                "patch": {
                    "perceived_difficulty": None,
                    "discomfort_notes": None,
                },
            }
        )


@pytest.mark.asyncio
async def test_idempotent_retry_and_conflict_over_tools(
    migrated_db: SQLiteRepository,
) -> None:
    server = _make_server(migrated_db)
    first = await _invoke(
        server,
        "record_activity_feedback",
        activity_source="intervals",
        external_activity_id="act-1",
        session_rpe=6,
        idempotency_key="mcp-key-1",
    )
    replay = await _invoke(
        server,
        "record_activity_feedback",
        activity_source="intervals",
        external_activity_id="act-1",
        session_rpe=6,
        idempotency_key="mcp-key-1",
    )
    assert replay["id"] == first["id"]
    tool = await _tool(server, "record_activity_feedback")
    with pytest.raises(RuntimeError, match="different request"):
        await tool.run(
            {
                "activity_source": "intervals",
                "external_activity_id": "act-1",
                "session_rpe": 7,
                "idempotency_key": "mcp-key-1",
            }
        )
    with pytest.raises(RuntimeError, match="already exists for this activity"):
        await tool.run(
            {
                "activity_source": "intervals",
                "external_activity_id": "act-1",
                "session_rpe": 7,
                "idempotency_key": "mcp-key-2",
            }
        )


@pytest.mark.asyncio
async def test_invalid_feedback_is_rejected_over_tools(
    migrated_db: SQLiteRepository,
) -> None:
    server = _make_server(migrated_db)
    tool = await _tool(server, "record_activity_feedback")
    with pytest.raises(RuntimeError, match="RPE, difficulty, enjoyment"):
        await tool.run({"activity_source": "intervals", "external_activity_id": "act-1"})
    with pytest.raises(RuntimeError, match="session_rpe must be in 0..10"):
        await tool.run(
            {
                "activity_source": "intervals",
                "external_activity_id": "act-1",
                "session_rpe": 11,
            }
        )
    with pytest.raises(RuntimeError, match="requires a planned_workout_id"):
        await tool.run({"untracked": True, "notes": "no workout"})
