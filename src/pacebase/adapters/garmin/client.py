"""HTTP transport for the Garmin Connect Personal API."""

from __future__ import annotations

import asyncio
import math
from email.utils import parsedate_to_datetime
from pathlib import Path
from time import time as wall_time
from typing import Any

import httpx

from pacebase.adapters.garmin.cache import GarminCache
from pacebase.domain.errors import (
    SourceAuthenticationError,
    SourcePayloadError,
    SourceTransportError,
    UnsupportedResourceError,
)

BASE_URL = "https://personal.connectapi.garmin.com"
TOKEN_PATH = "/personalapitoken-service/personal-api/personal-api-key/token"


TOKEN_LIFETIME = 23 * 3600


def _valid_token(token: str) -> bool:
    return bool(token) and token.isascii() and all(32 < ord(c) < 127 for c in token)


def _retry_after(value: str | None) -> float | None:
    if not value:
        return None
    try:
        delay = float(value)
        return delay if math.isfinite(delay) and delay >= 0 else None
    except ValueError:
        try:
            return max(0.0, parsedate_to_datetime(value).timestamp() - wall_time())
        except ValueError, OverflowError, OSError, TypeError:
            return None


class GarminClient:
    """Fetch personal data with a reusable short-lived bearer token."""

    def __init__(
        self,
        *,
        api_key: str,
        timeout: float = 30.0,
        sleep: Any = None,
        cache_dir: Path | None = None,
    ) -> None:
        if (
            not api_key
            or not api_key.isascii()
            or any(ord(char) <= 32 or ord(char) == 127 for char in api_key)
        ):
            raise SourceAuthenticationError("Invalid Garmin API key")
        self._api_key = api_key
        self._cache = GarminCache(cache_dir, api_key) if cache_dir else None
        self._retry_at = 0.0
        self._timeout = timeout
        self._sleep = sleep or asyncio.sleep
        self._token: str | None = None
        self._token_expiry = 0.0

    async def _request(
        self, method: str, path: str, headers: dict[str, str], params: Any = None
    ) -> httpx.Response:
        if not path.startswith("/") or path.startswith("//"):
            raise SourceTransportError("Invalid Garmin request path")
        for attempt in range(4):
            if self._cache:
                self._retry_at = max(self._retry_at, self._cache.read("cooldown")[0])
            if self._retry_at > wall_time():
                raise SourceTransportError("Garmin retry interval still active")
            try:
                async with httpx.AsyncClient(timeout=self._timeout, follow_redirects=False) as http:
                    response = await http.request(
                        method, BASE_URL + path, headers=headers, params=params
                    )
            except httpx.TransportError:
                if attempt == 3:
                    raise SourceTransportError("Garmin transport failure after retries") from None
                await self._sleep(2**attempt)
                continue
            status = response.status_code
            if status == 401 and method == "GET":
                return response
            if status in (401, 403):
                raise SourceAuthenticationError(f"Garmin authentication failed ({status})")
            if status == 429 or status >= 500:
                delay = _retry_after(response.headers.get("Retry-After"))
                if delay:
                    self._retry_at = wall_time() + delay
                    if self._cache:
                        self._retry_at = self._cache.extend_cooldown(self._retry_at)
                        delay = max(delay, self._retry_at - wall_time())
                    if delay > 60:
                        raise SourceTransportError("Garmin requested a longer retry interval")
                if attempt < 3:
                    await self._sleep(delay if delay is not None else 2**attempt)
                    continue
            if status in (404, 410, 501):
                raise UnsupportedResourceError("Garmin resource unavailable")
            if not 200 <= status < 300:
                raise SourceTransportError(f"Garmin request failed ({status})")
            return response
        raise SourceTransportError("Garmin request failed")

    async def _get_token(self) -> str:
        now = wall_time()
        if self._token and now < self._token_expiry <= now + TOKEN_LIFETIME:
            return self._token
        if self._cache:
            expiry, cached = self._cache.read("token")
            if now < expiry <= now + TOKEN_LIFETIME and _valid_token(cached):
                self._token, self._token_expiry = cached, expiry
                return cached
        response = await self._request(
            "POST", TOKEN_PATH, {"Authorization": f"ApiKey {self._api_key}"}
        )
        token = response.text.strip()
        if not _valid_token(token):
            raise SourceAuthenticationError("Garmin returned an invalid access token")
        self._token_expiry = now + TOKEN_LIFETIME
        if self._cache:
            self._cache.write("token", self._token_expiry, token)
        self._token = token
        return token

    async def _get(self, path: str, params: Any = None) -> httpx.Response:
        for _ in range(2):
            token = await self._get_token()
            response = await self._request(
                "GET", path, {"Authorization": f"Bearer {token}"}, params
            )
            if response.status_code != 401:
                return response
            self._token = None
            if self._cache:
                self._cache.write("token", 0)
        raise SourceAuthenticationError("Garmin authentication failed (401)")

    async def get_json(self, path: str, params: Any = None) -> Any:
        response = await self._get(path, params)
        if response.status_code == 204:
            return None
        try:
            return response.json()
        except ValueError:
            raise SourcePayloadError("Garmin returned invalid JSON") from None

    async def get_bytes(self, path: str, params: Any = None) -> bytes:
        return (await self._get(path, params)).content
