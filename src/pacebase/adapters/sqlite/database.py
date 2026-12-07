"""SQLite database connection management."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path

import aiosqlite

from pacebase.domain.errors import SchemaVersionError


@asynccontextmanager
async def open_database(path: Path) -> AsyncIterator[aiosqlite.Connection]:
    """Open an SQLite connection with recommended pragmas.

    Foreign keys are enforced; WAL journal mode is enabled for
    concurrent reads during long-running syncs. The busy timeout lets a
    starting process wait for another process's migration or write lock
    instead of failing with ``SQLITE_BUSY``.
    """
    db = await aiosqlite.connect(path)
    try:
        await db.execute("PRAGMA foreign_keys = ON")
        await db.execute("PRAGMA journal_mode = WAL")
        await db.execute("PRAGMA synchronous = NORMAL")
        await db.execute("PRAGMA busy_timeout = 5000")
        yield db
    finally:
        await db.close()


SCHEMA_VERSION = 13

Migration = Callable[[aiosqlite.Connection], Awaitable[None]]


async def _read_user_version(db: aiosqlite.Connection) -> int:
    cursor = await db.execute("PRAGMA user_version")
    row = await cursor.fetchone()
    return int(row[0]) if row else 0


async def _begin_immediate(db: aiosqlite.Connection) -> None:
    """Start a migration transaction, rolling back if ``BEGIN`` is interrupted.

    Cancellation can arrive after SQLite started the transaction but before
    the await returns. Rolling back here prevents a poisoned connection from
    making the next migration or write fail with "cannot start a transaction
    within a transaction". The caller owns this connection for startup, so the
    rollback cannot affect another writer's transaction.
    """
    try:
        await db.execute("BEGIN IMMEDIATE")
    except BaseException:
        await db.rollback()
        raise


async def run_migrations(db: aiosqlite.Connection) -> None:
    """Apply pending schema migrations transactionally and idempotently.

    Every migration step re-reads ``PRAGMA user_version`` after taking
    SQLite's ``BEGIN IMMEDIATE`` write lock. A process that starts
    concurrently therefore waits for the running migration to commit and then
    observes the updated version instead of replaying migrations against an
    already-migrated schema.

    Each step bumps ``user_version`` in the same transaction as its DDL, so
    the database never advertises a version whose schema was rolled back, and
    a failed step leaves the last successfully migrated version intact. A
    database written by a newer build is rejected rather than opened with an
    unknown schema.
    """
    from pacebase.adapters.sqlite.schema import apply_initial_schema
    from pacebase.adapters.sqlite.schema_v2 import apply_v2_schema
    from pacebase.adapters.sqlite.schema_v3 import apply_v3_schema
    from pacebase.adapters.sqlite.schema_v4 import apply_v4_schema
    from pacebase.adapters.sqlite.schema_v5 import apply_v5_schema
    from pacebase.adapters.sqlite.schema_v6 import apply_v6_schema
    from pacebase.adapters.sqlite.schema_v7 import apply_v7_schema
    from pacebase.adapters.sqlite.schema_v8 import apply_v8_schema
    from pacebase.adapters.sqlite.schema_v9 import apply_v9_schema
    from pacebase.adapters.sqlite.schema_v10 import apply_v10_schema
    from pacebase.adapters.sqlite.schema_v11 import apply_v11_schema
    from pacebase.adapters.sqlite.schema_v12 import apply_v12_schema
    from pacebase.adapters.sqlite.schema_v13 import apply_v13_schema

    migrations: tuple[tuple[int, Migration], ...] = (
        (1, apply_initial_schema),
        (2, apply_v2_schema),
        (3, apply_v3_schema),
        (4, apply_v4_schema),
        (5, apply_v5_schema),
        (6, apply_v6_schema),
        (7, apply_v7_schema),
        (8, apply_v8_schema),
        (9, apply_v9_schema),
        (10, apply_v10_schema),
        (11, apply_v11_schema),
        (12, apply_v12_schema),
        (13, apply_v13_schema),
    )
    if migrations[-1][0] != SCHEMA_VERSION:
        raise RuntimeError(
            f"SCHEMA_VERSION {SCHEMA_VERSION} does not match the latest migration "
            f"version {migrations[-1][0]}"
        )

    await db.execute("PRAGMA busy_timeout = 5000")
    # Fast path: a committed version is complete because every step bumps it in
    # the same transaction as its DDL. A stale read (an in-flight migration on
    # another connection) falls through to the locked per-step recheck below.
    current = await _read_user_version(db)
    if current > SCHEMA_VERSION:
        raise SchemaVersionError(
            f"database schema version {current} is newer than supported "
            f"version {SCHEMA_VERSION}; upgrade pacebase before opening it"
        )
    if current == SCHEMA_VERSION:
        return
    for version, apply in migrations:
        await _begin_immediate(db)
        try:
            current = await _read_user_version(db)
            if current > SCHEMA_VERSION:
                raise SchemaVersionError(
                    f"database schema version {current} is newer than supported "
                    f"version {SCHEMA_VERSION}; upgrade pacebase before opening it"
                )
            if current < version:
                await apply(db)
                await db.execute(f"PRAGMA user_version = {version}")
            await db.commit()
        except BaseException:
            await db.rollback()
            raise
