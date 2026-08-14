"""SQLite implementation of the repository protocols."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime
from typing import Any

import aiosqlite

from pacebase.domain.entities import (
    Activity,
    ActivityStream,
    DailyWellness,
    RawPayload,
    RunStreams,
    SyncCursor,
    SyncRun,
)


def _iso(value: datetime | date | None) -> str | None:
    """Canonical ISO representation for SQLite storage and comparison.

    For datetimes, always normalise to UTC so lexicographic string
    comparison in SQL matches instant comparison. ``+00:00`` suffixes
    sort correctly against other UTC offsets only when every stored
    value is on the same offset.
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            aware = value.replace(tzinfo=UTC)
        else:
            aware = value.astimezone(UTC)
        return aware.isoformat()
    return value.isoformat()


def _parse_iso_dt(value: str | None) -> datetime | None:
    if value is None:
        return None
    return datetime.fromisoformat(value)


def _parse_iso_date(value: str | None) -> date | None:
    if value is None:
        return None
    return date.fromisoformat(value)


def _row_to_activity(row: aiosqlite.Row) -> Activity:
    return Activity(
        id=row["id"],
        source=row["source"],
        external_id=row["external_id"],
        activity_type=row["type"],
        start_time=datetime.fromisoformat(row["start_time"]),
        source_updated_at=_parse_iso_dt(row["source_updated_at"]),
        duration=row["duration"],
        distance=row["distance"],
        elevation_gain=row["elevation_gain"],
        average_hr=row["average_hr"],
        max_hr=row["max_hr"],
        average_pace=row["average_pace"],
        average_speed=row["average_speed"],
        training_load=row["training_load"],
        perceived_effort=row["perceived_effort"],
    )


def _row_to_wellness(row: aiosqlite.Row) -> DailyWellness:
    return DailyWellness(
        id=row["id"],
        date=date.fromisoformat(row["date"]),
        source_updated_at=_parse_iso_dt(row["source_updated_at"]),
        resting_hr=row["resting_hr"],
        hrv=row["hrv"],
        sleep_duration=row["sleep_duration"],
        sleep_score=row["sleep_score"],
        stress=row["stress"],
        readiness=row["readiness"],
        weight=row["weight"],
        vo2max=row["vo2max"],
    )


def _row_to_sync_run(row: aiosqlite.Row) -> SyncRun:
    return SyncRun(
        id=row["id"],
        started_at=datetime.fromisoformat(row["started_at"]),
        completed_at=_parse_iso_dt(row["completed_at"]),
        status=row["status"],
        error_summary=row["error_summary"],
    )


def _row_to_cursor(row: aiosqlite.Row) -> SyncCursor:
    return SyncCursor(
        id=row["id"],
        dataset=row["dataset"],
        last_cursor_value=row["last_cursor_value"],
        last_synced_at=_parse_iso_dt(row["last_synced_at"]),
    )


def _row_to_stream(row: aiosqlite.Row) -> ActivityStream:
    return ActivityStream(
        id=row["id"],
        activity_id=row["activity_id"],
        type=row["type"],
        timestamp=datetime.fromisoformat(row["timestamp"]),
        value=row["value"],
    )


