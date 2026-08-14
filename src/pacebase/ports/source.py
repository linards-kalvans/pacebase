"""Upstream source adapter protocol."""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from typing import Any, Protocol, runtime_checkable

from pacebase.application.sync_window import SyncDateWindow
from pacebase.domain.entities import RunStreams
from pacebase.domain.types import Page


@runtime_checkable
class SourceAdapter(Protocol):
    """Minimal async interface for any fitness data source.

    The adapter yields raw provider JSON in ``Page`` containers so the
    mapper layer can normalize each item. Date-window filtering
    replaces cursor pagination: paginators accept one shared
    ``SyncDateWindow`` per dataset and yield a single page.

    The paginators are declared as plain ``def`` returning
    ``AsyncIterator`` so they match the actual async-generator
    implementation shape and accept ``async for`` iteration without
    requiring ``await``. Implementations must be ``async def`` with
    ``yield`` statements.
    """

    @property
    def capabilities(self) -> set[str]:
        """Capability flags advertised by this source."""
        ...

    def activity_pages(self, window: SyncDateWindow) -> AsyncIterator[Page[Mapping[str, Any]]]:
        """Yield the single activity page for ``window``."""
        ...

    def wellness_pages(self, window: SyncDateWindow) -> AsyncIterator[Page[Mapping[str, Any]]]:
        """Yield the single wellness page for ``window``."""
        ...

    async def run_streams(self, external_id: str) -> RunStreams | None:
        """Return HR/pace stream samples for one run, or ``None``."""
        ...
