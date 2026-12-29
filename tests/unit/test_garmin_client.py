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


@pytest.fixture
def garmin_exchange(tmp_path, monkeypatch):
    from pacebase.adapters.garmin import client

    now = [1800000000.0]
    monkeypatch.setattr(client, "wall_time", lambda: now[0])
    calls = []
    replies = []

    async def request(self, method, url, **kwargs):
        calls.append((method, kwargs["headers"]["Authorization"]))
        return replies.pop(0)

    monkeypatch.setattr(httpx.AsyncClient, "request", request)

    def fresh(key="private-key"):
        return GarminClient(api_key=key, cache_dir=tmp_path / "cache")

    return fresh, calls, replies, now


async def test_private_reuse_expiry_and_rotation(garmin_exchange, tmp_path):
    fresh, calls, replies, now = garmin_exchange
    for key, token in [
        ("private-key", "first"),
        ("private-key", None),
        ("private-key", "second"),
        ("other", "third"),
    ]:
        if token:
            replies.append(httpx.Response(200, text=token))
        replies.append(httpx.Response(204))
        await fresh(key).get_json("/test")
        now[0] += 12 * 3600
    assert [m for m, _ in calls] == ["POST", "GET", "GET", "POST", "GET", "POST", "GET"]
    assert calls[2][1] == "Bearer first"
    folder = tmp_path / "cache"
    assert folder.stat().st_mode & 0o777 == 0o700
    for path in folder.iterdir():
        assert path.stat().st_mode & 0o777 == 0o600
        assert "private-key" not in path.name + path.read_text()


async def test_rejected_token_renews_once(garmin_exchange):
    fresh, calls, replies, _ = garmin_exchange
    replies.extend(
        [
            httpx.Response(200, text="old"),
            httpx.Response(204),
            httpx.Response(401),
            httpx.Response(200, text="new"),
            httpx.Response(401),
        ]
    )
    await fresh().get_json("/test")
    with pytest.raises(SourceAuthenticationError):
        await fresh().get_json("/test")
    assert calls[2:] == [
        ("GET", "Bearer old"),
        ("POST", "ApiKey private-key"),
        ("GET", "Bearer new"),
    ]
    replies.extend([httpx.Response(200, text="good"), httpx.Response(204)])
    await fresh().get_json("/test")
    assert calls[-1][1] == "Bearer good"


@pytest.mark.parametrize("status", [504, 429])
async def test_retry_after_survives_restart(garmin_exchange, status):
    from email.utils import formatdate

    from pacebase.domain.errors import SourceTransportError

    fresh, calls, replies, now = garmin_exchange
    if status == 429:
        replies.append(httpx.Response(200, text="ok"))
    delay = "3600" if status == 504 else formatdate(now[0] + 3600, usegmt=True)
    replies.append(httpx.Response(status, headers={"Retry-After": delay}))
    with pytest.raises(SourceTransportError):
        await fresh().get_json("/test")
    count = len(calls)
    now[0] += 1800
    with pytest.raises(SourceTransportError):
        await fresh().get_json("/test")
    assert len(calls) == count
    now[0] += 1800
    if status == 504:
        replies.append(httpx.Response(200, text="ok"))
    replies.append(httpx.Response(204))
    await fresh().get_json("/test")
    assert calls[-1][1] == "Bearer ok"


async def test_refuse_symlink_cache(garmin_exchange, tmp_path):
    from pacebase.domain.errors import SourceTransportError

    fresh, calls, _, _ = garmin_exchange
    (tmp_path / "cache").symlink_to(tmp_path)
    with pytest.raises(SourceTransportError):
        await fresh().get_json("/test")
    assert not calls


async def test_corrupt_token_replaced_but_unsafe_permissions_refused(garmin_exchange, tmp_path):
    from pacebase.domain.errors import SourceTransportError

    fresh, calls, replies, _ = garmin_exchange
    for _ in range(2):
        replies.extend([httpx.Response(200, text="valid"), httpx.Response(204)])
    await fresh().get_json("/test")
    path = next((tmp_path / "cache").glob("*.token"))
    path.write_text("{")
    await fresh().get_json("/test")
    path.chmod(0o644)
    with pytest.raises(SourceTransportError):
        await fresh().get_json("/test")
    assert len(calls) == 4


async def test_overlapping_requests_keep_longest_cooldown(garmin_exchange, monkeypatch):
    from pacebase.domain.errors import SourceTransportError

    fresh, _, _, now = garmin_exchange
    calls = []

    async def request(self, method, url, **kwargs):
        calls.append(method)
        if len(calls) == 1:
            with pytest.raises(SourceTransportError):
                await fresh().get_json("/second")
            return httpx.Response(504, headers={"Retry-After": "120"})
        return httpx.Response(429, headers={"Retry-After": "3600"})

    monkeypatch.setattr(httpx.AsyncClient, "request", request)
    with pytest.raises(SourceTransportError):
        await fresh().get_json("/first")
    now[0] += 1800
    with pytest.raises(SourceTransportError):
        await fresh().get_json("/third")
    assert calls == ["POST", "POST"]
