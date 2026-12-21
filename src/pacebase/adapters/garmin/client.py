"""HTTP transport for the Garmin Connect Personal API."""

from __future__ import annotations

import asyncio
import time
from typing import Any

import httpx

from pacebase.domain.errors import (
    SourceAuthenticationError,
    SourcePayloadError,
    SourceTransportError,
)

BASE_URL = "https://personal.connectapi.garmin.com"
TOKEN_PATH = "/personalapitoken-service/personal-api/personal-api-key/token"


class GarminClient:
    """Fetch personal data with an in-memory, short-lived bearer token."""

    def __init__(self, *, api_key: str, timeout: float = 30.0, sleep: Any = None) -> None:
        if (
            not api_key
            or not api_key.isascii()
            or any(ord(char) <= 32 or ord(char) == 127 for char in api_key)
        ):
            raise SourceAuthenticationError("Invalid Garmin API key")
        self._api_key = api_key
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
            if status in (401, 403):
                raise SourceAuthenticationError(f"Garmin authentication failed ({status})")
            if (status == 429 or status >= 500) and attempt < 3:
                try:
                    delay = max(0.0, float(response.headers.get("Retry-After", 2**attempt)))
                except ValueError:
                    delay = float(2**attempt)
                if delay > 60:
                    raise SourceTransportError("Garmin requested a longer retry interval")
                await self._sleep(delay)
                continue
            if not 200 <= status < 300:
                raise SourceTransportError(f"Garmin request failed ({status})")
            return response
        raise SourceTransportError("Garmin request failed")

    async def _get_token(self) -> str:
        if self._token is None or time.monotonic() >= self._token_expiry:
            response = await self._request(
                "POST", TOKEN_PATH, {"Authorization": f"ApiKey {self._api_key}"}
            )
            token = response.text.strip()
            if (
                not token
                or not token.isascii()
                or any(ord(char) <= 32 or ord(char) == 127 for char in token)
            ):
                raise SourceAuthenticationError("Garmin returned an invalid access token")
            self._token = token
            self._token_expiry = time.monotonic() + 23 * 60 * 60
        return self._token

    async def _get(self, path: str, params: Any = None) -> httpx.Response:
        token = await self._get_token()
        return await self._request("GET", path, {"Authorization": f"Bearer {token}"}, params)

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
