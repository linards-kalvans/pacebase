"""Unit tests for ``IntervalsAdapter.activity_pages`` with a SyncDateWindow.

Verifies that the adapter translates a ``SyncDateWindow`` into the
``oldest``/``newest`` query parameters expected by the Intervals.icu API.
"""

from __future__ import annotations

from datetime import date
from typing import Any

import pytest

from pacebase.adapters.intervals.source import IntervalsAdapter
from pacebase.application.sync_window import SyncDateWindow


class _FakeAsyncClient:
    """Minimal async client stand-in: records the path, returns an empty list."""

    def __init__(self) -> None:
        self.captured_paths: list[str] = []

    async def get_json(self, path: str) -> Any:
        self.captured_paths.append(path)
        return []


@pytest.mark.asyncio
async def test_activity_pages_uses_sync_window_query_params() -> None:
    """activity_pages must call get_json with the exact window URL."""
    fake = _FakeAsyncClient()
    adapter = IntervalsAdapter(client=fake, athlete_id="0")  # type: ignore[arg-type]

    window = SyncDateWindow(oldest=date(2016, 8, 13), newest=date(2026, 8, 13))

    pages = []
    async for page in adapter.activity_pages(window):
        pages.append(page)

    assert fake.captured_paths == ["/athlete/0/activities?oldest=2016-08-13&newest=2026-08-13"]
    assert pages and pages[0].items == []
