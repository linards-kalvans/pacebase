"""Locally authored activity feedback — v9 schema.

Adds a standalone feedback record keyed by stable activity identity
``(activity_source, external_activity_id)`` instead of an internal activity
row id, plus an optional ``planned_workout_id``. Reimports therefore cannot
detach feedback, and a planned workout may be deleted without destroying the
athlete's own observations. ``is_untracked`` explicitly marks feedback about a
planned workout that has no recorded activity.

Provider-reported exertion (``activities.perceived_effort``) is untouched;
local ``session_rpe`` lives only in this table. Duplicate feedback for the same
recorded activity is rejected by a partial unique index, and a separate
idempotency ledger makes client retries safe. The ledger deliberately has no
foreign key so a removed feedback row cannot make its key reusable.
"""

from __future__ import annotations

import aiosqlite

V9_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE activity_feedback (
        id                  INTEGER PRIMARY KEY,
        activity_source     TEXT,
        external_activity_id TEXT,
        planned_workout_id  INTEGER,
        is_untracked        INTEGER NOT NULL DEFAULT 0
            CHECK(is_untracked IN (0, 1)),
        session_rpe         INTEGER CHECK(
            session_rpe IS NULL OR session_rpe BETWEEN 0 AND 10
        ),
        perceived_difficulty INTEGER CHECK(
            perceived_difficulty IS NULL OR perceived_difficulty BETWEEN 1 AND 5
        ),
        enjoyment           INTEGER CHECK(
            enjoyment IS NULL OR enjoyment BETWEEN 1 AND 5
        ),
        discomfort_notes    TEXT,
        notes               TEXT,
        created_at          TEXT NOT NULL,
        updated_at          TEXT NOT NULL,
        CHECK(
            (activity_source IS NOT NULL AND external_activity_id IS NOT NULL)
            OR (is_untracked = 1 AND planned_workout_id IS NOT NULL)
        ),
        CHECK(
            is_untracked = 0
            OR (activity_source IS NULL AND external_activity_id IS NULL)
        ),
        CHECK(
            session_rpe IS NOT NULL
            OR perceived_difficulty IS NOT NULL
            OR enjoyment IS NOT NULL
            OR (notes IS NOT NULL AND length(trim(notes)) > 0)
            OR (discomfort_notes IS NOT NULL AND length(trim(discomfort_notes)) > 0)
        )
    )
    """,
    """
    CREATE UNIQUE INDEX idx_activity_feedback_identity
    ON activity_feedback(activity_source, external_activity_id)
    WHERE external_activity_id IS NOT NULL
    """,
    """
    CREATE UNIQUE INDEX idx_activity_feedback_untracked
    ON activity_feedback(planned_workout_id)
    WHERE is_untracked = 1
    """,
    "CREATE INDEX idx_activity_feedback_workout ON activity_feedback(planned_workout_id)",
    "CREATE INDEX idx_activity_feedback_created ON activity_feedback(created_at)",
    """
    CREATE TABLE activity_feedback_idempotency (
        idempotency_key     TEXT PRIMARY KEY NOT NULL,
        request_fingerprint TEXT NOT NULL,
        feedback_id         INTEGER NOT NULL,
        created_at          TEXT NOT NULL
    )
    """,
    (
        "CREATE INDEX idx_activity_feedback_idempotency_feedback "
        "ON activity_feedback_idempotency(feedback_id)"
    ),
)


async def apply_v9_schema(db: aiosqlite.Connection) -> None:
    """Create activity feedback storage and its idempotency ledger."""
    for statement in V9_SCHEMA_STATEMENTS:
        await db.execute(statement)
