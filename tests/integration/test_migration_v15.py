"""Version 15 adds nullable metrics atomically."""

import sqlite3

import pytest

from pacebase.adapters.sqlite.database import SCHEMA_VERSION, run_migrations
from pacebase.adapters.sqlite.schema_v15 import ACTIVITY_COLUMNS, WELLNESS_COLUMNS


async def test_v15_migration_adds_null_fields_and_is_idempotent(migrated_db):
    db = migrated_db._db
    for table, columns in (("activities", ACTIVITY_COLUMNS), ("daily_wellness", WELLNESS_COLUMNS)):
        cursor = await db.execute(f"PRAGMA table_info({table})")
        found = {row[1]: row for row in await cursor.fetchall()}
        assert all(found[name][2] == kind and found[name][3] == 0 for name, kind in columns.items())
    await run_migrations(db)
    cursor = await db.execute("PRAGMA user_version")
    assert (await cursor.fetchone())[0] == SCHEMA_VERSION


async def test_v15_rollback_on_ddl_error(migrated_db, monkeypatch):
    from pacebase.adapters.sqlite import schema_v15

    db = migrated_db._db
    await db.execute("PRAGMA user_version = 14")
    await db.commit()
    monkeypatch.setattr(schema_v15, "ACTIVITY_COLUMNS", {"test_temporary": "REAL", "id": "REAL"})
    with pytest.raises(sqlite3.OperationalError):
        await run_migrations(db)
    cursor = await db.execute("PRAGMA user_version")
    assert (await cursor.fetchone())[0] == 14
    cursor = await db.execute("PRAGMA table_info(activities)")
    assert "test_temporary" not in {row[1] for row in await cursor.fetchall()}


def test_summary_projection_covers_every_new_column():
    from pacebase.adapters.garmin.metrics import activity_metrics, wellness_metrics

    for columns, mapper in (
        (ACTIVITY_COLUMNS, activity_metrics),
        (WELLNESS_COLUMNS, wellness_metrics),
    ):
        values = mapper({})
        assert set(columns) <= set(values)
        assert all(value is None for value in values.values())


async def test_backfill_rejects_non_garmin_database(migrated_db):
    from pacebase.backfill import backfill_metrics
    from pacebase.domain.errors import ConfigurationError

    with pytest.raises(ConfigurationError, match="provider"):
        await backfill_metrics(migrated_db._db)
