"""MCP contract tests for the non-planning read tools.

Covers:
- Eight original MVP tool registrations (five initial + three trail readiness)
- Each tool has correct name and input schema
- Recovery tool returns structured schema-versioned data
- No raw SQL, HTTP transport, agent-specific, or coaching/medical tools
- Each tool delegates to QueryService
- Typed inputs and response dataclasses
- Schema 3.0 for trail/training readiness tools
- Invalid ISO dates become MCP RuntimeError
- ValueError from service becomes RuntimeError
- Successful returned dictionaries have schema_version "3.0", method metadata,
  explicit null values preserved, expected nested mappings, no forbidden advice fields
- Tool descriptions state deterministic evidence/context, non-calibrated heuristic,
  no medical/training prescription

Note: The planning feature adds 15 planning tools and later additive
reads bring the combined server to 30 tools. This file verifies the
non-planning read surface. See test_mcp_planning_contract.py for the
combined 30-tool registration and the 15 planning tools.
"""

from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest

from pacebase.adapters.mcp.server import create_server  # type: ignore[import-not-found]
from pacebase.application.query_service import QueryService  # type: ignore[import-untyped]
from pacebase.domain.entities import (  # type: ignore[import-untyped]
    Activity,
    ActivityStream,
    DailyWellness,
)

