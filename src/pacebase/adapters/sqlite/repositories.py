"""SQLite implementation of the repository protocols."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime
from typing import Any

import aiosqlite

from pacebase.domain.activity_categories import is_running_activity_type
from pacebase.domain.entities import (
    Activity,
    ActivityStream,
    DailyWellness,
    Goal,
    GpxRoute,
    PlanTarget,
    PlanWeek,
    RawPayload,
    RunStreams,
    SubjectiveFeeling,
    SyncCursor,
    SyncRun,
    TrainingPlan,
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


def _row_to_goal(row: aiosqlite.Row) -> Goal:
    route: GpxRoute | None = None
    if row["gpx_xml"] is not None or row["route_geojson"] is not None:
        geojson: dict[str, object] | None = None
        if row["route_geojson"] is not None:
            try:
                parsed = json.loads(row["route_geojson"])
                if isinstance(parsed, dict):
                    geojson = parsed
            except ValueError, TypeError:
                geojson = None
        route = GpxRoute(
            raw_xml=row["gpx_xml"] or "",
            distance_m=float(row["distance_m"]) if row["distance_m"] is not None else None,
            ascent_m=float(row["ascent_m"]) if row["ascent_m"] is not None else None,
            route_geojson=geojson,
        )
    return Goal(
        id=row["id"],
        event=row["event"],
        target_date=date.fromisoformat(row["target_date"]) if row["target_date"] else None,
        distance_m=row["distance_m"],
        ascent_m=row["ascent_m"],
        status=row["status"],
        gpx_xml=row["gpx_xml"],
        route=route,
        created_at=_parse_iso_dt(row["created_at"]),
        updated_at=_parse_iso_dt(row["updated_at"]),
        deleted_at=_parse_iso_dt(row["deleted_at"]),
    )


def _row_to_plan_target(row: aiosqlite.Row) -> PlanTarget:
    return PlanTarget(
        kind=row["kind"],
        distance_m=row["distance_m"],
        duration_s=row["duration_s"],
        ascent_m=row["ascent_m"],
        description=row["description"],
    )


def _row_to_plan_week(row: aiosqlite.Row, targets: list[PlanTarget]) -> PlanWeek:
    return PlanWeek(
        week_start=date.fromisoformat(row["week_start"]) if row["week_start"] else None,
        outline=row["outline"],
        targets=list(targets),
    )


def _row_to_plan(
    row: aiosqlite.Row,
    *,
    weeks: list[PlanWeek],
    goal_ids: list[int],
) -> TrainingPlan:
    return TrainingPlan(
        id=row["id"],
        title=row["title"],
        description=row["description"],
        weeks=list(weeks),
        goal_ids=list(goal_ids),
        created_at=_parse_iso_dt(row["created_at"]),
        updated_at=_parse_iso_dt(row["updated_at"]),
    )


def _row_to_feeling(row: aiosqlite.Row) -> SubjectiveFeeling:
    return SubjectiveFeeling(
        id=row["id"],
        timestamp=_parse_iso_dt(row["timestamp"]),
        energy=row["energy"],
        sleep_quality=row["sleep_quality"],
        soreness=row["soreness"],
        stress=row["stress"],
        motivation=row["motivation"],
        note=row["note"],
        created_at=_parse_iso_dt(row["created_at"]),
        updated_at=_parse_iso_dt(row["updated_at"]),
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

        Returns ``None`` when the activity is not a running activity
        (silently skip streams for non-runs, matching design). Otherwise
        returns the integer id — letting the FK constraint raise
        ``IntegrityError`` when the activity does not exist anywhere.
        """
        page_activity = next((a for a in activities if a.external_id == external_id), None)
        if page_activity is not None:
            if not is_running_activity_type(page_activity.activity_type):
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
        if not is_running_activity_type(row["type"]):
            return None
        return int(row["id"])

    def _normalize_streams(
        self,
        external_id: str,
        samples: Sequence[Mapping[str, object]] | RunStreams,
        activities: Sequence[Activity],
    ) -> tuple[list[dict[str, Any]], bool] | None:
        """Return ``(normalized_samples, is_running)`` or ``None`` if not running.

        The running-category guard (via
        ``is_running_activity_type``) is applied identically to both
        input branches — ``RunStreams`` and plain sequences — so that
        non-running activities (ride, strength, etc.) never produce
        stream rows regardless of input type.

        ``is_running`` is ``False`` when the activity exists in the page
        and is not a running activity — the caller skips silently. When
        the activity does not exist anywhere, ``is_running`` is ``True``
        so the FK constraint can fire (caller raises ``IntegrityError``).
        """
        if isinstance(samples, RunStreams):
            activity = next((a for a in activities if a.external_id == external_id), None)
            if activity is not None and not is_running_activity_type(activity.activity_type):
                return None
            output: list[dict[str, Any]] = []
            for ts, val in samples.hr:
                output.append({"type": "hr", "timestamp": ts, "value": float(val)})
            for ts, val in samples.pace:
                output.append({"type": "pace", "timestamp": ts, "value": float(val)})
            return output, True
        activity = next((a for a in activities if a.external_id == external_id), None)
        if activity is not None and not is_running_activity_type(activity.activity_type):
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

    # ------------------------------------------------------------------
    # Planning — goals, plans, feelings
    # ------------------------------------------------------------------

    async def save_goal(self, goal: Goal) -> Goal:
        """Persist a goal, assigning ``id`` on first save."""
        now = goal.created_at or datetime.now(tz=UTC)
        updated_at = goal.updated_at or now
        route_geojson_json: str | None = None
        if goal.route is not None and goal.route.route_geojson is not None:
            route_geojson_json = json.dumps(goal.route.route_geojson)
        if goal.id is None:
            cursor = await self._db.execute(
                "INSERT INTO goals (event, target_date, distance_m, ascent_m, status, "
                "gpx_xml, route_geojson, created_at, updated_at, deleted_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    goal.event,
                    goal.target_date.isoformat() if goal.target_date else None,
                    goal.distance_m,
                    goal.ascent_m,
                    goal.status,
                    goal.gpx_xml,
                    route_geojson_json,
                    _iso(now),
                    _iso(updated_at),
                    _iso(goal.deleted_at),
                ),
            )
            await self._db.commit()
            assert cursor.lastrowid is not None
            return Goal(
                id=cursor.lastrowid,
                event=goal.event,
                target_date=goal.target_date,
                distance_m=goal.distance_m,
                ascent_m=goal.ascent_m,
                status=goal.status,
                gpx_xml=goal.gpx_xml,
                route=goal.route,
                created_at=now,
                updated_at=updated_at,
                deleted_at=goal.deleted_at,
            )
        # Update existing
        await self._db.execute(
            "UPDATE goals SET event = ?, target_date = ?, distance_m = ?, ascent_m = ?, "
            "status = ?, gpx_xml = ?, route_geojson = ?, created_at = ?, updated_at = ?, "
            "deleted_at = ? WHERE id = ?",
            (
                goal.event,
                goal.target_date.isoformat() if goal.target_date else None,
                goal.distance_m,
                goal.ascent_m,
                goal.status,
                goal.gpx_xml,
                route_geojson_json,
                _iso(goal.created_at),
                _iso(goal.updated_at),
                _iso(goal.deleted_at),
                goal.id,
            ),
        )
        await self._db.commit()
        return goal

    async def get_goal(self, goal_id: int) -> Goal | None:
        cursor = await self._db.execute("SELECT * FROM goals WHERE id = ?", (goal_id,))
        row = await cursor.fetchone()
        if row is None:
            return None
        return _row_to_goal(row)

    async def list_goals(
        self,
        *,
        status: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[Goal]:
        """List active goals with optional status filter and pagination."""
        if status is not None:
            cursor = await self._db.execute(
                "SELECT * FROM goals WHERE deleted_at IS NULL AND status = ? "
                "ORDER BY id LIMIT ? OFFSET ?",
                (status, int(limit), int(offset)),
            )
        else:
            cursor = await self._db.execute(
                "SELECT * FROM goals WHERE deleted_at IS NULL ORDER BY id LIMIT ? OFFSET ?",
                (int(limit), int(offset)),
            )
        rows = await cursor.fetchall()
        return [_row_to_goal(r) for r in rows]

    async def soft_delete_goal(self, goal_id: int) -> None:
        """Mark a goal as soft-deleted. Historic plan links remain."""
        now = _iso(datetime.now(tz=UTC))
        await self._db.execute(
            "UPDATE goals SET deleted_at = ?, updated_at = ? WHERE id = ?",
            (now, now, goal_id),
        )
        await self._db.commit()

    async def goal_is_deleted(self, goal_id: int) -> bool:
        cursor = await self._db.execute("SELECT deleted_at FROM goals WHERE id = ?", (goal_id,))
        row = await cursor.fetchone()
        if row is None:
            return False
        return row["deleted_at"] is not None

    async def save_plan(self, plan: TrainingPlan) -> TrainingPlan:
        """Persist a plan with nested weeks/targets and goal links atomically."""
        now = datetime.now(tz=UTC)
        created_at = plan.created_at or now
        updated_at = plan.updated_at or now
        await self._db.execute("BEGIN IMMEDIATE")
        try:
            if plan.id is None:
                cursor = await self._db.execute(
                    "INSERT INTO plans (title, description, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?)",
                    (
                        plan.title,
                        plan.description,
                        _iso(created_at),
                        _iso(updated_at),
                    ),
                )
                assert cursor.lastrowid is not None
                plan_id = int(cursor.lastrowid)
            else:
                plan_id = int(plan.id)
                await self._db.execute(
                    "UPDATE plans SET title = ?, description = ?, "
                    "created_at = ?, updated_at = ? WHERE id = ?",
                    (
                        plan.title,
                        plan.description,
                        _iso(plan.created_at or now),
                        _iso(plan.updated_at or now),
                        plan_id,
                    ),
                )
                # Hard-replace nested structure: delete children to keep
                # the save path a single source of truth. The FK cascade
                # on plan_weeks removes targets automatically.
                await self._db.execute("DELETE FROM plan_weeks WHERE plan_id = ?", (plan_id,))

            weeks = list(plan.weeks)
            for week_index, week in enumerate(weeks):
                week_cursor = await self._db.execute(
                    "INSERT INTO plan_weeks (plan_id, week_start, outline, position) "
                    "VALUES (?, ?, ?, ?)",
                    (
                        plan_id,
                        week.week_start.isoformat() if week.week_start else None,
                        week.outline,
                        week_index,
                    ),
                )
                assert week_cursor.lastrowid is not None
                week_id = int(week_cursor.lastrowid)
                for target_index, target in enumerate(week.targets):
                    await self._db.execute(
                        "INSERT INTO plan_targets (week_id, kind, distance_m, "
                        "duration_s, ascent_m, description, position) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (
                            week_id,
                            target.kind,
                            target.distance_m,
                            target.duration_s,
                            target.ascent_m,
                            target.description,
                            target_index,
                        ),
                    )

            # Always replace the goal links so save() can perform a
            # full plan upsert with no external orchestration.
            await self._db.execute("DELETE FROM plan_goal_links WHERE plan_id = ?", (plan_id,))
            for goal_id in plan.goal_ids:
                await self._db.execute(
                    "INSERT INTO plan_goal_links (plan_id, goal_id) VALUES (?, ?)",
                    (plan_id, int(goal_id)),
                )

            await self._db.commit()
        except Exception:
            await self._db.rollback()
            raise

        saved = await self.get_plan(plan_id)
        assert saved is not None
        return saved

    async def get_plan(self, plan_id: int) -> TrainingPlan | None:
        cursor = await self._db.execute("SELECT * FROM plans WHERE id = ?", (plan_id,))
        row = await cursor.fetchone()
        if row is None:
            return None
        weeks = await self._fetch_plan_weeks(plan_id)
        goal_ids = await self.get_plan_goal_links(plan_id)
        return _row_to_plan(row, weeks=weeks, goal_ids=goal_ids)

    async def list_plans(
        self,
        *,
        limit: int = 50,
        offset: int = 0,
    ) -> list[TrainingPlan]:
        cursor = await self._db.execute(
            "SELECT * FROM plans ORDER BY id LIMIT ? OFFSET ?",
            (int(limit), int(offset)),
        )
        rows = await cursor.fetchall()
        plans: list[TrainingPlan] = []
        for row in rows:
            weeks = await self._fetch_plan_weeks(int(row["id"]))
            goal_ids = await self.get_plan_goal_links(int(row["id"]))
            plans.append(_row_to_plan(row, weeks=weeks, goal_ids=goal_ids))
        return plans

    async def delete_plan(self, plan_id: int) -> None:
        """Hard-delete a plan. FK cascades clean up weeks/targets/links."""
        await self._db.execute("DELETE FROM plans WHERE id = ?", (plan_id,))
        await self._db.commit()

    async def replace_plan(
        self,
        *,
        plan_id: int,
        title: str,
        weeks: list[PlanWeek],
        goal_ids: list[int],
        description: str | None = None,
    ) -> TrainingPlan:
        """Atomically replace a plan's nested structure under a transaction.

        Failed inserts (e.g. invalid goal FK) roll back, leaving the
        original plan intact.
        """
        existing = await self.get_plan(plan_id)
        if existing is None:
            raise ValueError(f"plan id={plan_id} not found")
        replacement = TrainingPlan(
            id=plan_id,
            title=title,
            description=description,
            weeks=list(weeks),
            goal_ids=list(goal_ids),
            created_at=existing.created_at,
            updated_at=datetime.now(tz=UTC),
        )
        return await self.save_plan(replacement)

    async def set_plan_goal_links(self, plan_id: int, goal_ids: Sequence[int]) -> None:
        """Replace the goal links for a plan. Failed inserts roll back.

        Rejects links to soft-deleted or missing goals by raising
        ``ValueError`` instead of relying on FK behaviour alone —
        ``deleted_at`` is a soft-delete flag, not a missing row.
        """
        # Verify plan exists
        cursor = await self._db.execute("SELECT 1 FROM plans WHERE id = ?", (plan_id,))
        if (await cursor.fetchone()) is None:
            raise ValueError(f"plan id={plan_id} not found")
        # Verify goals exist and are not soft-deleted
        for goal_id in goal_ids:
            g_cursor = await self._db.execute(
                "SELECT deleted_at FROM goals WHERE id = ?", (int(goal_id),)
            )
            g_row = await g_cursor.fetchone()
            if g_row is None:
                raise ValueError(f"goal id={goal_id} not found")
            if g_row["deleted_at"] is not None:
                raise ValueError(f"cannot link to deleted goal id={goal_id}")
        await self._db.execute("BEGIN IMMEDIATE")
        try:
            await self._db.execute("DELETE FROM plan_goal_links WHERE plan_id = ?", (plan_id,))
            for goal_id in goal_ids:
                await self._db.execute(
                    "INSERT INTO plan_goal_links (plan_id, goal_id) VALUES (?, ?)",
                    (plan_id, int(goal_id)),
                )
            await self._db.commit()
        except Exception:
            await self._db.rollback()
            raise

    async def get_plan_goal_links(self, plan_id: int) -> list[int]:
        cursor = await self._db.execute(
            "SELECT goal_id FROM plan_goal_links WHERE plan_id = ? ORDER BY goal_id",
            (plan_id,),
        )
        rows = await cursor.fetchall()
        return [int(r["goal_id"]) for r in rows]

    async def _fetch_plan_weeks(self, plan_id: int) -> list[PlanWeek]:
        cursor = await self._db.execute(
            "SELECT * FROM plan_weeks WHERE plan_id = ? ORDER BY position, id",
            (plan_id,),
        )
        week_rows = await cursor.fetchall()
        weeks: list[PlanWeek] = []
        for wrow in week_rows:
            targets_cursor = await self._db.execute(
                "SELECT * FROM plan_targets WHERE week_id = ? ORDER BY position, id",
                (int(wrow["id"]),),
            )
            target_rows = await targets_cursor.fetchall()
            targets = [_row_to_plan_target(t) for t in target_rows]
            weeks.append(_row_to_plan_week(wrow, targets=targets))
        return weeks

    async def save_feeling(self, feeling: SubjectiveFeeling) -> SubjectiveFeeling:
        """Persist a feeling. Assigns ``id`` on first save."""
        now = feeling.created_at or datetime.now(tz=UTC)
        updated_at = feeling.updated_at or now
        if feeling.id is None:
            cursor = await self._db.execute(
                "INSERT INTO subjective_feelings (timestamp, energy, sleep_quality, "
                "soreness, stress, motivation, note, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    _iso(feeling.timestamp),
                    feeling.energy,
                    feeling.sleep_quality,
                    feeling.soreness,
                    feeling.stress,
                    feeling.motivation,
                    feeling.note,
                    _iso(now),
                    _iso(updated_at),
                ),
            )
            await self._db.commit()
            assert cursor.lastrowid is not None
            return SubjectiveFeeling(
                id=cursor.lastrowid,
                timestamp=feeling.timestamp,
                energy=feeling.energy,
                sleep_quality=feeling.sleep_quality,
                soreness=feeling.soreness,
                stress=feeling.stress,
                motivation=feeling.motivation,
                note=feeling.note,
                created_at=now,
                updated_at=updated_at,
            )
        await self._db.execute(
            "UPDATE subjective_feelings SET timestamp = ?, energy = ?, sleep_quality = ?, "
            "soreness = ?, stress = ?, motivation = ?, note = ?, created_at = ?, "
            "updated_at = ? WHERE id = ?",
            (
                _iso(feeling.timestamp),
                feeling.energy,
                feeling.sleep_quality,
                feeling.soreness,
                feeling.stress,
                feeling.motivation,
                feeling.note,
                _iso(feeling.created_at),
                _iso(feeling.updated_at),
                feeling.id,
            ),
        )
        await self._db.commit()
        return feeling

    async def get_feeling(self, feeling_id: int) -> SubjectiveFeeling | None:
        cursor = await self._db.execute(
            "SELECT * FROM subjective_feelings WHERE id = ?", (feeling_id,)
        )
        row = await cursor.fetchone()
        if row is None:
            return None
        return _row_to_feeling(row)

    async def list_feelings(
        self,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[SubjectiveFeeling]:
        clauses: list[str] = []
        params: list[Any] = []
        if start is not None:
            clauses.append("timestamp >= ?")
            params.append(_iso(start))
        if end is not None:
            clauses.append("timestamp <= ?")
            params.append(_iso(end))
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        params.extend([int(limit), int(offset)])
        cursor = await self._db.execute(
            f"SELECT * FROM subjective_feelings {where} ORDER BY timestamp DESC, id "
            f"LIMIT ? OFFSET ?",
            params,
        )
        rows = await cursor.fetchall()
        return [_row_to_feeling(r) for r in rows]

    async def delete_feeling(self, feeling_id: int) -> None:
        await self._db.execute("DELETE FROM subjective_feelings WHERE id = ?", (feeling_id,))
        await self._db.commit()
