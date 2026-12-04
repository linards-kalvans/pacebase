"""Regression tests for the tests-only SQLite write guard.

Module-attribute connect and Connection entry points must reject a custom
production path or alias before they open, while still allowing files under
pytest's temporary root.

Residual bypasses: references bound before the fixture runs (for example
``from sqlite3 import connect``) and subprocesses are not covered. Do not claim
universal isolation.
"""

from __future__ import annotations

from pathlib import Path
from uuid import uuid4

import aiosqlite
import pytest

from pacebase.adapters.sqlite.database import (  # type: ignore[import-untyped]
    open_database,
    run_migrations,
)
from tests.isolation_guard import DatabaseIsolationError


def _missing_tmp_path(label: str) -> Path:
    """Synthetic path outside pytest basetemp, guaranteed nonexistent."""
    path = Path("/tmp") / f"pacebase-isolation-{label}-{uuid4().hex}.db"
    assert not path.exists()
    return path


def test_sqlite3_connect_rejects_custom_production_path() -> None:
    import sqlite3

    production = _missing_tmp_path("sqlite3")
    with pytest.raises(DatabaseIsolationError, match="outside pytest temporary"):
        sqlite3.connect(production)

    assert not production.exists()


def test_sqlite3_dbapi2_connect_rejects_custom_production_path() -> None:
    import sqlite3.dbapi2

    production = _missing_tmp_path("dbapi2")
    with pytest.raises(DatabaseIsolationError, match="outside pytest temporary"):
        sqlite3.dbapi2.connect(production)

    assert not production.exists()


async def test_aiosqlite_connect_rejects_custom_production_path() -> None:
    production = _missing_tmp_path("aiosqlite")
    with pytest.raises(DatabaseIsolationError, match="outside pytest temporary"):
        await aiosqlite.connect(production)

    assert not production.exists()


async def test_aiosqlite_connect_rejects_memory_lookalike_uri() -> None:
    with pytest.raises(DatabaseIsolationError, match="SQLite URI"):
        await aiosqlite.connect("file::memory:../../production.db", uri=True)


async def test_open_database_rejects_custom_production_path() -> None:
    production = _missing_tmp_path("open_database")
    with pytest.raises(DatabaseIsolationError, match="outside pytest temporary"):
        async with open_database(production):
            pass

    assert not production.exists()


def test_sqlite3_connect_allows_pytest_temporary_path(tmp_path: Path) -> None:
    import sqlite3

    target = tmp_path / "sync-allowed.db"
    with sqlite3.connect(target) as db:
        assert type(db) is sqlite3.Connection
        db.execute("CREATE TABLE allowed (id INTEGER)")
        db.commit()

    assert target.exists()


def test_sqlite3_dbapi2_connect_matches_sqlite3_connection_alias(tmp_path: Path) -> None:
    import sqlite3
    import sqlite3.dbapi2

    assert sqlite3.Connection is sqlite3.dbapi2.Connection
    target = tmp_path / "alias-allowed.db"
    with sqlite3.dbapi2.connect(target) as db:
        assert type(db) is sqlite3.Connection
        assert isinstance(db, sqlite3.dbapi2.Connection)
        db.execute("CREATE TABLE allowed (id INTEGER)")
        db.commit()


def test_sqlite3_connect_preserves_explicit_factory(tmp_path: Path) -> None:
    import sqlite3

    class CustomConnection(sqlite3.Connection):
        marker = True

    target = tmp_path / "factory-allowed.db"
    with sqlite3.connect(target, factory=CustomConnection) as db:
        assert type(db) is CustomConnection
        assert db.marker is True


def test_sqlite3_connect_rejects_empty_database_name() -> None:
    import sqlite3

    with pytest.raises(DatabaseIsolationError, match="empty-string"):
        sqlite3.connect("")


@pytest.mark.parametrize("uri", [False, True])
def test_sqlite3_connect_rejects_memory_lookalike_uri(uri: bool) -> None:
    import sqlite3

    with pytest.raises(DatabaseIsolationError, match="SQLite URI"):
        sqlite3.connect("file::memory:../../production.db", uri=uri)


