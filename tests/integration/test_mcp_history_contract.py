"""FastMCP contracts for additive calendar-history tools.

Exercises the real FastMCP tool runner against SQLite. The legacy
``get_training_summary`` response is untouched; these four tools are
additive reads with explicit period, coverage, partial and null semantics.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any

import pytest

from pacebase.adapters.mcp.server import create_server  # type: ignore[import-untyped]
from pacebase.adapters.sqlite.repositories import SQLiteRepository  # type: ignore[import-untyped]
from pacebase.application.query_service import QueryService  # type: ignore[import-untyped]
from pacebase.domain.entities import Activity, DailyWellness  # type: ignore[import-untyped]


def _activity(
    external_id: str,
    start: datetime,
    *,
    activity_type: str = "run",
    distance: float | None = 10000.0,
) -> Activity:
    return Activity(
        source="intervals",
        external_id=external_id,
        activity_type=activity_type,
        start_time=start,
        source_updated_at=None,
        duration=3600,
        distance=distance,
        elevation_gain=100.0,
        training_load=50.0,
    )


async def _seed(repository: SQLiteRepository, activities: list[Activity]) -> None:
    await repository.persist_page(
        raw_payloads=[],
        activities=activities,
        wellness=[
            DailyWellness(
                date=date(2026, 8, 30),
                source_updated_at=None,
                resting_hr=50,
                hrv=80,
                hrv_type="sdnn",
                sleep_duration=7.5,
            )
        ],
        streams={},
        cursor=None,
    )


async def _cover(repository: SQLiteRepository, start: date, end: date) -> None:
    attempt = await repository.start_dataset_attempt(
        dataset="activities",
        request_kind="scheduled",
        requested_start=start,
        requested_end=end,
    )
    await repository.finish_dataset_attempt(attempt.id or 0, "clean")


def _server(repository: SQLiteRepository) -> Any:
    return create_server(QueryService(repository=repository, tz=UTC))


async def _tool(server: Any, name: str) -> Any:
    for tool in await server._inner.list_tools():
        if tool.name == name:
            return tool
    raise AssertionError(f"tool {name!r} not registered")


async def _mcp_tool(server: Any, name: str) -> Any:
    for tool in await server.list_tools():
        if tool.name == name:
            return tool
    raise AssertionError(f"tool {name!r} not registered")


async def _invoke(server: Any, name: str, **kwargs: Any) -> dict[str, Any]:
    tool = await _tool(server, name)
    result = await tool.run(kwargs)
    assert result.structured_content is not None
    return result.structured_content


@pytest.mark.asyncio
async def test_history_tools_expose_bounded_input_schemas(migrated_db: SQLiteRepository) -> None:
    server = _server(migrated_db)

    period = await _mcp_tool(server, "get_period_training_summary")
    assert set(period.inputSchema["properties"]) == {"start", "end"}

    rolling = await _mcp_tool(server, "get_rolling_training_summary")
    assert set(rolling.inputSchema["properties"]) == {"as_of", "windows"}
    assert "At most 10 distinct windows" in (rolling.description or "")
    assert "duplicate" in (rolling.description or "").lower()

    history = await _mcp_tool(server, "get_training_history")
    assert set(history.inputSchema["properties"]) == {"start", "end", "group_by"}
    assert "calendar_week" in str(history.inputSchema)

    athlete = await _mcp_tool(server, "get_athlete_summary")
    assert set(athlete.inputSchema["properties"]) == {"as_of", "lookback_days"}
    assert "365" in str(athlete.inputSchema)


@pytest.mark.asyncio
async def test_period_tool_returns_exact_hand_calculated_totals(
    migrated_db: SQLiteRepository,
) -> None:
    start, end = date(2026, 8, 3), date(2026, 8, 9)
    await _seed(
        migrated_db,
        [
            _activity("run-1", datetime(2026, 8, 3, 6, tzinfo=UTC), distance=5000.0),
            _activity("run-2", datetime(2026, 8, 5, 6, tzinfo=UTC), distance=7000.0),
            _activity(
                "ride-1",
                datetime(2026, 8, 6, 6, tzinfo=UTC),
                activity_type="ride",
                distance=30000.0,
            ),
        ],
    )
    await _cover(migrated_db, start, end)
    server = _server(migrated_db)

    result = await _invoke(
        server,
        "get_period_training_summary",
        start=start.isoformat(),
        end=end.isoformat(),
    )

    assert result["schema_version"] == "1.0"
    assert result["start_date"] == start.isoformat()
    assert result["end_date"] == end.isoformat()
    assert result["is_partial"] is False
    assert result["is_complete"] is True
    assert result["coverage_status"] == "complete"
    assert result["by_category"]["running"]["activity_count"] == 2
    assert result["by_category"]["running"]["distance_m"] == 12000.0
    assert result["by_category"]["cycling"]["distance_m"] == 30000.0
    assert result["by_category"]["swimming"]["distance_m"] == 0.0
    assert "days_7" not in result


@pytest.mark.asyncio
async def test_rolling_tool_defaults_and_explicit_windows(
    migrated_db: SQLiteRepository,
) -> None:
    as_of = date(2026, 8, 11)
    await _seed(
        migrated_db,
        [
            _activity("recent", datetime(2026, 8, 10, 6, tzinfo=UTC), distance=5000.0),
            _activity("older", datetime(2026, 8, 1, 6, tzinfo=UTC), distance=7000.0),
        ],
    )
    await _cover(migrated_db, date(2026, 7, 15), as_of)
    server = _server(migrated_db)

    defaulted = await _invoke(server, "get_rolling_training_summary", as_of=as_of.isoformat())
    explicit = await _invoke(
        server,
        "get_rolling_training_summary",
        as_of=as_of.isoformat(),
        windows=[14],
    )

    assert [window["total_days"] for window in defaulted["windows"]] == [7, 28]
    assert defaulted["windows"][0]["by_category"]["running"]["distance_m"] == 5000.0
    assert defaulted["windows"][1]["by_category"]["running"]["distance_m"] == 12000.0
    assert [window["total_days"] for window in explicit["windows"]] == [14]
    assert explicit["windows"][0]["by_category"]["running"]["distance_m"] == 12000.0


@pytest.mark.asyncio
async def test_history_tool_includes_empty_partial_and_complete_weeks(
    migrated_db: SQLiteRepository,
) -> None:
    start, end = date(2026, 8, 12), date(2026, 8, 25)
    await _seed(
        migrated_db,
        [_activity("mid", datetime(2026, 8, 13, 6, tzinfo=UTC), distance=5000.0)],
    )
    await _cover(migrated_db, start, end)
    server = _server(migrated_db)

    result = await _invoke(
        server,
        "get_training_history",
        start=start.isoformat(),
        end=end.isoformat(),
    )

    periods = result["periods"]
    assert len(periods) == 3
    assert [period["is_partial"] for period in periods] == [True, False, True]
    assert [period["is_complete"] for period in periods] == [False, True, False]
    assert periods[1]["by_category"]["running"]["distance_m"] == 0.0
    assert periods[1]["coverage_status"] == "complete"


@pytest.mark.asyncio
async def test_athlete_summary_tool_is_compact_and_reuses_recovery(
    migrated_db: SQLiteRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    as_of = date(2026, 8, 30)
    start = date(2026, 7, 20)
    await _seed(
        migrated_db,
        [_activity("run", datetime(2026, 8, 11, 6, tzinfo=UTC), distance=9000.0)],
    )
    await _cover(migrated_db, start, as_of)

    async def _fail(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("history reads must not request streams")

    monkeypatch.setattr(migrated_db, "get_streams", _fail)
    server = _server(migrated_db)

    result = await _invoke(
        server,
        "get_athlete_summary",
        as_of=as_of.isoformat(),
        lookback_days=42,
    )

    assert result["schema_version"] == "1.0"
    assert result["as_of"] == as_of.isoformat()
    assert result["requested_start"] == start.isoformat()
    assert result["complete_week_count"] == 6
    assert result["coverage"] == {
        "status": "complete",
        "start_date": start.isoformat(),
        "end_date": as_of.isoformat(),
        "covered_start": start.isoformat(),
        "covered_end": as_of.isoformat(),
        "covered_days": 42,
        "total_days": 42,
    }
    assert set(result["by_category"]) == {
        "running",
        "cycling",
        "swimming",
        "strength",
        "walking_hiking",
        "other",
    }
    assert result["by_category"]["running"]["weekly"]["complete_week_count"] == 6
    assert result["sustained_four_week_running"]["distance_m"] == 9000.0
    assert result["recovery"]["schema_version"] == "1.0"
    assert result["recovery"]["as_of"] == as_of.isoformat()
    assert result["recovery"]["hrv"]["value"] == 80
    assert "streams" not in result
    assert "activities" not in result


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool_name", "kwargs"),
    [
        ("get_period_training_summary", {"start": "bad", "end": "2026-08-10"}),
        ("get_rolling_training_summary", {"windows": [0]}),
        ("get_rolling_training_summary", {"windows": [7, 7]}),
        ("get_rolling_training_summary", {"windows": list(range(1, 12))}),
        ("get_training_history", {"start": "2026-08-01", "end": "2026-08-10", "group_by": "day"}),
        ("get_athlete_summary", {"lookback_days": 0}),
    ],
)
async def test_history_tool_validation_becomes_runtime_error(
    migrated_db: SQLiteRepository,
    tool_name: str,
    kwargs: dict[str, Any],
) -> None:
    server = _server(migrated_db)
    tool = await _tool(server, tool_name)
    with pytest.raises(RuntimeError):
        await tool.run(kwargs)


@pytest.mark.asyncio
async def test_legacy_training_summary_short_range_stays_clipped_and_unchanged(
    migrated_db: SQLiteRepository,
) -> None:
    # A two-day request excludes the older activity from the repository
    # fetch, so legacy 7/28-day totals remain intentionally truncated.
    start, end = date(2026, 8, 10), date(2026, 8, 11)
    await _seed(
        migrated_db,
        [
            _activity("outside-range", datetime(2026, 8, 1, 6, tzinfo=UTC), distance=7000.0),
            _activity("inside-range", datetime(2026, 8, 10, 6, tzinfo=UTC), distance=5000.0),
        ],
    )
    await _cover(migrated_db, start, end)
    server = _server(migrated_db)

    result = await _invoke(
        server,
        "get_training_summary",
        start=start.isoformat(),
        end=end.isoformat(),
    )

    assert result["schema_version"] == "2.0"
    assert set(result) == {"schema_version", "start", "end", "volume"}
    assert set(result["volume"]) == {"method", "days_7", "days_28"}
    assert result["volume"]["days_7"]["by_category"]["running"]["distance_m"] == 5000.0
    assert result["volume"]["days_28"]["by_category"]["running"]["distance_m"] == 5000.0

    tool = await _mcp_tool(server, "get_training_summary")
    description = " ".join((tool.description or "").split())
    assert "clipped to the requested" in description
    assert "get_rolling_training_summary" in description
