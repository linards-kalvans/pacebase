"""SQLite database connection management."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path

import aiosqlite

from pacebase.adapters.sqlite import (
    activity_feedback_schema,
    plan_revisions_schema,
    race_results_schema,
    subjective_feelings_schema,
)
from pacebase.domain.errors import ConfigurationError, SchemaRepairError, SchemaVersionError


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


SCHEMA_VERSION = 18

Migration = Callable[[aiosqlite.Connection], Awaitable[None]]

# Migrations that write identity-bearing tables validate them inside the same
# transaction, before the version bump commits. A recognized safe drift is
# repaired there too, so the version and shape commit together; ambiguity rolls
# back the whole step instead of leaving a version that advertises a shape it
# does not have.
_POST_MIGRATION_VALIDATORS: dict[int, Migration] = {
    14: subjective_feelings_schema.ensure_subjective_feelings_shape,
}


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


async def _ensure_schema_shapes(db: aiosqlite.Connection) -> None:
    """Validate required current-version shapes and narrowly repair known drift.

    The unlocked validation keeps the normal current-version fast path free of
    write-lock contention. If it fails, the write lock is taken and both the
    version and every shape are rechecked, so a concurrent starter that already
    repaired the database is observed instead of replayed. Safe repairs and
    validation share one transaction; any failure rolls every DDL statement back.
    """
    checks = (
        (
            activity_feedback_schema.validate_activity_feedback_shape,
            activity_feedback_schema.repair_activity_feedback_shape,
        ),
        (
            plan_revisions_schema.validate_plan_revisions_shape,
            plan_revisions_schema.repair_plan_revisions_shape,
        ),
        (
            race_results_schema.validate_race_results_activity_index,
            race_results_schema.repair_race_results_activity_index,
        ),
        (
            subjective_feelings_schema.validate_subjective_feelings_shape,
            subjective_feelings_schema.repair_subjective_feelings_shape,
        ),
    )
    try:
        for validate, _ in checks:
            await validate(db)
        return
    except SchemaRepairError:
        pass

    await _begin_immediate(db)
    try:
        current = await _read_user_version(db)
        if current > SCHEMA_VERSION:
            raise SchemaVersionError(
                f"database schema version {current} is newer than supported "
                f"version {SCHEMA_VERSION}; upgrade pacebase before opening it"
            )
        if current != SCHEMA_VERSION:
            raise SchemaRepairError(
                f"database schema version changed to {current} while validating "
                f"required shapes at version {SCHEMA_VERSION}"
            )
        for validate, repair in checks:
            try:
                await validate(db)
            except SchemaRepairError:
                await repair(db)
        await db.commit()
    except BaseException:
        await db.rollback()
        raise


@asynccontextmanager
async def preview_garmin_repair(db: aiosqlite.Connection) -> AsyncIterator[None]:
    """Allow a schema-16 preview without committing a migration or any repair state."""
    from pacebase.adapters.sqlite.schema_v17 import apply_v17_schema
    from pacebase.adapters.sqlite.schema_v18 import apply_v18_schema

    await db.execute("BEGIN")
    try:
        version = await _read_user_version(db)
        if version == 16:
            await apply_v17_schema(db)
        if version in (16, 17):
            await apply_v18_schema(db)
        elif version != SCHEMA_VERSION:
            raise ConfigurationError("Repair preview requires schema 16 through 18")
        yield
    finally:
        await db.rollback()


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
    from pacebase.adapters.sqlite.schema_v14 import apply_v14_schema
    from pacebase.adapters.sqlite.schema_v15 import apply_v15_schema
    from pacebase.adapters.sqlite.schema_v16 import apply_v16_schema
    from pacebase.adapters.sqlite.schema_v17 import apply_v17_schema
    from pacebase.adapters.sqlite.schema_v18 import apply_v18_schema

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
        (14, apply_v14_schema),
        (15, apply_v15_schema),
        (16, apply_v16_schema),
        (17, apply_v17_schema),
        (18, apply_v18_schema),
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
        await _ensure_schema_shapes(db)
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
                validator = _POST_MIGRATION_VALIDATORS.get(version)
                if validator is not None:
                    await validator(db)
                await db.execute(f"PRAGMA user_version = {version}")
            await db.commit()
        except BaseException:
            await db.rollback()
            raise

    await _ensure_schema_shapes(db)


# Legacy Intervals databases have SQLite's default application ID (0).
_APPLICATION_IDS = {"garmin": 0x50424741, "intervals": 0x50424943}


async def verify_database_source(db: aiosqlite.Connection, source: str) -> None:
    """Claim empty databases atomically. Never retag existing provider data."""
    expected = _APPLICATION_IDS[source]
    cursor = await db.execute("SELECT 1 FROM sqlite_schema LIMIT 1")
    empty = await cursor.fetchone() is None
    if empty:
        await _begin_immediate(db)
    try:
        row = await (await db.execute("PRAGMA application_id")).fetchone()
        current = row[0] if row else None
        if current == 0 and empty:
            await db.execute(f"PRAGMA application_id = {expected}")
        elif current != expected and not (source == "intervals" and current == 0):
            raise ConfigurationError("Selected provider does not match the database")
        if empty:
            await db.commit()
    except BaseException:
        if empty:
            await db.rollback()
        raise
