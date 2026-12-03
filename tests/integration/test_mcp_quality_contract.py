"""Explicit FastMCP contracts for additive quality and history tools.

The original read responses are unchanged; the added tools are additive
and are exercised through the real FastMCP tool runner against SQLite.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest

from pacebase.adapters.mcp.server import create_server  # type: ignore[import-untyped]
from pacebase.adapters.sqlite.repositories import SQLiteRepository  # type: ignore[import-untyped]
from pacebase.application.query_service import QueryService  # type: ignore[import-untyped]
from pacebase.domain.entities import DailyWellness  # type: ignore[import-untyped]

AS_OF = date(2026, 8, 11)

EXPECTED_TOOLS = {
    "get_recent_activities",
    "get_activity",
    "get_daily_wellness",
    "get_training_summary",
    "get_period_training_summary",
    "get_rolling_training_summary",
    "get_training_history",
    "get_athlete_summary",
    "get_recovery_status",
    "get_recovery_quality",
    "get_data_quality",
    "get_trail_race_readiness",
    "get_trail_race_evidence",
    "get_training_readiness",
    "assess_session_load",
}

OLD_RECOVERY_KEYS = {
    "schema_version",
    "method",
    "insufficient_data",
    "sample_count",
    "hrv_latest",
    "hrv_baseline_mean",
    "hrv_deviation",
    "hrv_sample_count",
    "resting_hr_latest",
    "resting_hr_baseline_mean",
    "resting_hr_deviation",
    "resting_hr_sample_count",
    "sleep_latest",
    "sleep_baseline_mean",
    "sleep_deviation",
    "sleep_sample_count",
}


def _make_server(repository: SQLiteRepository) -> Any:
    return create_server(QueryService(repository=repository, tz=UTC))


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


async def _seed_wellness(repository: SQLiteRepository) -> None:
    wellness = []
    for offset in range(20):
        day = AS_OF - timedelta(days=offset)
        if offset == 0:
            wellness.append(
                DailyWellness(
                    date=day,
                    resting_hr=50,
                    hrv=80,
                    hrv_type=None,
                    sleep_duration=7.5,
                )
            )
        else:
            wellness.append(
                DailyWellness(
                    date=day,
                    resting_hr=51,
                    hrv=60,
                    hrv_type="sdnn",
                    sleep_duration=7.8,
                )
            )
    await repository.persist_page(
        raw_payloads=[],
        activities=[],
        wellness=wellness,
        streams={},
        cursor=None,
    )


@pytest.mark.asyncio
async def test_additive_tools_are_registered_without_replacing_old_ones(
    migrated_db: SQLiteRepository,
) -> None:
    server = _make_server(migrated_db)
    tools = await server.list_tools()
    names = {tool.name for tool in tools}
    assert names == EXPECTED_TOOLS
    for name in EXPECTED_TOOLS:
        tool = next(t for t in tools if t.name == name)
        assert tool.inputSchema is not None
        assert tool.outputSchema is not None


@pytest.mark.asyncio
async def test_old_recovery_contract_is_unchanged(
    migrated_db: SQLiteRepository,
) -> None:
    await _seed_wellness(migrated_db)
    server = _make_server(migrated_db)

    result = await _invoke(server, "get_recovery_status", target_date=AS_OF.isoformat())

    assert result["schema_version"] == "1.0"
    assert set(result) == OLD_RECOVERY_KEYS


@pytest.mark.asyncio
async def test_recovery_quality_tool_reports_unknown_hrv_without_claims(
    migrated_db: SQLiteRepository,
) -> None:
    await _seed_wellness(migrated_db)
    server = _make_server(migrated_db)

    result = await _invoke(server, "get_recovery_quality", target_date=AS_OF.isoformat())

    assert result["schema_version"] == "1.0"
    assert result["as_of"] == AS_OF.isoformat()
    assert result["timezone"] == "UTC"
    assert result["method"] == "mean_non_null_28d"
    hrv = result["hrv"]
    assert hrv["value"] == 80
    assert hrv["unit"] == "ms"
    assert hrv["observed_date"] == AS_OF.isoformat()
    assert hrv["metric_type"] is None
    assert hrv["type_known"] is False
    assert hrv["baseline"] == {
        "method": "mean_non_null_28d",
        "start_date": None,
        "end_date": None,
        "sample_count": 0,
        "mean": None,
        "sufficient": False,
    }
    assert hrv["deviation"] is None
    assert hrv["reasons"] == ["hrv_type_unknown"]
    assert result["resting_hr"]["value"] == 50
    assert "metric_type" not in result["resting_hr"]
    assert "type_known" not in result["resting_hr"]
    assert result["sleep"]["value"] == 7.5
    assert "metric_type" not in result["sleep"]
    assert "type_known" not in result["sleep"]


@pytest.mark.asyncio
async def test_data_quality_tool_separates_as_of_observations_from_current_metadata(
    migrated_db: SQLiteRepository,
) -> None:
    await _seed_wellness(migrated_db)
    attempt = await migrated_db.start_dataset_attempt(
        dataset="wellness",
        request_kind="scheduled",
        requested_start=date(2026, 8, 1),
        requested_end=AS_OF,
    )
    await migrated_db.finish_dataset_attempt(attempt.id or 0, "clean")
    server = _make_server(migrated_db)

    result = await _invoke(server, "get_data_quality", as_of=AS_OF.isoformat())

    assert result["schema_version"] == "1.0"
    assert result["as_of"] == AS_OF.isoformat()
    assert result["operational_metadata_is_current"] is True
    assert set(result["observations"]) == {"wellness", "activities"}
    assert set(result["operational"]) == {"wellness", "activities"}

    wellness_observation = result["observations"]["wellness"]
    assert wellness_observation["last_observed_date"] == AS_OF.isoformat()
    assert wellness_observation["freshness"] == "fresh"
    assert wellness_observation["observed_record_count"] == 20
    assert wellness_observation["missing_field_counts"]["hrv"] == 0
    assert wellness_observation["covered_days"] == 11
    assert wellness_observation["observed_days_within_coverage"] == 11
    assert wellness_observation["gap_days"] == 0
    assert "covered_days" not in result["observations"]["activities"]

    wellness_operational = result["operational"]["wellness"]
    assert wellness_operational["status"] == "clean"
    assert wellness_operational["last_attempt"]["outcome"] == "clean"
    assert wellness_operational["last_attempt"]["request_kind"] == "scheduled"
    assert wellness_operational["last_scheduled_attempt"]["request_kind"] == "scheduled"
    assert wellness_operational["coverage"] == [{"start": "2026-08-01", "end": AS_OF.isoformat()}]
    assert wellness_operational["covered_through"] == AS_OF.isoformat()

    # No attempt metadata was written for activities: operational state
    # is unknown, and no observation claim is invented from that absence.
    assert result["operational"]["activities"]["status"] == "unknown"
    assert result["observations"]["activities"]["freshness"] == "unknown"


@pytest.mark.asyncio
async def test_data_quality_tool_uses_as_of_not_future_records(
    migrated_db: SQLiteRepository,
) -> None:
    await _seed_wellness(migrated_db)
    await migrated_db.persist_page(
        raw_payloads=[],
        activities=[],
        wellness=[
            DailyWellness(
                date=date(2026, 8, 20),
                resting_hr=40,
                hrv=200,
                hrv_type="sdnn",
                sleep_duration=9.0,
            )
        ],
        streams={},
        cursor=None,
    )
    server = _make_server(migrated_db)

    result = await _invoke(server, "get_data_quality", as_of=AS_OF.isoformat())

    assert result["observations"]["wellness"]["last_observed_date"] == AS_OF.isoformat()
    assert result["observations"]["wellness"]["observed_record_count"] == 20


@pytest.mark.asyncio
async def test_data_quality_invalid_date_becomes_runtime_error(
    migrated_db: SQLiteRepository,
) -> None:
    server = _make_server(migrated_db)
    tool = await _tool(server, "get_data_quality")
    with pytest.raises(RuntimeError):
        await tool.run({"as_of": "not-a-date"})


@pytest.mark.asyncio
async def test_trail_race_evidence_is_old_contract_without_probability_fields(
    migrated_db: SQLiteRepository,
) -> None:
    server = _make_server(migrated_db)
    race_date = (datetime.now(tz=UTC).date() + timedelta(days=30)).isoformat()

    legacy = await _invoke(
        server,
        "get_trail_race_readiness",
        race_date=race_date,
        distance_m=35000.0,
        elevation_gain_m=1600.0,
    )
    evidence = await _invoke(
        server,
        "get_trail_race_evidence",
        race_date=race_date,
        distance_m=35000.0,
        elevation_gain_m=1600.0,
    )

    assert evidence["schema_version"] == "1.0"
    assert "probability_lower_percent" not in evidence
    assert "probability_upper_percent" not in evidence
    expected = {
        key: value
        for key, value in legacy.items()
        if key not in {"probability_lower_percent", "probability_upper_percent"}
    }
    expected["schema_version"] = "1.0"
    assert evidence == expected

    tools = await server.list_tools()
    tool = next(t for t in tools if t.name == "get_trail_race_evidence")
    properties = tool.inputSchema["properties"]
    assert set(properties) == {"race_date", "distance_m", "elevation_gain_m"}


@pytest.mark.asyncio
async def test_recovery_quality_serializes_nested_metric_contract(
    migrated_db: SQLiteRepository,
) -> None:
    await _seed_wellness(migrated_db)
    server = _make_server(migrated_db)

    result = await _invoke(server, "get_recovery_quality", target_date=AS_OF.isoformat())

    assert set(result["hrv"]) == {
        "value",
        "unit",
        "observed_date",
        "age_days",
        "metric_type",
        "type_known",
        "baseline",
        "deviation",
        "freshness",
        "reasons",
    }
    assert set(result["resting_hr"]["baseline"]) == {
        "method",
        "start_date",
        "end_date",
        "sample_count",
        "mean",
        "sufficient",
    }
    assert result["hrv"]["age_days"] == 0
    assert result["hrv"]["freshness"] == "fresh"
    assert isinstance(result["as_of"], str)
    assert datetime.fromisoformat(result["as_of"]).date() == AS_OF
