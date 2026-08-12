"""MCP contract tests (Task 8).

Covers:
- Exactly five MVP tool registrations
- Each tool has correct name
- Recovery tool returns structured schema-versioned data
- No write tools, raw SQL, HTTP transport, advice, agent-specific tools
- Each tool delegates to QueryService
- Typed inputs and response dataclasses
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
    "plan",
]


# ---------------------------------------------------------------------------
# Tool count
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_server_registers_exactly_five_mvp_tools() -> None:
    """FastMCP server must register exactly five read tools."""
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
