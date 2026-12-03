"""Dataset metadata and HRV provenance — v3 schema.

Legacy wellness rows keep ``hrv_type`` NULL because the source did not
identify the measurement. ``dataset_sync_attempts`` records per-dataset
request bounds and terminal outcome; a NULL ``outcome`` marks an
interrupted attempt, and an absent row means legacy/unknown metadata.
"""

from __future__ import annotations

import aiosqlite

V3_SCHEMA_STATEMENTS: tuple[str, ...] = (
    # NULL means "unknown provenance"; only an explicit provider field
    # (e.g. ``hrv_sdnn``) earns a known type.
    "ALTER TABLE daily_wellness ADD COLUMN hrv_type TEXT",
    """
    CREATE TABLE dataset_sync_attempts (
        id              INTEGER PRIMARY KEY,
        dataset         TEXT NOT NULL CHECK(dataset IN ('activities', 'wellness')),
        request_kind    TEXT NOT NULL CHECK(request_kind IN ('scheduled', 'reimport')),
        requested_start TEXT NOT NULL,
        requested_end   TEXT NOT NULL,
        attempted_at    TEXT NOT NULL,
        completed_at    TEXT,
        outcome         TEXT CHECK(outcome IN ('clean', 'partial', 'failed')),
        error_reason    TEXT
    )
    """,
    "CREATE INDEX idx_dataset_attempts_dataset ON dataset_sync_attempts(dataset, attempted_at)",
    "CREATE INDEX idx_dataset_attempts_outcome ON dataset_sync_attempts(dataset, outcome)",
)


async def apply_v3_schema(db: aiosqlite.Connection) -> None:
    """Add HRV provenance and dataset attempt metadata for schema version 3."""
    for statement in V3_SCHEMA_STATEMENTS:
        await db.execute(statement)