@pytest.mark.parametrize("uri", [False, True])
def test_direct_connection_rejects_memory_lookalike_uri(uri: bool) -> None:
    import sqlite3

    with pytest.raises(DatabaseIsolationError, match="SQLite URI"):
        sqlite3.Connection("file::memory:../../production.db", uri=uri)


def test_sqlite3_connect_rejects_memory_uri_without_uri_flag() -> None:
    import sqlite3

    with pytest.raises(DatabaseIsolationError, match="SQLite URI"):
        sqlite3.connect("file::memory:")


def test_direct_connection_rejects_memory_uri_without_uri_flag() -> None:
    import sqlite3

    with pytest.raises(DatabaseIsolationError, match="SQLite URI"):
        sqlite3.Connection("file::memory:")


def test_sqlite3_connect_allows_exact_memory_uri() -> None:
    import sqlite3

    with sqlite3.connect("file::memory:?cache=shared", uri=True) as db:
        db.execute("CREATE TABLE memory_only (id INTEGER)")
        db.commit()


def test_sqlite3_connect_preserves_positional_factory(tmp_path: Path) -> None:
    import sqlite3

    class CustomConnection(sqlite3.Connection):
        marker = True

    target = tmp_path / "positional-factory.db"
    with pytest.warns(DeprecationWarning):
        db = sqlite3.connect(target, 5.0, 0, "", True, CustomConnection)
    try:
        assert type(db) is CustomConnection
        assert db.marker is True
    finally:
        db.close()


def test_sqlite3_connection_constructor_rejects_custom_production_path() -> None:
    import sqlite3

    production = _missing_tmp_path("direct-connection")
    with pytest.raises(DatabaseIsolationError, match="outside pytest temporary"):
        sqlite3.Connection(production)

    assert not production.exists()


def test_sqlite3_dbapi2_connection_constructor_rejects_custom_production_path() -> None:
    import sqlite3.dbapi2

    production = _missing_tmp_path("dbapi2-connection")
    with pytest.raises(DatabaseIsolationError, match="outside pytest temporary"):
        sqlite3.dbapi2.Connection(production)

    assert not production.exists()


def test_direct_connection_constructor_allows_pytest_temporary_path(tmp_path: Path) -> None:
    import sqlite3

    target = tmp_path / "direct-constructor.db"
    connection = sqlite3.Connection(target)
    connection.execute("CREATE TABLE allowed (id INTEGER)")
    connection.commit()
    connection.close()
    assert target.exists()


async def test_aiosqlite_connect_allows_pytest_temporary_path(tmp_path: Path) -> None:
    import sqlite3

    target = tmp_path / "async-allowed.db"
    async with aiosqlite.connect(target) as db:
        assert isinstance(db._connection, sqlite3.Connection)
        await db.execute("CREATE TABLE allowed (id INTEGER)")
        await db.commit()

    assert target.exists()


async def test_aiosqlite_connect_preserves_explicit_factory(tmp_path: Path) -> None:
    import sqlite3

    class CustomConnection(sqlite3.Connection):
        marker = True

    target = tmp_path / "async-factory-allowed.db"
    async with aiosqlite.connect(target, factory=CustomConnection) as db:
        assert type(db._connection) is CustomConnection
        assert db._connection.marker is True


async def test_open_database_allows_pytest_temporary_path(tmp_path: Path) -> None:
    target = tmp_path / "runtime-allowed.db"
    async with open_database(target) as db:
        await run_migrations(db)

    assert target.exists()


async def test_open_database_rejects_symlink_alias(tmp_path: Path) -> None:
    production = _missing_tmp_path("symlink")
    alias = tmp_path / "symlink-alias.db"
    alias.symlink_to(production)

    with pytest.raises(DatabaseIsolationError, match="outside pytest temporary"):
        async with open_database(alias):
            pass

    assert not production.exists()
