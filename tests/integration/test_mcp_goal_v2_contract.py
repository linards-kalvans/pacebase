"""Real MCP contract tests for versioned typed goals.

These tests build the actual SQLite repository, ``QueryService``,
``PlanningService`` and FastMCP server. They exercise the typed goal
contract end to end, including calendar-period progress from persisted
activities and clean dataset coverage.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from pacebase.adapters.gpx.parser import SafeGpxParser  # type: ignore[import-untyped]
from pacebase.adapters.mcp.server import create_server  # type: ignore[import-not-found]
from pacebase.adapters.sqlite.database import (  # type: ignore[import-untyped]
    open_database,
    run_migrations,
)
from pacebase.adapters.sqlite.repositories import SQLiteRepository  # type: ignore[import-untyped]
from pacebase.application.planning_service import PlanningService  # type: ignore[import-not-found]
from pacebase.application.query_service import QueryService  # type: ignore[import-untyped]
from pacebase.domain.entities import Activity  # type: ignore[import-untyped]

RIGA = ZoneInfo("Europe/Riga")


@dataclass
class _Runtime:
    repository: SQLiteRepository
    server: Any


@pytest.fixture
async def goal_runtime(db_path) -> AsyncIterator[_Runtime]:
    async with open_database(db_path) as db:
        await run_migrations(db)
        repository = SQLiteRepository(db)
        query_service = QueryService(repository=repository, tz=RIGA)
        planning_service = PlanningService(
            repository=repository,
            gpx_parser=SafeGpxParser(),
            tz=RIGA,
            progress_source=query_service,
        )
        yield _Runtime(
            repository=repository,
            server=create_server(query_service, planning_service),
        )


async def _invoke(server: Any, tool_name: str, **kwargs: Any) -> dict[str, Any]:
    tools = await server._inner.list_tools()
    tool = next((candidate for candidate in tools if candidate.name == tool_name), None)
    assert tool is not None, f"tool {tool_name} not registered"
    result = await tool.run(kwargs)
    assert result.structured_content is not None
    return result.structured_content


async def _seed_activities(
    repository: SQLiteRepository,
    activities: list[tuple[str, str, float]],
) -> None:
    await repository.persist_page(
        raw_payloads=[],
        activities=[
            Activity(
                external_id=external_id,
                activity_type=activity_type,
                start_time=datetime.fromisoformat(f"{day}T08:00:00").replace(tzinfo=RIGA),
                distance=distance_m,
                duration=3600,
                elevation_gain=100.0,
                training_load=50.0,
            )
            for external_id, day, distance_m in activities
            for activity_type in ["weighttraining" if external_id.startswith("strength") else "run"]
        ],
        wellness=[],
        streams=None,
        cursor=None,
    )


async def _seed_benchmark_activities(
    repository: SQLiteRepository,
    activities: list[tuple[str, str, float, int]],
) -> None:
    await repository.persist_page(
        raw_payloads=[],
        activities=[
            Activity(
                external_id=external_id,
                activity_type="run",
                start_time=datetime.fromisoformat(f"{day}T08:00:00").replace(tzinfo=RIGA),
                distance=distance_m,
                duration=duration_s,
                elevation_gain=100.0,
                training_load=50.0,
            )
            for external_id, day, distance_m, duration_s in activities
        ],
        wellness=[],
        streams=None,
        cursor=None,
    )


async def _seed_coverage(
    repository: SQLiteRepository,
    start: date,
    end: date,
) -> None:
    attempt = await repository.start_dataset_attempt(
        dataset="activities",
        request_kind="reimport",
        requested_start=start,
        requested_end=end,
    )
    assert attempt.id is not None
    await repository.finish_dataset_attempt(attempt.id, "clean")


@pytest.mark.asyncio
async def test_typed_volume_goal_progress_end_to_end(goal_runtime: _Runtime) -> None:
    await _seed_activities(
        goal_runtime.repository,
        [
            ("run-1", "2026-08-10", 10000.0),
            ("run-2", "2026-08-11", 15000.0),
            ("run-3", "2026-08-12", 12000.0),
        ],
    )
    await _seed_coverage(goal_runtime.repository, date(2026, 8, 10), date(2026, 8, 16))

    created = await _invoke(
        goal_runtime.server,
        "create_goal_v2",
        event="Weekly volume",
        goal_type="volume",
        effective_start="2026-08-01",
        category="running",
        metric="run_distance",
        unit="m",
        period="calendar_week",
        target_min=35000.0,
        target_max=45000.0,
    )
    assert created["schema_version"] == "2.0"
    assert created["target_date"] is None
    assert created["goal_type"] == "volume"

    progress = await _invoke(
        goal_runtime.server,
        "get_goal_progress",
        goal_id=created["id"],
        as_of="2026-08-12",
    )

    assert progress["schema_version"] == "1.0"
    assert progress["period_start"] == "2026-08-10"
    assert progress["period_end"] == "2026-08-16"
    assert progress["elapsed_days"] == 3
    assert progress["remaining_days"] == 4
    assert progress["actual"] == 37000.0
    assert progress["coverage"] == {
        "status": "complete",
        "covered_days": 3,
        "total_days": 3,
    }
    assert progress["target_met"] is None
    assert progress["progress_status"] == "in_progress"


@pytest.mark.asyncio
async def test_legacy_update_preserves_typed_goal_and_legacy_payload(
    goal_runtime: _Runtime,
) -> None:
    created = await _invoke(
        goal_runtime.server,
        "create_goal_v2",
        event="Strength consistency",
        goal_type="consistency",
        priority="B",
        effective_start="2026-08-01",
        notes="Three sessions per week",
        category="strength",
        metric="strength_session_count",
        unit="count",
        period="calendar_week",
        target_min=3.0,
    )

    updated = await _invoke(
        goal_runtime.server,
        "update_goal_v2",
        goal_id=created["id"],
        patch={"notes": None, "target_max": 4.0},
    )
    assert updated["notes"] is None
    assert updated["target_max"] == 4.0

    legacy_updated = await _invoke(
        goal_runtime.server,
        "update_goal",
        goal_id=created["id"],
        status="completed",
    )
    assert legacy_updated["schema_version"] == "1.0"
    assert legacy_updated["status"] == "completed"
    assert "metric" not in legacy_updated

    fetched = await _invoke(goal_runtime.server, "get_goal_v2", goal_id=created["id"])
    assert fetched["status"] == "completed"
    assert fetched["goal_type"] == "consistency"
    assert fetched["metric"] == "strength_session_count"
    assert fetched["period"] == "calendar_week"
    assert fetched["target_min"] == 3.0
    assert fetched["target_max"] == 4.0
    assert fetched["priority"] == "B"


@pytest.mark.asyncio
async def test_consistency_progress_counts_strength_sessions(
    goal_runtime: _Runtime,
) -> None:
    await _seed_activities(
        goal_runtime.repository,
        [
            ("strength-1", "2026-08-10", 0.0),
            ("strength-2", "2026-08-12", 0.0),
        ],
    )
    await _seed_coverage(goal_runtime.repository, date(2026, 8, 10), date(2026, 8, 16))
    created = await _invoke(
        goal_runtime.server,
        "create_goal_v2",
        event="Strength consistency",
        goal_type="consistency",
        effective_start="2026-08-01",
        category="strength",
        metric="strength_session_count",
        unit="count",
        period="calendar_week",
        target_min=3.0,
    )

    progress = await _invoke(
        goal_runtime.server,
        "get_goal_progress",
        goal_id=created["id"],
        as_of="2026-08-12",
    )

    assert progress["actual"] == 2.0
    assert progress["target_met"] is None
    assert progress["progress_status"] == "in_progress"


@pytest.mark.asyncio
async def test_unknown_coverage_period_is_not_a_failure(goal_runtime: _Runtime) -> None:
    created = await _invoke(
        goal_runtime.server,
        "create_goal_v2",
        event="Weekly volume",
        goal_type="volume",
        effective_start="2026-08-01",
        category="running",
        metric="run_distance",
        unit="m",
        period="calendar_week",
        target_min=35000.0,
    )

    progress = await _invoke(
        goal_runtime.server,
        "get_goal_progress",
        goal_id=created["id"],
        as_of="2026-08-12",
    )

    assert progress["coverage"]["status"] == "uncovered"
    assert progress["actual"] is None
    assert progress["target_met"] is None
    assert progress["progress_status"] == "in_progress"
    assert "coverage_incomplete" in progress["reasons"]


@pytest.mark.asyncio
async def test_open_once_goal_reports_unknown_remaining_days(goal_runtime: _Runtime) -> None:
    await _seed_activities(goal_runtime.repository, [("run-1", "2026-08-05", 42000.0)])
    await _seed_coverage(goal_runtime.repository, date(2026, 8, 1), date(2026, 8, 10))
    created = await _invoke(
        goal_runtime.server,
        "create_goal_v2",
        event="1000 km year",
        goal_type="volume",
        effective_start="2026-08-01",
        category="running",
        metric="run_distance",
        unit="m",
        period="once",
        target_min=1000000.0,
    )

    progress = await _invoke(
        goal_runtime.server,
        "get_goal_progress",
        goal_id=created["id"],
        as_of="2026-08-10",
    )

    assert progress["period_is_open"] is True
    assert progress["remaining_days"] is None
    assert progress["total_days"] is None
    assert progress["elapsed_days"] == 10
    assert progress["target_met"] is None
    assert progress["progress_status"] == "in_progress"


@pytest.mark.asyncio
async def test_race_goal_progress_is_limited_to_event_details(goal_runtime: _Runtime) -> None:
    created = await _invoke(
        goal_runtime.server,
        "create_goal_v2",
        event="Example spring trail race",
        goal_type="race",
        target_date="2027-05-15",
        distance_m=35000.0,
        ascent_m=1200.0,
        priority="A",
        terrain="trail",
        completion_objective="Finish comfortably",
    )

    progress = await _invoke(
        goal_runtime.server,
        "get_goal_progress",
        goal_id=created["id"],
        as_of="2026-08-12",
    )

    assert progress["progress_status"] == "not_measurable"
    assert "race_progress_limited_to_event_details" in progress["reasons"]
    assert progress["distance_m"] == 35000.0
    assert progress["ascent_m"] == 1200.0
    assert progress["completion_objective"] == "Finish comfortably"
    assert progress["days_until_target"] is not None


@pytest.mark.asyncio
async def test_list_goals_v2_filters_and_returns_typed_payload(goal_runtime: _Runtime) -> None:
    await _invoke(
        goal_runtime.server,
        "create_goal_v2",
        event="Weekly volume",
        goal_type="volume",
        effective_start="2026-08-01",
        metric="run_distance",
        unit="m",
        period="calendar_week",
        target_min=35000.0,
    )
    await _invoke(
        goal_runtime.server,
        "create_goal",
        event="Spring race",
        target_date="2027-05-15",
        distance_m=35000.0,
        ascent_m=1200.0,
        status="active",
    )

    listing = await _invoke(
        goal_runtime.server,
        "list_goals_v2",
        status="active",
        goal_type="volume",
    )

    assert listing["schema_version"] == "2.0"
    assert [goal["event"] for goal in listing["goals"]] == ["Weekly volume"]
    assert listing["goals"][0]["metric"] == "run_distance"


@pytest.mark.asyncio
async def test_invalid_typed_goal_becomes_runtime_error(goal_runtime: _Runtime) -> None:
    tools = await goal_runtime.server._inner.list_tools()
    tool = next(candidate for candidate in tools if candidate.name == "create_goal_v2")
    with pytest.raises(RuntimeError):
        await tool.run(
            {
                "event": "Bad range",
                "goal_type": "volume",
                "effective_start": "2026-08-01",
                "metric": "run_distance",
                "unit": "m",
                "period": "calendar_week",
                "target_min": 45000.0,
                "target_max": 35000.0,
            }
        )


@pytest.mark.asyncio
async def test_performance_goal_progress_uses_exact_whole_activity_benchmark(
    goal_runtime: _Runtime,
) -> None:
    await _seed_benchmark_activities(
        goal_runtime.repository,
        [
            ("bench-1", "2026-08-05", 10000.0, 2800),
            ("bench-2", "2026-08-10", 10000.0, 2600),
            # Not an exact benchmark distance; no tolerance is applied.
            ("bench-3", "2026-08-12", 10001.0, 2500),
        ],
    )
    await _seed_coverage(goal_runtime.repository, date(2026, 8, 1), date(2026, 8, 31))

    created = await _invoke(
        goal_runtime.server,
        "create_goal_v2",
        event="10k benchmark",
        goal_type="performance",
        target_date="2026-08-31",
        distance_m=10000.0,
        category="running",
        target_time_s=2700,
        period="once",
        effective_start="2026-08-01",
    )

    progress = await _invoke(
        goal_runtime.server,
        "get_goal_progress",
        goal_id=created["id"],
        as_of="2026-08-31",
    )

    assert progress["actual"] == 2600.0
    assert progress["actual_unit"] == "s"
    assert progress["target_comparison"] == "at_most"
    assert progress["is_period_complete"] is True
    assert progress["coverage"]["status"] == "complete"
    assert progress["target_met"] is True
    assert progress["progress_status"] == "period_complete"
