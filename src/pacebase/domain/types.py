"""Shared domain types — generic page containers and dataset labels."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import TypeVar

from pacebase.domain.entities import RawPayload

type MetricValues = Mapping[str, int | float | str | None]

T = TypeVar("T")


@dataclass(frozen=True, kw_only=True)
class Page[T]:
    """A page of records from a paginated source.

    ``items`` are the records in this page. ``next_cursor`` is
    the provider-supplied cursor for the following page; ``None``
    means the source is exhausted.
    """

    items: Sequence[T]
    next_cursor: str | None = None
    request_path: str | None = None
    # Optional normalized measurements keyed by the item identity.
    metrics: Mapping[str, MetricValues] = field(default_factory=dict, repr=False)
    # When projections join multiple endpoints, preserve the original responses.
    raw_payloads: Sequence[RawPayload] | None = None


# Dataset labels used by cursors and sync orchestration.
DATASETS: tuple[str, ...] = ("activities", "wellness")
