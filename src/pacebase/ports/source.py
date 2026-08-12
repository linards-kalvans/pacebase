"""Upstream source adapter protocol."""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from typing import Any, Protocol, runtime_checkable

from pacebase.domain.entities import RunStreams
from pacebase.domain.types import Page


@runtime_checkable
class SourceAdapter(Protocol):
    """Minimal async interface for any fitness data source.

    The adapter yields raw provider JSON in ``Page`` containers so the
    mapper layer can normalize each item. It exposes run streams
    separately, only for run-type activities.
    """

    @property
    def capabilities(self) -> set[str]:
        """Capability flags advertised by this source."""
        ...

    def activity_pages(self, cursor: str | None = None) -> AsyncIterator[Page[Mapping[str, Any]]]:
        """Yield activity pages until the source is exhausted."""
        ...

    def wellness_pages(self, cursor: str | None = None) -> AsyncIterator[Page[Mapping[str, Any]]]:
        """Yield wellness pages until the source is exhausted."""
        ...

    async def run_streams(self, external_id: str) -> RunStreams | None:
        """Return HR/pace stream samples for one run, or ``None``."""
        ...
