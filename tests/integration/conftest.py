"""Integration test fixtures with production adapter imports.

All pacebase.* imports live here so unit tests can collect independently.
"""

from collections.abc import AsyncIterator, Mapping
from datetime import date, datetime
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio

from pacebase import cli
from pacebase.adapters.intervals import mapper
from pacebase.adapters.sqlite.database import (  # type: ignore[import-untyped]
    open_database,
    run_migrations,
)
from pacebase.adapters.sqlite.repositories import SQLiteRepository  # type: ignore[import-untyped]
from pacebase.config import load_settings  # type: ignore[import-untyped]
from pacebase.domain.entities import RunStreams  # type: ignore[import-untyped]
from pacebase.domain.errors import SourceTransportError  # type: ignore[import-untyped]
from pacebase.domain.types import Page  # type: ignore[import-untyped]
from tests.isolation_guard import (
    assert_database_write_allowed,
    configured_allowed_root,
)

_real_build_runtime = cli.build_runtime


async def _guard_build_runtime(settings: Any = None, *, scheduled: bool = False) -> Any:
    """Tests-only guard: reject unsafe paths before ``build_runtime`` mkdirs.

    The root conftest also guards ``sqlite3.connect``/``aiosqlite.connect``,
    but the composition root creates the parent directory before connecting.
    Checking here keeps a production path from being created at all.
    """
    cfg = settings or load_settings()
    assert_database_write_allowed(Path(cfg.database_path), configured_allowed_root())
    return await _real_build_runtime(settings, scheduled=scheduled)


cli.build_runtime = _guard_build_runtime


@pytest_asyncio.fixture
async def migrated_db(db_path: Path) -> AsyncIterator[SQLiteRepository]:
    """A SQLiteRepository connected to a migrated temporary database."""
    async with open_database(db_path) as db:
        await run_migrations(db)
        repo = SQLiteRepository(db)
        yield repo


@pytest_asyncio.fixture
async def seeded_repo(migrated_db: SQLiteRepository) -> SQLiteRepository:
    """A migrated database pre-seeded with an empty persist_page."""
    await migrated_db.persist_page(
        raw_payloads=[],
        activities=[],
        wellness=[],
        streams={},
        cursor=None,
    )
    return migrated_db


# ---------------------------------------------------------------------------
# Fake source adapter
# ---------------------------------------------------------------------------


class _CallablePages:
    """Wraps a list so it is both iterable and callable as a method.

    The Intervals adapter exposes ``activity_pages(cursor)`` /
    ``wellness_pages(cursor)`` as async-generator methods. The tests
    configure those methods by assigning a plain ``list`` to the
    matching attribute. We intercept that assignment so the list is
    also callable, returning the async generator the sync service
    iterates over.
    """

    def __init__(self, pages: list[Page[Mapping[str, Any]]]) -> None:
        self._pages = list(pages)
        self._transport_error: SourceTransportError | None = None

    def __iter__(self) -> object:
        return iter(self._pages)

    def __len__(self) -> int:
        return len(self._pages)

    def __call__(self, cursor: str | None = None) -> AsyncIterator[Page[Mapping[str, Any]]]:
        return self._async_iter()

    async def _async_iter(self) -> AsyncIterator[Page[Mapping[str, Any]]]:

        if self._transport_error is not None:
            raise self._transport_error
        for page in self._pages:
            yield page

    def raise_transport(self, message: str) -> None:
        from pacebase.domain.errors import SourceTransportError  # type: ignore[import-untyped]

        self._transport_error = SourceTransportError(message)


class FakeSourceAdapter:
    """Fake implementation of SourceAdapter for integration tests.

    Configurable per-test via `activities_pages`, `wellness_pages`,
    `streams_map`, and `failure_mode`.
    """

    name = "intervals"
    map_activity = staticmethod(mapper.map_activity)
    map_wellness = staticmethod(mapper.map_wellness)

    def external_id(self, item):
        return str(item.get("id", ""))

    def __init__(self) -> None:
        # Use the callable wrapper so tests can assign a plain list and
        # the sync service can still call the attribute as a method.
        object.__setattr__(self, "activities_pages", _CallablePages([]))
        object.__setattr__(self, "wellness_pages", _CallablePages([]))
        self.streams_map: dict[str, RunStreams | None] = {}
        self.failure_mode: str | None = None
        self.failure_message: str = "fake failure"
        self.capabilities: set[str] = {"activities", "wellness", "run_streams"}

    def __setattr__(self, name: str, value: object) -> None:
        if (
            name == "activities_pages"
            and not isinstance(value, _CallablePages)
            or name == "wellness_pages"
            and not isinstance(value, _CallablePages)
        ):
            value = _CallablePages(list(value))  # type: ignore[arg-type]
        object.__setattr__(self, name, value)

    def _raise_transport(self) -> None:
        from pacebase.domain.errors import SourceTransportError  # type: ignore[import-untyped]

        raise SourceTransportError(self.failure_message)

    async def activity_pages(
        self, cursor: str | None = None
    ) -> AsyncIterator[Page[Mapping[str, Any]]]:
        if self.failure_mode == "transport":
            self._raise_transport()
        for page in self.activities_pages:
            yield page

    async def wellness_pages(
        self, cursor: str | None = None
    ) -> AsyncIterator[Page[Mapping[str, Any]]]:
        if self.failure_mode == "transport":
            self._raise_transport()
        for page in self.wellness_pages:
            yield page

    async def run_streams(self, external_id: str) -> RunStreams | None:
        return self.streams_map.get(external_id)


@pytest.fixture
def fake_source() -> FakeSourceAdapter:
    """A FakeSourceAdapter cleared for each test."""
    return FakeSourceAdapter()


# ---------------------------------------------------------------------------
# Fake reader for QueryService / MCP contract tests
# ---------------------------------------------------------------------------


class FakeReader:
    """Minimal fake reader fulfilling only the QueryService protocol.

    No production adapter imports needed beyond the port definition.
    Instantiate with zero args; QueryService uses it as its repository.
    """

    def __init__(self) -> None:
        self._activities: list[Any] = []
        self._wellness: list[Any] = []

    async def list_range(self, start: datetime, end: datetime) -> list[Any]:
        return self._activities

    async def get_by_id(self, activity_id: int) -> Any | None:
        return None

    async def get_streams(self, activity_id: int) -> list[Any]:
        return []

    async def list_wellness_range(self, start: date, end: date) -> list[Any]:
        return self._wellness