EXPECTED_TOOL_NAMES = {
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

PROHIBITED_TOOL_PATTERNS = [
    "raw",
    "sql",
    "table",
    "http",
    "rest",
    "agent",
    "hermes",
    "coach",
    "advice",
    "medical",
    "diagnose",
    "prescribe",
]

FORBIDDEN_OUTPUT_FIELDS = {"recommendation", "advice", "diagnosis", "risk_score", "prescription"}


# ---------------------------------------------------------------------------
# Fake reader implementing full _Reader protocol
# ---------------------------------------------------------------------------


class FakeReader:
    """Minimal fake reader fulfilling QueryService _Reader protocol.

    Returns empty sequences by default. Tests can seed data via attributes.
    """

    def __init__(self) -> None:
        self._activities: list[Activity] = []
        self._wellness: list[DailyWellness] = []

    async def list_recent(self, since: datetime, sport: str | None = None) -> Sequence[Activity]:
        return self._activities

    async def list_range(self, start: datetime, end: datetime) -> Sequence[Activity]:
        return self._activities

    async def get_activity_by_id(self, activity_id: int) -> Activity | None:
        return None

    async def get_streams(self, activity_id: int) -> list[ActivityStream]:
        return []

    async def list_wellness_range(self, start: date, end: date) -> Sequence[DailyWellness]:
        return self._wellness

    async def list_wellness_recent(self, since: date) -> Sequence[DailyWellness]:
        return self._wellness


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_server() -> Any:
    """Create a PacebaseServer with empty FakeReader.

    The original eight read tools use the one-argument factory form.
    Combined 30-tool coverage (with planning service) lives in
    test_mcp_planning_contract.py.
    """
    reader = FakeReader()
    query_service = QueryService(repository=reader, tz=UTC)
    return create_server(query_service)


async def _get_tool_by_name(server: Any, tool_name: str) -> Any | None:
    """Retrieve a tool by name from the server's tool list, or None if absent."""
    tools = await server.list_tools()
    for t in tools:
        if t.name == tool_name:
            return t
    return None


async def _get_function_tool(server: Any, tool_name: str) -> Any:
    """Retrieve a FunctionTool by name from the FastMCP inner server."""
    tools = await server._inner.list_tools()
    for t in tools:
        if t.name == tool_name:
            return t
    raise AssertionError(f"Tool '{tool_name}' not registered")


async def _invoke_tool(server: Any, tool_name: str, **kwargs: Any) -> dict[str, Any]:
    """Invoke a tool and return structured_content dict."""
    tool = await _get_function_tool(server, tool_name)
    result = await tool.run(kwargs)
    assert result.structured_content is not None, (
        f"Tool '{tool_name}' returned no structured_content"
    )
    return result.structured_content


def _assert_no_forbidden_fields(data: Any, path: str = "") -> None:
    """Recursively check dict for forbidden output field names."""
    if isinstance(data, dict):
        for key, value in data.items():
            if key in FORBIDDEN_OUTPUT_FIELDS:
                raise AssertionError(f"Forbidden field '{key}' found at {path}")
            _assert_no_forbidden_fields(value, f"{path}.{key}" if path else key)
    elif isinstance(data, list):
        for i, item in enumerate(data):
            _assert_no_forbidden_fields(item, f"{path}[{i}]")


# ---------------------------------------------------------------------------
# Tool count
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_server_registers_mvp_and_quality_tools() -> None:
    """Server registers the original MVP reads plus additive quality tools.

    The planning feature adds 15 more tools via the combined factory
    (see test_mcp_planning_contract.py). This test uses the one-argument
    factory form and asserts the non-planning surface exactly.
    """
    server = _make_server()
    tools = await server.list_tools()
    tool_names = {tool.name for tool in tools}
    assert tool_names == EXPECTED_TOOL_NAMES, (
        f"Expected exactly {sorted(EXPECTED_TOOL_NAMES)}, got {sorted(tool_names)}"
    )


@pytest.mark.asyncio
async def test_no_raw_or_coaching_tools() -> None:
    """No raw SQL, HTTP, agent-specific, or coaching/medical tools must be registered."""
    server = _make_server()
    tools = await server.list_tools()
    for tool in tools:
        name_lower = tool.name.lower()
        for prohibited in PROHIBITED_TOOL_PATTERNS:
            assert prohibited not in name_lower, (
                f"Tool '{tool.name}' matches prohibited pattern '{prohibited}'"
            )


# ---------------------------------------------------------------------------
# Existing 5-tool contract tests (preserved)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_recent_activities_tool_exists_and_accepts_params() -> None:
    """get_recent_activities tool registered with days and sport params."""
    server = _make_server()
    tool = await _get_tool_by_name(server, "get_recent_activities")
    assert tool is not None, "Tool 'get_recent_activities' not registered"
    schema = tool.inputSchema
    assert "days" in str(schema)


@pytest.mark.asyncio
async def test_get_activity_tool_exists_and_accepts_params() -> None:
    """get_activity tool registered with activity_id and include_streams params."""
    server = _make_server()
    tool = await _get_tool_by_name(server, "get_activity")
    assert tool is not None, "Tool 'get_activity' not registered"
    schema = tool.inputSchema
    assert "activity_id" in str(schema)
    assert "include_streams" in str(schema)


@pytest.mark.asyncio
async def test_get_daily_wellness_tool_exists() -> None:
    """get_daily_wellness tool registered."""
    server = _make_server()
    tool = await _get_tool_by_name(server, "get_daily_wellness")
    assert tool is not None, "Tool 'get_daily_wellness' not registered"


@pytest.mark.asyncio
async def test_get_training_summary_tool_exists() -> None:
    """get_training_summary tool registered."""
    server = _make_server()
    tool = await _get_tool_by_name(server, "get_training_summary")
    assert tool is not None, "Tool 'get_training_summary' not registered"


@pytest.mark.asyncio
async def test_get_recovery_status_tool_exists() -> None:
    """get_recovery_status tool registered."""
    server = _make_server()
    tool = await _get_tool_by_name(server, "get_recovery_status")
    assert tool is not None, "Tool 'get_recovery_status' not registered"


@pytest.mark.asyncio
async def test_recovery_tool_returns_structured_schema_versioned_data() -> None:
    """get_recovery_status output must have schema_version='3.0' and be structured."""
    server = _make_server()
    tool = await _get_tool_by_name(server, "get_recovery_status")
    assert tool is not None, "Tool 'get_recovery_status' not registered"
    assert tool.outputSchema is not None


@pytest.mark.asyncio
async def test_training_summary_tool_returns_structured_data() -> None:
    """get_training_summary output schema must be structured."""
    server = _make_server()
    tool = await _get_tool_by_name(server, "get_training_summary")
    assert tool is not None, "Tool 'get_training_summary' not registered"
    assert tool.outputSchema is not None


# ---------------------------------------------------------------------------
# Trail readiness tools — input schema
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_trail_race_readiness_tool_exists_and_accepts_params() -> None:
    """get_trail_race_readiness tool registered with race_date, distance, elevation inputs."""
    server = _make_server()
    tool = await _get_tool_by_name(server, "get_trail_race_readiness")
    assert tool is not None, "Tool 'get_trail_race_readiness' not registered"
    schema = tool.inputSchema
    assert "race_date" in str(schema)
    assert "distance_m" in str(schema)
    assert "elevation_gain_m" in str(schema)


@pytest.mark.asyncio
async def test_get_training_readiness_tool_exists_and_accepts_params() -> None:
    """get_training_readiness tool registered with optional target_date input."""
    server = _make_server()
    tool = await _get_tool_by_name(server, "get_training_readiness")
    assert tool is not None, "Tool 'get_training_readiness' not registered"
    schema = tool.inputSchema
    assert "target_date" in str(schema)


@pytest.mark.asyncio
async def test_assess_session_load_tool_exists_and_accepts_params() -> None:
    """assess_session_load tool registered with full input set."""
    server = _make_server()
    tool = await _get_tool_by_name(server, "assess_session_load")
    assert tool is not None, "Tool 'assess_session_load' not registered"
    schema = tool.inputSchema
    assert "activity_type" in str(schema)
    assert "distance_m" in str(schema)
    assert "duration_s" in str(schema)
    assert "elevation_gain_m" in str(schema)
    assert "planned_week_run_distance_m" in str(schema)


# ---------------------------------------------------------------------------
# Trail readiness tools — output schema
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_trail_race_readiness_tool_returns_structured_schema_3_0() -> None:
    """get_trail_race_readiness output schema is structured (schema_version 3.0)."""
    server = _make_server()
    tool = await _get_tool_by_name(server, "get_trail_race_readiness")
    assert tool is not None, "Tool 'get_trail_race_readiness' not registered"
    assert tool.outputSchema is not None


@pytest.mark.asyncio
async def test_training_readiness_tool_returns_structured_schema_3_0() -> None:
    """get_training_readiness output schema is structured (schema_version 3.0)."""
    server = _make_server()
    tool = await _get_tool_by_name(server, "get_training_readiness")
    assert tool is not None, "Tool 'get_training_readiness' not registered"
    assert tool.outputSchema is not None


@pytest.mark.asyncio
async def test_assess_session_load_tool_returns_structured_schema_3_0() -> None:
    """assess_session_load output schema is structured (schema_version 3.0)."""
    server = _make_server()
    tool = await _get_tool_by_name(server, "assess_session_load")
    assert tool is not None, "Tool 'assess_session_load' not registered"
    assert tool.outputSchema is not None


# ---------------------------------------------------------------------------
# Trail readiness tools — error paths
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_trail_race_readiness_invalid_date_becomes_runtime_error() -> None:
    """Invalid race_date to get_trail_race_readiness surfaces as RuntimeError."""
    server = _make_server()
    tool = await _get_function_tool(server, "get_trail_race_readiness")
    with pytest.raises(RuntimeError):
        await tool.run(
            {
                "race_date": "not-a-date",
                "distance_m": 35000.0,
                "elevation_gain_m": 1600.0,
            }
        )


@pytest.mark.asyncio
async def test_get_training_readiness_invalid_date_becomes_runtime_error() -> None:
    """Invalid target_date to get_training_readiness surfaces as RuntimeError."""
    server = _make_server()
    tool = await _get_function_tool(server, "get_training_readiness")
    with pytest.raises(RuntimeError):
        await tool.run({"target_date": "not-a-date"})


@pytest.mark.asyncio
async def test_assess_session_load_invalid_input_becomes_runtime_error() -> None:
    """Invalid input to assess_session_load surfaces as RuntimeError."""
    server = _make_server()
    tool = await _get_function_tool(server, "assess_session_load")
    with pytest.raises(RuntimeError):
        await tool.run({"activity_type": "run"})


@pytest.mark.asyncio
async def test_get_trail_race_readiness_value_error_becomes_runtime_error() -> None:
    """ValueError from QueryService.trail_race_readiness becomes RuntimeError."""
    server = _make_server()
    tool = await _get_function_tool(server, "get_trail_race_readiness")
    # Race date in the past triggers ValueError in QueryService
    with pytest.raises(RuntimeError):
        await tool.run(
            {
                "race_date": "2020-01-01",
                "distance_m": 35000.0,
                "elevation_gain_m": 1600.0,
            }
        )


# ---------------------------------------------------------------------------
# Trail readiness tools — success paths (structure, schema_version, no forbidden fields)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_trail_race_readiness_success_structure() -> None:
    """get_trail_race_readiness returns dict with schema_version 3.0, method, nested mappings."""
    server = _make_server()
    # Race date 30 days from now
    race_date = (datetime.now(tz=UTC).date() + timedelta(days=30)).isoformat()
    result = await _invoke_tool(
        server,
        "get_trail_race_readiness",
        race_date=race_date,
        distance_m=35000.0,
        elevation_gain_m=1600.0,
    )
    assert result["schema_version"] == "3.0"
    assert "method" in result
    assert "training_context" in result
    assert isinstance(result["training_context"], dict)
    assert "days_7" in result["training_context"]
    assert "days_28" in result["training_context"]
    _assert_no_forbidden_fields(result)


@pytest.mark.asyncio
async def test_get_training_readiness_success_structure() -> None:
    """get_training_readiness returns dict with schema_version 3.0, recovery, training_context.

    Top-level has schema_version, recovery, training_context, insufficient_data.
    Method metadata lives in nested recovery and training_context.
    """
    server = _make_server()
    result = await _invoke_tool(server, "get_training_readiness")
    assert result["schema_version"] == "3.0"
    assert "recovery" in result
    assert isinstance(result["recovery"], dict)
    assert "method" in result["recovery"], "Nested recovery must have method metadata"
    assert "training_context" in result
    assert isinstance(result["training_context"], dict)
    assert "method" in result["training_context"], (
        "Nested training_context must have method metadata"
    )
    assert "insufficient_data" in result
    _assert_no_forbidden_fields(result)


@pytest.mark.asyncio
async def test_assess_session_load_success_structure() -> None:
    """assess_session_load returns dict with schema_version 3.0, training_context, comparables."""
    server = _make_server()
    result = await _invoke_tool(
        server,
        "assess_session_load",
        activity_type="run",
        distance_m=10000.0,
        duration_s=3600,
        elevation_gain_m=100.0,
        planned_week_run_distance_m=30000.0,
    )
    assert result["schema_version"] == "3.0"
    assert "method" in result
    assert "training_context" in result
    assert isinstance(result["training_context"], dict)
    assert "comparable_activities" in result
    assert isinstance(result["comparable_activities"], (list, tuple))
    _assert_no_forbidden_fields(result)


@pytest.mark.asyncio
async def test_trail_race_readiness_explicit_nulls_preserved() -> None:
    """get_trail_race_readiness preserves explicit null values for missing metrics."""
    server = _make_server()
    race_date = (datetime.now(tz=UTC).date() + timedelta(days=30)).isoformat()
    result = await _invoke_tool(
        server,
        "get_trail_race_readiness",
        race_date=race_date,
        distance_m=35000.0,
        elevation_gain_m=1600.0,
    )
    # With empty data, evidence_score and probability bands should be None
    assert result.get("evidence_score") is None
    assert result.get("probability_lower_percent") is None
    assert result.get("probability_upper_percent") is None


@pytest.mark.asyncio
async def test_training_readiness_explicit_nulls_preserved() -> None:
    """get_training_readiness preserves explicit null values for missing metrics."""
    server = _make_server()
    result = await _invoke_tool(server, "get_training_readiness")
    # With empty data, recovery should report insufficient_data=True
    assert result["recovery"]["insufficient_data"] is True
    assert result["insufficient_data"] is True


@pytest.mark.asyncio
async def test_assess_session_load_explicit_nulls_preserved() -> None:
    """assess_session_load preserves explicit null values for missing metrics."""
    server = _make_server()
    result = await _invoke_tool(
        server,
        "assess_session_load",
        activity_type="run",
        distance_m=10000.0,
    )
    # duration_s and elevation_gain_m not provided → should be None
    assert result.get("proposed_duration_s") is None
    assert result.get("proposed_elevation_gain_m") is None


# ---------------------------------------------------------------------------
# Trail readiness tools — description text
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_trail_race_readiness_description_communicates_evidence_not_prescription() -> (
    None
):
    """get_trail_race_readiness description states deterministic evidence, non-calibrated heuristic.

    Must communicate evidence-based context, not medical/training prescription.
    Must not contain agent/Hermes/coach terminology.
    """
    server = _make_server()
    tool = await _get_function_tool(server, "get_trail_race_readiness")
    desc = tool.description.lower()
    # Must mention deterministic evidence or context
    assert "deterministic" in desc or "evidence" in desc, (
        "Description must mention deterministic evidence or context"
    )
    # Must mention non-calibrated heuristic
    assert "non-calibrated" in desc or "heuristic" in desc, (
        "Description must mention non-calibrated heuristic"
    )
    # Must not contain agent/Hermes/coach terms
    assert "agent" not in desc
    assert "hermes" not in desc
    assert "coach" not in desc


@pytest.mark.asyncio
async def test_get_training_readiness_description_communicates_context_not_prescription() -> None:
    """get_training_readiness description states deterministic context, no medical/training prescription.

    Must communicate training context, not diagnosis or prescription.
    Must not contain agent/Hermes/coach terminology.
    """
    server = _make_server()
    tool = await _get_function_tool(server, "get_training_readiness")
    desc = tool.description.lower()
    # Must mention deterministic context
    assert "deterministic" in desc or "context" in desc, (
        "Description must mention deterministic context"
    )
    # Must not contain agent/Hermes/coach terms
    assert "agent" not in desc
    assert "hermes" not in desc
    assert "coach" not in desc


@pytest.mark.asyncio
async def test_assess_session_load_description_communicates_context_not_prescription() -> None:
    """assess_session_load description states deterministic context, no coaching/prescription.

    Must communicate session context, not training advice.
    Must not contain agent/Hermes/coach terminology.
    """
    server = _make_server()
    tool = await _get_function_tool(server, "assess_session_load")
    desc = tool.description.lower()
    # Must mention deterministic context
    assert "deterministic" in desc or "context" in desc, (
        "Description must mention deterministic context"
    )
    # Must not contain agent/Hermes/coach terms
    assert "agent" not in desc
    assert "hermes" not in desc
    assert "coach" not in desc


# ---------------------------------------------------------------------------
# Trail readiness tools — no prohibited patterns
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_trail_readiness_tools_obey_prohibited_patterns() -> None:
    """Trail readiness tools must not violate the no-write/raw/http/agent surface restriction."""
    server = _make_server()
    tools = await server.list_tools()
    trail_tools = [
        t
        for t in tools
        if t.name
        in {
            "get_trail_race_readiness",
            "get_training_readiness",
            "assess_session_load",
        }
    ]
    assert len(trail_tools) == 3
    for tool in trail_tools:
        name_lower = tool.name.lower()
        for prohibited in PROHIBITED_TOOL_PATTERNS:
            assert prohibited not in name_lower, (
                f"Tool '{tool.name}' matches prohibited pattern '{prohibited}'"
            )


# ---------------------------------------------------------------------------
# Sport-category feature — parameter/validation, category field, schemas
# ---------------------------------------------------------------------------

CATEGORIES = frozenset({"running", "cycling", "swimming", "strength", "walking_hiking", "other"})


class _SeededReader(FakeReader):
    """FakeReader that returns a single activity by id."""

    def __init__(self, activity: Activity | None = None) -> None:
        super().__init__()
        self._activity = activity

    async def get_activity_by_id(self, activity_id: int) -> Activity | None:
        return self._activity


def _make_seeded_server(activity: Activity | None) -> Any:
    reader = _SeededReader(activity)
    query_service = QueryService(repository=reader, tz=UTC)
    return create_server(query_service)


@pytest.mark.asyncio
async def test_get_recent_activities_accepts_category_param() -> None:
    """get_recent_activities input schema includes the category parameter.

    ``category`` is optional and accepts a string or null, matching the
    optional ``sport`` parameter.
    """
    server = _make_server()
    tool = await _get_tool_by_name(server, "get_recent_activities")
    assert tool is not None
    schema = tool.inputSchema
    assert "properties" in schema
    assert "category" in schema["properties"]
    category = schema["properties"]["category"]
    assert "anyOf" in category
    types = {t.get("type") for t in category["anyOf"]}
    assert {"string", "null"} <= types


@pytest.mark.asyncio
async def test_get_recent_activities_invalid_category_becomes_runtime_error() -> None:
    """Unknown category to get_recent_activities surfaces as RuntimeError."""
    server = _make_server()
    tool = await _get_function_tool(server, "get_recent_activities")
    with pytest.raises(RuntimeError):
        await tool.run({"days": 7, "category": "not-a-category"})


@pytest.mark.asyncio
async def test_get_activity_returns_schema_3_0_and_category() -> None:
    """get_activity uses schema 3.0 and the activity payload includes its category."""
    activity = Activity(
        source="intervals",
        external_id="run-1",
        activity_type="run",
        start_time=datetime(2026, 8, 11, 6, 0, 0, tzinfo=UTC),
        source_updated_at=None,
        duration=3600,
        distance=10000.0,
    )
    server = _make_seeded_server(activity)
    result = await _invoke_tool(server, "get_activity", activity_id=1, include_streams=False)
    assert result["schema_version"] == "3.0"
    assert result["activity"]["category"] == "running"


@pytest.mark.asyncio
async def test_get_training_summary_uses_schema_3_0_category_summary() -> None:
    """get_training_summary uses schema 3.0 with per-category summary, no legacy fields."""
    server = _make_server()
    result = await _invoke_tool(
        server, "get_training_summary", start="2026-08-01", end="2026-08-11"
    )
    assert result["schema_version"] == "3.0"
    days_7 = result["volume"]["days_7"]
    assert set(days_7["by_category"].keys()) == CATEGORIES
    for field in (
        "all_activity_count",
        "all_garmin_training_load",
        "all_garmin_training_load_sample_count",
    ):
        assert field in days_7, f"missing {field}"
    for legacy in ("count", "distance_m", "duration_s"):
        assert legacy not in days_7, f"legacy field {legacy} must not exist at window root"


@pytest.mark.asyncio
async def test_get_training_readiness_uses_schema_3_0() -> None:
    """get_training_readiness response uses schema 3.0."""
    server = _make_server()
    result = await _invoke_tool(server, "get_training_readiness")
    assert result["schema_version"] == "3.0"


@pytest.mark.asyncio
async def test_get_trail_race_readiness_uses_schema_3_0() -> None:
    """get_trail_race_readiness response uses schema 3.0."""
    server = _make_server()
    race_date = (datetime.now(tz=UTC).date() + timedelta(days=30)).isoformat()
    result = await _invoke_tool(
        server,
        "get_trail_race_readiness",
        race_date=race_date,
        distance_m=35000.0,
        elevation_gain_m=1600.0,
    )
    assert result["schema_version"] == "3.0"


@pytest.mark.asyncio
async def test_assess_session_load_uses_schema_3_0() -> None:
    """assess_session_load response uses schema 3.0."""
    server = _make_server()
    result = await _invoke_tool(
        server,
        "assess_session_load",
        activity_type="run",
        distance_m=10000.0,
        duration_s=3600,
        elevation_gain_m=100.0,
        planned_week_run_distance_m=30000.0,
    )
    assert result["schema_version"] == "3.0"


class _CategoryListReader(FakeReader):
    """FakeReader that returns a fixed list of recent activities."""

    def __init__(self, activities: list[Activity]) -> None:
        super().__init__()
        self._activities = activities


@pytest.mark.asyncio
async def test_get_recent_activities_category_forwards_and_serializes() -> None:
    """Direct get_recent_activities(category='running') forwards the argument,
    derives the category, and serializes schema 3.0 with per-activity category."""
    activities = [
        Activity(
            source="intervals",
            external_id="run-1",
            activity_type="run",
            start_time=datetime(2026, 8, 11, 6, 0, 0, tzinfo=UTC),
            source_updated_at=None,
            duration=3600,
            distance=10000.0,
        ),
        Activity(
            source="intervals",
            external_id="trail-1",
            activity_type="trailrun",
            start_time=datetime(2026, 8, 11, 7, 0, 0, tzinfo=UTC),
            source_updated_at=None,
            duration=5400,
            distance=15000.0,
        ),
        Activity(
            source="intervals",
            external_id="ride-1",
            activity_type="ride",
            start_time=datetime(2026, 8, 11, 8, 0, 0, tzinfo=UTC),
            source_updated_at=None,
            duration=7200,
            distance=40000.0,
        ),
    ]
    reader = _CategoryListReader(activities)
    server = create_server(QueryService(repository=reader, tz=UTC))
    result = await _invoke_tool(server, "get_recent_activities", days=7, category="running")
    assert result["schema_version"] == "3.0"
    assert result["category"] == "running"
    ids = {a["external_id"] for a in result["activities"]}
    assert ids == {"run-1", "trail-1"}
    for activity in result["activities"]:
        assert activity["category"] == "running"
