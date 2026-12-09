"""Race-result correction, retraction and retry safety — v14 schema.

Adds narrow correction/retraction provenance to the explicit race-result table
and a reported-only creation idempotency ledger. Existing result rows are
untouched: their new columns stay NULL, so no historical result is presented as
corrected or retracted.

``invalidated_at``/``invalidation_reason`` are always written together by the
retraction use case. ``corrected_at`` records the last correction and
``correction_reason`` retains the caller's latest reason when one was supplied.
``race_result_idempotency`` maps a caller key to the result it created so an
identical reported-only retry returns that row in its current state instead of
inserting a duplicate; a different request fingerprint for the same key is
rejected.

The activity-identity uniqueness index is rebuilt as a partial index over live
rows only, so retracting a result frees its activity identity for a corrected
re-link while the tombstone remains stored.
"""

from __future__ import annotations

import aiosqlite

V14_SCHEMA_STATEMENTS: tuple[str, ...] = (
    "ALTER TABLE race_results ADD COLUMN invalidated_at TEXT",
    "ALTER TABLE race_results ADD COLUMN invalidation_reason TEXT",
    "ALTER TABLE race_results ADD COLUMN corrected_at TEXT",
    "ALTER TABLE race_results ADD COLUMN correction_reason TEXT",
    # The v12 uniqueness index still lists retracted rows, so a corrected
    # re-link of the same activity would collide with its own tombstone. Replace
    # it with a partial index that only constrains live identities.
    "DROP INDEX IF EXISTS idx_race_results_activity",
    """
    CREATE UNIQUE INDEX idx_race_results_activity
    ON race_results(goal_id, activity_source, external_activity_id)
    WHERE activity_source IS NOT NULL AND invalidated_at IS NULL
    """,
    """
    CREATE TABLE race_result_idempotency (
        idempotency_key     TEXT PRIMARY KEY,
        request_fingerprint TEXT NOT NULL,
        race_result_id      INTEGER NOT NULL
                            REFERENCES race_results(id) ON DELETE CASCADE,
        created_at          TEXT NOT NULL
    )
    """,
    ("CREATE INDEX idx_race_result_idempotency_result ON race_result_idempotency(race_result_id)"),
)


async def apply_v14_schema(db: aiosqlite.Connection) -> None:
    """Add correction/retraction provenance and the retry ledger."""
    for statement in V14_SCHEMA_STATEMENTS:
        await db.execute(statement)
