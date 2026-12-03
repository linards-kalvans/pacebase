"""Simultaneous startup and newer-schema migration coverage.

Two processes can open the same database at once (for example ``pacebase sync``
and the MCP server). The migration step must serialize on SQLite's write lock
and recheck ``user_version`` so migrations are never replayed.
"""

from __future__ import annotations

import asyncio

import aiosqlite
import pytest

from pacebase.adapters.sqlite import database as database_module  # type: ignore[import-untyped]
from pacebase.adapters.sqlite import schema_v10  # type: ignore[import-untyped]
from pacebase.adapters.sqlite.database import (  # type: ignore[import-untyped]
    SCHEMA_VERSION,
    open_database,
    run_migrations,
)
from pacebase.domain.errors import SchemaVersionError  # type: ignore[import-untyped]


@pytest.mark.asyncio
async def test_simultaneous_startup_migrations_serialize_and_recheck(
    db_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The second starter waits, rechecks the version and skips replay."""
    blocked = asyncio.Event()
    release = asyncio.Event()
    original_apply = schema_v10.apply_v10_schema

    async def paused_apply(db: aiosqlite.Connection) -> None:
        blocked.set()
        await release.wait()
        await original_apply(db)

    monkeypatch.setattr(schema_v10, "apply_v10_schema", paused_apply)

    async with open_database(db_path) as first_db, open_database(db_path) as second_db:
        first = asyncio.create_task(run_migrations(first_db))
        await asyncio.wait_for(blocked.wait(), timeout=5.0)

        second = asyncio.create_task(run_migrations(second_db))
        await asyncio.sleep(0.1)

        # The first starter holds the write lock at the paused v10 step; the
        # second must be waiting and must not have replayed earlier steps.
        assert not first.done()
        assert not second.done()

        release.set()
        await asyncio.gather(first, second)

    async with aiosqlite.connect(db_path) as db:
        version_row = await (await db.execute("PRAGMA user_version")).fetchone()
        assert version_row[0] == SCHEMA_VERSION
        assert await (await db.execute("PRAGMA foreign_key_check")).fetchall() == []


@pytest.mark.asyncio
async def test_migrations_reject_newer_schema(db_path) -> None:
    """A database written by a newer build is rejected without changes."""
    newer_version = SCHEMA_VERSION + 1
    async with aiosqlite.connect(db_path) as db:
        await db.execute(f"PRAGMA user_version = {newer_version}")
        await db.commit()

        with pytest.raises(SchemaVersionError):
            await run_migrations(db)

        version_row = await (await db.execute("PRAGMA user_version")).fetchone()
        assert version_row[0] == newer_version
        tables = await (
            await db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        ).fetchall()
        assert tables == []


@pytest.mark.asyncio
async def test_fast_path_does_not_contend_for_write_lock(db_path) -> None:
    """An up-to-date database opens while another connection holds the write lock."""
    async with open_database(db_path) as writer, open_database(db_path) as starter:
        await run_migrations(writer)
        await writer.execute("BEGIN IMMEDIATE")
        try:
            await asyncio.wait_for(run_migrations(starter), timeout=1.0)
        finally:
            await writer.rollback()

        version_row = await (await starter.execute("PRAGMA user_version")).fetchone()
        assert version_row[0] == SCHEMA_VERSION


@pytest.mark.asyncio
async def test_cancelled_migration_begin_rolls_back(
    db_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancelling between migration BEGIN execution and return must not poison the DB."""
    async with open_database(db_path) as db:
        original_execute = db.execute
        begin_started = asyncio.Event()
        never = asyncio.Event()
        paused = False

        async def suspending_execute(sql: str, *args: object, **kwargs: object) -> object:
            nonlocal paused
            if not paused and sql.strip().upper() == "BEGIN IMMEDIATE":
                paused = True
                result = await original_execute(sql, *args, **kwargs)  # type: ignore[arg-type]
                begin_started.set()
                await never.wait()
                return result
            return await original_execute(sql, *args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(db, "execute", suspending_execute)

        cancelled = asyncio.create_task(run_migrations(db))
        await asyncio.wait_for(begin_started.wait(), timeout=2.0)
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled

        monkeypatch.setattr(db, "execute", original_execute)
        await run_migrations(db)

        version_row = await (await db.execute("PRAGMA user_version")).fetchone()
        assert version_row[0] == SCHEMA_VERSION


@pytest.mark.asyncio
async def test_schema_version_must_match_latest_migration(
    db_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The declared schema version cannot silently drift from the migration list."""
    monkeypatch.setattr(database_module, "SCHEMA_VERSION", SCHEMA_VERSION + 1)
    async with aiosqlite.connect(db_path) as db:
        with pytest.raises(RuntimeError, match="does not match"):
            await database_module.run_migrations(db)
