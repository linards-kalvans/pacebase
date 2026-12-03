"""Partial subjective feedback — v6 schema.

Rebuilds ``subjective_feelings`` so every rating is nullable and unknown
values stay ``NULL`` instead of being invented as 3. Existing ids,
timestamps, ratings and notes are copied unchanged. The table still allows
multiple records per day.

A separate idempotency ledger records client-supplied keys and canonical
request fingerprints. It intentionally has no foreign key to
``subjective_feelings``: a hard-deleted feeling must not make its key
reusable, otherwise a delayed retry could silently resurrect deleted
feedback.
"""

from __future__ import annotations

import aiosqlite

_FEELING_COLUMNS = (
    "id, timestamp, energy, sleep_quality, soreness, stress, motivation, "
    "note, created_at, updated_at"
)

V6_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE subjective_feelings_new (
        id              INTEGER PRIMARY KEY AUTOINCREMENT,
        timestamp       TEXT NOT NULL,
        energy          INTEGER CHECK(energy IS NULL OR energy BETWEEN 1 AND 5),
        sleep_quality   INTEGER CHECK(
            sleep_quality IS NULL OR sleep_quality BETWEEN 1 AND 5
        ),
        soreness        INTEGER CHECK(soreness IS NULL OR soreness BETWEEN 1 AND 5),
        stress          INTEGER CHECK(stress IS NULL OR stress BETWEEN 1 AND 5),
        motivation      INTEGER CHECK(motivation IS NULL OR motivation BETWEEN 1 AND 5),
        note            TEXT,
        created_at      TEXT NOT NULL,
        updated_at      TEXT NOT NULL,
        CHECK (
            energy IS NOT NULL
            OR sleep_quality IS NOT NULL
            OR soreness IS NOT NULL
            OR stress IS NOT NULL
            OR motivation IS NOT NULL
            OR (note IS NOT NULL AND length(trim(note)) > 0)
        )
    )
    """,
    f"""
    INSERT INTO subjective_feelings_new ({_FEELING_COLUMNS})
    SELECT {_FEELING_COLUMNS} FROM subjective_feelings
    """,
    "DROP TABLE subjective_feelings",
    "ALTER TABLE subjective_feelings_new RENAME TO subjective_feelings",
    "CREATE INDEX idx_feelings_timestamp ON subjective_feelings(timestamp)",
    """
    CREATE TABLE subjective_feeling_idempotency (
        idempotency_key     TEXT PRIMARY KEY NOT NULL,
        request_fingerprint TEXT NOT NULL,
        feeling_id          INTEGER NOT NULL,
        created_at          TEXT NOT NULL
    )
    """,
    ("CREATE INDEX idx_feeling_idempotency_feeling ON subjective_feeling_idempotency(feeling_id)"),
)


async def apply_v6_schema(db: aiosqlite.Connection) -> None:
    """Make feeling ratings nullable and add the idempotency ledger."""
    for statement in V6_SCHEMA_STATEMENTS:
        await db.execute(statement)
