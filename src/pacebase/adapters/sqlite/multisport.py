"""Sport-specific projections, kept out of the running stream tables."""

import json
from collections import Counter
from contextlib import nullcontext
from datetime import UTC, date, datetime, timedelta
from typing import Any

import aiosqlite

from pacebase.application.garmin_repair import detail_sport
from pacebase.domain.entities import RawPayload
from pacebase.domain.errors import SourcePayloadError


class MultisportMixin:
    _db: aiosqlite.Connection
    _db_lock: Any
    _write_transaction: Any
    _record_status: Any
    get_activity_by_source: Any

    async def _project_vo2(self, raw: RawPayload) -> None:
        from pacebase.adapters.garmin.vo2 import parse_vo2

        if raw.fetch_time is None:
            raise SourcePayloadError("Missing VO2 observation time")
        observed = raw.fetch_time.astimezone(UTC).isoformat(timespec="microseconds")
        measurements = parse_vo2(raw)
        # Full multi-sport responses replace the requested days, including missing
        # values. Keep a timestamp even for empty days to reject late responses.
        if "CYCLING" in raw.request_path:
            _, first, last = raw.entity_external_id.split("/")
            day = date.fromisoformat(first)
            seen = {d for d, _, _ in measurements}
            while day <= date.fromisoformat(last):
                cursor = await self._db.execute(
                    """INSERT INTO sport_vo2_snapshots VALUES(?,?)
                    ON CONFLICT(day) DO UPDATE SET observed_at=excluded.observed_at
                    WHERE excluded.observed_at>=sport_vo2_snapshots.observed_at""",
                    (str(day), observed),
                )
                if cursor.rowcount:
                    await self._db.execute(
                        "DELETE FROM sport_vo2max WHERE day=? AND observed_at<=?",
                        (str(day), observed),
                    )
                    await self._record_status(
                        "vo2_day", str(day), "data" if str(day) in seen else "empty"
                    )
                if str(day) == last:
                    break
                day += timedelta(days=1)
        await self._db.executemany(
            """INSERT INTO sport_vo2max SELECT ?,?,?,?
            WHERE NOT EXISTS(SELECT 1 FROM sport_vo2_snapshots WHERE day=? AND observed_at>?)
            ON CONFLICT(day,sport) DO UPDATE SET vo2max=excluded.vo2max,observed_at=excluded.observed_at
            WHERE excluded.observed_at>=sport_vo2max.observed_at""",
            [(key, sport, value, observed, key, observed) for key, sport, value in measurements],
        )

    async def save_sport_file(
        self,
        raw: RawPayload,
        sport: str,
        records: list[dict[str, Any]] | None,
        *,
        archive: bool = True,
    ) -> None:
        async with self._write_transaction() if archive else nullcontext():
            key = raw.entity_external_id
            activity = await self.get_activity_by_source("garmin", key)
            if (
                activity is None
                or detail_sport(activity) != sport
                or raw.source != "garmin"
                or raw.entity_type != "sport_file"
            ):
                raise SourcePayloadError("Sport file identity mismatch")
            if archive:
                await self._db.execute(
                    """INSERT INTO raw_payloads
                    (source,entity_type,entity_external_id,fetch_time,payload_json,request_path)
                    VALUES(?,?,?,?,?,?)""",
                    (
                        raw.source,
                        raw.entity_type,
                        key,
                        raw.fetch_time.isoformat() if raw.fetch_time else None,
                        raw.payload_json,
                        raw.request_path,
                    ),
                )
            if records is not None:
                await self._db.execute(
                    "DELETE FROM sport_records WHERE activity_id=?", (activity.id,)
                )
                await self._db.executemany(
                    "INSERT INTO sport_records VALUES(?,?,?,?)",
                    [
                        (activity.id, sport, i, json.dumps(item, allow_nan=False))
                        for i, item in enumerate(records)
                    ],
                )
            await self._record_status(
                sport + "_file",
                key,
                "unsupported" if records is None else "data" if records else "empty",
            )

    async def replay_sports(self) -> dict[str, int]:
        """Rebuild the latest valid sport projections without appending to raw history."""
        from pacebase.adapters.garmin.multisport import project_original

        counts: Counter[str] = Counter()
        async with self._db_lock:
            async with self._db.execute("""SELECT id FROM raw_payloads WHERE source='garmin' AND
                (entity_type IN ('sport_file','vo2_history') OR
                (entity_type='wellness' AND entity_external_id LIKE 'vo2/%' AND request_path LIKE '%CYCLING%'))
                ORDER BY id ASC""") as cursor:
                ids = [r[0] async for r in cursor]

            for identity in ids:
                async with self._write_transaction():
                    row = await (
                        await self._db.execute(
                            """SELECT entity_type,entity_external_id,fetch_time,payload_json,request_path
                        FROM raw_payloads WHERE id=?""",
                            (identity,),
                        )
                    ).fetchone()
                    if row is None:
                        continue
                    kind, key, stamp, payload, path = row
                    # Replay in archive order. Failed decodes preserve the last
                    # good projection while still recording the newest failure.
                    raw = RawPayload(
                        source="garmin",
                        entity_type=kind,
                        entity_external_id=key,
                        fetch_time=datetime.fromisoformat(stamp),
                        payload_json=payload,
                        request_path=path,
                    )
                    if kind != "sport_file":
                        await self._project_vo2(raw)
                        counts["vo2_batches"] += 1
                        continue
                    try:
                        status = await project_original(self, raw, archive=False)
                    except SourcePayloadError:
                        counts["skipped"] += 1
                        continue
                    counts[status] += 1

        return dict(counts)

    async def sport_detail(
        self, external_id: str, sport: str | None, offset: int, limit: int
    ) -> dict[str, Any]:
        async with self._db_lock:
            rows = await self._db.execute_fetchall(
                """SELECT r.payload_json FROM sport_records r JOIN activities a ON r.activity_id=a.id
                WHERE a.source='garmin' AND a.external_id=? AND r.sport=? AND r.position>=? ORDER BY r.position LIMIT ?""",
                (external_id, sport, offset, limit + 1),
            )
            children = await self._db.execute_fetchall(
                "SELECT external_id FROM activities WHERE source='garmin' AND parent_external_id=? ORDER BY start_time,id",
                (external_id,),
            )
            status = await self._db.execute_fetchall(
                "SELECT status FROM garmin_repair_state WHERE kind=? AND external_id=?",
                (f"{sport}_file", external_id),
            )
            rows = list(rows)
            status = list(status)
            return {
                "records": [json.loads(r[0]) for r in rows[:limit]],
                "next_offset": offset + limit if len(rows) > limit else None,
                "child_external_ids": [r[0] for r in children],
                "status": status[0][0] if status else "not_requested",
            }

    async def sport_vo2max(self, start: date, end: date) -> list[dict[str, Any]]:
        async with self._db_lock:
            rows = await self._db.execute_fetchall(
                "SELECT day,sport,vo2max FROM sport_vo2max WHERE day BETWEEN ? AND ? ORDER BY day,sport",
                (str(start), str(end)),
            )
            return [dict(row) for row in rows]
