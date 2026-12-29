"""Rebuild additional Garmin measurements offline, without advancing sync state."""

import argparse
import asyncio
import base64
import json
from datetime import date
from pathlib import Path
from typing import Any

import aiosqlite

from pacebase.adapters.garmin.fit import running_dynamics
from pacebase.adapters.garmin.mapper import map_activity, map_wellness
from pacebase.adapters.garmin.metrics import activity_metrics, wellness_metrics
from pacebase.adapters.garmin.source import wellness_items
from pacebase.adapters.sqlite.database import open_database, run_migrations, verify_database_source
from pacebase.adapters.sqlite.metrics import raw_measurements, raw_watermark, write_metrics
from pacebase.domain.errors import SourcePayloadError
from pacebase.domain.types import MetricValues


async def backfill_metrics(
    db: aiosqlite.Connection, *, summaries_only: bool = False
) -> tuple[int, int]:
    """Project archived responses into existing rows. Never synthesize absent dates."""
    await verify_database_source(db, "garmin")
    activities: dict[tuple[str, str], dict[str, int | float | str | None]] = {}
    wellness: dict[str, MetricValues] = {}
    weights: list[tuple[float, str, float]] = []
    hrv_types: list[tuple[str, str, int]] = []
    page: dict[str, Any] = {}
    window = None

    dynamics: dict[str, dict[str, float]] = {}
    failed_files: set[str] = set()

    # Decode outside the write transaction, then reject stale work if any sync overlapped.
    baseline = await raw_watermark(db)
    async for kind, external_id, raw in raw_measurements(db, "garmin"):
        if kind == "activity":
            if ("garmin", external_id) in activities:
                continue
            payload = json.loads(raw)
            try:
                activity = map_activity(payload)
            except SourcePayloadError:
                continue  # Match sync: a rejected item never supersedes a valid projection.
            if activity.external_id != external_id:
                raise SourcePayloadError("Inconsistent Garmin activity identity")
            activities[activity.identity] = activity_metrics(payload)
            if summaries_only:
                for name in ("avg_ground_contact_time_ms", "avg_vertical_oscillation_mm"):
                    if activities[activity.identity][name] is None:
                        del activities[activity.identity][name]
        elif kind == "activity_file":
            if summaries_only or external_id in dynamics:
                continue
            data = base64.b64decode(json.loads(raw)["zip_base64"], validate=True)
            try:
                dynamics[external_id] = running_dynamics(data)
            except SourcePayloadError:
                failed_files.add(external_id)
        else:
            payload = json.loads(raw)
            name, start, end = external_id.split("/")
            if page and (window != (start, end) or name in page):
                raise SourcePayloadError("Incomplete Garmin wellness responses")
            window = (start, end)
            page[name] = payload
            if page.keys() == {"summary", "sleep", "hrv", "weight", "vo2"}:
                for item in wellness_items(
                    page, date.fromisoformat(start), date.fromisoformat(end)
                ):
                    if item["id"] in wellness:
                        continue
                    try:
                        day = map_wellness(item)
                    except SourcePayloadError, AttributeError, TypeError, ValueError:
                        continue
                    if day.weight is not None:
                        weights.append(
                            (day.weight, item["id"], item["weight"]["latestWeight"]["weight"])
                        )
                    if day.hrv_type is not None and day.hrv is not None:
                        hrv_types.append((day.hrv_type, item["id"], day.hrv))
                    wellness[item["id"]] = wellness_metrics(item)
                page = {}
    if page:
        raise SourcePayloadError("Incomplete Garmin wellness responses")

    for external_id, measurements in dynamics.items():
        values = activities.get(("garmin", external_id))
        if values is None:
            raise SourcePayloadError("Missing Garmin activity for stored file")
        for key, value in measurements.items():
            if values[key] is None:
                values[key] = value
    if failed_files - dynamics.keys():
        raise SourcePayloadError("A stored run has no decodable activity file")

    await db.execute("BEGIN IMMEDIATE")
    try:
        if baseline != await raw_watermark(db):
            raise RuntimeError("Raw records changed. Retry after sync completes.")
        await write_metrics(db, activities=activities, wellness=wellness)
        await db.executemany(
            "UPDATE daily_wellness SET hrv_type=? WHERE date=? AND hrv=? AND hrv_type IS NULL",
            hrv_types,
        )
        await db.executemany(
            "UPDATE daily_wellness SET weight=? WHERE date=? AND weight=? AND weight>1000",
            weights,
        )
        await db.commit()
    except BaseException:
        await db.rollback()
        raise
    return len(activities), len(wellness)


async def _run(path: Path, *, summaries_only: bool = False) -> None:
    if not path.is_file():
        raise FileNotFoundError("An existing Garmin database is required")
    async with open_database(path) as db:
        await verify_database_source(db, "garmin")
        await run_migrations(db)
        activities, days = await backfill_metrics(db, summaries_only=summaries_only)
        print(f"Processed {activities} Garmin activity summaries and {days} wellness dates.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument(
        "--summaries-only",
        action="store_true",
        help="Skip FIT decoding and preserve existing running dynamics when absent from summaries",
    )
    args = parser.parse_args()
    asyncio.run(_run(args.database, summaries_only=args.summaries_only))
