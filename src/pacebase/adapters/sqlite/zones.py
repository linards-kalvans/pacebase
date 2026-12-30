"""Dated Garmin heart-rate zone observations, separate from manual profile zones."""

from __future__ import annotations

import json
import math
from datetime import UTC, datetime, tzinfo
from typing import Any

import aiosqlite

from pacebase.domain.entities import RawPayload


async def apply_zone_schema(db: aiosqlite.Connection) -> None:
    await db.execute("""CREATE TABLE garmin_zone_snapshots (
        id INTEGER PRIMARY KEY,
        observed_date TEXT NOT NULL,
        observed_at TEXT NOT NULL,
        configurations_json TEXT NOT NULL
    )""")
    await db.execute(
        "CREATE INDEX idx_garmin_zone_snapshots_date ON garmin_zone_snapshots(observed_at, id)"
    )


class ZoneMixin:
    _db: aiosqlite.Connection
    _db_lock: Any
    _write_transaction: Any

    async def store_zone_observation(
        self, raw: RawPayload, configurations: list[dict[str, Any]], observed_date: str
    ) -> bool:
        if raw.fetch_time is None or raw.fetch_time.tzinfo is None:
            raise ValueError("Zone observation requires an aware timestamp")
        canonical = json.dumps(
            configurations, sort_keys=True, separators=(",", ":"), allow_nan=False
        )
        async with self._write_transaction():
            await self._db.execute(
                "INSERT INTO raw_payloads (source,entity_type,entity_external_id,fetch_time,"
                "payload_json,request_path) VALUES (?,?,?,?,?,?)",
                (
                    raw.source,
                    raw.entity_type,
                    raw.entity_external_id,
                    raw.fetch_time.astimezone(UTC).isoformat(timespec="microseconds"),
                    raw.payload_json,
                    raw.request_path,
                ),
            )
            cursor = await self._db.execute(
                "SELECT configurations_json FROM garmin_zone_snapshots ORDER BY id DESC LIMIT 1"
            )
            previous = await cursor.fetchone()
            if previous is not None and previous[0] == canonical:
                return False
            await self._db.execute(
                "INSERT INTO garmin_zone_snapshots(observed_date,observed_at,configurations_json) "
                "VALUES (?,?,?)",
                (
                    observed_date,
                    raw.fetch_time.astimezone(UTC).isoformat(timespec="microseconds"),
                    canonical,
                ),
            )
            return True

    async def zone_comparison(self, external_id: str, tz: tzinfo) -> dict[str, Any]:
        """Return manual and Garmin sources and activity observations separately."""
        async with self._db_lock:
            cursor = await self._db.execute(
                "SELECT start_time FROM activities WHERE source='garmin' AND external_id=?",
                (external_id,),
            )
            activity = await cursor.fetchone()
            if activity is None:
                raise LookupError("Garmin activity not found")
            timestamp = datetime.fromisoformat(activity[0])
            if timestamp.tzinfo is None:
                raise ValueError("Stored activity timestamp has no timezone")
            day = timestamp.astimezone(tz).date().isoformat()
            cursor = await self._db.execute(
                "SELECT observed_date, configurations_json, observed_at FROM garmin_zone_snapshots "
                "WHERE observed_at<=? ORDER BY observed_at DESC,id DESC LIMIT 1",
                (timestamp.astimezone(UTC).isoformat(timespec="microseconds"),),
            )
            snapshot = await cursor.fetchone()
            cursor = await self._db.execute(
                "SELECT method,unit,lower_bound,upper_bound,effective_date,description "
                "FROM athlete_profile_zones WHERE profile_id=1 AND source='manual' "
                "AND zone_type='heart_rate' AND effective_date=(SELECT MAX(effective_date) "
                "FROM athlete_profile_zones WHERE profile_id=1 AND source='manual' "
                "AND zone_type='heart_rate' AND effective_date<=?) ORDER BY position,id",
                (day,),
            )
            manual = [
                dict(
                    zip(
                        (
                            "method",
                            "unit",
                            "lower_bound",
                            "upper_bound",
                            "effective_date",
                            "description",
                        ),
                        row,
                        strict=True,
                    )
                )
                for row in await cursor.fetchall()
            ]
            cursor = await self._db.execute(
                "SELECT entity_type,payload_json FROM raw_payloads WHERE source='garmin' "
                "AND entity_external_id=? AND entity_type IN ('activity','activity_detail') "
                "ORDER BY fetch_time DESC,id DESC",
                (external_id,),
            )
            observations: list[dict[str, Any]] = []
            seen: set[tuple[str, str, str]] = set()
            for kind, payload in await cursor.fetchall():
                try:
                    obj = json.loads(payload)
                except TypeError, ValueError:
                    continue
                if not isinstance(obj, dict):
                    continue
                identity = obj.get("activityId", obj.get("id"))
                if identity is not None and str(identity) != external_id:
                    continue
                fields = [
                    ("lactateThresholdBpm", obj.get("lactateThresholdBpm")),
                    ("getlactateThresholdSpeed", obj.get("getlactateThresholdSpeed")),
                ]
                summary = obj.get("summaryDTO")
                if isinstance(summary, dict):
                    fields.extend(
                        (f"summaryDTO.{key}", summary.get(key))
                        for key in ("lactateThresholdHeartRate", "lactateThresholdSpeed")
                    )
                for name, value in fields:
                    if (
                        value is None
                        or isinstance(value, bool)
                        or not isinstance(value, (int, float))
                        or not math.isfinite(value)
                    ):
                        continue
                    identity = (kind, name, str(value))
                    if identity in seen:
                        continue
                    seen.add(identity)
                    unit = (
                        "cm/ms"
                        if name == "getlactateThresholdSpeed"
                        else ("m/s" if name.endswith("Speed") else "bpm")
                    )
                    observations.append(
                        {
                            "source_payload": kind,
                            "field": name,
                            "value": value,
                            "unit": unit,
                            "meaning": "activity lactate threshold observation",
                        }
                    )
            return {
                "activity_date": day,
                "manual": manual,
                "garmin": None
                if snapshot is None
                else {
                    "observed_date": snapshot[0],
                    "observed_at": snapshot[2],
                    "configurations": json.loads(snapshot[1]),
                    "date_basis": "first observation of configuration",
                },
                "activity_threshold_observations": observations,
                "precedence": "manual" if manual else "garmin" if snapshot else None,
            }
