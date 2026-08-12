"""Intervals adapter — paginated source over the Intervals.icu API."""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from datetime import UTC, datetime
from typing import Any

from pacebase.adapters.intervals.client import IntervalsClient
from pacebase.adapters.intervals.mapper import map_activity, map_run_streams, map_wellness
from pacebase.domain.entities import RunStreams
from pacebase.domain.errors import (
    SourceAuthenticationError,
    SourceTransportError,
)
from pacebase.domain.types import Page


class IntervalsAdapter:
    """Source adapter for Intervals.icu.

    Implements the ``SourceAdapter`` protocol by translating HTTP
    responses into ``Page`` containers of raw JSON. Mapping to
    domain entities happens in the sync service.
    """

    def __init__(
        self,
        *,
        client: IntervalsClient,
        athlete_id: str = "0",
    ) -> None:
        self._client = client
        self._athlete_id = athlete_id

    @property
    def capabilities(self) -> set[str]:
        return {"activities", "wellness", "run_streams"}

    async def activity_pages(
        self, cursor: str | None = None
    ) -> AsyncIterator[Page[Mapping[str, Any]]]:
        path = f"/athlete/{self._athlete_id}/activities"
        items = await self._client.get_json(path)
        if not isinstance(items, list):
            items = []
        yield Page(items=list(items), next_cursor=None)

    async def wellness_pages(
        self, cursor: str | None = None
    ) -> AsyncIterator[Page[Mapping[str, Any]]]:
        path = f"/athlete/{self._athlete_id}/wellness"
        items = await self._client.get_json(path)
        if not isinstance(items, list):
            items = []
        yield Page(items=list(items), next_cursor=None)

    async def run_streams(self, external_id: str) -> RunStreams | None:
        path = f"/activity/{external_id}/streams"
        try:
            payload = await self._client.get_json(path)
        except SourceAuthenticationError, SourceTransportError:
            return None
        if not isinstance(payload, Mapping):
            return None
        # Need start_time to anchor offsets. Fetch activity summary first.
        summary = await self._client.get_json(f"/activity/{external_id}")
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


def map_activity_payload(payload: Mapping[str, Any], *, source: str = "intervals"):
    """Convenience wrapper around the activity mapper."""
    return map_activity(payload, source=source)


def map_wellness_payload(payload: Mapping[str, Any], *, source: str = "intervals"):
    """Convenience wrapper around the wellness mapper."""
    return map_wellness(payload, source=source)
