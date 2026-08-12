"""Shared domain types — generic page containers and dataset labels."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import TypeVar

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


# Dataset labels used by cursors and sync orchestration.
DATASETS: tuple[str, ...] = ("activities", "wellness")
