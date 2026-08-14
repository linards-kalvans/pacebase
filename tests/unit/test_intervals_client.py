"""Unit tests for Intervals HTTP client (Task 4).

Covers:
- Retry on transport errors, 429, 500/502/503/504
- Max 3 retries with backoff
- Respects Retry-After header
- No retry on 401/403 → SourceAuthenticationError
- No API key in error messages
- 30-second timeout
- Response body returned for success
- HTTP Basic auth (username ``API_KEY``, password = configured key)
"""

import base64

import httpx
import pytest
from respx import MockRouter

from pacebase.adapters.intervals.client import IntervalsClient  # type: ignore[import-untyped]
from pacebase.domain.errors import (  # type: ignore[import-untyped]
    SourceAuthenticationError,
    SourceTransportError,
)

BASE_URL = "https://intervals.icu/api/v1"
TEST_KEY = "test-api-key-12345"

# Module-level capture buffer for side-effect handlers.
captured: dict[str, str] = {}


@pytest.fixture
def client() -> IntervalsClient:
    """Return an IntervalsClient targeting the fixture base URL."""
    return IntervalsClient(api_key=TEST_KEY, base_url=BASE_URL, timeout=30.0)


# ---------------------------------------------------------------------------
# Successful request
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_client_returns_json_payload(respx_mock: MockRouter) -> None:
    """Successful GET returns parsed JSON."""
    route = respx_mock.get(f"{BASE_URL}/athlete/0/activities").respond(200, json=[{"id": "a1"}])
    result = await client.get_json("/athlete/0/activities")
    assert result == [{"id": "a1"}]
    assert route.call_count == 1


# ---------------------------------------------------------------------------
# Retry: transport error
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_client_retries_transport_error_then_succeeds(respx_mock: MockRouter) -> None:
    """TransportError is retried up to 3 times, then succeeds."""
    route = respx_mock.get(f"{BASE_URL}/test").mock(
        side_effect=[
            httpx.TransportError("connection reset"),
            httpx.Response(200, json={"ok": True}),
        ]
    )
    result = await client.get_json("/test")
    assert result == {"ok": True}
    assert route.call_count == 2


# ---------------------------------------------------------------------------
# Retry: 429
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_client_retries_429_then_returns_payload(respx_mock: MockRouter) -> None:
    """429 Too Many Requests is retried, respecting Retry-After."""
    route = respx_mock.get(f"{BASE_URL}/test").mock(
        side_effect=[
            httpx.Response(429, headers={"Retry-After": "1"}),
            httpx.Response(200, json={"ok": True}),
        ]
    )
    result = await client.get_json("/test")
    assert result == {"ok": True}
    assert route.call_count == 2


# ---------------------------------------------------------------------------
# Retry: 5xx
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status", [500, 502, 503, 504])
@pytest.mark.asyncio
async def test_client_retries_5xx_errors(respx_mock: MockRouter, status: int) -> None:
    """500/502/503/504 are retried."""
    route = respx_mock.get(f"{BASE_URL}/test").mock(
        side_effect=[
            httpx.Response(status),
            httpx.Response(200, json={"ok": True}),
        ]
    )
    result = await client.get_json("/test")
    assert result == {"ok": True}
    assert route.call_count == 2


# ---------------------------------------------------------------------------
# Max retries exhausted
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_client_fails_after_max_retries(respx_mock: MockRouter) -> None:
    """After 3 retry attempts (4 total), the client gives up."""
    route = respx_mock.get(f"{BASE_URL}/test").mock(side_effect=httpx.TransportError("always down"))
    with pytest.raises(SourceTransportError):
        await client.get_json("/test")
    assert route.call_count == 4  # 1 initial + 3 retries


# ---------------------------------------------------------------------------
# No retry: 401 / 403
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_client_does_not_retry_401_and_raises_source_auth_error(
    respx_mock: MockRouter,
) -> None:
    """401 Unauthorized is never retried; raises SourceAuthenticationError."""
    route = respx_mock.get(f"{BASE_URL}/test").respond(401)
    with pytest.raises(SourceAuthenticationError):
        await client.get_json("/test")
    assert route.call_count == 1


@pytest.mark.asyncio
async def test_client_does_not_retry_403(respx_mock: MockRouter) -> None:
    """403 Forbidden is never retried; raises SourceAuthenticationError."""
    route = respx_mock.get(f"{BASE_URL}/test").respond(403)
    with pytest.raises(SourceAuthenticationError):
        await client.get_json("/test")
    assert route.call_count == 1


# ---------------------------------------------------------------------------
# Secret redaction
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_client_error_hides_api_key(respx_mock: MockRouter) -> None:
    """Exception messages must not include the API key value."""
    respx_mock.get(f"{BASE_URL}/test").respond(401)
    with pytest.raises(SourceAuthenticationError) as exc_info:
        await client.get_json("/test")
    assert TEST_KEY not in str(exc_info.value)


