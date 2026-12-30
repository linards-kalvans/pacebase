"""Schema 16 adds nullable provider measurements atomically."""

import sqlite3

import pytest

from pacebase.adapters.sqlite import schema_v16
from pacebase.adapters.sqlite.database import SCHEMA_VERSION, run_migrations


async def test_v16_shapes_and_idempotence(migrated_db):
    db = migrated_db._db
    for table, columns in (
        ("activities", schema_v16.NEW_ACTIVITY_COLUMNS),
        ("daily_wellness", schema_v16.NEW_WELLNESS_COLUMNS),
    ):
        async with db.execute(f"PRAGMA table_info({table})") as cursor:
            found = {row[1]: row for row in await cursor.fetchall()}
        assert all(found[name][2] == kind and found[name][3] == 0 for name, kind in columns.items())
    async with db.execute("PRAGMA table_info(garmin_details)") as cursor:
        rows = await cursor.fetchall()
    assert {row[1] for row in rows} == {
        "kind",
        "external_id",
        "request_path",
        "payload_json",
        "fetched_at",
    }
    assert all(row[3] for row in rows)
    await run_migrations(db)
    async with db.execute("PRAGMA user_version") as cursor:
        assert (await cursor.fetchone())[0] == SCHEMA_VERSION


async def test_v16_rolls_back_partial_ddl(migrated_db, monkeypatch):
    db = migrated_db._db
    await db.execute("PRAGMA user_version = 15")
    await db.commit()
    monkeypatch.setattr(
        schema_v16, "NEW_ACTIVITY_COLUMNS", {"temporary_test_column": "REAL", "id": "REAL"}
    )
    with pytest.raises(sqlite3.OperationalError):
        await run_migrations(db)
    async with db.execute("PRAGMA user_version") as cursor:
        assert (await cursor.fetchone())[0] == 15
    async with db.execute("PRAGMA table_info(activities)") as cursor:
        assert "temporary_test_column" not in {row[1] for row in await cursor.fetchall()}
