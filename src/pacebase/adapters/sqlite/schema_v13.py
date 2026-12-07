"""Official race measurement provenance — v13 schema.

Adds caller-supplied ``official_distance_m``/``official_ascent_m`` alongside the
legacy *effective* ``distance_m``/``ascent_m`` used by existing consumers. The
effective values are not rewritten: a GPX override keeps winning there exactly
as before, while the official fields preserve the event values independently.

``distance_source``/``ascent_source`` record where the effective value came
from. Rows written before this migration have no recorded origin, so they are
marked ``legacy_unknown`` rather than claimed as official. Nothing is copied
into the official columns: an unknown historical value is never presented as a
caller-supplied measurement.
"""

from __future__ import annotations

import aiosqlite

_SOURCE_CHECK = "CHECK({column} IS NULL OR {column} IN ('official', 'gpx', 'legacy_unknown'))"

V13_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    ALTER TABLE goals ADD COLUMN official_distance_m REAL CHECK(
        official_distance_m IS NULL OR official_distance_m >= 0
    )
    """,
    """
    ALTER TABLE goals ADD COLUMN official_ascent_m REAL CHECK(
        official_ascent_m IS NULL OR official_ascent_m >= 0
    )
    """,
    "ALTER TABLE goals ADD COLUMN distance_source TEXT "
    + _SOURCE_CHECK.format(column="distance_source"),
    "ALTER TABLE goals ADD COLUMN ascent_source TEXT "
    + _SOURCE_CHECK.format(column="ascent_source"),
    # Existing effective measurements predate provenance tracking. Mark them as
    # unknown origin rather than guessing official vs GPX-derived, and leave the
    # official columns NULL so no unverified value is ever labeled official.
    "UPDATE goals SET distance_source = 'legacy_unknown' WHERE distance_m IS NOT NULL",
    "UPDATE goals SET ascent_source = 'legacy_unknown' WHERE ascent_m IS NOT NULL",
)


async def apply_v13_schema(db: aiosqlite.Connection) -> None:
    """Add official measurement columns and conservative legacy provenance."""
    for statement in V13_SCHEMA_STATEMENTS:
        await db.execute(statement)
