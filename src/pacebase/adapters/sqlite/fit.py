"""Private FIT projections, stored independently from the existing HR/pace contract."""

from __future__ import annotations

import base64
import binascii
import json
from datetime import UTC, datetime
from typing import Any

import aiosqlite

from pacebase.adapters.garmin.fit import decode_run_streams
from pacebase.adapters.garmin.mapper import map_activity
from pacebase.adapters.garmin.metrics import activity_metrics
from pacebase.domain.activity_categories import is_running_activity_type
from pacebase.domain.entities import RunStreams
from pacebase.domain.errors import SourcePayloadError


async def apply_fit_schema(db: aiosqlite.Connection) -> None:
    await db.execute("""CREATE TABLE garmin_fit_records (
        activity_id INTEGER NOT NULL REFERENCES activities(id) ON DELETE CASCADE,
        kind TEXT NOT NULL, position INTEGER NOT NULL, payload_json TEXT NOT NULL,
        PRIMARY KEY (activity_id, kind, position))""")
    await db.execute("""CREATE TABLE garmin_fit_diagnostics (
        activity_id INTEGER PRIMARY KEY REFERENCES activities(id) ON DELETE CASCADE,
        outcome TEXT NOT NULL, updated_at TEXT NOT NULL)""")


async def replace_fit(db: aiosqlite.Connection, activity_id: int, streams: RunStreams) -> None:
    if streams.decode_failed:
        return
    await db.execute("DELETE FROM garmin_fit_records WHERE activity_id = ?", (activity_id,))
    for kind, records in (
        ("sample", streams.fit_samples),
        ("lap", streams.fit_laps),
        ("session", streams.fit_sessions),
        ("event", streams.fit_events),
    ):
        await db.executemany(
            "INSERT INTO garmin_fit_records VALUES (?, ?, ?, ?)",
            [
                (activity_id, kind, i, json.dumps(record, sort_keys=True, allow_nan=False))
                for i, record in enumerate(records)
            ],
        )
    # Resolve provenance again on revisions. Existing columns may have come
    # from an older FIT file or from an authoritative Garmin summary.
    summary = {}
    async with db.execute(
        """SELECT r.payload_json,a.external_id FROM raw_payloads r JOIN activities a
        ON a.source=r.source AND a.external_id=r.entity_external_id WHERE a.id=?
        AND r.entity_type='activity' ORDER BY r.id DESC""",
        (activity_id,),
    ) as rows:
        async for payload, identity in rows:
            try:
                obj = json.loads(payload)
                if isinstance(obj, dict) and map_activity(obj).external_id == identity:
                    summary = activity_metrics(obj)
                    break
            except ValueError, TypeError, OverflowError, SourcePayloadError:
                continue
    values = []
    for field in ("avg_ground_contact_time_ms", "avg_vertical_oscillation_mm"):
        value = summary.get(field)
        values.append(value if value is not None else streams.dynamics.get(field))
    await db.execute(
        """UPDATE activities SET avg_ground_contact_time_ms=?,avg_vertical_oscillation_mm=?
        WHERE id=?""",
        (*values, activity_id),
    )
    await diagnostic(db, activity_id, "decoded")


async def diagnostic(db: aiosqlite.Connection, activity_id: int, outcome: str) -> None:
    await db.execute(
        "INSERT INTO garmin_fit_diagnostics VALUES (?, ?, ?) "
        "ON CONFLICT(activity_id) DO UPDATE SET outcome=excluded.outcome, "
        "updated_at=excluded.updated_at",
        (activity_id, outcome, datetime.now(UTC).isoformat()),
    )


