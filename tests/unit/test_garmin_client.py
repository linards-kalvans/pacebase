import httpx
import pytest

from pacebase.adapters.garmin.client import GarminClient
from pacebase.domain.errors import SourceAuthenticationError


@pytest.mark.asyncio
async def test_token_and_json(monkeypatch):
    seen = []

    async def request(self, method, url, **kwargs):
        seen.append((method, url, kwargs))
        if method == "POST":
            return httpx.Response(200, text="token-value")
        return httpx.Response(200, json={"ok": True})

    monkeypatch.setattr(httpx.AsyncClient, "request", request)
    client = GarminClient(api_key="secret")
    assert await client.get_json("/test") == {"ok": True}
    assert await client.get_json("/test") == {"ok": True}
    assert [item[0] for item in seen] == ["POST", "GET", "GET"]
    assert seen[1][2]["headers"]["Authorization"] == "Bearer token-value"


@pytest.mark.asyncio
async def test_auth_failure_does_not_expose_secret(monkeypatch):
    async def request(self, method, url, **kwargs):
        return httpx.Response(401, text="secret")

    monkeypatch.setattr(httpx.AsyncClient, "request", request)
    with pytest.raises(SourceAuthenticationError) as error:
        await GarminClient(api_key="secret").get_json("/test")
    assert "secret" not in str(error.value)


@pytest.mark.asyncio
async def test_no_content_and_retry(monkeypatch):
    responses = iter([httpx.Response(200, text="token"), httpx.Response(429), httpx.Response(204)])
    sleeps = []

    async def request(self, method, url, **kwargs):
        return next(responses)

    async def sleep(delay):
        sleeps.append(delay)

    monkeypatch.setattr(httpx.AsyncClient, "request", request)
    assert await GarminClient(api_key="key", sleep=sleep).get_json("/test") is None
    assert sleeps == [1]


@pytest.mark.parametrize("key", ["", "bad\nkey", "é", "bad key"])
def test_invalid_key(key):
    with pytest.raises(SourceAuthenticationError):
        GarminClient(api_key=key)


@pytest.mark.asyncio
@pytest.mark.parametrize("token", ["", "token\nvalue", "é"])
async def test_invalid_token(monkeypatch, token):
    async def request(self, method, url, **kwargs):
        return httpx.Response(200, text=token)

    monkeypatch.setattr(httpx.AsyncClient, "request", request)
    with pytest.raises(SourceAuthenticationError):
        await GarminClient(api_key="key").get_json("/test")
