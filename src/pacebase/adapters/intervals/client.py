"""Intervals.icu HTTP client — authenticated, bounded-retry, redacted errors."""

from __future__ import annotations

import asyncio
from typing import Any

import httpx

from pacebase.domain.errors import (
    SourceAuthenticationError,
    SourceTransportError,
)

RETRY_STATUSES: frozenset[int] = frozenset({429, 500, 502, 503, 504})
NO_RETRY_4XX: frozenset[int] = frozenset({400, 401, 403, 404, 405, 422})
AUTH_STATUSES: frozenset[int] = frozenset({401, 403})
MAX_ATTEMPTS = 4  # 1 initial + 3 retries
DEFAULT_TIMEOUT = 30.0

# Intervals.icu expects the literal username ``API_KEY`` paired with the
# configured personal key as the password. The Basic scheme transmits
# the pair base64-encoded; the raw key never appears in plain text on
# the wire or in any log/print path.
BASIC_AUTH_USERNAME = "API_KEY"


class IntervalsClient:
    """Async authenticated HTTP client for the Intervals.icu API.

    Retries only transport errors, 429, and 5xx (500/502/503/504).
    Other 4xx errors (including 401/403) raise immediately as
    authentication or transport errors. ``Retry-After`` is honoured
    when present on retried responses. Authentication uses HTTP Basic
    with the username ``API_KEY`` and the configured personal key as
    the password.
    """

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str,
        timeout: float = DEFAULT_TIMEOUT,
        sleep: Any = None,
    ) -> None:
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._sleep = sleep or asyncio.sleep

    def _headers(self) -> dict[str, str]:
        return {"Accept": "application/json"}

    def _auth(self) -> httpx.BasicAuth:
        return httpx.BasicAuth(username=BASIC_AUTH_USERNAME, password=self.api_key)

    async def get_json(self, path: str) -> Any:
        """GET ``path`` and return parsed JSON.

        Raises ``SourceAuthenticationError`` for 401/403. Raises
        ``SourceTransportError`` for transport failures, 429 after
        retries exhausted, other 5xx after retries exhausted, and any
        non-retried 4xx.
        """
        url = self._join(path)
        attempt = 0
        last_exc: Exception | None = None
        while attempt < MAX_ATTEMPTS:
            attempt += 1
            try:
                async with httpx.AsyncClient(timeout=self.timeout) as http:
                    response = await http.get(url, headers=self._headers(), auth=self._auth())
            except httpx.TransportError as exc:
                last_exc = exc
                if attempt >= MAX_ATTEMPTS:
                    raise SourceTransportError(f"GET {path} transport error after retries") from exc
                await self._backoff(attempt)
                continue

            status = response.status_code
            if status in AUTH_STATUSES:
                raise SourceAuthenticationError(f"GET {path} returned status {status}")

            if status in RETRY_STATUSES:
                last_exc = None
                if attempt >= MAX_ATTEMPTS:
                    raise SourceTransportError(f"GET {path} returned status {status} after retries")
                retry_after = response.headers.get("Retry-After")
                wait = self._parse_retry_after(retry_after, attempt)
                await self._sleep(wait)
                continue

            if status in NO_RETRY_4XX:
                raise SourceTransportError(f"GET {path} returned status {status}")

            if status >= 400:
                if attempt >= MAX_ATTEMPTS:
                    raise SourceTransportError(f"GET {path} returned status {status} after retries")
                await self._backoff(attempt)
                continue

            return response.json()

        # Defensive fallback; loop above always returns or raises.
        if last_exc is not None:
            raise SourceTransportError(
                f"GET {path} failed: {type(last_exc).__name__}"
            ) from last_exc
        raise SourceTransportError(f"GET {path} failed after retries")

    async def _backoff(self, attempt: int) -> None:
        delay = 2 ** (attempt - 1)  # 1, 2, 4 seconds
        await self._sleep(delay)

    def _parse_retry_after(self, value: str | None, attempt: int) -> float:
        if value is None:
            return float(2 ** (attempt - 1))
        try:
            return float(value)
        except ValueError:
            return float(2 ** (attempt - 1))

    def _join(self, path: str) -> str:
        if path.startswith(("http://", "https://")):
            return path
        return f"{self.base_url}/{path.lstrip('/')}"
