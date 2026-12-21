"""Intervals adapter — paginated source over the Intervals.icu API."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Mapping
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlencode

from pacebase.adapters.intervals.mapper import map_activity, map_run_streams, map_wellness
from pacebase.application.sync_window import SyncDateWindow
from pacebase.domain.entities import RunStreams
from pacebase.domain.errors import (
    SourceAuthenticationError,
    SourcePayloadError,
    SourceTransportError,
)
from pacebase.domain.types import Page

_JsonResult = Any | Awaitable[Any]


def _window_query(window: SyncDateWindow) -> str:
    """Serialize ``window`` to the Intervals.icu ``oldest``/``newest`` query string.

    Query keys are emitted in fixed order so tests can assert the
    exact URL.
    """
    return urlencode(
        [
            ("oldest", window.oldest.isoformat()),
            ("newest", window.newest.isoformat()),
        ]
    )


class IntervalsAdapter:
    """Source adapter for Intervals.icu.

    Implements the ``SourceAdapter`` protocol by translating a
    ``SyncDateWindow`` into the ``oldest``/``newest`` query parameters
    required by the activity and wellness list endpoints. Mapping to
    domain entities happens in the sync service.
    """

    name = "intervals"
    map_activity = staticmethod(map_activity)
    map_wellness = staticmethod(map_wellness)

    def external_id(self, item: Mapping[str, Any]) -> str:
        return str(item.get("id", ""))

    def __init__(
        self,
        *,
        client: Any,
        athlete_id: str = "0",
    ) -> None:
        self._client = client
        self._athlete_id = athlete_id

    @property
    def capabilities(self) -> set[str]:
        return {"activities", "wellness", "run_streams"}

    async def activity_pages(
        self, window: SyncDateWindow
    ) -> AsyncIterator[Page[Mapping[str, Any]]]:
        """Yield the single activity page for ``window``."""
        path = f"/athlete/{self._athlete_id}/activities?{_window_query(window)}"
        items = await self._fetch_json(path)
        if not isinstance(items, list):
            raise SourcePayloadError("activities endpoint returned a non-list payload")
        yield Page(items=list(items), next_cursor=None)

    async def wellness_pages(
        self, window: SyncDateWindow
    ) -> AsyncIterator[Page[Mapping[str, Any]]]:
        """Yield the single wellness page for ``window``."""
        path = f"/athlete/{self._athlete_id}/wellness?{_window_query(window)}"
        items = await self._fetch_json(path)
        if not isinstance(items, list):
            raise SourcePayloadError("wellness endpoint returned a non-list payload")
        yield Page(items=list(items), next_cursor=None)

    async def run_streams(self, external_id: str) -> RunStreams | None:
        """Fetch HR/pace streams for one activity by external id."""
        path = f"/activity/{external_id}/streams"
        try:
            payload = await self._fetch_json(path)
        except SourceAuthenticationError, SourceTransportError:
            return None
        # Accept both list (new API) and dict (legacy) formats
        if not isinstance(payload, (Mapping, list)):
            return None
        # Need start_time to anchor offsets. Fetch activity summary first.
        summary = await self._fetch_json(f"/activity/{external_id}")
        if not isinstance(summary, Mapping):
            return None
        start_raw = summary.get("start_date_local")
        if not isinstance(start_raw, str):
            return None
        try:
            if start_raw.endswith("Z"):
                start_raw = start_raw[:-1] + "+00:00"
            start_time = datetime.fromisoformat(start_raw)
        except ValueError:
            return None
        if start_time.tzinfo is None:
            start_time = start_time.replace(tzinfo=UTC)
        return map_run_streams(payload, start_time=start_time.astimezone(UTC))

    async def _fetch_json(self, path: str) -> Any:
        """Call ``self._client.get_json`` and await the result if needed.

        ``IntervalsClient.get_json`` is async; tests can inject a stub
        that returns a plain value (sync) or a coroutine.
        """
        import asyncio

        result = self._client.get_json(path)
        if asyncio.iscoroutine(result):
            result = await result
        return result
