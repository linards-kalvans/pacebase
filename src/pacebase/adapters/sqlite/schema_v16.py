"""Add archived Garmin measurements and detailed response projections."""

import aiosqlite

from pacebase.domain.archived_metrics import ARCHIVED_ACTIVITY, ARCHIVED_WELLNESS

_TYPES = {int: "INTEGER", float: "REAL", str: "TEXT"}
NEW_ACTIVITY_COLUMNS = {name: _TYPES[kind] for name, kind in ARCHIVED_ACTIVITY.items()}
NEW_WELLNESS_COLUMNS = {name: _TYPES[kind] for name, kind in ARCHIVED_WELLNESS.items()}


async def apply_v16_schema(db: aiosqlite.Connection) -> None:
    """Apply inside the migration transaction."""
    for table, columns in (
        ("activities", NEW_ACTIVITY_COLUMNS),
        ("daily_wellness", NEW_WELLNESS_COLUMNS),
    ):
        for name, kind in columns.items():
            await db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")
    await db.execute("""CREATE TABLE garmin_details (
        kind TEXT NOT NULL,
        external_id TEXT NOT NULL,
        request_path TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        fetched_at TEXT NOT NULL,
        PRIMARY KEY(kind, external_id, request_path)
    )""")
