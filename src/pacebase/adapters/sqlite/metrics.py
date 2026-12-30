"""Write extended measurements within the caller's page or replay transaction."""

from collections.abc import AsyncIterator, Mapping

import aiosqlite

from pacebase.domain.measurements import ACTIVITY_METRICS, WELLNESS_METRICS
from pacebase.domain.types import MetricValues


async def write_metrics(
    db: aiosqlite.Connection,
    *,
    activities: Mapping[tuple[str, str], MetricValues],
    wellness: Mapping[str, MetricValues],
) -> None:
    """Only SQL identifiers from the schema are interpolated. Bind every measurement."""
    # Missing keys (a failed file decode) keep the old value. Explicit NULL clears it.
    batches: dict[tuple[str, ...], list[tuple[object, ...]]] = {}
    for identity, values in activities.items():
        columns = tuple(key for key in ACTIVITY_METRICS if key in values)
        if columns:
            batches.setdefault(columns, []).append((*(values[key] for key in columns), *identity))
    for columns, rows in batches.items():
        assignments = ", ".join(f"{key}=?" for key in columns)
        await db.executemany(
            f"UPDATE activities SET {assignments} WHERE source=? AND external_id=?", rows
        )
    # A ride must never populate running cadence, including on offline backfill.
    if activities:
        await db.executemany(
            """UPDATE activities SET avg_running_cadence_spm=NULL,max_running_cadence_spm=NULL
            WHERE source=? AND external_id=? AND source='garmin' AND lower(type) IN ('ride','mountainbike','virtualride','gravelride')""",
            list(activities),
        )
    if wellness:
        assignments = ", ".join(f"{key}=?" for key in WELLNESS_METRICS)
        await db.executemany(
            f"UPDATE daily_wellness SET {assignments} WHERE date=?",
            [
                (*(values.get(key) for key in WELLNESS_METRICS), day)
                for day, values in wellness.items()
            ],
        )


async def raw_watermark(db: aiosqlite.Connection) -> int:
    async with db.execute("SELECT COALESCE(max(id),0) FROM raw_payloads") as cursor:
        row = await cursor.fetchone()
        assert row is not None
        return int(row[0])


async def raw_measurements(
    db: aiosqlite.Connection, source: str
) -> AsyncIterator[tuple[str, str, str]]:
    """Read newest first. Keep each atomic wellness batch together and allow older FIT fallbacks."""
    async with db.execute(
        "SELECT entity_type, entity_external_id, payload_json FROM raw_payloads WHERE source=? "
        "AND entity_type IN ('activity', 'activity_file', 'wellness') ORDER BY id DESC",
        (source,),
    ) as cursor:
        async for row in cursor:
            yield row[0], row[1], row[2]
