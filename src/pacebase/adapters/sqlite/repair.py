"""Persistent request-level state for Garmin historical repair."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import aiosqlite


async def apply_repair_schema(db: aiosqlite.Connection) -> None:
    await db.execute("""CREATE TABLE garmin_repair_state (
        kind TEXT NOT NULL, external_id TEXT NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('data','empty','unsupported','retryable')),
        checked_at TEXT NOT NULL, PRIMARY KEY(kind, external_id)
    )""")


class RepairMixin:
    _db: aiosqlite.Connection
    _db_lock: Any

    async def repair_statuses(self) -> dict[tuple[str, str], str]:
        """Include existing archives to avoid re-fetching pre-migration work."""
        async with self._db_lock:
            async with self._db.execute(
                "SELECT kind, external_id, status FROM garmin_repair_state"
            ) as rows:
                result = {(kind, identity): status async for kind, identity, status in rows}
            async with self._db.execute("""SELECT a.external_id,d.outcome FROM garmin_fit_diagnostics d
                JOIN activities a ON a.id=d.activity_id""") as rows:
                async for identity, outcome in rows:
                    result.setdefault(
                        ("file", identity), "retryable" if outcome == "decode_failed" else "data"
                    )
            async with self._db.execute(
                "SELECT entity_external_id FROM raw_payloads WHERE source='garmin' "
                "AND entity_type='activity_file' GROUP BY entity_external_id"
            ) as rows:
                async for (identity,) in rows:
                    result.setdefault(("file", identity), "archived")
            async with self._db.execute(
                "SELECT kind, external_id, request_path,payload_json FROM garmin_details"
            ) as rows:
                async for kind, identity, path, payload in rows:
                    target = detail_kind(kind, path)
                    if target is not None and (target, identity) not in result:
                        result[target, identity] = detail_status(target, json.loads(payload))
            return result

    async def _record_status(self, kind: str, identity: str, status: str) -> None:
        await self._db.execute(
            "INSERT INTO garmin_repair_state(kind, external_id, status, checked_at) "
            "VALUES (?, ?, ?, ?) ON CONFLICT(kind, external_id) DO UPDATE SET "
            "status=excluded.status, checked_at=excluded.checked_at",
            (kind, identity, status, datetime.now(UTC).isoformat()),
        )

    async def set_repair_status(self, kind: str, identity: str, status: str) -> None:
        async with self._db_lock:
            try:
                await self._record_status(kind, identity, status)
                await self._db.commit()
            except BaseException:
                await self._db.rollback()
                raise


def detail_kind(kind: str, path: str) -> str | None:
    if kind == "activity_detail":
        return "activity"
    if kind == "activity_workout":
        return "workout"
    if kind == "wellness_detail":
        if "/hrv-service/" in path:
            return "hrv"
        if "dailyHeartRate" in path:
            return "heart_rate"
        if "bodyBattery/reports/daily" in path:
            return "body_battery"
    return None


def detail_status(kind: str, payload: dict[str, Any]) -> str:
    if kind == "heart_rate":
        values = payload.get("daily_heart_rate", {}).get("heartRateValues")
    elif kind == "body_battery":
        values = any(row.get("bodyBatteryValuesArray") for row in payload.get("body_battery", []))
    else:
        values = any(payload.values())
    return "data" if values else "empty"