async def read_fit(
    db: aiosqlite.Connection, external_id: str, offset: int, limit: int
) -> dict[str, Any]:
    if offset < 0 or not 1 <= limit <= 1000:
        raise ValueError("offset must be nonnegative and limit between 1 and 1000")
    cursor = await db.execute(
        """SELECT a.id,d.outcome,s.status,EXISTS(SELECT 1 FROM raw_payloads r
        WHERE r.source=a.source AND r.entity_type='activity_file' AND r.entity_external_id=a.external_id)
        FROM activities a LEFT JOIN garmin_fit_diagnostics d ON d.activity_id=a.id
        LEFT JOIN garmin_repair_state s ON s.kind='file' AND s.external_id=a.external_id
        WHERE a.source='garmin' AND a.external_id=?""",
        (external_id,),
    )
    row = await cursor.fetchone()
    if row is None:
        raise ValueError("Garmin activity not found")
    result: dict[str, Any] = {
        "status": row[1] or row[2] or ("archived" if row[3] else "not_requested")
    }
    for kind, key in (
        ("sample", "samples"),
        ("lap", "laps"),
        ("session", "sessions"),
        ("event", "events"),
    ):
        cursor = await db.execute(
            "SELECT payload_json FROM garmin_fit_records WHERE activity_id=? AND kind=? "
            "AND position>=? ORDER BY position LIMIT ?",
            (
                row[0],
                kind,
                offset if kind == "sample" else 0,
                limit + 1 if kind == "sample" else 1001,
            ),
        )
        values = [json.loads(item[0]) for item in await cursor.fetchall()]
        if kind == "sample":
            result["next_offset"] = offset + limit if len(values) > limit else None
            values = values[:limit]
        elif len(values) > 1000:
            result.setdefault("truncated", []).append(key)
            values = values[:1000]
        result[key] = values
    pauses = []
    pause_start = None
    for event in result["events"]:
        event_type = event.get("event_type")
        if event_type in {"stop", "stop_all", "stop_disable", "stop_disable_all"}:
            if pause_start is None:
                pause_start = event["timestamp"]
        elif event_type == "start" and pause_start is not None:
            pauses.append({"start_time": pause_start, "end_time": event["timestamp"]})
            pause_start = None
    result["pauses"] = pauses
    return result


async def replace_run_streams(
    db: aiosqlite.Connection, activity_id: int, streams: RunStreams
) -> None:
    """Replace both projections under the caller's write transaction."""
    await replace_fit(db, activity_id, streams)
    await db.execute("DELETE FROM activity_streams WHERE activity_id=?", (activity_id,))
    for kind, samples in (("hr", streams.hr), ("pace", streams.pace)):
        await db.executemany(
            "INSERT INTO activity_streams (activity_id,type,timestamp,value) VALUES (?,?,?,?)",
            [(activity_id, kind, ts.astimezone(UTC).isoformat(), value) for ts, value in samples],
        )


async def replay_fit(db: aiosqlite.Connection, external_id: str | None = None) -> dict[str, int]:
    """Recover the newest valid original per run in isolated transactions."""
    cursor = await db.execute(
        """SELECT a.id FROM activities a
        WHERE a.source='garmin' AND (? IS NULL OR a.external_id=?) AND EXISTS (SELECT 1 FROM raw_payloads r
        WHERE r.source='garmin' AND r.entity_type='activity_file'
        AND r.entity_external_id=a.external_id) ORDER BY a.id""",
        (external_id, external_id),
    )
    rows = await cursor.fetchall()
    result = {"decoded": 0, "failed": 0, "skipped": 0}
    for (activity_id,) in rows:
        try:
            await db.execute("BEGIN IMMEDIATE")
            current = await (
                await db.execute(
                    "SELECT type,external_id FROM activities WHERE source='garmin' AND id=?",
                    (activity_id,),
                )
            ).fetchone()
            if current is None or not is_running_activity_type(current[0]):
                result["skipped"] += 1
                await db.rollback()
                continue
            failed = False
            async with db.execute(
                """SELECT payload_json FROM raw_payloads WHERE source='garmin'
                AND entity_type='activity_file' AND entity_external_id=? ORDER BY id DESC""",
                (current[1],),
            ) as originals:
                while (raw_row := await originals.fetchone()) is not None:
                    try:
                        data = base64.b64decode(json.loads(raw_row[0])["zip_base64"], validate=True)
                        streams = decode_run_streams(data)
                    except ValueError, KeyError, TypeError, binascii.Error, SourcePayloadError:
                        failed = True
                        result["failed"] += 1
                        # A damaged revision must never downgrade valid stored samples.
                        existing = await (
                            await db.execute(
                                "SELECT 1 FROM garmin_fit_records WHERE activity_id=? LIMIT 1",
                                (activity_id,),
                            )
                        ).fetchone()
                        if existing:
                            await diagnostic(db, activity_id, "retained_previous")
                            break
                        continue
                    await replace_run_streams(db, activity_id, streams)
                    if failed:
                        await diagnostic(db, activity_id, "recovered_previous")
                    result["decoded"] += 1
                    break
                else:
                    await diagnostic(db, activity_id, "decode_failed")
            await db.commit()
        except BaseException:
            await db.rollback()
            raise
    return result
