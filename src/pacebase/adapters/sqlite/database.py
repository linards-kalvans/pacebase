"""SQLite database connection management."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path

import aiosqlite


@asynccontextmanager
async def open_database(path: Path) -> AsyncIterator[aiosqlite.Connection]:
    """Open an SQLite connection with recommended pragmas.

    Foreign keys are enforced; WAL journal mode is enabled for
    concurrent reads during long-running syncs.
    """
    db = await aiosqlite.connect(path)
    try:
        await db.execute("PRAGMA foreign_keys = ON")
        await db.execute("PRAGMA journal_mode = WAL")
        await db.execute("PRAGMA synchronous = NORMAL")
        yield db
    finally:
        await db.close()


SCHEMA_VERSION = 10

Migration = Callable[[aiosqlite.Connection], Awaitable[None]]


async def _apply_migration(
    db: aiosqlite.Connection,
    version: int,
    apply: Migration,
) -> None:
    """Apply one migration and its version bump atomically.

    A failed step rolls back both the schema changes and the
    ``user_version`` bump, so a retry can safely start from the last
    known-good schema.
    """
    await db.execute("BEGIN IMMEDIATE")
    try:
        await apply(db)
        await db.execute(f"PRAGMA user_version = {version}")
        await db.commit()
    except Exception:
        await db.rollback()
        raise


async def run_migrations(db: aiosqlite.Connection) -> None:
    """Apply pending schema migrations transactionally and idempotently.

    Each migration step bumps ``PRAGMA user_version`` in the same
    transaction as its DDL, so the database never advertises a version
    whose schema was rolled back.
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

    cursor = await db.execute("PRAGMA user_version")
    row = await cursor.fetchone()
    current = int(row[0]) if row else 0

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
    )
    for version, apply in migrations:
        if current < version:
            await _apply_migration(db, version, apply)
            current = version
