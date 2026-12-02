"""SQLite database connection management."""

from __future__ import annotations

from collections.abc import AsyncIterator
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


SCHEMA_VERSION = 2


async def run_migrations(db: aiosqlite.Connection) -> None:
    """Apply pending schema migrations idempotently.

    Each migration step bumps ``PRAGMA user_version`` so the database
    self-describes its current state on subsequent connections.
    """
    from pacebase.adapters.sqlite.schema import apply_initial_schema
    from pacebase.adapters.sqlite.schema_v2 import apply_v2_schema

    cursor = await db.execute("PRAGMA user_version")
    row = await cursor.fetchone()
    current = int(row[0]) if row else 0

    if current < 1:
        await apply_initial_schema(db)
        await db.execute("PRAGMA user_version = 1")
        await db.commit()
        current = 1

    if current < 2:
        await apply_v2_schema(db)
        await db.execute("PRAGMA user_version = 2")
        await db.commit()