class SQLiteRepository:
    """Async SQLite-backed repository implementing all reader and writer protocols."""

    def __init__(self, db: aiosqlite.Connection) -> None:
        self._db = db
        self._db.row_factory = aiosqlite.Row

    # ------------------------------------------------------------------
    # Read methods
    # ------------------------------------------------------------------

    async def get_activity(self, external_id: str) -> Activity | None:
        cursor = await self._db.execute(
            "SELECT * FROM activities WHERE external_id = ? ORDER BY id LIMIT 1",
            (external_id,),
        )
        row = await cursor.fetchone()
        if row is None:
            return None
        return _row_to_activity(row)

    async def get_activity_by_id(self, activity_id: int) -> Activity | None:
        cursor = await self._db.execute("SELECT * FROM activities WHERE id = ?", (activity_id,))
        row = await cursor.fetchone()
        if row is None:
            return None
        return _row_to_activity(row)

    async def list_range(self, start: datetime, end: datetime) -> Sequence[Activity]:
        cursor = await self._db.execute(
            "SELECT * FROM activities WHERE start_time >= ? AND start_time <= ? "
            "ORDER BY start_time DESC",
            (_iso(start), _iso(end)),
        )
        rows = await cursor.fetchall()
        return [_row_to_activity(r) for r in rows]

    async def list_recent(self, since: datetime, sport: str | None = None) -> Sequence[Activity]:
        if sport is None:
            cursor = await self._db.execute(
                "SELECT * FROM activities WHERE start_time >= ? ORDER BY start_time DESC",
                (_iso(since),),
            )
        else:
            cursor = await self._db.execute(
                "SELECT * FROM activities WHERE start_time >= ? AND type = ? "
                "ORDER BY start_time DESC",
                (_iso(since), sport),
            )
        rows = await cursor.fetchall()
        return [_row_to_activity(r) for r in rows]

    async def activity_count(self) -> int:
        cursor = await self._db.execute("SELECT COUNT(*) FROM activities")
        row = await cursor.fetchone()
        return int(row[0]) if row else 0

    async def stream_count(self, activity_id: int) -> int:
        cursor = await self._db.execute(
            "SELECT COUNT(*) FROM activity_streams WHERE activity_id = ?",
            (activity_id,),
        )
        row = await cursor.fetchone()
        return int(row[0]) if row else 0

    async def get_streams(self, activity_id: int) -> list[ActivityStream]:
        cursor = await self._db.execute(
            "SELECT * FROM activity_streams WHERE activity_id = ? ORDER BY id",
            (activity_id,),
        )
        rows = await cursor.fetchall()
        return [_row_to_stream(r) for r in rows]

    async def get_wellness(self, day: date) -> DailyWellness | None:
        cursor = await self._db.execute(
            "SELECT * FROM daily_wellness WHERE date = ?", (day.isoformat(),)
        )
        row = await cursor.fetchone()
        if row is None:
            return None
        return _row_to_wellness(row)

    async def list_wellness_range(self, start: date, end: date) -> Sequence[DailyWellness]:
        cursor = await self._db.execute(
            "SELECT * FROM daily_wellness WHERE date >= ? AND date <= ? ORDER BY date DESC",
            (start.isoformat(), end.isoformat()),
        )
        rows = await cursor.fetchall()
        return [_row_to_wellness(r) for r in rows]

    async def list_wellness_recent(self, since: date) -> Sequence[DailyWellness]:
        cursor = await self._db.execute(
            "SELECT * FROM daily_wellness WHERE date >= ? ORDER BY date DESC",
            (since.isoformat(),),
        )
        rows = await cursor.fetchall()
        return [_row_to_wellness(r) for r in rows]

    async def wellness_count(self) -> int:
        cursor = await self._db.execute("SELECT COUNT(*) FROM daily_wellness")
        row = await cursor.fetchone()
        return int(row[0]) if row else 0

    async def get_cursor(self, dataset: str) -> SyncCursor | None:
        cursor = await self._db.execute("SELECT * FROM sync_cursors WHERE dataset = ?", (dataset,))
        row = await cursor.fetchone()
        if row is None:
            return None
        return _row_to_cursor(row)

    async def cursor_value(self, dataset: str) -> str | None:
        cur = await self.get_cursor(dataset)
        return cur.last_cursor_value if cur else None

    async def get_sync_run(self, run_id: int) -> SyncRun | None:
        cursor = await self._db.execute("SELECT * FROM sync_runs WHERE id = ?", (run_id,))
        row = await cursor.fetchone()
        if row is None:
            return None
        return _row_to_sync_run(row)

    async def latest_terminal_completed_at(self) -> datetime | None:
        """Return the most recent terminal (succeeded/partial-failure) completion.

        Failed runs are excluded — only terminal-completed runs
        advance the planner's baseline. Returns ``None`` when no
        prior terminal run exists.
        """
        cursor = await self._db.execute(
            "SELECT completed_at FROM sync_runs "
            "WHERE status IN ('succeeded', 'partial-failure') "
            "AND completed_at IS NOT NULL "
            "ORDER BY completed_at DESC LIMIT 1"
        )
        row = await cursor.fetchone()
        if row is None:
            return None
        raw = row["completed_at"]
        if not isinstance(raw, str):
            return None
        return datetime.fromisoformat(raw)

    async def raw_payload_count(self, entity_type: str, entity_external_id: str) -> int:
        cursor = await self._db.execute(
            "SELECT COUNT(*) FROM raw_payloads WHERE entity_type = ? AND entity_external_id = ?",
            (entity_type, entity_external_id),
        )
        row = await cursor.fetchone()
        return int(row[0]) if row else 0

    # ------------------------------------------------------------------
    # Write methods
    # ------------------------------------------------------------------

    async def start_sync_run(self) -> SyncRun:
        now = datetime.now().astimezone()
        cursor = await self._db.execute(
            "INSERT INTO sync_runs (started_at, status) VALUES (?, ?)",
            (_iso(now), "started"),
        )
        await self._db.commit()
        run_id = cursor.lastrowid
        assert run_id is not None
        return SyncRun(id=run_id, started_at=now, status="started")

    async def finish_sync_run(
        self, run_id: int, status: str, error_summary: str | None = None
    ) -> None:
        now = datetime.now().astimezone()
        await self._db.execute(
            "UPDATE sync_runs SET completed_at = ?, status = ?, error_summary = ? WHERE id = ?",
            (_iso(now), status, error_summary, run_id),
        )
        await self._db.commit()

    async def set_cursor(self, dataset: str, value: str, synced_at: datetime | None = None) -> None:
        ts = _iso(synced_at) if synced_at is not None else _iso(datetime.now().astimezone())
        await self._db.execute(
            "INSERT INTO sync_cursors (dataset, last_cursor_value, last_synced_at) "
            "VALUES (?, ?, ?) "
            "ON CONFLICT(dataset) DO UPDATE SET "
            "last_cursor_value = excluded.last_cursor_value, "
            "last_synced_at = excluded.last_synced_at",
            (dataset, value, ts),
        )
        await self._db.commit()

    async def persist_page(
        self,
        *,
        raw_payloads: Sequence[RawPayload],
        activities: Sequence[Activity],
        wellness: Sequence[DailyWellness],
        streams: Mapping[str, Sequence[Mapping[str, object]]] | Mapping[str, RunStreams] | None,
        cursor: SyncCursor | None,
    ) -> None:
        """Atomically persist a page: raw, projections, streams, cursor."""
        await self._db.execute("BEGIN IMMEDIATE")
        try:
            for raw in raw_payloads:
                await self._db.execute(
                    "INSERT INTO raw_payloads "
                    "(source, entity_type, entity_external_id, fetch_time, "
                    "payload_json, request_path, request_cursor) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        raw.source,
                        raw.entity_type,
                        raw.entity_external_id,
                        _iso(raw.fetch_time),
                        raw.payload_json,
                        raw.request_path,
                        raw.request_cursor,
                    ),
                )

            for activity in activities:
                await self._upsert_activity(activity)

            for w in wellness:
                await self._upsert_wellness(w)

            if streams:
                for external_id, samples in streams.items():
                    normalized = self._normalize_streams(external_id, samples, activities)
                    if normalized is None:
                        continue
                    samples_list, _is_run = normalized
                    # Resolve internal id; raises if not found (FK enforcement).
                    internal_id = await self._resolve_activity_id_for_streams(
                        external_id, activities
                    )
                    # Replace existing streams for this activity (revision semantics).
                    await self._db.execute(
                        "DELETE FROM activity_streams WHERE activity_id = ?",
                        (internal_id,),
                    )
                    for sample in samples_list:
                        await self._db.execute(
                            "INSERT INTO activity_streams "
                            "(activity_id, type, timestamp, value) "
                            "VALUES (?, ?, ?, ?)",
                            (
                                internal_id,
                                sample["type"],
                                _iso(sample["timestamp"]),
                                float(sample["value"]),
                            ),
                        )

            if cursor is not None:
                await self._db.execute(
                    "INSERT INTO sync_cursors (dataset, last_cursor_value, last_synced_at) "
                    "VALUES (?, ?, ?) "
                    "ON CONFLICT(dataset) DO UPDATE SET "
                    "last_cursor_value = excluded.last_cursor_value, "
                    "last_synced_at = excluded.last_synced_at",
                    (
                        cursor.dataset,
                        cursor.last_cursor_value,
                        _iso(cursor.last_synced_at or datetime.now().astimezone()),
                    ),
                )

            await self._db.commit()
        except Exception:
            await self._db.rollback()
            raise

    async def _upsert_activity(self, activity: Activity) -> None:
        await self._db.execute(
            "INSERT INTO activities ("
            "source, external_id, source_updated_at, type, start_time, duration, "
            "distance, elevation_gain, average_hr, max_hr, average_pace, "
            "average_speed, training_load, perceived_effort) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(source, external_id) DO UPDATE SET "
            "source_updated_at = excluded.source_updated_at, "
            "type = excluded.type, "
            "start_time = excluded.start_time, "
            "duration = excluded.duration, "
            "distance = excluded.distance, "
            "elevation_gain = excluded.elevation_gain, "
            "average_hr = excluded.average_hr, "
            "max_hr = excluded.max_hr, "
            "average_pace = excluded.average_pace, "
            "average_speed = excluded.average_speed, "
            "training_load = excluded.training_load, "
            "perceived_effort = excluded.perceived_effort",
            (
                activity.source,
                activity.external_id,
                _iso(activity.source_updated_at),
                activity.activity_type,
                _iso(activity.start_time),
                activity.duration,
                activity.distance,
                activity.elevation_gain,
                activity.average_hr,
                activity.max_hr,
                activity.average_pace,
                activity.average_speed,
                activity.training_load,
                activity.perceived_effort,
            ),
        )

    async def _upsert_wellness(self, w: DailyWellness) -> None:
        await self._db.execute(
            "INSERT INTO daily_wellness ("
            "date, source_updated_at, resting_hr, hrv, sleep_duration, sleep_score, "
            "stress, readiness, weight, vo2max) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(date) DO UPDATE SET "
            "source_updated_at = excluded.source_updated_at, "
            "resting_hr = excluded.resting_hr, "
            "hrv = excluded.hrv, "
            "sleep_duration = excluded.sleep_duration, "
            "sleep_score = excluded.sleep_score, "
            "stress = excluded.stress, "
            "readiness = excluded.readiness, "
            "weight = excluded.weight, "
            "vo2max = excluded.vo2max",
            (
                w.date.isoformat() if w.date is not None else "",
                _iso(w.source_updated_at),
                w.resting_hr,
                w.hrv,
                w.sleep_duration,
                w.sleep_score,
                w.stress,
                w.readiness,
                w.weight,
                w.vo2max,
            ),
        )

    async def _resolve_activity_id_for_streams(
        self, external_id: str, activities: Sequence[Activity]
    ) -> int | None:
        """Resolve the internal activity id needed to insert streams.

        Returns ``None`` when the activity is not a run (silently skip
        streams for non-runs, matching design). Otherwise returns the
        integer id — letting the FK constraint raise ``IntegrityError``
        when the activity does not exist anywhere.
        """
        page_activity = next((a for a in activities if a.external_id == external_id), None)
        if page_activity is not None:
            if page_activity.activity_type != "run":
                return None
            if page_activity.id is not None:
                return page_activity.id

        cursor = await self._db.execute(
            "SELECT id, type FROM activities WHERE external_id = ?",
            (external_id,),
        )
        row = await cursor.fetchone()
        if row is None:
            # Will cause FK violation when streams are inserted.
            return -1
        if row["type"] != "run":
            return None
        return int(row["id"])

    def _normalize_streams(
        self,
        external_id: str,
        samples: Sequence[Mapping[str, object]] | RunStreams,
        activities: Sequence[Activity],
    ) -> tuple[list[dict[str, Any]], bool] | None:
        """Return ``(normalized_samples, is_run)`` or ``None`` if not a run.

        ``is_run`` is ``False`` when the activity exists in the page and
        is not a run — the caller skips silently. When the activity
        does not exist anywhere, ``is_run`` is ``True`` so the FK
        constraint can fire (caller raises ``IntegrityError``).
        """
        if isinstance(samples, RunStreams):
            output: list[dict[str, Any]] = []
            for ts, val in samples.hr:
                output.append({"type": "hr", "timestamp": ts, "value": float(val)})
            for ts, val in samples.pace:
                output.append({"type": "pace", "timestamp": ts, "value": float(val)})
            return output, True
        activity = next((a for a in activities if a.external_id == external_id), None)
        if activity is not None and activity.activity_type != "run":
            return None
        normalized: list[dict[str, Any]] = []
        for s in samples:
            sample_map = dict(s)
            normalized.append(
                {
                    "type": sample_map["type"],
                    "timestamp": sample_map["timestamp"],
                    "value": sample_map["value"],
                }
            )
        return normalized, True

    async def apply_migrations(self) -> None:
        """Apply pending schema migrations. Convenience for the CLI."""
        from pacebase.adapters.sqlite.database import run_migrations

        await run_migrations(self._db)
