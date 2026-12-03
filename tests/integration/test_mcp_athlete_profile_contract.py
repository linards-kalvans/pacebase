"""Offline MCP contracts for durable athlete profile and constraints.

Runs the real FastMCP tool surface against a throwaway migrated SQLite
database and the real application services. No provider credentials or
live network calls are used.
"""

from __future__ import annotations

from datetime import UTC, date, timedelta
from typing import Any

import pytest

from pacebase.adapters.gpx.parser import SafeGpxParser  # type: ignore[import-untyped]
from pacebase.adapters.mcp.server import create_server  # type: ignore[import-untyped]
from pacebase.adapters.sqlite.repositories import SQLiteRepository  # type: ignore[import-untyped]
from pacebase.application.planning_service import PlanningService  # type: ignore[import-untyped]
from pacebase.application.query_service import QueryService  # type: ignore[import-untyped]
from pacebase.domain.entities import DailyWellness  # type: ignore[import-untyped]

AS_OF = date(2026, 8, 11)


def _make_server(repository: SQLiteRepository, *, with_planning: bool = True) -> Any:
    query_service = QueryService(repository=repository, tz=UTC)
    if not with_planning:
        return create_server(query_service)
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
async def test_profile_tools_are_gated_by_planning_service(
    migrated_db: SQLiteRepository,
) -> None:
    without_planning = await _make_server(migrated_db, with_planning=False).list_tools()
    without_names = {tool.name for tool in without_planning}
    assert "get_athlete_profile" not in without_names

    with_planning = await _make_server(migrated_db).list_tools()
    with_names = {tool.name for tool in with_planning}
    assert {
        "get_athlete_profile",
        "update_athlete_profile",
        "set_training_constraint",
        "list_training_constraints",
        "update_training_constraint",
        "archive_training_constraint",
    } <= with_names


@pytest.mark.asyncio
async def test_get_and_update_profile_offline(migrated_db: SQLiteRepository) -> None:
    server = _make_server(migrated_db)

    initial = await _invoke(server, "get_athlete_profile")
    assert initial["schema_version"] == "1.0"
    assert initial["id"] == 1
    assert initial["version"] == 0
    assert initial["primary_sport"] is None
    assert initial["zones"] == []
    assert initial["hrv_references"] == []

    updated = await _invoke(
        server,
        "update_athlete_profile",
        patch={
            "primary_sport": "running",
            "available_days": ["monday", "thursday"],
            "coaching_preferences": {
                "conservative_progression": False,
                "planning_detail": "outline",
            },
            "zones": [
                {
                    "zone_type": "intensity",
                    "method": "rpe",
                    "unit": "rpe",
                    "lower_bound": 3,
                    "upper_bound": 5,
                    "source": "manual",
                    "effective_date": "2026-01-01",
                }
            ],
        },
        expected_version=0,
    )
    assert updated["version"] == 1
    assert updated["primary_sport"] == "running"
    assert updated["available_days"] == ["monday", "thursday"]
    assert updated["coaching_preferences"] == {
        "conservative_progression": False,
        "planning_detail": "outline",
    }
    assert updated["zones"][0]["effective_date"] == "2026-01-01"

    reread = await _invoke(server, "get_athlete_profile")
    assert reread["version"] == 1
    assert reread["primary_sport"] == "running"

    cleared = await _invoke(
        server, "update_athlete_profile", patch={"primary_sport": None}, expected_version=1
    )
    assert cleared["primary_sport"] is None
    assert cleared["version"] == 2


@pytest.mark.asyncio
async def test_profile_tool_rejects_unknown_patch_and_stale_version(
    migrated_db: SQLiteRepository,
) -> None:
    server = _make_server(migrated_db)

    with pytest.raises(RuntimeError, match="unknown field"):
        await _invoke(server, "update_athlete_profile", patch={"invented": True})

    await _invoke(server, "update_athlete_profile", patch={"primary_sport": "running"})
    with pytest.raises(RuntimeError, match="version conflict"):
        await _invoke(
            server,
            "update_athlete_profile",
            patch={"primary_sport": "cycling"},
            expected_version=0,
        )


@pytest.mark.asyncio
async def test_constraint_tools_create_list_update_archive_offline(
    migrated_db: SQLiteRepository,
) -> None:
    server = _make_server(migrated_db)

    created = await _invoke(
        server,
        "set_training_constraint",
        constraint_type="time",
        start_date="2026-08-01",
        end_date="2026-08-20",
        scope="work",
        notes="Long days",
    )
    constraint_id = created["id"]
    assert created["version"] == 0

    listed = await _invoke(server, "list_training_constraints", as_of="2026-08-10")
    assert [item["id"] for item in listed["constraints"]] == [constraint_id]

    outside = await _invoke(server, "list_training_constraints", as_of="2026-08-21")
    assert outside["constraints"] == []

    updated = await _invoke(
        server,
        "update_training_constraint",
        constraint_id=constraint_id,
        patch={"notes": None, "scope": "travel"},
        expected_version=0,
    )
    assert updated["notes"] is None
    assert updated["scope"] == "travel"
    assert updated["version"] == 1

    archived = await _invoke(
        server, "archive_training_constraint", constraint_id=constraint_id, expected_version=1
    )
    assert archived["archived_at"] is not None
    assert archived["version"] == 2

    hidden = await _invoke(server, "list_training_constraints", as_of="2026-08-10")
    assert hidden["constraints"] == []
    included = await _invoke(
        server, "list_training_constraints", as_of="2026-08-10", include_archived=True
    )
    assert [item["id"] for item in included["constraints"]] == [constraint_id]


@pytest.mark.asyncio
async def test_recovery_quality_compares_matching_profile_hrv_band(
    migrated_db: SQLiteRepository,
) -> None:
    wellness = []
    for offset in range(20):
        wellness.append(
            DailyWellness(
                date=AS_OF - timedelta(days=offset),
                hrv=80 if offset == 0 else 60,
                hrv_type="sdnn",
            )
        )
    await migrated_db.persist_page(
        raw_payloads=[], activities=[], wellness=wellness, streams={}, cursor=None
    )
    server = _make_server(migrated_db)
    await _invoke(
        server,
        "update_athlete_profile",
        patch={
            "hrv_references": [
                {
                    "source": "manual",
                    "unit": "ms",
                    "measurement_type": "sdnn",
                    "reference_kind": "nightly",
                    "lower_bound": 50,
                    "upper_bound": 70,
                    "effective_date": "2026-08-01",
                }
            ]
        },
    )

    result = await _invoke(server, "get_recovery_quality", target_date=AS_OF.isoformat())

    hrv = result["hrv"]
    assert hrv["metric_type"] == "sdnn"
    assert hrv["reference"]["status"] == "above"
    assert hrv["reference"]["lower_bound"] == 50
    assert hrv["reference"]["upper_bound"] == 70
    assert hrv["reference"]["measurement_type"] == "sdnn"
    assert hrv["reference"]["reference_kind"] == "nightly"
    assert hrv["reference"]["unit"] == "ms"
    assert hrv["reference"]["effective_date"] == "2026-08-01"