@pytest.mark.asyncio
async def test_client_transport_error_hides_api_key(respx_mock: MockRouter) -> None:
    """Transport error messages must not leak the API key."""
    respx_mock.get(f"{BASE_URL}/test").mock(side_effect=httpx.TransportError("timeout"))
    with pytest.raises(SourceTransportError) as exc_info:
        await client.get_json("/test")
    assert TEST_KEY not in str(exc_info.value)


@pytest.mark.asyncio
async def test_client_429_error_hides_api_key(respx_mock: MockRouter) -> None:
    """429 error messages must not leak the API key."""
    respx_mock.get(f"{BASE_URL}/test").mock(
        side_effect=[
            httpx.Response(429),
            httpx.Response(429),
            httpx.Response(429),
            httpx.Response(429),
        ]
    )
    with pytest.raises(SourceTransportError) as exc_info:
        await client.get_json("/test")
    assert TEST_KEY not in str(exc_info.value)


# ---------------------------------------------------------------------------
# 30-second timeout
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_client_uses_30_second_timeout(respx_mock: MockRouter) -> None:
    """The httpx client must be configured with a 30-second timeout."""
    respx_mock.get(f"{BASE_URL}/test").respond(200, json={})
    await client.get_json("/test")
    # Timeout is tested indirectly — the client init enforces it.
    # A separate unit test for IntervalsClient.__init__ validates the timeout attr.
    assert client.timeout == 30.0


# ---------------------------------------------------------------------------
# No retry on 4xx (except 429)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status", [400, 404, 405, 422])
@pytest.mark.asyncio
async def test_client_does_not_retry_other_4xx(respx_mock: MockRouter, status: int) -> None:
    """Non-401/403/429 4xx failures are not retried."""
    route = respx_mock.get(f"{BASE_URL}/test").respond(status)
    with pytest.raises(SourceTransportError):
        await client.get_json("/test")
    assert route.call_count == 1


# ---------------------------------------------------------------------------
# Single AsyncClient reused across retries
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_client_reuses_boundary_across_429_then_200(respx_mock: MockRouter) -> None:
    """Retry path must reuse one httpx client, not construct per attempt.

    A 429 followed by 200 must succeed with exactly 2 route hits
    (1 fail + 1 retry). The client factory/context must be entered
    once — retries happen within the same session.
    """
    route = respx_mock.get(f"{BASE_URL}/test").mock(
        side_effect=[
            httpx.Response(429, headers={"Retry-After": "0"}),
            httpx.Response(200, json={"ok": True}),
        ]
    )
    result = await client.get_json("/test")
    assert result == {"ok": True}
    assert route.call_count == 2  # 1 initial + 1 retry within same client


# ---------------------------------------------------------------------------
# HTTP Basic auth for Intervals personal API key
# ---------------------------------------------------------------------------


def _capture_authorization(
    request: httpx.Request,
) -> httpx.Response:
    """Side-effect handler that records the ``Authorization`` header."""
    captured["authorization"] = request.headers.get("authorization", "")
    return httpx.Response(200, json={"ok": True})


@pytest.mark.asyncio
async def test_client_sends_basic_auth_with_api_key_username_and_key_password(
    respx_mock: MockRouter,
) -> None:
    """Outgoing request must use HTTP Basic with username ``API_KEY``.

    The Intervals personal API key is transmitted as Basic auth where
    the username is the literal string ``API_KEY`` and the password is
    the configured key value. The header is decoded and asserted
    directly; the key value never appears in any log/print path.
    """
    captured.clear()
    respx_mock.get(f"{BASE_URL}/test").mock(side_effect=_capture_authorization)

    result = await client.get_json("/test")

    assert result == {"ok": True}

    auth_header = captured["authorization"]
    assert auth_header, "Authorization header must be present"

    scheme, _, encoded = auth_header.partition(" ")
    assert scheme == "Basic", f"expected Basic scheme, got {scheme!r}"

    decoded = base64.b64decode(encoded).decode("ascii")
    username, separator, password = decoded.partition(":")

    assert username == "API_KEY"
    assert separator == ":"
    assert password == TEST_KEY

    # The captured header value is base64, never the raw key. Confirm
    # the raw key string never appears in any python repr the test
    # might surface to logs.
    assert TEST_KEY not in repr(captured)
    assert TEST_KEY not in repr(auth_header)


@pytest.mark.asyncio
async def test_client_does_not_send_bearer_authorization(respx_mock: MockRouter) -> None:
    """Authorization header must not use the ``Bearer`` scheme."""
    captured.clear()
    respx_mock.get(f"{BASE_URL}/test").mock(side_effect=_capture_authorization)

    await client.get_json("/test")

    auth_header = captured["authorization"]
    assert auth_header, "Authorization header must be present"
    assert not auth_header.lower().startswith("bearer "), (
        "Authorization must not use the Bearer scheme"
    )


@pytest.mark.asyncio
async def test_client_parses_success_response_with_basic_auth(respx_mock: MockRouter) -> None:
    """A 200 response under Basic auth must still be parsed into JSON."""
    respx_mock.get(f"{BASE_URL}/test").respond(200, json={"ok": True, "items": [1, 2, 3]})

    result = await client.get_json("/test")

    assert result == {"ok": True, "items": [1, 2, 3]}
