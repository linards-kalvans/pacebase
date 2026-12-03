"""Offline FastMCP contracts for legacy and versioned subjective feedback.

Runs the real FastMCP tool surface against a throwaway migrated SQLite
database and the real application services. No provider credentials or live
network calls are used.
"""

from __future__ import annotations

from datetime import UTC
from typing import Any

import pytest

from pacebase.adapters.gpx.parser import SafeGpxParser  # type: ignore[import-untyped]
from pacebase.adapters.mcp.server import create_server  # type: ignore[import-untyped]
from pacebase.adapters.sqlite.repositories import SQLiteRepository  # type: ignore[import-untyped]
from pacebase.application.planning_service import PlanningService  # type: ignore[import-untyped]
from pacebase.application.query_service import QueryService  # type: ignore[import-untyped]


def _make_server(repository: SQLiteRepository) -> Any:
    query_service = QueryService(repository=repository, tz=UTC)
    planning_service = PlanningService(repository=repository, gpx_parser=SafeGpxParser(), tz=UTC)
    return create_server(query_service, planning_service)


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
async def test_partial_feedback_tools_are_registered(migrated_db: SQLiteRepository) -> None:
    names = {tool.name for tool in await _make_server(migrated_db).list_tools()}
    assert {"record_subjective_feeling_v2", "update_subjective_feeling_v2"} <= names
    assert "record_subjective_feeling" in names
    assert "update_subjective_feeling" in names


@pytest.mark.asyncio
async def test_legacy_fully_specified_call_and_reads_stay_compatible(
    migrated_db: SQLiteRepository,
) -> None:
    server = _make_server(migrated_db)
    created = await _invoke(
        server,
        "record_subjective_feeling",
        energy=3,
        sleep_quality=4,
        soreness=2,
        stress=3,
        motivation=4,
        note="legacy note",
    )
    assert created["schema_version"] == "1.0"
    assert created["energy"] == 3
    assert created["sleep_quality"] == 4
    assert created["soreness"] == 2
    assert created["stress"] == 3
    assert created["motivation"] == 4
    assert created["note"] == "legacy note"

    fetched = await _invoke(server, "get_subjective_feeling", feeling_id=created["id"])
    assert fetched["schema_version"] == "1.0"
    assert fetched["energy"] == 3

    listed = await _invoke(server, "list_subjective_feelings", limit=10, offset=0)
    assert listed["schema_version"] == "1.0"
    assert len(listed["feelings"]) == 1
    assert listed["feelings"][0]["energy"] == 3


@pytest.mark.asyncio
async def test_v2_accepts_note_only_and_single_rating(
    migrated_db: SQLiteRepository,
) -> None:
    server = _make_server(migrated_db)
    note_only = await _invoke(
        server,
        "record_subjective_feeling_v2",
        note="rest day, legs heavy",
    )
    assert note_only["schema_version"] == "2.0"
    assert note_only["note"] == "rest day, legs heavy"
    assert note_only["energy"] is None
    assert note_only["sleep_quality"] is None

    single = await _invoke(server, "record_subjective_feeling_v2", motivation=2)
    assert single["schema_version"] == "2.0"
    assert single["motivation"] == 2
    assert single["energy"] is None


@pytest.mark.asyncio
async def test_v2_all_empty_rejected(migrated_db: SQLiteRepository) -> None:
    server = _make_server(migrated_db)
    tool = await _tool(server, "record_subjective_feeling_v2")
    with pytest.raises(RuntimeError, match="at least one"):
        await tool.run({})


@pytest.mark.asyncio
async def test_legacy_read_of_partial_row_is_nullable(
    migrated_db: SQLiteRepository,
) -> None:
    server = _make_server(migrated_db)
    created = await _invoke(server, "record_subjective_feeling_v2", energy=4)
    fetched = await _invoke(server, "get_subjective_feeling", feeling_id=created["id"])
    assert fetched["schema_version"] == "1.0"
    assert fetched["energy"] == 4
    assert fetched["sleep_quality"] is None
    assert fetched["soreness"] is None
    assert fetched["stress"] is None
    assert fetched["motivation"] is None


@pytest.mark.asyncio
async def test_v2_idempotent_retry_preserves_id_and_timestamp(
    migrated_db: SQLiteRepository,
) -> None:
    server = _make_server(migrated_db)
    first = await _invoke(
        server,
        "record_subjective_feeling_v2",
        energy=4,
        idempotency_key="mcp-retry-1",
    )
    second = await _invoke(
        server,
        "record_subjective_feeling_v2",
        energy=4,
        idempotency_key="mcp-retry-1",
    )
    assert second["id"] == first["id"]
    assert second["timestamp"] == first["timestamp"]

    listed = await _invoke(server, "list_subjective_feelings", limit=10, offset=0)
    assert len(listed["feelings"]) == 1


@pytest.mark.asyncio
async def test_v2_conflicting_retry_rejected(migrated_db: SQLiteRepository) -> None:
    server = _make_server(migrated_db)
    await _invoke(
        server,
        "record_subjective_feeling_v2",
        energy=4,
        idempotency_key="mcp-retry-2",
    )
    tool = await _tool(server, "record_subjective_feeling_v2")
    with pytest.raises(RuntimeError, match="different request"):
        await tool.run({"energy": 2, "idempotency_key": "mcp-retry-2"})


@pytest.mark.asyncio
async def test_v2_patch_explicit_clear_and_last_observation_guard(
    migrated_db: SQLiteRepository,
) -> None:
    server = _make_server(migrated_db)
    created = await _invoke(
        server,
        "record_subjective_feeling_v2",
        energy=4,
        note="legs heavy",
    )

    cleared = await _invoke(
        server,
        "update_subjective_feeling_v2",
        feeling_id=created["id"],
        patch={"energy": None},
    )
    assert cleared["energy"] is None
    assert cleared["note"] == "legs heavy"

    tool = await _tool(server, "update_subjective_feeling_v2")
    with pytest.raises(RuntimeError, match="at least one"):
        await tool.run({"feeling_id": created["id"], "patch": {"note": None}})

    replaced = await _invoke(
        server,
        "update_subjective_feeling_v2",
        feeling_id=created["id"],
        patch={"note": None, "soreness": 2},
    )
    assert replaced["note"] is None
    assert replaced["soreness"] == 2


@pytest.mark.asyncio
async def test_multiple_records_per_day_allowed(migrated_db: SQLiteRepository) -> None:
    server = _make_server(migrated_db)
    await _invoke(
        server,
        "record_subjective_feeling_v2",
        energy=2,
        timestamp="2026-08-11T07:00:00+00:00",
    )
    await _invoke(
        server,
        "record_subjective_feeling_v2",
        energy=4,
        timestamp="2026-08-11T21:00:00+00:00",
    )
    listed = await _invoke(
        server,
        "list_subjective_feelings",
        start="2026-08-11T00:00:00+00:00",
        end="2026-08-11T23:59:59+00:00",
        limit=10,
        offset=0,
    )
    assert len(listed["feelings"]) == 2


@pytest.mark.asyncio
async def test_retry_after_delete_rejected(migrated_db: SQLiteRepository) -> None:
    server = _make_server(migrated_db)
    created = await _invoke(
        server,
        "record_subjective_feeling_v2",
        energy=4,
        idempotency_key="mcp-retry-3",
    )
    await _invoke(server, "delete_subjective_feeling", feeling_id=created["id"])

    tool = await _tool(server, "record_subjective_feeling_v2")
    with pytest.raises(RuntimeError, match="deleted"):
        await tool.run({"energy": 4, "idempotency_key": "mcp-retry-3"})
