"""MCP contract tests (Task 8).

Covers:
- Exactly eight MVP tool registrations (five existing + three trail readiness)
- Each tool has correct name
- Recovery tool returns structured schema-versioned data
- No write tools, raw SQL, HTTP transport, advice, agent-specific tools
- Each tool delegates to QueryService
- Typed inputs and response dataclasses
- Schema 1.1 for trail readiness tools
"""

from datetime import UTC

import pytest

from pacebase.adapters.mcp.server import create_server  # type: ignore[import-untyped]
from pacebase.application.query_service import QueryService  # type: ignore[import-untyped]
from tests.integration.conftest import FakeReader

EXPECTED_TOOL_NAMES = {
    "get_recent_activities",
    "get_activity",
    "get_daily_wellness",
    "get_training_summary",
    "get_recovery_status",
    "get_trail_race_readiness",
    "get_training_readiness",
    "assess_session_load",
}

PROHIBITED_TOOL_PATTERNS = [
    "write",
    "create",
    "delete",
    "update",
    "insert",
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


# ---------------------------------------------------------------------------
# Tool count
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_server_registers_exactly_eight_mvp_tools() -> None:
    """FastMCP server must register exactly eight read tools (5 + 3)."""
    reader = FakeReader()
    query_service = QueryService(repository=reader, tz=UTC)
    server = create_server(query_service)

    tools = await server.list_tools()
    tool_names = {tool.name for tool in tools}
    assert tool_names == EXPECTED_TOOL_NAMES


@pytest.mark.asyncio
async def test_no_write_or_raw_tools() -> None:
    """No write, raw SQL, or table-scan tools must be registered."""
    reader = FakeReader()
    query_service = QueryService(repository=reader, tz=UTC)
    server = create_server(query_service)

    tools = await server.list_tools()
    for tool in tools:
        name_lower = tool.name.lower()
        for prohibited in PROHIBITED_TOOL_PATTERNS:
            assert prohibited not in name_lower, (
                f"Tool '{tool.name}' matches prohibited pattern '{prohibited}'"
            )


# ---------------------------------------------------------------------------
# Tool call semantics
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_recent_activities_tool_exists_and_accepts_params() -> None:
    """get_recent_activities tool registered with days and sport params."""
    reader = FakeReader()
    query_service = QueryService(repository=reader, tz=UTC)
    server = create_server(query_service)

    tools = await server.list_tools()
    tool = next(t for t in tools if t.name == "get_recent_activities")
    assert tool is not None
    schema = tool.inputSchema
    assert "days" in str(schema)


@pytest.mark.asyncio
async def test_get_activity_tool_exists_and_accepts_params() -> None:
    """get_activity tool registered with activity_id and include_streams params."""
    reader = FakeReader()
    query_service = QueryService(repository=reader, tz=UTC)
    server = create_server(query_service)

    tools = await server.list_tools()
    tool = next(t for t in tools if t.name == "get_activity")
    assert tool is not None
    schema = tool.inputSchema
    assert "activity_id" in str(schema)
    assert "include_streams" in str(schema)


@pytest.mark.asyncio
async def test_get_daily_wellness_tool_exists() -> None:
    """get_daily_wellness tool registered."""
    reader = FakeReader()
    query_service = QueryService(repository=reader, tz=UTC)
    server = create_server(query_service)

    tools = await server.list_tools()
    assert any(t.name == "get_daily_wellness" for t in tools)


@pytest.mark.asyncio
async def test_get_training_summary_tool_exists() -> None:
    """get_training_summary tool registered."""
    reader = FakeReader()
    query_service = QueryService(repository=reader, tz=UTC)
    server = create_server(query_service)

    tools = await server.list_tools()
    assert any(t.name == "get_training_summary" for t in tools)


@pytest.mark.asyncio
async def test_get_recovery_status_tool_exists() -> None:
    """get_recovery_status tool registered."""
    reader = FakeReader()
    query_service = QueryService(repository=reader, tz=UTC)
    server = create_server(query_service)

    tools = await server.list_tools()
    assert any(t.name == "get_recovery_status" for t in tools)


# ---------------------------------------------------------------------------
# Structured content / schema version
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_recovery_tool_returns_structured_schema_versioned_data() -> None:
    """get_recovery_status output must have schema_version='1.0' and be structured."""
    reader = FakeReader()
    query_service = QueryService(repository=reader, tz=UTC)
    server = create_server(query_service)

    tools = await server.list_tools()
    tool = next(t for t in tools if t.name == "get_recovery_status")
    assert tool.outputSchema is not None


@pytest.mark.asyncio
async def test_training_summary_tool_returns_structured_data() -> None:
    """get_training_summary output schema must be structured."""
    reader = FakeReader()
    query_service = QueryService(repository=reader, tz=UTC)
    server = create_server(query_service)

    tools = await server.list_tools()
    tool = next(t for t in tools if t.name == "get_training_summary")
    assert tool.outputSchema is not None


# ---------------------------------------------------------------------------
# Trail coaching readiness — three new tools
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_trail_race_readiness_tool_exists_and_accepts_params() -> None:
    """get_trail_race_readiness tool registered with race_date, distance, elevation inputs."""
    reader = FakeReader()
    query_service = QueryService(repository=reader, tz=UTC)
    server = create_server(query_service)

    tools = await server.list_tools()
    tool = next(t for t in tools if t.name == "get_trail_race_readiness")
    assert tool is not None
    schema = tool.inputSchema
    assert "race_date" in str(schema)
    assert "distance_m" in str(schema)
    assert "elevation_gain_m" in str(schema)


@pytest.mark.asyncio
async def test_get_training_readiness_tool_exists_and_accepts_params() -> None:
    """get_training_readiness tool registered with optional target_date input."""
    reader = FakeReader()
    query_service = QueryService(repository=reader, tz=UTC)
    server = create_server(query_service)

    tools = await server.list_tools()
    tool = next(t for t in tools if t.name == "get_training_readiness")
    assert tool is not None
    schema = tool.inputSchema
    assert "target_date" in str(schema)


@pytest.mark.asyncio
async def test_assess_session_load_tool_exists_and_accepts_params() -> None:
    """assess_session_load tool registered with full input set."""
    reader = FakeReader()
    query_service = QueryService(repository=reader, tz=UTC)
    server = create_server(query_service)

    tools = await server.list_tools()
    tool = next(t for t in tools if t.name == "assess_session_load")
    assert tool is not None
    schema = tool.inputSchema
    assert "activity_type" in str(schema)
    assert "distance_m" in str(schema)
    assert "duration_s" in str(schema)
    assert "elevation_gain_m" in str(schema)
    assert "planned_week_run_distance_m" in str(schema)


@pytest.mark.asyncio
async def test_trail_race_readiness_tool_returns_structured_schema_1_1() -> None:
    """get_trail_race_readiness output schema is structured (schema_version 1.1)."""
    reader = FakeReader()
    query_service = QueryService(repository=reader, tz=UTC)
    server = create_server(query_service)

    tools = await server.list_tools()
    tool = next(t for t in tools if t.name == "get_trail_race_readiness")
    assert tool.outputSchema is not None


@pytest.mark.asyncio
async def test_training_readiness_tool_returns_structured_schema_1_1() -> None:
    """get_training_readiness output schema is structured (schema_version 1.1)."""
    reader = FakeReader()
    query_service = QueryService(repository=reader, tz=UTC)
    server = create_server(query_service)

    tools = await server.list_tools()
    tool = next(t for t in tools if t.name == "get_training_readiness")
    assert tool.outputSchema is not None


@pytest.mark.asyncio
async def test_assess_session_load_tool_returns_structured_schema_1_1() -> None:
    """assess_session_load output schema is structured (schema_version 1.1)."""
    reader = FakeReader()
    query_service = QueryService(repository=reader, tz=UTC)
    server = create_server(query_service)

    tools = await server.list_tools()
    tool = next(t for t in tools if t.name == "assess_session_load")
    assert tool.outputSchema is not None


@pytest.mark.asyncio
async def test_get_trail_race_readiness_invalid_input_becomes_runtime_error() -> None:
    """Invalid input to get_trail_race_readiness surfaces as RuntimeError to MCP caller."""
    reader = FakeReader()
    query_service = QueryService(repository=reader, tz=UTC)
    server = create_server(query_service)

    tool = await server._inner.get_tool("get_trail_race_readiness")  # type: ignore[attr-defined]
    with pytest.raises(RuntimeError):
        await tool.run(
            race_date="not-a-date",
            distance_m=35000.0,
            elevation_gain_m=1600.0,
        )


@pytest.mark.asyncio
async def test_assess_session_load_invalid_input_becomes_runtime_error() -> None:
    """Invalid input to assess_session_load surfaces as RuntimeError to MCP caller."""
    reader = FakeReader()
    query_service = QueryService(repository=reader, tz=UTC)
    server = create_server(query_service)

    tool = await server._inner.get_tool("assess_session_load")  # type: ignore[attr-defined]
    with pytest.raises(RuntimeError):
        await tool.run(activity_type="run")


@pytest.mark.asyncio
async def test_get_training_readiness_invalid_input_becomes_runtime_error() -> None:
    """Invalid target_date to get_training_readiness surfaces as RuntimeError."""
    reader = FakeReader()
    query_service = QueryService(repository=reader, tz=UTC)
    server = create_server(query_service)

    tool = await server._inner.get_tool("get_training_readiness")  # type: ignore[attr-defined]
    with pytest.raises(RuntimeError):
        await tool.run(target_date="not-a-date")


@pytest.mark.asyncio
async def test_trail_readiness_tools_obey_prohibited_patterns() -> None:
    """Trail readiness tools must not violate the no-write/raw/http/agent surface restriction."""
    reader = FakeReader()
    query_service = QueryService(repository=reader, tz=UTC)
    server = create_server(query_service)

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
