"""SQLite implementation of the repository protocols."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta, tzinfo
from functools import wraps
from typing import Any, cast

import aiosqlite

from pacebase.adapters.sqlite.metrics import write_metrics
from pacebase.adapters.sqlite.multisport import MultisportMixin
from pacebase.adapters.sqlite.repair import RepairMixin, detail_kind, detail_status
from pacebase.adapters.sqlite.zones import ZoneMixin
from pacebase.domain.activity_categories import is_running_activity_type
from pacebase.domain.activity_feedback import ActivityFeedback, ActivityFeedbackView
from pacebase.domain.entities import (
    Activity,
    ActivityStream,
    AthleteProfile,
    AvailabilityWindow,
    CoachingPreferences,
    DailyWellness,
    DatasetCoverage,
    DatasetSyncAttempt,
    Goal,
    GpxRoute,
    HrvReference,
    PlannedWorkout,
    PlanRevision,
    PlanTarget,
    PlanWeek,
    RaceResult,
    RawPayload,
    RunStreams,
    SubjectiveFeeling,
    SyncCursor,
    SyncRun,
    TrainingBlock,
    TrainingConstraint,
    TrainingPlan,
    TrainingZone,
)
from pacebase.domain.errors import ConflictError, NotFoundError, SourcePayloadError
from pacebase.domain.measurements import ACTIVITY_METRICS, WELLNESS_METRICS
from pacebase.domain.plan_revisions import (
    plan_creation_diff,
    plan_diff,
    plan_snapshot,
)
from pacebase.domain.types import MetricValues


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


def _fully_observed_day_end(
    requested_end: date,
    completed_at: datetime,
    timezone: tzinfo | None,
) -> date:
    """Return the last day a clean attempt can prove was fully observed.

    A clean fetch proves the requested days only up to the local calendar day
    *before* the attempt completed: the completion day itself may still receive
    records after the fetch. Without this guard a same-day clean sync marks the
    current day as covered, letting a later activity silently reverse a
    ``not_supported`` or ``partial`` conclusion. Days before the completion day
    stay covered, so genuinely complete historical conclusions are retained. A
    requested end after the completion day is also capped: those future or
    never-observed days are never reported as covered.
    """
    if completed_at.tzinfo is None:
        completed_at = completed_at.replace(tzinfo=UTC)
    zone = timezone if timezone is not None else UTC
    completion_day = completed_at.astimezone(zone).date()
    # Always cap at the day before completion, even when the request somehow
    # extends past it: days after completion were never observed and must never
    # be reported as covered.
    return min(requested_end, completion_day - timedelta(days=1))


def _row_to_activity(row: aiosqlite.Row) -> Activity:
    return Activity(
        id=row["id"],
        source=row["source"],
        external_id=row["external_id"],
        activity_type=row["type"],
        provider_type=row["provider_type"],
        parent_external_id=row["parent_external_id"],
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
        metrics={name: row[name] for name in ACTIVITY_METRICS},
    )


def _row_to_wellness(row: aiosqlite.Row) -> DailyWellness:
    return DailyWellness(
        id=row["id"],
        date=date.fromisoformat(row["date"]),
        source_updated_at=_parse_iso_dt(row["source_updated_at"]),
        resting_hr=row["resting_hr"],
        hrv=row["hrv"],
        hrv_type=row["hrv_type"],
        sleep_duration=row["sleep_duration"],
        sleep_score=row["sleep_score"],
        stress=row["stress"],
        readiness=row["readiness"],
        weight=row["weight"],
        vo2max=row["vo2max"],
        metrics={name: row[name] for name in WELLNESS_METRICS},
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


def _row_to_dataset_attempt(row: aiosqlite.Row) -> DatasetSyncAttempt:
    return DatasetSyncAttempt(
        id=row["id"],
        dataset=row["dataset"],
        request_kind=row["request_kind"],
        requested_start=_parse_iso_date(row["requested_start"]),
        requested_end=_parse_iso_date(row["requested_end"]),
        attempted_at=_parse_iso_dt(row["attempted_at"]),
        completed_at=_parse_iso_dt(row["completed_at"]),
        outcome=row["outcome"],
        error_reason=row["error_reason"],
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
        target_date=_parse_iso_date(row["target_date"]),
        distance_m=row["distance_m"],
        ascent_m=row["ascent_m"],
        official_distance_m=row["official_distance_m"],
        official_ascent_m=row["official_ascent_m"],
        distance_source=row["distance_source"],
        ascent_source=row["ascent_source"],
        status=row["status"],
        gpx_xml=row["gpx_xml"],
        route=route,
        created_at=_parse_iso_dt(row["created_at"]),
        updated_at=_parse_iso_dt(row["updated_at"]),
        deleted_at=_parse_iso_dt(row["deleted_at"]),
        goal_type=row["goal_type"],
        priority=row["priority"],
        effective_start=_parse_iso_date(row["effective_start"]),
        notes=row["notes"],
        category=row["category"],
        terrain=row["terrain"],
        target_time_s=row["target_time_s"],
        completion_objective=row["completion_objective"],
        event_url=row["event_url"],
        metric=row["metric"],
        unit=row["unit"],
        period=row["period"],
        target_min=row["target_min"],
        target_max=row["target_max"],
    )


def _row_to_race_result(row: aiosqlite.Row) -> RaceResult:
    return RaceResult(
        id=row["id"],
        goal_id=row["goal_id"],
        activity_source=row["activity_source"],
        external_activity_id=row["external_activity_id"],
        completion_status=row["completion_status"],
        elapsed_time_s=row["elapsed_time_s"],
        official_result=row["official_result"],
        notes=row["notes"],
        source=row["source"],
        recorded_at=_parse_iso_dt(row["recorded_at"]),
        is_primary=bool(row["is_primary"]),
        invalidated_at=(
            _parse_iso_dt(row["invalidated_at"]) if row["invalidated_at"] is not None else None
        ),
        invalidation_reason=row["invalidation_reason"],
        corrected_at=(
            _parse_iso_dt(row["corrected_at"]) if row["corrected_at"] is not None else None
        ),
        correction_reason=row["correction_reason"],
        created_at=_parse_iso_dt(row["created_at"]),
        updated_at=_parse_iso_dt(row["updated_at"]),
    )


def _row_to_plan_target(row: aiosqlite.Row) -> PlanTarget:
    return PlanTarget(
        id=row["id"],
        kind=row["kind"],
        distance_m=row["distance_m"],
        duration_s=row["duration_s"],
        ascent_m=row["ascent_m"],
        description=row["description"],
        metric=row["metric"],
        unit=row["unit"],
        min_value=row["min_value"],
        max_value=row["max_value"],
        target_value=row["target_value"],
    )


def _row_to_training_block(row: aiosqlite.Row) -> TrainingBlock:
    return TrainingBlock(
        id=row["id"],
        plan_id=row["plan_id"],
        title=row["title"],
        phase=row["phase"],
        purpose=row["purpose"],
        start_date=_parse_iso_date(row["start_date"]),
        end_date=_parse_iso_date(row["end_date"]),
        created_at=_parse_iso_dt(row["created_at"]),
        updated_at=_parse_iso_dt(row["updated_at"]),
    )


def _row_to_planned_workout(row: aiosqlite.Row) -> PlannedWorkout:
    return PlannedWorkout(
        id=row["id"],
        week_id=row["week_id"],
        scheduled_date=_parse_iso_date(row["scheduled_date"]),
        sport=row["sport"],
        workout_type=row["workout_type"],
        purpose=row["purpose"],
        description=row["description"],
        priority=row["priority"],
        flexible=bool(row["flexible"]),
        status=row["status"],
        activity_source=row["activity_source"],
        external_activity_id=row["external_activity_id"],
        link_method=row["link_method"],
        linked_at=_parse_iso_dt(row["linked_at"]),
        completion_method=row["completion_method"],
        distance_min_m=row["distance_min_m"],
        distance_max_m=row["distance_max_m"],
        duration_min_s=row["duration_min_s"],
        duration_max_s=row["duration_max_s"],
        ascent_min_m=row["ascent_min_m"],
        ascent_max_m=row["ascent_max_m"],
        intensity_method=row["intensity_method"],
        intensity_scale=row["intensity_scale"],
        intensity_unit=row["intensity_unit"],
        intensity_min=row["intensity_min"],
        intensity_max=row["intensity_max"],
        created_at=_parse_iso_dt(row["created_at"]),
        updated_at=_parse_iso_dt(row["updated_at"]),
    )


def _row_to_plan_week(
    row: aiosqlite.Row,
    *,
    targets: list[PlanTarget],
    workouts: list[PlannedWorkout],
) -> PlanWeek:
    recovery_raw = row["recovery_week"]
    return PlanWeek(
        id=row["id"],
        week_start=date.fromisoformat(row["week_start"]) if row["week_start"] else None,
        block_id=row["block_id"],
        purpose=row["purpose"],
        outline=row["outline"],
        recovery_week=None if recovery_raw is None else bool(recovery_raw),
        targets=list(targets),
        workouts=list(workouts),
    )


def _row_to_plan(
    row: aiosqlite.Row,
    *,
    weeks: list[PlanWeek],
    goal_ids: list[int],
    blocks: list[TrainingBlock] | None = None,
) -> TrainingPlan:
    return TrainingPlan(
        id=row["id"],
        title=row["title"],
        description=row["description"],
        weeks=list(weeks),
        goal_ids=list(goal_ids),
        created_at=_parse_iso_dt(row["created_at"]),
        updated_at=_parse_iso_dt(row["updated_at"]),
        status=row["status"],
        version=row["version"],
        structure_version=row["structure_version"],
        blocks=list(blocks or []),
        audited=bool(row["audited"]),
        current_revision=int(row["current_revision"]),
    )


def _row_to_plan_revision(
    row: aiosqlite.Row,
    *,
    include_snapshot: bool,
) -> PlanRevision:
    return PlanRevision(
        id=row["id"],
        plan_id=row["plan_id"],
        revision=row["revision"],
        base_version=row["base_version"],
        version=row["version"],
        reason=row["reason"],
        actor=row["actor"],
        source=row["source"],
        created_at=_parse_iso_dt(row["created_at"]),
        idempotency_key=row["idempotency_key"],
        request_fingerprint=row["request_fingerprint"],
        snapshot=(json.loads(row["snapshot_json"]) if include_snapshot else None),
        diff=json.loads(row["diff_json"]),
        warnings=list(json.loads(row["warnings_json"])),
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


def _row_to_activity_feedback_view(row: aiosqlite.Row) -> ActivityFeedbackView:
    feedback = ActivityFeedback(
        id=row["id"],
        activity_source=row["activity_source"],
        external_activity_id=row["external_activity_id"],
        planned_workout_id=row["planned_workout_id"],
        is_untracked=bool(row["is_untracked"]),
        session_rpe=row["session_rpe"],
        perceived_difficulty=row["perceived_difficulty"],
        enjoyment=row["enjoyment"],
        discomfort_notes=row["discomfort_notes"],
        notes=row["notes"],
        created_at=_parse_iso_dt(row["created_at"]),
        updated_at=_parse_iso_dt(row["updated_at"]),
    )
    return ActivityFeedbackView(
        feedback=feedback,
        provider_perceived_effort=row["provider_perceived_effort"],
        recorded_activity_found=row["recorded_activity_id"] is not None,
        planned_workout_found=bool(row["planned_workout_found"]),
    )


def _json_list(value: str | None, field_name: str) -> list[Any]:
    if value is None or value == "":
        return []
    parsed = json.loads(value)
    if not isinstance(parsed, list):
        raise TypeError(f"{field_name} must be stored as a JSON list")
    return parsed


def _json_object(value: str | None, field_name: str) -> dict[str, Any]:
    if value is None or value == "":
        return {}
    parsed = json.loads(value)
    if not isinstance(parsed, dict):
        raise TypeError(f"{field_name} must be stored as a JSON object")
    return parsed


def _row_to_zone(row: aiosqlite.Row) -> TrainingZone:
    return TrainingZone(
        zone_type=row["zone_type"],
        method=row["method"],
        unit=row["unit"],
        lower_bound=float(row["lower_bound"]),
        upper_bound=float(row["upper_bound"]),
        source=row["source"],
        effective_date=date.fromisoformat(row["effective_date"]),
        description=row["description"],
    )


def _row_to_hrv_reference(row: aiosqlite.Row) -> HrvReference:
    return HrvReference(
        source=row["source"],
        unit=row["unit"],
        measurement_type=row["measurement_type"],
        reference_kind=row["reference_kind"],
        lower_bound=float(row["lower_bound"]),
        upper_bound=float(row["upper_bound"]),
        effective_date=date.fromisoformat(row["effective_date"]),
        description=row["description"],
    )


def _row_to_athlete_profile(
    row: aiosqlite.Row,
    *,
    zones: list[TrainingZone],
    hrv_references: list[HrvReference],
) -> AthleteProfile:
    availability_raw = _json_list(row["availability"], "availability")
    availability = [
        AvailabilityWindow(
            day=item["day"],
            min_duration_s=item.get("min_duration_s"),
            max_duration_s=item.get("max_duration_s"),
        )
        for item in availability_raw
        if isinstance(item, dict)
    ]
    coaching_raw = _json_object(row["coaching_preferences"], "coaching_preferences")
    return AthleteProfile(
        id=row["id"],
        version=row["version"],
        primary_sport=row["primary_sport"],
        secondary_sports=list(_json_list(row["secondary_sports"], "secondary_sports")),
        terrain_preferences=list(_json_list(row["terrain_preferences"], "terrain_preferences")),
        preferred_long_run_days=list(
            _json_list(row["preferred_long_run_days"], "preferred_long_run_days")
        ),
        available_days=list(_json_list(row["available_days"], "available_days")),
        availability=availability,
        strength_equipment=list(_json_list(row["strength_equipment"], "strength_equipment")),
        coaching_preferences=CoachingPreferences(
            conservative_progression=coaching_raw.get("conservative_progression"),
            planning_detail=coaching_raw.get("planning_detail"),
        ),
        zones=zones,
        hrv_references=hrv_references,
        created_at=_parse_iso_dt(row["created_at"]),
        updated_at=_parse_iso_dt(row["updated_at"]),
    )


def _row_to_training_constraint(row: aiosqlite.Row) -> TrainingConstraint:
    return TrainingConstraint(
        id=row["id"],
        constraint_type=row["constraint_type"],
        scope=row["scope"],
        notes=row["notes"],
        start_date=date.fromisoformat(row["start_date"]),
        end_date=date.fromisoformat(row["end_date"]),
        archived_at=_parse_iso_dt(row["archived_at"]),
        version=row["version"],
        created_at=_parse_iso_dt(row["created_at"]),
        updated_at=_parse_iso_dt(row["updated_at"]),
    )


class _ReentrantLock:
    """An asyncio lock that the owning task can re-enter.

    SQLite permits one transaction per connection. Writes hold the lock for
    their whole transaction; reads take the same lock so they never observe a
    writer's uncommitted rows. A write method that calls a read method
    (``get_plan`` while still inside its own transaction) re-enters instead of
    deadlocking.
    """

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._owner: asyncio.Task[Any] | None = None
        self._depth = 0

    async def __aenter__(self) -> None:
        task = asyncio.current_task()
        if task is not None and self._owner is task:
            self._depth += 1
            return
        await self._lock.acquire()
        self._owner = task
        self._depth = 1

    async def __aexit__(self, *exc: object) -> None:
        self._depth -= 1
        if self._depth == 0:
            self._owner = None
            self._lock.release()


def _serialized_write[F: Callable[..., Awaitable[Any]]](method: F) -> F:
    """Serialize a write that owns its own transaction on the shared connection.

    Every repository operation shares one ``aiosqlite`` connection, and SQLite
    allows only one transaction per connection. Holding the connection-level
    lock for the whole method prevents a second writer from starting a
    transaction inside the first one or committing its uncommitted rows.
    """

    @wraps(method)
    async def wrapper(self: SQLiteRepository, *args: Any, **kwargs: Any) -> Any:
        async with self._db_lock:
            return await method(self, *args, **kwargs)

    return cast(F, wrapper)


def _transactional_write[F: Callable[..., Awaitable[Any]]](method: F) -> F:
    """Serialize a write and wrap it in one explicit rollback-safe transaction."""

    @wraps(method)
    async def wrapper(self: SQLiteRepository, *args: Any, **kwargs: Any) -> Any:
        async with self._write_transaction():
            return await method(self, *args, **kwargs)

    return cast(F, wrapper)


def _serialized_read[F: Callable[..., Awaitable[Any]]](method: F) -> F:
    """Run a read only while no writer's transaction is open on the connection."""

    @wraps(method)
    async def wrapper(self: SQLiteRepository, *args: Any, **kwargs: Any) -> Any:
        async with self._db_lock:
            return await method(self, *args, **kwargs)

    return cast(F, wrapper)


class SQLiteRepository(RepairMixin, ZoneMixin, MultisportMixin):
    """Async SQLite-backed repository implementing all reader and writer protocols."""

    def __init__(self, db: aiosqlite.Connection) -> None:
        self._db = db
        self._db.row_factory = aiosqlite.Row
        # SQLite allows one transaction per connection. All reads and writes
        # serialize on this lock so concurrent services sharing the CLI
        # connection cannot interleave BEGIN/COMMIT, commit another write's
        # uncommitted rows, or read a partially applied write.
        self._db_lock = _ReentrantLock()

    # ------------------------------------------------------------------
    # Read methods
    # ------------------------------------------------------------------

    @_serialized_read
    async def get_activity(self, external_id: str) -> Activity | None:
        cursor = await self._db.execute(
            "SELECT * FROM activities WHERE external_id = ? ORDER BY id LIMIT 1",
            (external_id,),
        )
        row = await cursor.fetchone()
        if row is None:
            return None
        return _row_to_activity(row)

    @_serialized_read
    async def get_activity_by_id(self, activity_id: int) -> Activity | None:
        cursor = await self._db.execute("SELECT * FROM activities WHERE id = ?", (activity_id,))
        row = await cursor.fetchone()
        if row is None:
            return None
        return _row_to_activity(row)

    @_serialized_read
    async def get_activity_by_source(self, source: str, external_id: str) -> Activity | None:
        """Return one activity by its stable provider identity."""
        cursor = await self._db.execute(
            "SELECT * FROM activities WHERE source = ? AND external_id = ?",
            (source, external_id),
        )
        row = await cursor.fetchone()
        if row is None:
            return None
        return _row_to_activity(row)

    @_serialized_read
    async def list_repair_activities(self, start: datetime, end: datetime) -> Sequence[Activity]:
        cursor = await self._db.execute(
            "SELECT * FROM activities WHERE start_time >= ? AND start_time <= ? "
            "ORDER BY start_time DESC",
            (_iso(start), _iso(end)),
        )
        rows = await cursor.fetchall()
        return [_row_to_activity(r) for r in rows]

    @_serialized_read
    async def list_range(self, start: datetime, end: datetime) -> Sequence[Activity]:
        cursor = await self._db.execute(
            "SELECT * FROM counted_activities WHERE start_time >= ? AND start_time <= ? "
            "ORDER BY start_time DESC",
            (_iso(start), _iso(end)),
        )
        rows = await cursor.fetchall()
        return [_row_to_activity(r) for r in rows]

    @_serialized_read
    async def list_range_bounded(
        self,
        start: datetime,
        end: datetime,
        *,
        limit: int,
    ) -> tuple[Sequence[Activity], bool]:
        """Return at most ``limit`` activities and whether more rows exist.

        Ordering is deterministic so a truncated candidate window returns the
        same rows on every call. One extra row is read to detect truncation but
        is not returned.
        """
        if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
            raise ValueError(f"limit must be a positive integer, got {limit!r}")
        cursor = await self._db.execute(
            "SELECT * FROM counted_activities WHERE start_time >= ? AND start_time <= ? "
            "ORDER BY start_time DESC, source, external_id LIMIT ?",
            (_iso(start), _iso(end), limit + 1),
        )
        rows = list(await cursor.fetchall())
        truncated = len(rows) > limit
        return ([_row_to_activity(r) for r in rows[:limit]], truncated)

    @_serialized_read
    async def list_recent(self, since: datetime, sport: str | None = None) -> Sequence[Activity]:
        if sport is None:
            cursor = await self._db.execute(
                "SELECT * FROM counted_activities WHERE start_time >= ? ORDER BY start_time DESC",
                (_iso(since),),
            )
        else:
            cursor = await self._db.execute(
                "SELECT * FROM counted_activities WHERE start_time >= ? AND type = ? "
                "ORDER BY start_time DESC",
                (_iso(since), sport),
            )
        rows = await cursor.fetchall()
        return [_row_to_activity(r) for r in rows]

    @_serialized_read
    async def activity_count(self) -> int:
        cursor = await self._db.execute("SELECT COUNT(*) FROM activities")
        row = await cursor.fetchone()
        return int(row[0]) if row else 0

    @_serialized_read
    async def latest_activity_start_time(self, *, on_or_before: datetime) -> datetime | None:
        cursor = await self._db.execute(
            "SELECT start_time FROM counted_activities WHERE start_time <= ? "
            "ORDER BY start_time DESC LIMIT 1",
            (_iso(on_or_before),),
        )
        row = await cursor.fetchone()
        if row is None:
            return None
        return datetime.fromisoformat(row["start_time"])

    @_serialized_read
    async def stream_count(self, activity_id: int) -> int:
        cursor = await self._db.execute(
            "SELECT COUNT(*) FROM activity_streams WHERE activity_id = ?",
            (activity_id,),
        )
        row = await cursor.fetchone()
        return int(row[0]) if row else 0

    @_serialized_read
    async def get_streams(self, activity_id: int) -> list[ActivityStream]:
        cursor = await self._db.execute(
            "SELECT * FROM activity_streams WHERE activity_id = ? ORDER BY id",
            (activity_id,),
        )
        rows = await cursor.fetchall()
        return [_row_to_stream(r) for r in rows]

    @_serialized_read
    async def get_wellness(self, day: date) -> DailyWellness | None:
        cursor = await self._db.execute(
            "SELECT * FROM daily_wellness WHERE date = ?", (day.isoformat(),)
        )
        row = await cursor.fetchone()
        if row is None:
            return None
        return _row_to_wellness(row)

    @_serialized_read
    async def list_wellness_range(self, start: date, end: date) -> Sequence[DailyWellness]:
        cursor = await self._db.execute(
            "SELECT * FROM daily_wellness WHERE date >= ? AND date <= ? ORDER BY date DESC",
            (start.isoformat(), end.isoformat()),
        )
        rows = await cursor.fetchall()
        return [_row_to_wellness(r) for r in rows]

    @_serialized_read
    async def list_wellness_recent(self, since: date) -> Sequence[DailyWellness]:
        cursor = await self._db.execute(
            "SELECT * FROM daily_wellness WHERE date >= ? ORDER BY date DESC",
            (since.isoformat(),),
        )
        rows = await cursor.fetchall()
        return [_row_to_wellness(r) for r in rows]

    @_serialized_read
    async def wellness_count(self) -> int:
        cursor = await self._db.execute("SELECT COUNT(*) FROM daily_wellness")
        row = await cursor.fetchone()
        return int(row[0]) if row else 0

    @_serialized_read
    async def latest_wellness_date(self, *, on_or_before: date) -> date | None:
        cursor = await self._db.execute(
            "SELECT date FROM daily_wellness WHERE date <= ? ORDER BY date DESC LIMIT 1",
            (on_or_before.isoformat(),),
        )
        row = await cursor.fetchone()
        if row is None:
            return None
        return date.fromisoformat(row["date"])

    @_serialized_read
    async def get_cursor(self, dataset: str) -> SyncCursor | None:
        cursor = await self._db.execute("SELECT * FROM sync_cursors WHERE dataset = ?", (dataset,))
        row = await cursor.fetchone()
        if row is None:
            return None
        return _row_to_cursor(row)

    @_serialized_read
    async def cursor_value(self, dataset: str) -> str | None:
        cur = await self.get_cursor(dataset)
        return cur.last_cursor_value if cur else None

    @_serialized_read
    async def get_sync_run(self, run_id: int) -> SyncRun | None:
        cursor = await self._db.execute("SELECT * FROM sync_runs WHERE id = ?", (run_id,))
        row = await cursor.fetchone()
        if row is None:
            return None
        return _row_to_sync_run(row)

    @_serialized_read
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

    @_serialized_read
    async def latest_dataset_attempt(
        self, dataset: str, *, request_kind: str | None = None
    ) -> DatasetSyncAttempt | None:
        sql = "SELECT * FROM dataset_sync_attempts WHERE dataset = ?"
        params: list[Any] = [dataset]
        if request_kind is not None:
            sql += " AND request_kind = ?"
            params.append(request_kind)
        sql += " ORDER BY attempted_at DESC, id DESC LIMIT 1"
        cursor = await self._db.execute(sql, params)
        row = await cursor.fetchone()
        if row is None:
            return None
        return _row_to_dataset_attempt(row)

    @_serialized_read
    async def latest_clean_dataset_attempt(
        self, dataset: str, *, request_kind: str | None = None
    ) -> DatasetSyncAttempt | None:
        sql = (
            "SELECT * FROM dataset_sync_attempts "
            "WHERE dataset = ? AND outcome = 'clean' AND completed_at IS NOT NULL"
        )
        params: list[Any] = [dataset]
        if request_kind is not None:
            sql += " AND request_kind = ?"
            params.append(request_kind)
        sql += " ORDER BY completed_at DESC, id DESC LIMIT 1"
        cursor = await self._db.execute(sql, params)
        row = await cursor.fetchone()
        if row is None:
            return None
        return _row_to_dataset_attempt(row)

    @_serialized_read
    async def list_clean_coverage(
        self, dataset: str, *, timezone: tzinfo | None = None
    ) -> Sequence[DatasetCoverage]:
        cursor = await self._db.execute(
            "SELECT requested_start, requested_end, completed_at "
            "FROM dataset_sync_attempts "
            "WHERE dataset = ? AND outcome = 'clean' AND completed_at IS NOT NULL "
            "ORDER BY requested_start, requested_end",
            (dataset,),
        )
        rows = await cursor.fetchall()
        intervals: list[tuple[date, date]] = []
        for row in rows:
            start = date.fromisoformat(row["requested_start"])
            requested_end = date.fromisoformat(row["requested_end"])
            completed_at = _parse_iso_dt(row["completed_at"])
            if completed_at is None:
                continue
            # Exclude the completion day unless a later attempt re-covers it:
            # only fully observed days can support a negative conclusion.
            end = _fully_observed_day_end(requested_end, completed_at, timezone)
            if end >= start:
                intervals.append((start, end))
        merged: list[tuple[date, date]] = []
        for start, end in intervals:
            if merged and start <= merged[-1][1] + timedelta(days=1):
                previous_start, previous_end = merged[-1]
                merged[-1] = (previous_start, max(previous_end, end))
            else:
                merged.append((start, end))
        return [DatasetCoverage(dataset=dataset, start=start, end=end) for start, end in merged]

    @_serialized_read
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

    @asynccontextmanager
    async def _write_transaction_locked(self) -> AsyncIterator[None]:
        """Run one transaction while the caller already holds the write lock."""
        await self._begin_write()
        try:
            yield
            await self._db.commit()
        except BaseException:
            await self._db.rollback()
            raise

    async def _begin_write(self) -> None:
        """Start a write transaction, rolling back if ``BEGIN`` is interrupted.

        The ``BEGIN`` is awaited before the caller's transaction ``try`` block.
        Cancellation can be delivered after SQLite has started the transaction
        but before the await returns, so an unguarded ``BEGIN`` can leave the
        shared connection poisoned. The connection lock is held here, so this
        rollback can only belong to this write, never another writer's.
        """
        try:
            await self._db.execute("BEGIN IMMEDIATE")
        except BaseException:
            await self._db.rollback()
            raise

    @asynccontextmanager
    async def _write_transaction(self) -> AsyncIterator[None]:
        """Serialize a write and own exactly one transaction on the connection."""
        async with self._db_lock, self._write_transaction_locked():
            yield

    @_transactional_write
    async def store_details(self, records: Sequence[tuple[RawPayload, dict[str, Any]]]) -> None:
        """Archive each response and publish its sanitized projection atomically."""
        for raw, projection in records:
            stamp = _iso(raw.fetch_time)
            await self._db.execute(
                "INSERT INTO raw_payloads (source,entity_type,entity_external_id,fetch_time,payload_json,request_path) VALUES (?,?,?,?,?,?)",
                (
                    raw.source,
                    raw.entity_type,
                    raw.entity_external_id,
                    stamp,
                    raw.payload_json,
                    raw.request_path,
                ),
            )
            change = await self._db.execute(
                "INSERT INTO garmin_details (kind,external_id,request_path,payload_json,fetched_at) VALUES (?,?,?,?,?) "
                "ON CONFLICT(kind,external_id,request_path) DO UPDATE SET "
                "payload_json=excluded.payload_json,fetched_at=excluded.fetched_at "
                "WHERE excluded.fetched_at>=garmin_details.fetched_at",
                (
                    raw.entity_type,
                    raw.entity_external_id,
                    raw.request_path,
                    json.dumps(projection, allow_nan=False),
                    stamp,
                ),
            )

            kind = detail_kind(raw.entity_type, raw.request_path)
            if kind and change.rowcount:
                await self._record_status(
                    kind, raw.entity_external_id, detail_status(kind, projection)
                )

    @_serialized_read
    async def read_details(self, kind: str, start: str, end: str) -> dict[str, dict[str, Any]]:
        result: dict[str, dict[str, Any]] = {}
        async with self._db.execute(
            "SELECT external_id,payload_json FROM garmin_details WHERE kind=? AND external_id BETWEEN ? AND ? ORDER BY fetched_at",
            (kind, start, end),
        ) as rows:
            async for identity, payload in rows:
                result.setdefault(identity, {}).update(json.loads(payload))
        return result

    @_transactional_write
    async def start_sync_run(self) -> SyncRun:
        now = datetime.now().astimezone()
        cursor = await self._db.execute(
            "INSERT INTO sync_runs (started_at, status) VALUES (?, ?)",
            (_iso(now), "started"),
        )
        run_id = cursor.lastrowid
        assert run_id is not None
        return SyncRun(id=run_id, started_at=now, status="started")

    @_transactional_write
    async def finish_sync_run(
        self, run_id: int, status: str, error_summary: str | None = None
    ) -> None:
        now = datetime.now().astimezone()
        await self._db.execute(
            "UPDATE sync_runs SET completed_at = ?, status = ?, error_summary = ? WHERE id = ?",
            (_iso(now), status, error_summary, run_id),
        )

    @_transactional_write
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

    @_transactional_write
    async def start_dataset_attempt(
        self,
        *,
        dataset: str,
        request_kind: str,
        requested_start: date,
        requested_end: date,
    ) -> DatasetSyncAttempt:
        now = datetime.now().astimezone()
        attempt = DatasetSyncAttempt(
            dataset=dataset,
            request_kind=request_kind,
            requested_start=requested_start,
            requested_end=requested_end,
            attempted_at=now,
        )
        cursor = await self._db.execute(
            "INSERT INTO dataset_sync_attempts "
            "(dataset, request_kind, requested_start, requested_end, attempted_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                attempt.dataset,
                attempt.request_kind,
                _iso(attempt.requested_start),
                _iso(attempt.requested_end),
                _iso(attempt.attempted_at),
            ),
        )
        assert cursor.lastrowid is not None
        return DatasetSyncAttempt(
            id=cursor.lastrowid,
            dataset=attempt.dataset,
            request_kind=attempt.request_kind,
            requested_start=attempt.requested_start,
            requested_end=attempt.requested_end,
            attempted_at=attempt.attempted_at,
        )

    @_transactional_write
    async def finish_dataset_attempt(
        self,
        attempt_id: int,
        outcome: str,
        error_reason: str | None = None,
        *,
        completed_at: datetime | None = None,
    ) -> None:
        if outcome not in {"clean", "partial", "failed"}:
            raise ValueError(f"invalid dataset attempt outcome: {outcome!r}")
        now = completed_at if completed_at is not None else datetime.now().astimezone()
        await self._db.execute(
            "UPDATE dataset_sync_attempts "
            "SET completed_at = ?, outcome = ?, error_reason = ? WHERE id = ?",
            (_iso(now), outcome, error_reason, attempt_id),
        )

    @_serialized_write
    async def persist_page(
        self,
        *,
        raw_payloads: Sequence[RawPayload],
        activities: Sequence[Activity],
        wellness: Sequence[DailyWellness],
        streams: Mapping[str, Sequence[Mapping[str, object]]] | Mapping[str, RunStreams] | None,
        cursor: SyncCursor | None,
        metrics: Mapping[str, MetricValues] | None = None,
    ) -> None:
        """Atomically persist a page: raw, projections, streams, cursor."""
        await self._begin_write()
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

                if (
                    raw.source == "garmin"
                    and raw.entity_type in ("wellness", "vo2_history")
                    and raw.entity_external_id.startswith("vo2/")
                ):
                    await self._project_vo2(raw)
            for activity in activities:
                await self._upsert_activity(activity)

            for w in wellness:
                await self._upsert_wellness(w)

            if metrics:
                # A malformed item may have raw data but no valid normalized row.
                await write_metrics(
                    self._db,
                    activities={a.identity: metrics[a.external_id] for a in activities},
                    wellness={
                        w.date.isoformat(): metrics[w.date.isoformat()] for w in wellness if w.date
                    },
                )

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
                    if internal_id is None:
                        continue
                    if (
                        isinstance(samples, RunStreams)
                        and samples.raw_payload is not None
                        and samples.raw_payload.source == "garmin"
                    ):
                        from pacebase.adapters.sqlite.fit import replace_fit

                        await replace_fit(self._db, internal_id, samples)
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
        except BaseException:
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

        if activity.source == "garmin":
            await self._update_garmin_type(activity)

    async def _update_garmin_type(self, activity: Activity) -> None:
        """Update sport metadata in the caller's transaction, keeping every raw revision."""
        if activity.provider_type is not None:
            await self._db.execute(
                "UPDATE activities SET type=?,provider_type=?,parent_external_id=? "
                "WHERE source=? AND external_id=?",
                (
                    activity.activity_type,
                    activity.provider_type,
                    activity.parent_external_id,
                    *activity.identity,
                ),
            )
        from pacebase.application.garmin_repair import detail_sport

        sport = detail_sport(activity) or ""
        await self._db.execute(
            "DELETE FROM sport_records WHERE activity_id=(SELECT id FROM activities WHERE source=? AND external_id=?) AND sport<>?",
            (*activity.identity, sport),
        )
        await self._db.execute(
            "DELETE FROM garmin_repair_state WHERE external_id=? AND kind GLOB '*_file' AND kind<>?",
            (activity.external_id, sport + "_file"),
        )
        if activity.category == "cycling":
            await self._db.execute(
                "UPDATE activities SET avg_running_cadence_spm=NULL,max_running_cadence_spm=NULL WHERE source=? AND external_id=?",
                activity.identity,
            )
        if activity.category != "running":
            for table in ("activity_streams", "garmin_fit_records", "garmin_fit_diagnostics"):
                await self._db.execute(
                    f"DELETE FROM {table} WHERE activity_id=(SELECT id FROM activities WHERE source=? AND external_id=?)",
                    activity.identity,
                )
            await self._db.execute(
                "DELETE FROM garmin_repair_state WHERE kind='file' AND external_id=?",
                (activity.external_id,),
            )

    async def _upsert_wellness(self, w: DailyWellness) -> None:
        await self._db.execute(
            "INSERT INTO daily_wellness ("
            "date, source_updated_at, resting_hr, hrv, hrv_type, sleep_duration, "
            "sleep_score, stress, readiness, weight, vo2max) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(date) DO UPDATE SET "
            "source_updated_at = excluded.source_updated_at, "
            "resting_hr = excluded.resting_hr, "
            "hrv = excluded.hrv, "
            "hrv_type = COALESCE(excluded.hrv_type, daily_wellness.hrv_type), "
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
                w.hrv_type,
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

    @_serialized_write
    async def replay_fit(self, external_id: str | None = None) -> dict[str, int]:
        from pacebase.adapters.sqlite.fit import replay_fit

        return await replay_fit(self._db, external_id)

    @_serialized_read
    async def fit_detail(
        self, external_id: str, offset: int = 0, limit: int = 500
    ) -> dict[str, Any]:
        from pacebase.adapters.sqlite.fit import read_fit

        return await read_fit(self._db, external_id, offset, limit)

    @_transactional_write
    async def save_fit(self, external_id: str, streams: RunStreams) -> None:
        """Persist a downloaded FIT original and its projection in one transaction."""
        from pacebase.adapters.sqlite.fit import diagnostic, replace_run_streams

        cursor = await self._db.execute(
            "SELECT id, type FROM activities WHERE source='garmin' AND external_id=?",
            (external_id,),
        )
        row = await cursor.fetchone()
        if row is None or not is_running_activity_type(row["type"]):
            raise SourcePayloadError("Garmin running activity not found")
        if (
            streams.raw_payload is None
            or streams.raw_payload.entity_external_id != external_id
            or streams.raw_payload.entity_type != "activity_file"
            or streams.raw_payload.source != "garmin"
        ):
            raise ValueError("Matching raw FIT payload required")
        raw = streams.raw_payload
        await self._db.execute(
            "INSERT INTO raw_payloads (source,entity_type,entity_external_id,fetch_time,payload_json,request_path,request_cursor) VALUES (?,?,?,?,?,?,?)",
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
        await self._record_status(
            "file", external_id, "unsupported" if streams.decode_failed else "data"
        )
        if streams.decode_failed:
            await diagnostic(self._db, row["id"], "decode_failed")
        else:
            await replace_run_streams(self._db, row["id"], streams)

    @_serialized_write
    async def apply_migrations(self) -> None:
        """Apply pending schema migrations. Convenience for the CLI."""
        from pacebase.adapters.sqlite.database import run_migrations

        await run_migrations(self._db)

    # ------------------------------------------------------------------
    # Planning — goals, plans, feelings
    # ------------------------------------------------------------------

    @_transactional_write
    async def save_goal(self, goal: Goal) -> Goal:
        """Persist a goal, assigning ``id`` on first save."""
        now = goal.created_at or datetime.now(tz=UTC)
        updated_at = goal.updated_at or now
        route_geojson_json: str | None = None
        if goal.route is not None and goal.route.route_geojson is not None:
            route_geojson_json = json.dumps(goal.route.route_geojson)
        values = (
            goal.event,
            goal.target_date.isoformat() if goal.target_date else None,
            goal.distance_m,
            goal.ascent_m,
            goal.official_distance_m,
            goal.official_ascent_m,
            goal.distance_source,
            goal.ascent_source,
            goal.status,
            goal.gpx_xml,
            route_geojson_json,
            _iso(now),
            _iso(updated_at),
            _iso(goal.deleted_at),
            goal.goal_type,
            goal.priority,
            goal.effective_start.isoformat() if goal.effective_start else None,
            goal.notes,
            goal.category,
            goal.terrain,
            goal.target_time_s,
            goal.completion_objective,
            goal.event_url,
            goal.metric,
            goal.unit,
            goal.period,
            goal.target_min,
            goal.target_max,
        )
        if goal.id is None:
            cursor = await self._db.execute(
                "INSERT INTO goals (event, target_date, distance_m, ascent_m, "
                "official_distance_m, official_ascent_m, distance_source, ascent_source, "
                "status, gpx_xml, route_geojson, created_at, updated_at, deleted_at, "
                "goal_type, priority, effective_start, notes, category, terrain, "
                "target_time_s, completion_objective, event_url, metric, unit, period, "
                "target_min, target_max) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
                "?, ?, ?, ?, ?, ?)",
                values,
            )
            assert cursor.lastrowid is not None
            return Goal(
                id=cursor.lastrowid,
                event=goal.event,
                target_date=goal.target_date,
                distance_m=goal.distance_m,
                ascent_m=goal.ascent_m,
                official_distance_m=goal.official_distance_m,
                official_ascent_m=goal.official_ascent_m,
                distance_source=goal.distance_source,
                ascent_source=goal.ascent_source,
                status=goal.status,
                gpx_xml=goal.gpx_xml,
                route=goal.route,
                created_at=now,
                updated_at=updated_at,
                deleted_at=goal.deleted_at,
                goal_type=goal.goal_type,
                priority=goal.priority,
                effective_start=goal.effective_start,
                notes=goal.notes,
                category=goal.category,
                terrain=goal.terrain,
                target_time_s=goal.target_time_s,
                completion_objective=goal.completion_objective,
                event_url=goal.event_url,
                metric=goal.metric,
                unit=goal.unit,
                period=goal.period,
                target_min=goal.target_min,
                target_max=goal.target_max,
            )
        # Update existing
        if await self._update_goal_row(goal) == 0:
            raise NotFoundError(f"goal id={goal.id} not found")
        return goal

    async def _update_goal_row(self, goal: Goal) -> int:
        """Full-row update that refuses to resurrect a soft-deleted goal.

        The ``deleted_at IS NULL`` predicate rejects a stale write instead of
        clearing a concurrent delete. Callers needing a read-modify-write that
        keeps concurrent disjoint patches use :meth:`update_goal_atomic`.
        Timestamps come from the entity the application built with its own
        clock, never from a repository wall clock.
        """
        assert goal.id is not None
        fallback_now = datetime.now(tz=UTC)
        route_geojson_json: str | None = None
        if goal.route is not None and goal.route.route_geojson is not None:
            route_geojson_json = json.dumps(goal.route.route_geojson)
        cursor = await self._db.execute(
            "UPDATE goals SET event = ?, target_date = ?, distance_m = ?, ascent_m = ?, "
            "official_distance_m = ?, official_ascent_m = ?, distance_source = ?, "
            "ascent_source = ?, status = ?, gpx_xml = ?, route_geojson = ?, created_at = ?, "
            "updated_at = ?, deleted_at = ?, goal_type = ?, priority = ?, effective_start = ?, "
            "notes = ?, category = ?, terrain = ?, target_time_s = ?, completion_objective = ?, "
            "event_url = ?, metric = ?, unit = ?, period = ?, target_min = ?, target_max = ? "
            "WHERE id = ? AND deleted_at IS NULL",
            (
                goal.event,
                goal.target_date.isoformat() if goal.target_date else None,
                goal.distance_m,
                goal.ascent_m,
                goal.official_distance_m,
                goal.official_ascent_m,
                goal.distance_source,
                goal.ascent_source,
                goal.status,
                goal.gpx_xml,
                route_geojson_json,
                _iso(goal.created_at or fallback_now),
                _iso(goal.updated_at or goal.created_at or fallback_now),
                _iso(goal.deleted_at),
                goal.goal_type,
                goal.priority,
                goal.effective_start.isoformat() if goal.effective_start else None,
                goal.notes,
                goal.category,
                goal.terrain,
                goal.target_time_s,
                goal.completion_objective,
                goal.event_url,
                goal.metric,
                goal.unit,
                goal.period,
                goal.target_min,
                goal.target_max,
                goal.id,
            ),
        )
        return int(cursor.rowcount)

    @_transactional_write
    async def update_goal_atomic(
        self,
        goal_id: int,
        apply: Callable[[Goal], Goal],
    ) -> Goal:
        """Apply ``apply`` to the latest active goal inside one transaction.

        The row is re-read after ``BEGIN IMMEDIATE`` acquires the write lock,
        so concurrent patches to disjoint fields cannot overwrite each other
        and the patch always merges into the latest committed state. A goal
        that is missing or soft-deleted before this transaction is rejected
        with ``NotFoundError`` instead of being resurrected. ``apply`` is the
        application-supplied merge/validation callback; it must keep the
        goal id unchanged.
        """
        cursor = await self._db.execute(
            "SELECT * FROM goals WHERE id = ? AND deleted_at IS NULL",
            (goal_id,),
        )
        row = await cursor.fetchone()
        if row is None:
            raise NotFoundError(f"goal id={goal_id} not found")
        updated = apply(_row_to_goal(row))
        if updated.id != goal_id:
            raise ValueError("atomic goal update must preserve the goal id")
        if await self._update_goal_row(updated) == 0:
            raise NotFoundError(f"goal id={goal_id} not found")
        return updated

    @_serialized_read
    async def get_goal(self, goal_id: int) -> Goal | None:
        cursor = await self._db.execute("SELECT * FROM goals WHERE id = ?", (goal_id,))
        row = await cursor.fetchone()
        if row is None:
            return None
        return _row_to_goal(row)

    @_serialized_read
    async def list_goals(
        self,
        *,
        status: str | None = None,
        goal_type: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[Goal]:
        """List active goals with optional status/type filters and pagination."""
        clauses = ["deleted_at IS NULL"]
        params: list[Any] = []
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        if goal_type is not None:
            clauses.append("goal_type = ?")
            params.append(goal_type)
        where = " AND ".join(clauses)
        cursor = await self._db.execute(
            f"SELECT * FROM goals WHERE {where} ORDER BY id LIMIT ? OFFSET ?",
            [*params, int(limit), int(offset)],
        )
        rows = await cursor.fetchall()
        return [_row_to_goal(r) for r in rows]

    @_serialized_read
    async def list_upcoming_race_goals(
        self,
        *,
        as_of: date,
        limit: int,
        offset: int = 0,
    ) -> list[Goal]:
        """Return active race goals on or after ``as_of`` in date order.

        Results are ordered by ``(target_date, id)`` so the first page holds
        the soonest races regardless of insertion order, instead of scanning
        the ID-ordered mixed goal list. The requested ``limit`` is applied
        as-is, so callers pass ``limit + 1`` when they need a truncation
        indicator. ``offset`` paginates the same stable ordering.
        """
        if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
            raise ValueError(f"limit must be a positive integer, got {limit!r}")
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise ValueError(f"offset must be a non-negative integer, got {offset!r}")
        cursor = await self._db.execute(
            "SELECT * FROM goals WHERE deleted_at IS NULL "
            "AND status = 'active' AND goal_type = 'race' "
            "AND target_date IS NOT NULL AND target_date >= ? "
            "ORDER BY target_date, id LIMIT ? OFFSET ?",
            (as_of.isoformat(), int(limit), int(offset)),
        )
        rows = await cursor.fetchall()
        return [_row_to_goal(r) for r in rows]

    async def _require_live_race_goal(self, goal_id: int) -> None:
        """Reject a missing, soft-deleted or non-race goal inside a transaction."""
        cursor = await self._db.execute(
            "SELECT deleted_at, goal_type FROM goals WHERE id = ?", (goal_id,)
        )
        row = await cursor.fetchone()
        if row is None or row["deleted_at"] is not None:
            raise NotFoundError(f"goal id={goal_id} not found")
        if row["goal_type"] != "race":
            raise ValueError(f"goal id={goal_id} is not a race goal")

    async def _race_result_by_id(self, result_id: int) -> RaceResult | None:
        cursor = await self._db.execute("SELECT * FROM race_results WHERE id = ?", (result_id,))
        row = await cursor.fetchone()
        return None if row is None else _row_to_race_result(row)

    async def _race_result_id_by_identity(
        self,
        *,
        goal_id: int,
        activity_source: str,
        external_activity_id: str,
    ) -> int | None:
        # A retracted row keeps its identity as historical evidence but must not
        # capture a corrected re-link. Only live rows participate in identity
        # matching, mirroring the partial unique index from v14.
        cursor = await self._db.execute(
            "SELECT id FROM race_results WHERE goal_id = ? "
            "AND activity_source = ? AND external_activity_id = ? "
            "AND invalidated_at IS NULL",
            (goal_id, activity_source, external_activity_id),
        )
        row = await cursor.fetchone()
        return None if row is None else int(row["id"])

    async def _race_result_idempotent_replay(
        self,
        *,
        goal_id: int,
        idempotency_key: str,
        request_fingerprint: str,
    ) -> RaceResult | None:
        """Return the row created for ``idempotency_key`` in its current state.

        Replay returns the latest stored row, including any later correction or
        retraction, instead of resurrecting the original creation snapshot or
        inserting a duplicate. A retracted row therefore stays retracted on
        replay; only an explicit create with a fresh key can produce a live row.
        """
        cursor = await self._db.execute(
            "SELECT request_fingerprint, race_result_id FROM race_result_idempotency "
            "WHERE idempotency_key = ?",
            (idempotency_key,),
        )
        row = await cursor.fetchone()
        if row is None:
            return None
        if str(row["request_fingerprint"]) != request_fingerprint:
            raise ConflictError("idempotency key was already used for a different request")
        stored = await self._race_result_by_id(int(row["race_result_id"]))
        if stored is None or stored.goal_id != goal_id:
            raise ConflictError("idempotency key refers to a race result that no longer exists")
        return stored

    async def _write_race_result_row(self, result: RaceResult, *, now: datetime) -> int:
        values = (
            result.goal_id,
            result.activity_source,
            result.external_activity_id,
            result.completion_status,
            result.elapsed_time_s,
            result.official_result,
            result.notes,
            result.source,
            _iso(result.recorded_at),
            1 if result.is_primary else 0,
            _iso(result.invalidated_at) if result.invalidated_at is not None else None,
            result.invalidation_reason,
            _iso(result.corrected_at) if result.corrected_at is not None else None,
            result.correction_reason,
        )
        if result.id is None:
            cursor = await self._db.execute(
                "INSERT INTO race_results (goal_id, activity_source, external_activity_id, "
                "completion_status, elapsed_time_s, official_result, notes, source, "
                "recorded_at, is_primary, invalidated_at, invalidation_reason, "
                "corrected_at, correction_reason, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (*values, _iso(result.created_at or now), _iso(result.updated_at or now)),
            )
            assert cursor.lastrowid is not None
            return int(cursor.lastrowid)
        await self._db.execute(
            "UPDATE race_results SET goal_id = ?, activity_source = ?, "
            "external_activity_id = ?, completion_status = ?, elapsed_time_s = ?, "
            "official_result = ?, notes = ?, source = ?, recorded_at = ?, "
            "is_primary = ?, invalidated_at = ?, invalidation_reason = ?, "
            "corrected_at = ?, correction_reason = ?, updated_at = ? WHERE id = ?",
            (*values, _iso(now), result.id),
        )
        return int(result.id)

    async def _apply_race_result_patch_locked(
        self,
        *,
        goal_id: int,
        result_id: int | None,
        activity_source: str | None,
        external_activity_id: str | None,
        apply: Callable[[RaceResult | None], RaceResult],
        idempotency_key: str | None,
        request_fingerprint: str | None,
    ) -> RaceResult:
        if (activity_source is None) != (external_activity_id is None):
            raise ValueError("activity_source and external_activity_id must be provided together")
        # The goal is validated against the latest committed row under the write
        # lock, so a concurrent soft delete or type change cannot admit a link.
        await self._require_live_race_goal(goal_id)
        if idempotency_key is not None:
            if result_id is not None or activity_source is not None:
                raise ValueError("idempotency keys apply only to new reported-only race results")
            if not request_fingerprint:
                raise ValueError("request_fingerprint is required with an idempotency key")
            replay = await self._race_result_idempotent_replay(
                goal_id=goal_id,
                idempotency_key=idempotency_key,
                request_fingerprint=request_fingerprint,
            )
            if replay is not None:
                return replay

        existing: RaceResult | None = None
        if result_id is not None:
            existing = await self._race_result_by_id(result_id)
            if existing is None or existing.goal_id != goal_id:
                raise NotFoundError(f"race result id={result_id} not found for goal id={goal_id}")
        elif activity_source is not None:
            matched_id = await self._race_result_id_by_identity(
                goal_id=goal_id,
                activity_source=activity_source,
                external_activity_id=external_activity_id or "",
            )
            if matched_id is not None:
                existing = await self._race_result_by_id(matched_id)

        candidate = apply(existing)
        if not isinstance(candidate, RaceResult):
            raise TypeError("race result patch must return a RaceResult")
        if candidate.goal_id != goal_id:
            raise ValueError("atomic race result update must preserve the goal id")
        if existing is None:
            if candidate.id is not None:
                raise ValueError("new race result must not carry an id")
        elif candidate.id != existing.id:
            raise ValueError("atomic race result update must preserve the result id")

        # An apply callback that reconstructs the stored row byte-for-byte is a
        # true no-op: keep the original updated_at and correction/retraction
        # provenance instead of recording a phantom mutation.
        if existing is not None and candidate == existing:
            return existing

        now = datetime.now(tz=UTC)
        if candidate.is_primary:
            if existing is None:
                await self._db.execute(
                    "UPDATE race_results SET is_primary = 0, updated_at = ? "
                    "WHERE goal_id = ? AND is_primary = 1",
                    (_iso(now), goal_id),
                )
            elif not existing.is_primary:
                await self._db.execute(
                    "UPDATE race_results SET is_primary = 0, updated_at = ? "
                    "WHERE goal_id = ? AND is_primary = 1 AND id <> ?",
                    (_iso(now), goal_id, existing.id),
                )

        try:
            saved_id = await self._write_race_result_row(candidate, now=now)
            if existing is None and idempotency_key is not None:
                await self._db.execute(
                    "INSERT INTO race_result_idempotency ("
                    "idempotency_key, request_fingerprint, race_result_id, created_at"
                    ") VALUES (?, ?, ?, ?)",
                    (
                        idempotency_key,
                        request_fingerprint or "",
                        saved_id,
                        _iso(now),
                    ),
                )
        except sqlite3.IntegrityError as exc:
            raise ConflictError("race result conflicts with existing data") from exc
        saved = await self._race_result_by_id(saved_id)
        assert saved is not None
        return saved

    @_transactional_write
    async def save_race_result(
        self,
        result: RaceResult,
        *,
        idempotency_key: str | None = None,
        request_fingerprint: str | None = None,
    ) -> RaceResult:
        """Persist one caller-supplied race result inside one transaction.

        This remains the full-row primitive used for seeding and compatibility:
        every supplied field is written and an omitted field is not preserved.
        Atomic corrections and concurrent-safe linking go through
        :meth:`apply_race_result_patch` instead. Re-linking the same goal and
        recorded activity updates that row instead of duplicating it; marking a
        row primary clears any previous primary for the same goal in the same
        transaction. The goal must still exist, be undeleted and be a race goal
        at commit time.

        Full-row replacement must not resurrect a retracted row: a supplied
        ``id`` that names an invalidated result is rejected with
        ``ConflictError`` rather than silently clearing its retraction. Creating
        a new result for the same activity identity is allowed and leaves the
        tombstone intact, because identity matching ignores retracted rows.
        """

        def full_row(existing: RaceResult | None) -> RaceResult:
            if existing is None:
                return result
            if existing.invalidated_at is not None:
                raise ConflictError(
                    f"race result id={existing.id} is retracted and cannot be overwritten"
                )
            return replace(result, id=existing.id)

        return await self._apply_race_result_patch_locked(
            goal_id=result.goal_id,
            result_id=result.id,
            activity_source=result.activity_source,
            external_activity_id=result.external_activity_id,
            apply=full_row,
            idempotency_key=idempotency_key,
            request_fingerprint=request_fingerprint,
        )

    @_transactional_write
    async def apply_race_result_patch(
        self,
        *,
        goal_id: int,
        result_id: int | None = None,
        activity_source: str | None = None,
        external_activity_id: str | None = None,
        apply: Callable[[RaceResult | None], RaceResult],
        idempotency_key: str | None = None,
        request_fingerprint: str | None = None,
    ) -> RaceResult:
        """Merge a race-result patch into the latest committed row atomically.

        The goal and any existing result are re-read after ``BEGIN IMMEDIATE``
        acquires the write lock, so concurrent disjoint corrections cannot
        overwrite each other, two first links to the same activity keep both
        callers' complementary fields, and a concurrently soft-deleted or
        retyped goal is rejected instead of receiving an invalid link. ``apply``
        is the application-supplied merge/validation callback; it receives the
        latest row (or ``None`` when creating) and must preserve the goal id and
        any existing result id. Primary flags clear the previous primary for the
        goal in the same transaction. A reported-only creation may carry an
        idempotency key: the same key and request fingerprint returns the
        original row, while a different fingerprint raises ``ConflictError``.
        """
        return await self._apply_race_result_patch_locked(
            goal_id=goal_id,
            result_id=result_id,
            activity_source=activity_source,
            external_activity_id=external_activity_id,
            apply=apply,
            idempotency_key=idempotency_key,
            request_fingerprint=request_fingerprint,
        )

    @_serialized_read
    async def list_race_results(
        self, goal_id: int, *, include_invalidated: bool = False
    ) -> list[RaceResult]:
        """Return explicit race results for one goal in deterministic order.

        Retracted results stay stored as historical evidence but are excluded
        from consumers by default, so they cannot affect selection, benchmark
        or preparation logic. Pass ``include_invalidated=True`` only for an
        audit-style read.
        """
        query = "SELECT * FROM race_results WHERE goal_id = ?"
        if not include_invalidated:
            query += " AND invalidated_at IS NULL"
        query += " ORDER BY recorded_at, id"
        cursor = await self._db.execute(query, (goal_id,))
        rows = await cursor.fetchall()
        return [_row_to_race_result(row) for row in rows]

    @_serialized_read
    async def list_race_results_in_range(
        self, *, start: date, end: date
    ) -> list[tuple[Goal, RaceResult]]:
        """Return explicit results for race goals dated inside a range.

        The goal projection deliberately excludes ``gpx_xml`` and
        ``route_geojson`` so benchmark reads never load large route blobs.
        Only fields needed to interpret a confirmed benchmark are returned.
        """
        if start > end:
            raise ValueError("start must not be after end")
        cursor = await self._db.execute(
            "SELECT id, event, target_date, category, distance_m, "
            "official_distance_m, distance_source "
            "FROM goals WHERE deleted_at IS NULL AND goal_type = 'race' "
            "AND target_date IS NOT NULL AND target_date >= ? AND target_date <= ? "
            "ORDER BY target_date, id",
            (start.isoformat(), end.isoformat()),
        )
        goal_rows = await cursor.fetchall()
        if not goal_rows:
            return []
        goals: dict[int, Goal] = {}
        for row in goal_rows:
            goal = Goal(
                id=row["id"],
                event=row["event"],
                target_date=_parse_iso_date(row["target_date"]),
                category=row["category"],
                distance_m=row["distance_m"],
                official_distance_m=row["official_distance_m"],
                distance_source=row["distance_source"],
                goal_type="race",
            )
            assert goal.id is not None
            goals[goal.id] = goal
        placeholders = ", ".join("?" for _ in goals)
        cursor = await self._db.execute(
            f"SELECT * FROM race_results WHERE goal_id IN ({placeholders}) "
            "AND invalidated_at IS NULL "
            "ORDER BY goal_id, recorded_at, id",
            tuple(goals),
        )
        result_rows = await cursor.fetchall()
        results_by_goal: dict[int, list[RaceResult]] = {}
        for row in result_rows:
            result = _row_to_race_result(row)
            results_by_goal.setdefault(result.goal_id, []).append(result)
        pairs: list[tuple[Goal, RaceResult]] = []
        for goal_id, goal in goals.items():
            for result in results_by_goal.get(goal_id, []):
                pairs.append((goal, result))
        return pairs

    @_transactional_write
    async def soft_delete_goal(self, goal_id: int) -> None:
        """Mark a goal as soft-deleted. Historic plan links remain."""
        now = _iso(datetime.now(tz=UTC))
        await self._db.execute(
            "UPDATE goals SET deleted_at = ?, updated_at = ? WHERE id = ?",
            (now, now, goal_id),
        )

    @_serialized_read
    async def goal_is_deleted(self, goal_id: int) -> bool:
        cursor = await self._db.execute("SELECT deleted_at FROM goals WHERE id = ?", (goal_id,))
        row = await cursor.fetchone()
        if row is None:
            return False
        return row["deleted_at"] is not None

    @_serialized_write
    async def save_plan(
        self,
        plan: TrainingPlan,
        *,
        expected_version: int | None = None,
    ) -> TrainingPlan:
        """Persist a legacy plan with nested weeks/targets and goal links.

        This full-replacement path is retained for untouched legacy plans. It
        rejects plans written through the v2 structure so a legacy update can
        never silently destroy blocks, objectives or planned workouts. The
        version and lifecycle status are re-read inside the write transaction;
        an optional ``expected_version`` rejects stale legacy writes.
        """
        now = datetime.now(tz=UTC)
        created_at = plan.created_at or now
        updated_at = plan.updated_at or now
        await self._begin_write()
        try:
            if plan.id is None:
                if expected_version is not None:
                    raise ValueError("expected_version is only valid for an existing plan")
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
                guard = await self._db.execute(
                    "SELECT structure_version, version, status, audited FROM plans WHERE id = ?",
                    (plan_id,),
                )
                guard_row = await guard.fetchone()
                if guard_row is None:
                    raise ValueError(f"plan id={plan_id} not found")
                if int(guard_row["structure_version"]) >= 2:
                    raise ValueError(
                        f"plan id={plan_id} uses the v2 structure; use update_training_plan_v2 "
                        "or archive_training_plan instead of the legacy full replacement"
                    )
                if int(guard_row["audited"]) == 1:
                    raise ValueError(
                        f"plan id={plan_id} is audited; use revise_training_plan so the "
                        "legacy full replacement cannot bypass revision history"
                    )
                if guard_row["status"] in {"completed", "archived"}:
                    raise ValueError(
                        f"plan id={plan_id} is {guard_row['status']}; "
                        "completed or archived plans cannot be edited"
                    )
                current_version = int(guard_row["version"])
                if expected_version is not None and int(expected_version) != current_version:
                    raise ConflictError(
                        f"plan id={plan_id} version {expected_version} is stale; "
                        f"current version is {current_version}"
                    )
                update_cursor = await self._db.execute(
                    "UPDATE plans SET title = ?, description = ?, "
                    "created_at = ?, updated_at = ?, version = version + 1 "
                    "WHERE id = ? AND version = ?",
                    (
                        plan.title,
                        plan.description,
                        _iso(plan.created_at or now),
                        _iso(plan.updated_at or now),
                        plan_id,
                        current_version,
                    ),
                )
                if update_cursor.rowcount == 0:
                    raise ConflictError(f"plan id={plan_id} changed during the legacy update")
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
                    await self._insert_plan_target(week_id, target, target_index)

            # Always replace the goal links so save() can perform a
            # full plan upsert with no external orchestration.
            await self._db.execute("DELETE FROM plan_goal_links WHERE plan_id = ?", (plan_id,))
            for goal_id in plan.goal_ids:
                await self._db.execute(
                    "INSERT INTO plan_goal_links (plan_id, goal_id) VALUES (?, ?)",
                    (plan_id, int(goal_id)),
                )

            await self._db.commit()
        except BaseException:
            await self._db.rollback()
            raise

        saved = await self.get_plan(plan_id)
        assert saved is not None
        return saved

    @_serialized_read
    async def get_plan(self, plan_id: int) -> TrainingPlan | None:
        cursor = await self._db.execute("SELECT * FROM plans WHERE id = ?", (plan_id,))
        row = await cursor.fetchone()
        if row is None:
            return None
        weeks = await self._fetch_plan_weeks(plan_id)
        goal_ids = await self.get_plan_goal_links(plan_id)
        blocks = await self._fetch_plan_blocks(plan_id)
        return _row_to_plan(row, weeks=weeks, goal_ids=goal_ids, blocks=blocks)

    @_serialized_read
    async def list_plans(
        self,
        *,
        limit: int = 50,
        offset: int = 0,
        status: str | None = None,
    ) -> list[TrainingPlan]:
        if status is None:
            cursor = await self._db.execute(
                "SELECT * FROM plans ORDER BY id LIMIT ? OFFSET ?",
                (int(limit), int(offset)),
            )
        else:
            cursor = await self._db.execute(
                "SELECT * FROM plans WHERE status = ? ORDER BY id LIMIT ? OFFSET ?",
                (status, int(limit), int(offset)),
            )
        rows = await cursor.fetchall()
        plans: list[TrainingPlan] = []
        for row in rows:
            plan_id = int(row["id"])
            weeks = await self._fetch_plan_weeks(plan_id)
            goal_ids = await self.get_plan_goal_links(plan_id)
            blocks = await self._fetch_plan_blocks(plan_id)
            plans.append(_row_to_plan(row, weeks=weeks, goal_ids=goal_ids, blocks=blocks))
        return plans

    @_serialized_read
    async def list_plans_for_goal(self, goal_id: int) -> list[TrainingPlan]:
        """Return plans explicitly linked to one goal, ordered by plan id."""
        cursor = await self._db.execute(
            "SELECT p.* FROM plans p "
            "JOIN plan_goal_links l ON l.plan_id = p.id "
            "WHERE l.goal_id = ? ORDER BY p.id",
            (goal_id,),
        )
        rows = await cursor.fetchall()
        plans: list[TrainingPlan] = []
        for row in rows:
            plan_id = int(row["id"])
            weeks = await self._fetch_plan_weeks(plan_id)
            goal_ids = await self.get_plan_goal_links(plan_id)
            blocks = await self._fetch_plan_blocks(plan_id)
            plans.append(_row_to_plan(row, weeks=weeks, goal_ids=goal_ids, blocks=blocks))
        return plans

    @_serialized_write
    async def delete_plan(
        self,
        plan_id: int,
        *,
        expected_version: int | None = None,
    ) -> None:
        """Hard-delete a legacy plan atomically. FK cascades clean up children.

        Plans written through the v2 structure are rejected: callers must use
        ``archive_training_plan`` so history is preserved. The version and
        status are re-read inside the delete transaction so a concurrent v2
        update or lifecycle change cannot be silently erased.
        """
        await self._begin_write()
        try:
            cursor = await self._db.execute(
                "SELECT structure_version, version, status, audited FROM plans WHERE id = ?",
                (plan_id,),
            )
            row = await cursor.fetchone()
            if row is None:
                await self._db.commit()
                return
            if int(row["structure_version"]) >= 2:
                raise ValueError(
                    f"plan id={plan_id} uses the v2 structure; archive it instead of deleting"
                )
            if int(row["audited"]) == 1:
                raise ValueError(
                    f"plan id={plan_id} is audited; delete is blocked so audit history "
                    "cannot be bypassed"
                )
            if row["status"] in {"completed", "archived"}:
                raise ValueError(
                    f"plan id={plan_id} is {row['status']}; completed or archived plans "
                    "cannot be deleted"
                )
            current_version = int(row["version"])
            if expected_version is not None and int(expected_version) != current_version:
                raise ConflictError(
                    f"plan id={plan_id} version {expected_version} is stale; "
                    f"current version is {current_version}"
                )
            delete_cursor = await self._db.execute(
                "DELETE FROM plans WHERE id = ? AND version = ?",
                (plan_id, current_version),
            )
            if delete_cursor.rowcount == 0:
                raise ConflictError(f"plan id={plan_id} changed during the legacy delete")
            await self._db.commit()
        except BaseException:
            await self._db.rollback()
            raise

    async def replace_plan(
        self,
        *,
        plan_id: int,
        title: str,
        weeks: list[PlanWeek],
        goal_ids: list[int],
        description: str | None = None,
    ) -> TrainingPlan:
        """Atomically replace a legacy plan's nested structure under a transaction.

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

    # ------------------------------------------------------------------
    # Versioned v2 plan structure and lifecycle
    # ------------------------------------------------------------------

    @_serialized_write
    async def create_plan_v2(self, plan: TrainingPlan) -> TrainingPlan:
        """Create a v2 plan with blocks, weeks, objectives and workouts atomically."""
        now = datetime.now(tz=UTC)
        created_at = plan.created_at or now
        updated_at = plan.updated_at or now
        status = plan.status or "draft"
        await self._begin_write()
        try:
            cursor = await self._db.execute(
                "INSERT INTO plans "
                "(title, description, status, version, structure_version, "
                "audited, current_revision, created_at, updated_at) "
                "VALUES (?, ?, ?, 0, 2, 1, 0, ?, ?)",
                (plan.title, plan.description, status, _iso(created_at), _iso(updated_at)),
            )
            assert cursor.lastrowid is not None
            plan_id = int(cursor.lastrowid)
            block_ids: list[int] = []
            for block_index, block in enumerate(plan.blocks):
                block_cursor = await self._db.execute(
                    "INSERT INTO plan_blocks "
                    "(plan_id, title, phase, purpose, start_date, end_date, position, "
                    "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        plan_id,
                        block.title,
                        block.phase,
                        block.purpose,
                        _iso(block.start_date),
                        _iso(block.end_date),
                        block_index,
                        _iso(created_at),
                        _iso(updated_at),
                    ),
                )
                assert block_cursor.lastrowid is not None
                block_ids.append(int(block_cursor.lastrowid))

            for week_index, week in enumerate(plan.weeks):
                if week.block_id is not None:
                    raise ValueError(
                        "use block_index to link a block when creating a new plan; "
                        "block_id refers to an existing plan block"
                    )
                block_id = self._resolve_block_id(week, block_ids)
                week_id = await self._insert_plan_week(
                    plan_id, week, week_index, block_id, created_at, updated_at
                )
                for target_index, target in enumerate(week.targets):
                    await self._insert_plan_target(week_id, target, target_index)
                for workout_index, workout in enumerate(week.workouts):
                    await self._insert_planned_workout(
                        week_id, workout, workout_index, created_at, updated_at
                    )

            for goal_id in plan.goal_ids:
                await self._db.execute(
                    "INSERT INTO plan_goal_links (plan_id, goal_id) VALUES (?, ?)",
                    (plan_id, int(goal_id)),
                )
            await self._db.execute("UPDATE plans SET current_revision = 1 WHERE id = ?", (plan_id,))
            created_plan = await self.get_plan(plan_id)
            assert created_plan is not None
            snapshot = plan_snapshot(created_plan)
            diff = plan_creation_diff(snapshot)
            await self._db.execute(
                "INSERT INTO plan_revisions "
                "(plan_id, revision, base_version, version, reason, actor, source, "
                "created_at, idempotency_key, request_fingerprint, snapshot_json, "
                "diff_json, warnings_json) "
                "VALUES (?, 1, 0, 0, ?, ?, ?, ?, NULL, NULL, ?, ?, '[]')",
                (
                    plan_id,
                    "plan created",
                    "system:create_training_plan_v2",
                    "planning_service",
                    _iso(updated_at),
                    json.dumps(snapshot, sort_keys=True, separators=(",", ":")),
                    json.dumps(diff, sort_keys=True, separators=(",", ":")),
                ),
            )
            await self._db.commit()
        except BaseException:
            await self._db.rollback()
            raise

        saved = await self.get_plan(plan_id)
        assert saved is not None
        return saved

    async def _replace_v2_structure_locked(
        self,
        plan: TrainingPlan,
        *,
        expected_version: int,
        updated_at: datetime,
        allow_completed_correction: bool = False,
        allow_archived_correction: bool = False,
    ) -> None:
        """Replace a v2 plan structure while the caller owns the transaction."""
        assert plan.id is not None
        plan_id = int(plan.id)
        row_cursor = await self._db.execute(
            "SELECT version, status FROM plans WHERE id = ?", (plan_id,)
        )
        row = await row_cursor.fetchone()
        if row is None:
            raise ValueError(f"plan id={plan_id} not found")
        status_blocked = (row["status"] == "archived" and not allow_archived_correction) or (
            row["status"] == "completed" and not allow_completed_correction
        )
        if status_blocked:
            raise ValueError(
                f"plan id={plan_id} is {row['status']}; completed or archived plans "
                "cannot be edited"
            )
        if int(row["version"]) != int(expected_version):
            raise ConflictError(
                f"plan id={plan_id} version {expected_version} is stale; "
                f"current version is {int(row['version'])}"
            )
        await self._db.execute(
            "UPDATE plans SET title = ?, description = ?, structure_version = 2, "
            "version = version + 1, updated_at = ? WHERE id = ? AND version = ?",
            (
                plan.title,
                plan.description,
                _iso(updated_at),
                plan_id,
                int(expected_version),
            ),
        )

        existing_block_ids = await self._existing_ids(
            "SELECT id FROM plan_blocks WHERE plan_id = ?", plan_id
        )
        kept_block_ids: set[int] = set()
        block_ids_by_index: list[int] = []
        for block_index, block in enumerate(plan.blocks):
            if block.id is not None:
                if int(block.id) not in existing_block_ids:
                    raise ValueError(
                        f"training block id={block.id} does not belong to plan id={plan_id}"
                    )
                await self._db.execute(
                    "UPDATE plan_blocks SET title = ?, phase = ?, purpose = ?, "
                    "start_date = ?, end_date = ?, position = ?, updated_at = ? "
                    "WHERE id = ? AND plan_id = ?",
                    (
                        block.title,
                        block.phase,
                        block.purpose,
                        _iso(block.start_date),
                        _iso(block.end_date),
                        block_index,
                        _iso(updated_at),
                        int(block.id),
                        plan_id,
                    ),
                )
                block_id = int(block.id)
            else:
                block_cursor = await self._db.execute(
                    "INSERT INTO plan_blocks "
                    "(plan_id, title, phase, purpose, start_date, end_date, position, "
                    "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        plan_id,
                        block.title,
                        block.phase,
                        block.purpose,
                        _iso(block.start_date),
                        _iso(block.end_date),
                        block_index,
                        _iso(updated_at),
                        _iso(updated_at),
                    ),
                )
                assert block_cursor.lastrowid is not None
                block_id = int(block_cursor.lastrowid)
            kept_block_ids.add(block_id)
            block_ids_by_index.append(block_id)

        existing_week_ids = await self._existing_ids(
            "SELECT id FROM plan_weeks WHERE plan_id = ?", plan_id
        )
        workout_rows = await (
            await self._db.execute(
                "SELECT w.id FROM planned_workouts w "
                "JOIN plan_weeks pw ON w.week_id = pw.id WHERE pw.plan_id = ?",
                (plan_id,),
            )
        ).fetchall()
        existing_workout_ids = {int(row["id"]) for row in workout_rows}
        kept_workout_ids: set[int] = set()
        kept_week_ids: set[int] = set()
        for week_index, week in enumerate(plan.weeks):
            week_block_id = self._resolve_block_id(week, block_ids_by_index)
            if week_block_id is not None and week_block_id not in kept_block_ids:
                raise ValueError(
                    f"plan week references block id={week_block_id} that is not part of the update"
                )
            if week.id is not None:
                if int(week.id) not in existing_week_ids:
                    raise ValueError(f"plan week id={week.id} does not belong to plan id={plan_id}")
                await self._db.execute(
                    "UPDATE plan_weeks SET week_start = ?, outline = ?, position = ?, "
                    "block_id = ?, purpose = ?, recovery_week = ? "
                    "WHERE id = ? AND plan_id = ?",
                    (
                        _iso(week.week_start),
                        week.outline,
                        week_index,
                        week_block_id,
                        week.purpose,
                        None if week.recovery_week is None else int(week.recovery_week),
                        int(week.id),
                        plan_id,
                    ),
                )
                week_id = int(week.id)
            else:
                week_id = await self._insert_plan_week(
                    plan_id, week, week_index, week_block_id, updated_at, updated_at
                )
            kept_week_ids.add(week_id)

            existing_target_ids = await self._existing_ids(
                "SELECT id FROM plan_targets WHERE week_id = ?", week_id
            )
            kept_target_ids: set[int] = set()
            for target_index, target in enumerate(week.targets):
                if target.id is not None:
                    if int(target.id) not in existing_target_ids:
                        raise ValueError(
                            f"plan target id={target.id} does not belong to week id={week_id}"
                        )
                    await self._update_plan_target(target, target_index)
                    kept_target_ids.add(int(target.id))
                else:
                    target_id = await self._insert_plan_target(week_id, target, target_index)
                    kept_target_ids.add(target_id)
            await self._delete_missing("plan_targets", "week_id", week_id, kept_target_ids)

            for workout_index, workout in enumerate(week.workouts):
                if workout.id is not None:
                    if int(workout.id) not in existing_workout_ids:
                        raise ValueError(
                            f"planned workout id={workout.id} does not belong to plan id={plan_id}"
                        )
                    await self._update_planned_workout(
                        workout,
                        workout_index,
                        updated_at,
                        week_id=week_id,
                    )
                    kept_workout_ids.add(int(workout.id))
                else:
                    workout_id = await self._insert_planned_workout(
                        week_id, workout, workout_index, updated_at, updated_at
                    )
                    kept_workout_ids.add(workout_id)

        await self._delete_missing("plan_weeks", "plan_id", plan_id, kept_week_ids)
        await self._delete_plan_workouts_except(plan_id, kept_workout_ids)
        await self._delete_missing("plan_blocks", "plan_id", plan_id, kept_block_ids)

        await self._db.execute("DELETE FROM plan_goal_links WHERE plan_id = ?", (plan_id,))
        for goal_id in plan.goal_ids:
            await self._db.execute(
                "INSERT INTO plan_goal_links (plan_id, goal_id) VALUES (?, ?)",
                (plan_id, int(goal_id)),
            )

    @_serialized_write
    async def update_plan_v2(
        self,
        plan: TrainingPlan,
        *,
        expected_version: int,
    ) -> TrainingPlan:
        """Replace a non-audited plan structure with optimistic concurrency.

        Audited plans must use ``apply_plan_revision`` so a direct mutation
        cannot bypass immutable revision history. The service routes all v2
        updates through the revision path.
        """
        assert plan.id is not None
        plan_id = int(plan.id)
        now = datetime.now(tz=UTC)
        updated_at = plan.updated_at or now
        await self._begin_write()
        try:
            guard = await self._db.execute("SELECT audited FROM plans WHERE id = ?", (plan_id,))
            guard_row = await guard.fetchone()
            if guard_row is not None and int(guard_row["audited"]) == 1:
                raise ValueError(
                    f"plan id={plan_id} is audited; use apply_plan_revision so the "
                    "direct v2 update cannot bypass revision history"
                )
            await self._replace_v2_structure_locked(
                plan, expected_version=expected_version, updated_at=updated_at
            )
            await self._db.commit()
        except BaseException:
            await self._db.rollback()
            raise

        saved = await self.get_plan(plan_id)
        assert saved is not None
        return saved

    @_serialized_write
    async def apply_plan_revision(
        self,
        plan: TrainingPlan,
        *,
        expected_version: int,
        reason: str,
        actor: str | None,
        source: str | None,
        idempotency_key: str | None,
        request_fingerprint: str,
        changes: object,
        warnings: Sequence[str] = (),
        allow_completed_correction: bool = False,
        allow_archived_correction: bool = False,
        reassigned_activity_links: frozenset[tuple[str, str]] = frozenset(),
    ) -> PlanRevision:
        """Serialize revision writes on this connection.

        Concurrent link/revision requests would otherwise each attempt
        ``BEGIN IMMEDIATE`` on the same SQLite connection. The lock makes the
        second writer wait, then observe the first writer's committed state and
        fail as a normal stale/conflict error instead of a raw operational
        error.

        ``allow_completed_correction`` / ``allow_archived_correction`` are set
        only by the explicit correction service paths; ordinary revisions keep
        rejecting completed and archived plans. ``reassigned_activity_links``
        lists identities whose owning workout changes in this revision so only
        those stored links are cleared before the structural rewrite, letting
        an activity move between workouts without tripping the partial unique
        index.
        """
        return await self._apply_plan_revision_locked(
            plan,
            expected_version=expected_version,
            reason=reason,
            actor=actor,
            source=source,
            idempotency_key=idempotency_key,
            request_fingerprint=request_fingerprint,
            changes=changes,
            warnings=warnings,
            allow_completed_correction=allow_completed_correction,
            allow_archived_correction=allow_archived_correction,
            reassigned_activity_links=reassigned_activity_links,
        )

    async def _clear_plan_activity_links_locked(self, plan_id: int) -> None:
        """Clear activity links for a plan inside the caller's transaction.

        Only the explicit completed-plan correction path uses this. The final
        structure rewrite immediately re-applies the proposed links, so a link
        moved between workouts never trips the partial unique index.
        """
        await self._db.execute(
            "UPDATE planned_workouts SET activity_source = NULL, "
            "external_activity_id = NULL, link_method = NULL, linked_at = NULL, "
            "completion_method = NULL "
            "WHERE external_activity_id IS NOT NULL AND week_id IN "
            "(SELECT id FROM plan_weeks WHERE plan_id = ?)",
            (int(plan_id),),
        )

    async def _clear_reassigned_activity_links_locked(
        self, plan_id: int, identities: frozenset[tuple[str, str]]
    ) -> None:
        """Clear only moved activity links for a plan inside the caller's transaction.

        Ordinary revisions use this so an activity can be unlinked from one
        workout and linked to another in a single audited revision. Only the
        identities whose owner changes are cleared; unrelated links stay
        untouched and the final structural rewrite re-applies the proposed
        owners. The partial unique index remains the last-resort guard.
        """
        for activity_source, external_activity_id in identities:
            await self._db.execute(
                "UPDATE planned_workouts SET activity_source = NULL, "
                "external_activity_id = NULL, link_method = NULL, linked_at = NULL, "
                "completion_method = NULL "
                "WHERE activity_source = ? AND external_activity_id = ? AND week_id IN "
                "(SELECT id FROM plan_weeks WHERE plan_id = ?)",
                (activity_source, external_activity_id, int(plan_id)),
            )

    async def _apply_plan_revision_locked(
        self,
        plan: TrainingPlan,
        *,
        expected_version: int,
        reason: str,
        actor: str | None,
        source: str | None,
        idempotency_key: str | None,
        request_fingerprint: str,
        changes: object,
        warnings: Sequence[str] = (),
        allow_completed_correction: bool = False,
        allow_archived_correction: bool = False,
        reassigned_activity_links: frozenset[tuple[str, str]] = frozenset(),
    ) -> PlanRevision:
        """Atomically apply an immutable plan revision.

        The plan version and the revision row commit together. A stale
        ``expected_version`` aborts without any partial mutation. Reusing an
        idempotency key with the same fingerprint returns the original revision;
        reusing it with a different fingerprint raises ``ConflictError``.
        """
        assert plan.id is not None
        plan_id = int(plan.id)
        now = datetime.now(tz=UTC)
        updated_at = now
        await self._begin_write()
        try:
            if idempotency_key is not None:
                existing_cursor = await self._db.execute(
                    "SELECT * FROM plan_revisions WHERE plan_id = ? AND idempotency_key = ?",
                    (plan_id, idempotency_key),
                )
                existing = await existing_cursor.fetchone()
                if existing is not None:
                    if existing["request_fingerprint"] != request_fingerprint:
                        raise ConflictError(
                            f"idempotency key {idempotency_key!r} was already used for "
                            "plan id=" + str(plan_id) + " with a different payload"
                        )
                    await self._db.commit()
                    return replace(
                        _row_to_plan_revision(existing, include_snapshot=True),
                        idempotent_replay=True,
                    )

            row_cursor = await self._db.execute(
                "SELECT current_revision, status, version FROM plans WHERE id = ?",
                (plan_id,),
            )
            row = await row_cursor.fetchone()
            if row is None:
                raise ValueError(f"plan id={plan_id} not found")
            before = await self.get_plan(plan_id)
            assert before is not None
            if allow_completed_correction or allow_archived_correction:
                # A correction may move an activity from one workout to another
                # in a single revision. Clear this plan's stored links first so
                # the partial unique index never observes a transient double
                # assignment while workouts are rewritten in structural order.
                await self._clear_plan_activity_links_locked(plan_id)
            elif reassigned_activity_links:
                # Ordinary revisions use the same ordering guarantee but clear
                # only the identities whose owner actually changes, so an
                # unrelated stored link cannot be dropped by the rewrite.
                await self._clear_reassigned_activity_links_locked(
                    plan_id, reassigned_activity_links
                )
            await self._replace_v2_structure_locked(
                plan,
                expected_version=expected_version,
                updated_at=updated_at,
                allow_completed_correction=allow_completed_correction,
                allow_archived_correction=allow_archived_correction,
            )
            revision_number = int(row["current_revision"]) + 1
            await self._db.execute(
                "UPDATE plans SET audited = 1, current_revision = ? WHERE id = ?",
                (revision_number, plan_id),
            )
            applied = await self.get_plan(plan_id)
            assert applied is not None
            before_snapshot = plan_snapshot(before)
            after_snapshot = plan_snapshot(applied)
            diff = plan_diff(before_snapshot, after_snapshot, operations=changes)
            insert_cursor = await self._db.execute(
                "INSERT INTO plan_revisions "
                "(plan_id, revision, base_version, version, reason, actor, source, "
                "created_at, idempotency_key, request_fingerprint, snapshot_json, "
                "diff_json, warnings_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    plan_id,
                    revision_number,
                    int(expected_version),
                    int(expected_version) + 1,
                    reason,
                    actor,
                    source,
                    _iso(now),
                    idempotency_key,
                    request_fingerprint,
                    json.dumps(after_snapshot, sort_keys=True, separators=(",", ":")),
                    json.dumps(diff, sort_keys=True, separators=(",", ":")),
                    json.dumps(list(warnings), separators=(",", ":")),
                ),
            )
            assert insert_cursor.lastrowid is not None
            revision_id = int(insert_cursor.lastrowid)
            await self._db.commit()
        except sqlite3.IntegrityError as exc:
            await self._db.rollback()
            raise ConflictError("plan revision conflicts with existing data") from exc
        except BaseException:
            await self._db.rollback()
            raise

        revision_cursor = await self._db.execute(
            "SELECT * FROM plan_revisions WHERE id = ?", (revision_id,)
        )
        revision_row = await revision_cursor.fetchone()
        assert revision_row is not None
        return _row_to_plan_revision(revision_row, include_snapshot=True)

    @_serialized_read
    async def get_plan_revision(self, plan_id: int, revision: int) -> PlanRevision | None:
        cursor = await self._db.execute(
            "SELECT * FROM plan_revisions WHERE plan_id = ? AND revision = ?",
            (int(plan_id), int(revision)),
        )
        row = await cursor.fetchone()
        if row is None:
            return None
        return _row_to_plan_revision(row, include_snapshot=True)

    @_serialized_read
    async def get_plan_revision_by_idempotency_key(
        self, plan_id: int, idempotency_key: str
    ) -> PlanRevision | None:
        cursor = await self._db.execute(
            "SELECT * FROM plan_revisions WHERE plan_id = ? AND idempotency_key = ?",
            (int(plan_id), idempotency_key),
        )
        row = await cursor.fetchone()
        if row is None:
            return None
        return _row_to_plan_revision(row, include_snapshot=True)

    @_serialized_read
    async def list_plan_revisions(
        self,
        plan_id: int,
        *,
        limit: int = 50,
        offset: int = 0,
    ) -> list[PlanRevision]:
        cursor = await self._db.execute(
            "SELECT * FROM plan_revisions WHERE plan_id = ? "
            "ORDER BY revision DESC LIMIT ? OFFSET ?",
            (int(plan_id), int(limit), int(offset)),
        )
        rows = await cursor.fetchall()
        return [_row_to_plan_revision(row, include_snapshot=False) for row in rows]

    async def _record_lifecycle_revision_locked(
        self,
        before: TrainingPlan,
        after: TrainingPlan,
        *,
        reason: str,
        now: datetime,
    ) -> None:
        """Record an audited lifecycle change inside the caller's transaction."""
        if not before.audited:
            return
        revision_number = before.current_revision + 1
        await self._db.execute(
            "UPDATE plans SET audited = 1, current_revision = ? WHERE id = ?",
            (revision_number, int(before.id or 0)),
        )
        after = replace(after, current_revision=revision_number)
        before_snapshot = plan_snapshot(before)
        after_snapshot = plan_snapshot(after)
        diff = plan_diff(
            before_snapshot,
            after_snapshot,
            operations=[{"op": "set_status", "status": after.status}],
        )
        await self._db.execute(
            "INSERT INTO plan_revisions "
            "(plan_id, revision, base_version, version, reason, actor, source, "
            "created_at, idempotency_key, request_fingerprint, snapshot_json, "
            "diff_json, warnings_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?, ?, '[]')",
            (
                int(before.id or 0),
                revision_number,
                before.version,
                after.version,
                reason,
                "system:set_plan_status",
                "planning_service",
                _iso(now),
                json.dumps(after_snapshot, sort_keys=True, separators=(",", ":")),
                json.dumps(diff, sort_keys=True, separators=(",", ":")),
            ),
        )

    @_serialized_write
    async def set_plan_status(
        self,
        plan_id: int,
        status: str,
        *,
        expected_version: int,
        replace_active: bool = False,
    ) -> TrainingPlan:
        """Atomically change lifecycle status and audit audited plans."""
        now = datetime.now(tz=UTC)
        await self._begin_write()
        try:
            cursor = await self._db.execute(
                "SELECT version, status FROM plans WHERE id = ?", (plan_id,)
            )
            row = await cursor.fetchone()
            if row is None:
                raise ValueError(f"plan id={plan_id} not found")
            if int(row["version"]) != int(expected_version):
                raise ConflictError(
                    f"plan id={plan_id} version {expected_version} is stale; "
                    f"current version is {int(row['version'])}"
                )
            before_target = await self.get_plan(plan_id)
            assert before_target is not None
            if status == "active":
                active_cursor = await self._db.execute(
                    "SELECT id FROM plans WHERE status = 'active' AND id <> ?", (plan_id,)
                )
                active_row = await active_cursor.fetchone()
                if active_row is not None:
                    if not replace_active:
                        raise ConflictError(
                            f"plan id={int(active_row['id'])} is already active; "
                            "archive it first or pass replace_active=true"
                        )
                    other_id = int(active_row["id"])
                    before_other = await self.get_plan(other_id)
                    assert before_other is not None
                    await self._db.execute(
                        "UPDATE plans SET status = 'archived', version = version + 1, "
                        "updated_at = ? WHERE id = ?",
                        (_iso(now), other_id),
                    )
                    after_other = await self.get_plan(other_id)
                    assert after_other is not None
                    await self._record_lifecycle_revision_locked(
                        before_other,
                        after_other,
                        reason="plan archived by activation replacement",
                        now=now,
                    )
            await self._db.execute(
                "UPDATE plans SET status = ?, version = version + 1, updated_at = ? "
                "WHERE id = ? AND version = ?",
                (status, _iso(now), plan_id, int(expected_version)),
            )
            after_target = await self.get_plan(plan_id)
            assert after_target is not None
            await self._record_lifecycle_revision_locked(
                before_target,
                after_target,
                reason=f"plan status changed to {status}",
                now=now,
            )
            await self._db.commit()
        except BaseException:
            await self._db.rollback()
            raise

        saved = await self.get_plan(plan_id)
        assert saved is not None
        return saved

    @_serialized_read
    async def get_active_plan(self) -> TrainingPlan | None:
        cursor = await self._db.execute("SELECT * FROM plans WHERE status = 'active' LIMIT 1")
        row = await cursor.fetchone()
        if row is None:
            return None
        plan_id = int(row["id"])
        weeks = await self._fetch_plan_weeks(plan_id)
        goal_ids = await self.get_plan_goal_links(plan_id)
        blocks = await self._fetch_plan_blocks(plan_id)
        return _row_to_plan(row, weeks=weeks, goal_ids=goal_ids, blocks=blocks)

    @_serialized_read
    async def list_planned_workouts(
        self,
        *,
        start: date,
        end: date,
        plan_id: int | None = None,
        status: str | None = None,
        limit: int = 500,
    ) -> list[PlannedWorkout]:
        """Return dated workouts in range plus flexible items in overlapping weeks."""
        sql = [
            "SELECT w.*, pw.week_start AS week_start, pw.plan_id AS plan_id",
            "FROM planned_workouts w",
            "JOIN plan_weeks pw ON w.week_id = pw.id",
            "WHERE (",
            "(w.scheduled_date IS NOT NULL AND w.scheduled_date BETWEEN ? AND ?)",
            "OR (w.scheduled_date IS NULL AND pw.week_start <= ?",
            "AND date(pw.week_start, '+6 days') >= ?)",
            ")",
        ]
        params: list[Any] = [
            _iso(start),
            _iso(end),
            _iso(end),
            _iso(start),
        ]
        if plan_id is not None:
            sql.append("AND pw.plan_id = ?")
            params.append(int(plan_id))
        if status is not None:
            sql.append("AND w.status = ?")
            params.append(status)
        sql.append(
            "ORDER BY COALESCE(w.scheduled_date, pw.week_start), pw.week_start, w.position, w.id"
        )
        sql.append("LIMIT ?")
        params.append(int(limit))
        cursor = await self._db.execute(" ".join(sql), tuple(params))
        rows = await cursor.fetchall()
        workouts: list[PlannedWorkout] = []
        for row in rows:
            workout = _row_to_planned_workout(row)
            workouts.append(
                replace(
                    workout,
                    plan_id=int(row["plan_id"]),
                    week_start=_parse_iso_date(row["week_start"]),
                )
            )
        return workouts

    @_serialized_read
    async def get_planned_workout(self, workout_id: int) -> PlannedWorkout | None:
        """Return one planned workout with its parent plan and week metadata."""
        cursor = await self._db.execute(
            "SELECT w.*, pw.week_start AS week_start, pw.plan_id AS plan_id "
            "FROM planned_workouts w "
            "JOIN plan_weeks pw ON w.week_id = pw.id "
            "WHERE w.id = ?",
            (int(workout_id),),
        )
        row = await cursor.fetchone()
        if row is None:
            return None
        return replace(
            _row_to_planned_workout(row),
            plan_id=int(row["plan_id"]),
            week_start=_parse_iso_date(row["week_start"]),
        )

    @_serialized_read
    async def find_workout_for_activity(
        self, activity_source: str, external_activity_id: str
    ) -> PlannedWorkout | None:
        """Return the workout linked to a stable activity identity, if any."""
        cursor = await self._db.execute(
            "SELECT w.*, pw.week_start AS week_start, pw.plan_id AS plan_id "
            "FROM planned_workouts w "
            "JOIN plan_weeks pw ON w.week_id = pw.id "
            "WHERE w.activity_source = ? AND w.external_activity_id = ?",
            (activity_source, external_activity_id),
        )
        row = await cursor.fetchone()
        if row is None:
            return None
        return replace(
            _row_to_planned_workout(row),
            plan_id=int(row["plan_id"]),
            week_start=_parse_iso_date(row["week_start"]),
        )

    @_serialized_read
    async def find_workouts_for_activities(
        self, identities: Sequence[tuple[str, str]]
    ) -> dict[tuple[str, str], PlannedWorkout]:
        """Return links for many stable activity identities in one query.

        Callers chunk the identities to keep SQL parameters bounded.
        """
        if not identities:
            return {}
        clauses = " OR ".join(
            "(w.activity_source = ? AND w.external_activity_id = ?)" for _ in identities
        )
        params = [value for identity in identities for value in identity]
        cursor = await self._db.execute(
            "SELECT w.*, pw.week_start AS week_start, pw.plan_id AS plan_id "
            "FROM planned_workouts w "
            "JOIN plan_weeks pw ON w.week_id = pw.id "
            f"WHERE {clauses}",
            params,
        )
        rows = await cursor.fetchall()
        linked: dict[tuple[str, str], PlannedWorkout] = {}
        for row in rows:
            identity = (row["activity_source"], row["external_activity_id"])
            if identity not in linked:
                linked[identity] = replace(
                    _row_to_planned_workout(row),
                    plan_id=int(row["plan_id"]),
                    week_start=_parse_iso_date(row["week_start"]),
                )
        return linked

    def _resolve_block_id(self, week: PlanWeek, block_ids: Sequence[int]) -> int | None:
        if week.block_id is not None:
            return int(week.block_id)
        if week.block_index is None:
            return None
        if week.block_index >= len(block_ids):
            raise ValueError(f"plan week block_index={week.block_index} is outside the block list")
        return int(block_ids[week.block_index])

    async def _insert_plan_week(
        self,
        plan_id: int,
        week: PlanWeek,
        position: int,
        block_id: int | None,
        created_at: datetime,
        updated_at: datetime,
    ) -> int:
        cursor = await self._db.execute(
            "INSERT INTO plan_weeks "
            "(plan_id, week_start, outline, position, block_id, purpose, recovery_week) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                plan_id,
                _iso(week.week_start),
                week.outline,
                position,
                block_id,
                week.purpose,
                None if week.recovery_week is None else int(week.recovery_week),
            ),
        )
        assert cursor.lastrowid is not None
        return int(cursor.lastrowid)

    async def _insert_plan_target(self, week_id: int, target: PlanTarget, position: int) -> int:
        cursor = await self._db.execute(
            "INSERT INTO plan_targets "
            "(week_id, kind, distance_m, duration_s, ascent_m, description, metric, unit, "
            "min_value, max_value, target_value, position) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                week_id,
                target.kind,
                target.distance_m,
                target.duration_s,
                target.ascent_m,
                target.description,
                target.metric,
                target.unit,
                target.min_value,
                target.max_value,
                target.target_value,
                position,
            ),
        )
        assert cursor.lastrowid is not None
        return int(cursor.lastrowid)

    async def _update_plan_target(self, target: PlanTarget, position: int) -> None:
        assert target.id is not None
        await self._db.execute(
            "UPDATE plan_targets SET kind = ?, distance_m = ?, duration_s = ?, "
            "ascent_m = ?, description = ?, metric = ?, unit = ?, min_value = ?, "
            "max_value = ?, target_value = ?, position = ? WHERE id = ?",
            (
                target.kind,
                target.distance_m,
                target.duration_s,
                target.ascent_m,
                target.description,
                target.metric,
                target.unit,
                target.min_value,
                target.max_value,
                target.target_value,
                position,
                int(target.id),
            ),
        )

    async def _insert_planned_workout(
        self,
        week_id: int,
        workout: PlannedWorkout,
        position: int,
        created_at: datetime,
        updated_at: datetime,
    ) -> int:
        cursor = await self._db.execute(
            "INSERT INTO planned_workouts "
            "(week_id, scheduled_date, sport, workout_type, purpose, description, priority, "
            "flexible, status, distance_min_m, distance_max_m, duration_min_s, "
            "duration_max_s, ascent_min_m, ascent_max_m, intensity_method, intensity_scale, "
            "intensity_unit, intensity_min, intensity_max, position, created_at, updated_at, "
            "activity_source, external_activity_id, link_method, linked_at, "
            "completion_method) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
            "?, ?, ?, ?, ?)",
            self._planned_workout_values(workout, week_id, position, created_at, updated_at),
        )
        assert cursor.lastrowid is not None
        return int(cursor.lastrowid)

    async def _update_planned_workout(
        self,
        workout: PlannedWorkout,
        position: int,
        updated_at: datetime,
        *,
        week_id: int,
    ) -> None:
        assert workout.id is not None
        values = self._planned_workout_values(
            workout,
            int(week_id),
            position,
            workout.created_at or updated_at,
            updated_at,
        )
        await self._db.execute(
            "UPDATE planned_workouts SET week_id = ?, scheduled_date = ?, sport = ?, "
            "workout_type = ?, purpose = ?, description = ?, priority = ?, flexible = ?, "
            "status = ?, distance_min_m = ?, distance_max_m = ?, duration_min_s = ?, "
            "duration_max_s = ?, ascent_min_m = ?, ascent_max_m = ?, intensity_method = ?, "
            "intensity_scale = ?, intensity_unit = ?, intensity_min = ?, intensity_max = ?, "
            "position = ?, updated_at = ?, activity_source = ?, external_activity_id = ?, "
            "link_method = ?, linked_at = ?, completion_method = ? WHERE id = ?",
            (
                values[0],
                values[1],
                *values[2:21],
                values[22],
                values[23],
                values[24],
                values[25],
                values[26],
                values[27],
                int(workout.id),
            ),
        )

    @staticmethod
    def _planned_workout_values(
        workout: PlannedWorkout,
        week_id: int,
        position: int,
        created_at: datetime,
        updated_at: datetime,
    ) -> tuple[Any, ...]:
        return (
            week_id,
            _iso(workout.scheduled_date),
            workout.sport,
            workout.workout_type,
            workout.purpose,
            workout.description,
            workout.priority,
            int(workout.flexible),
            workout.status,
            workout.distance_min_m,
            workout.distance_max_m,
            workout.duration_min_s,
            workout.duration_max_s,
            workout.ascent_min_m,
            workout.ascent_max_m,
            workout.intensity_method,
            workout.intensity_scale,
            workout.intensity_unit,
            workout.intensity_min,
            workout.intensity_max,
            position,
            _iso(created_at),
            _iso(updated_at),
            workout.activity_source,
            workout.external_activity_id,
            workout.link_method,
            _iso(workout.linked_at),
            workout.completion_method,
        )

    async def _delete_plan_workouts_except(self, plan_id: int, kept_ids: set[int]) -> None:
        if kept_ids:
            placeholders = ", ".join("?" for _ in kept_ids)
            await self._db.execute(
                "DELETE FROM planned_workouts WHERE id IN ("
                "SELECT w.id FROM planned_workouts w "
                "JOIN plan_weeks pw ON w.week_id = pw.id "
                f"WHERE pw.plan_id = ? AND w.id NOT IN ({placeholders}))",
                (plan_id, *sorted(kept_ids)),
            )
        else:
            await self._db.execute(
                "DELETE FROM planned_workouts WHERE id IN ("
                "SELECT w.id FROM planned_workouts w "
                "JOIN plan_weeks pw ON w.week_id = pw.id WHERE pw.plan_id = ?)",
                (plan_id,),
            )

    async def _existing_ids(self, sql: str, value: int) -> set[int]:
        cursor = await self._db.execute(sql, (value,))
        rows = await cursor.fetchall()
        return {int(row["id"]) for row in rows}

    async def _delete_missing(
        self, table: str, parent_column: str, parent_id: int, kept_ids: set[int]
    ) -> None:
        if kept_ids:
            placeholders = ", ".join("?" for _ in kept_ids)
            params: list[Any] = [parent_id, *sorted(kept_ids)]
            await self._db.execute(
                f"DELETE FROM {table} WHERE {parent_column} = ? AND id NOT IN ({placeholders})",
                tuple(params),
            )
        else:
            await self._db.execute(f"DELETE FROM {table} WHERE {parent_column} = ?", (parent_id,))

    async def _fetch_plan_blocks(self, plan_id: int) -> list[TrainingBlock]:
        cursor = await self._db.execute(
            "SELECT * FROM plan_blocks WHERE plan_id = ? ORDER BY position, id", (plan_id,)
        )
        rows = await cursor.fetchall()
        return [_row_to_training_block(row) for row in rows]

    @_serialized_write
    async def set_plan_goal_links(self, plan_id: int, goal_ids: Sequence[int]) -> None:
        """Replace the goal links for a plan. Failed inserts roll back.

        Rejects links to soft-deleted or missing goals by raising
        ``ValueError`` instead of relying on FK behaviour alone —
        ``deleted_at`` is a soft-delete flag, not a missing row. The audited
        guard is re-read inside the write transaction so a concurrent audit
        cannot race a direct link replacement.
        """
        await self._begin_write()
        try:
            cursor = await self._db.execute("SELECT audited FROM plans WHERE id = ?", (plan_id,))
            plan_row = await cursor.fetchone()
            if plan_row is None:
                raise ValueError(f"plan id={plan_id} not found")
            if int(plan_row["audited"]) == 1:
                raise ValueError(
                    f"plan id={plan_id} is audited; change goal links through "
                    "revise_training_plan so revision history is preserved"
                )
            for goal_id in goal_ids:
                g_cursor = await self._db.execute(
                    "SELECT deleted_at FROM goals WHERE id = ?", (int(goal_id),)
                )
                g_row = await g_cursor.fetchone()
                if g_row is None:
                    raise ValueError(f"goal id={goal_id} not found")
                if g_row["deleted_at"] is not None:
                    raise ValueError(f"cannot link to deleted goal id={goal_id}")
            await self._db.execute("DELETE FROM plan_goal_links WHERE plan_id = ?", (plan_id,))
            for goal_id in goal_ids:
                await self._db.execute(
                    "INSERT INTO plan_goal_links (plan_id, goal_id) VALUES (?, ?)",
                    (plan_id, int(goal_id)),
                )
            await self._db.commit()
        except BaseException:
            await self._db.rollback()
            raise

    @_serialized_read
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
            week_id = int(wrow["id"])
            targets_cursor = await self._db.execute(
                "SELECT * FROM plan_targets WHERE week_id = ? ORDER BY position, id",
                (week_id,),
            )
            target_rows = await targets_cursor.fetchall()
            targets = [_row_to_plan_target(t) for t in target_rows]
            workouts_cursor = await self._db.execute(
                "SELECT * FROM planned_workouts WHERE week_id = ? ORDER BY position, id",
                (week_id,),
            )
            workout_rows = await workouts_cursor.fetchall()
            workouts = [_row_to_planned_workout(w) for w in workout_rows]
            weeks.append(_row_to_plan_week(wrow, targets=targets, workouts=workouts))
        return weeks

    @_serialized_write
    async def save_feeling(
        self,
        feeling: SubjectiveFeeling,
        *,
        idempotency_key: str | None = None,
        request_fingerprint: str | None = None,
    ) -> SubjectiveFeeling:
        """Persist a feeling. Assigns ``id`` on first save.

        Supplying ``idempotency_key`` makes creation transactional: the
        same key and canonical fingerprint returns the original row, while
        a different fingerprint (or a key whose feeling was deleted) raises
        ``ConflictError`` instead of duplicating or resurrecting data.
        """
        if idempotency_key is not None:
            if feeling.id is not None:
                raise ValueError("idempotency keys apply only to new feelings")
            if not request_fingerprint:
                raise ValueError("request_fingerprint is required with an idempotency key")
            return await self._save_feeling_idempotent(
                feeling,
                idempotency_key=idempotency_key,
                request_fingerprint=request_fingerprint,
            )
        now = feeling.created_at or datetime.now(tz=UTC)
        updated_at = feeling.updated_at or now
        async with self._write_transaction_locked():
            if feeling.id is None:
                feeling_id = await self._insert_feeling(feeling, now=now, updated_at=updated_at)
                return SubjectiveFeeling(
                    id=feeling_id,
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
            await self._update_feeling_row(feeling)
            return feeling

    async def _update_feeling_row(self, feeling: SubjectiveFeeling) -> int:
        """Full-row feeling update. Returns the affected row count."""
        assert feeling.id is not None
        cursor = await self._db.execute(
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
        return int(cursor.rowcount)

    @_transactional_write
    async def update_feeling_atomic(
        self,
        feeling_id: int,
        apply: Callable[[SubjectiveFeeling], SubjectiveFeeling],
    ) -> SubjectiveFeeling:
        """Apply ``apply`` to the latest feeling inside one transaction.

        Re-reading under ``BEGIN IMMEDIATE`` keeps concurrent edits to
        disjoint ratings or notes instead of letting the last full-row write
        overwrite them. A feeling deleted before the transaction (hard delete)
        raises ``NotFoundError`` instead of returning a phantom entity.
        """
        cursor = await self._db.execute(
            "SELECT * FROM subjective_feelings WHERE id = ?", (feeling_id,)
        )
        row = await cursor.fetchone()
        if row is None:
            raise NotFoundError(f"feeling id={feeling_id} not found")
        updated = apply(_row_to_feeling(row))
        if updated.id != feeling_id:
            raise ValueError("atomic feeling update must preserve the feeling id")
        if await self._update_feeling_row(updated) == 0:
            raise NotFoundError(f"feeling id={feeling_id} not found")
        return updated

    async def _insert_feeling(
        self,
        feeling: SubjectiveFeeling,
        *,
        now: datetime,
        updated_at: datetime,
    ) -> int:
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
        assert cursor.lastrowid is not None
        return int(cursor.lastrowid)

    async def _save_feeling_idempotent(
        self,
        feeling: SubjectiveFeeling,
        *,
        idempotency_key: str,
        request_fingerprint: str,
    ) -> SubjectiveFeeling:
        await self._begin_write()
        try:
            cursor = await self._db.execute(
                "SELECT request_fingerprint, feeling_id "
                "FROM subjective_feeling_idempotency WHERE idempotency_key = ?",
                (idempotency_key,),
            )
            existing = await cursor.fetchone()
            if existing is not None:
                if str(existing["request_fingerprint"]) != request_fingerprint:
                    raise ConflictError("idempotency key was already used for a different request")
                stored = await self.get_feeling(int(existing["feeling_id"]))
                if stored is None:
                    raise ConflictError(
                        "idempotency key refers to a feeling that was already deleted"
                    )
                await self._db.commit()
                return stored
            now = feeling.created_at or datetime.now(tz=UTC)
            updated_at = feeling.updated_at or now
            feeling_id = await self._insert_feeling(feeling, now=now, updated_at=updated_at)
            await self._db.execute(
                "INSERT INTO subjective_feeling_idempotency ("
                "idempotency_key, request_fingerprint, feeling_id, created_at"
                ") VALUES (?, ?, ?, ?)",
                (idempotency_key, request_fingerprint, feeling_id, _iso(now)),
            )
            await self._db.commit()
            return SubjectiveFeeling(
                id=feeling_id,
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
        except BaseException:
            await self._db.rollback()
            raise

    @_serialized_read
    async def get_feeling(self, feeling_id: int) -> SubjectiveFeeling | None:
        cursor = await self._db.execute(
            "SELECT * FROM subjective_feelings WHERE id = ?", (feeling_id,)
        )
        row = await cursor.fetchone()
        if row is None:
            return None
        return _row_to_feeling(row)

    @_serialized_read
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

    @_transactional_write
    async def delete_feeling(self, feeling_id: int) -> None:
        await self._db.execute("DELETE FROM subjective_feelings WHERE id = ?", (feeling_id,))

    # ------------------------------------------------------------------
    # Locally authored activity feedback
    # ------------------------------------------------------------------

    _ACTIVITY_FEEDBACK_SELECT = (
        "SELECT f.*, "
        "a.id AS recorded_activity_id, "
        "a.perceived_effort AS provider_perceived_effort, "
        "EXISTS(SELECT 1 FROM planned_workouts w WHERE w.id = f.planned_workout_id) "
        "AS planned_workout_found "
        "FROM activity_feedback f "
        "LEFT JOIN activities a "
        "ON a.source = f.activity_source "
        "AND a.external_id = f.external_activity_id"
    )

    @_serialized_write
    async def save_activity_feedback(
        self,
        feedback: ActivityFeedback,
        *,
        idempotency_key: str | None = None,
        request_fingerprint: str | None = None,
    ) -> ActivityFeedbackView:
        """Persist feedback and return it with link evidence.

        Creation validates the optional planned workout and rejects a second
        feedback record for the same stable activity identity. Corrections
        only validate the planned workout when the link actually changes, so a
        record whose linked workout was deleted remains correctable and
        readable with ``planned_workout_found=false``.

        Supplying an idempotency key makes the write transactional: the same
        key and canonical fingerprint returns the original row, a different
        fingerprint is a ``ConflictError``. Validation, uniqueness checks, the
        write and the ledger entry all happen in one ``BEGIN IMMEDIATE``
        transaction so a failure leaves no partial state; SQLite integrity
        failures are surfaced as ``ConflictError`` rather than raw errors.
        """
        if idempotency_key is not None:
            if feedback.id is not None:
                raise ValueError("idempotency keys apply only to new feedback")
            if not request_fingerprint:
                raise ValueError("request_fingerprint is required with an idempotency key")
        await self._begin_write()
        try:
            if feedback.id is None and idempotency_key is not None:
                replay = await self._activity_feedback_replay(
                    idempotency_key, request_fingerprint or ""
                )
                if replay is not None:
                    await self._db.commit()
                    return replay
            now = feedback.created_at or datetime.now(tz=UTC)
            updated_at = feedback.updated_at or now
            try:
                if feedback.id is None:
                    await self._require_planned_workout(feedback.planned_workout_id)
                    await self._reject_duplicate_feedback(feedback)
                    feedback_id = await self._insert_activity_feedback(
                        feedback, created_at=now, updated_at=updated_at
                    )
                    if idempotency_key is not None:
                        await self._db.execute(
                            "INSERT INTO activity_feedback_idempotency ("
                            "idempotency_key, request_fingerprint, feedback_id, "
                            "created_at"
                            ") VALUES (?, ?, ?, ?)",
                            (
                                idempotency_key,
                                request_fingerprint,
                                feedback_id,
                                _iso(now),
                            ),
                        )
                else:
                    previous = await self._activity_feedback_anchor(feedback.id)
                    if (
                        previous["activity_source"] != feedback.activity_source
                        or previous["external_activity_id"] != feedback.external_activity_id
                        or bool(previous["is_untracked"]) != feedback.is_untracked
                    ):
                        raise ValueError(
                            "activity feedback identity and untracked mode are immutable"
                        )
                    if feedback.planned_workout_id != previous["planned_workout_id"]:
                        await self._require_planned_workout(feedback.planned_workout_id)
                    if feedback.is_untracked:
                        await self._reject_duplicate_feedback(feedback, exclude_id=feedback.id)
                    await self._update_activity_feedback(feedback, updated_at=updated_at)
                    feedback_id = feedback.id
            except sqlite3.IntegrityError as exc:
                raise ConflictError("activity feedback conflicts with existing data") from exc
            view = await self._get_activity_feedback_view(feedback_id)
            if view is None:
                raise NotFoundError(f"activity feedback {feedback_id} not found")
            await self._db.commit()
            return view
        except BaseException:
            await self._db.rollback()
            raise

    @_transactional_write
    async def update_activity_feedback_atomic(
        self,
        feedback_id: int,
        apply: Callable[[ActivityFeedback], ActivityFeedback],
    ) -> ActivityFeedbackView:
        """Apply ``apply`` to the latest feedback row in one transaction.

        Re-reading under ``BEGIN IMMEDIATE`` keeps concurrent corrections of
        disjoint fields instead of letting a stale full-row write erase them.
        Identity/untracked mode stay immutable and the planned-workout link is
        validated only when it changes, matching the ordinary save path.
        """
        view = await self._get_activity_feedback_view(feedback_id)
        if view is None:
            raise NotFoundError(f"activity feedback {feedback_id} not found")
        latest = view.feedback
        updated = apply(latest)
        if updated.id != feedback_id:
            raise ValueError("atomic activity feedback update must preserve the feedback id")
        if (
            updated.activity_source != latest.activity_source
            or updated.external_activity_id != latest.external_activity_id
            or updated.is_untracked != latest.is_untracked
        ):
            raise ValueError("activity feedback identity and untracked mode are immutable")
        if updated.planned_workout_id != latest.planned_workout_id:
            await self._require_planned_workout(updated.planned_workout_id)
        if updated.is_untracked:
            await self._reject_duplicate_feedback(updated, exclude_id=feedback_id)
        try:
            await self._update_activity_feedback(
                updated, updated_at=updated.updated_at or datetime.now(tz=UTC)
            )
        except sqlite3.IntegrityError as exc:
            raise ConflictError("activity feedback conflicts with existing data") from exc
        saved = await self._get_activity_feedback_view(feedback_id)
        if saved is None:
            raise NotFoundError(f"activity feedback {feedback_id} not found")
        return saved

    async def _activity_feedback_replay(
        self, idempotency_key: str, request_fingerprint: str
    ) -> ActivityFeedbackView | None:
        cursor = await self._db.execute(
            "SELECT request_fingerprint, feedback_id "
            "FROM activity_feedback_idempotency WHERE idempotency_key = ?",
            (idempotency_key,),
        )
        existing = await cursor.fetchone()
        if existing is None:
            return None
        if str(existing["request_fingerprint"]) != request_fingerprint:
            raise ConflictError("idempotency key was already used for a different request")
        stored = await self._get_activity_feedback_view(int(existing["feedback_id"]))
        if stored is None:
            raise ConflictError("idempotency key refers to feedback that no longer exists")
        return stored

    async def _require_planned_workout(self, workout_id: int | None) -> None:
        if workout_id is None:
            return
        cursor = await self._db.execute(
            "SELECT 1 FROM planned_workouts WHERE id = ?", (workout_id,)
        )
        if await cursor.fetchone() is None:
            raise NotFoundError(f"planned workout {workout_id} not found")

    async def _activity_feedback_anchor(self, feedback_id: int) -> aiosqlite.Row:
        cursor = await self._db.execute(
            "SELECT activity_source, external_activity_id, planned_workout_id, "
            "is_untracked FROM activity_feedback WHERE id = ?",
            (feedback_id,),
        )
        row = await cursor.fetchone()
        if row is None:
            raise NotFoundError(f"activity feedback {feedback_id} not found")
        return row

    async def _reject_duplicate_feedback(
        self, feedback: ActivityFeedback, *, exclude_id: int | None = None
    ) -> None:
        if feedback.is_untracked:
            cursor = await self._db.execute(
                "SELECT 1 FROM activity_feedback "
                "WHERE is_untracked = 1 AND planned_workout_id = ? "
                "AND (? IS NULL OR id != ?)",
                (feedback.planned_workout_id, exclude_id, exclude_id),
            )
            message = (
                "feedback already exists for this untracked planned workout; "
                "use update_activity_feedback"
            )
        else:
            cursor = await self._db.execute(
                "SELECT 1 FROM activity_feedback "
                "WHERE activity_source = ? AND external_activity_id = ? "
                "AND (? IS NULL OR id != ?)",
                (
                    feedback.activity_source,
                    feedback.external_activity_id,
                    exclude_id,
                    exclude_id,
                ),
            )
            message = "feedback already exists for this activity; use update_activity_feedback"
        if await cursor.fetchone() is not None:
            raise ConflictError(message)

    async def _insert_activity_feedback(
        self,
        feedback: ActivityFeedback,
        *,
        created_at: datetime,
        updated_at: datetime,
    ) -> int:
        cursor = await self._db.execute(
            "INSERT INTO activity_feedback ("
            "activity_source, external_activity_id, planned_workout_id, is_untracked, "
            "session_rpe, perceived_difficulty, enjoyment, discomfort_notes, notes, "
            "created_at, updated_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                feedback.activity_source,
                feedback.external_activity_id,
                feedback.planned_workout_id,
                int(feedback.is_untracked),
                feedback.session_rpe,
                feedback.perceived_difficulty,
                feedback.enjoyment,
                feedback.discomfort_notes,
                feedback.notes,
                _iso(created_at),
                _iso(updated_at),
            ),
        )
        assert cursor.lastrowid is not None
        return int(cursor.lastrowid)

    async def _update_activity_feedback(
        self, feedback: ActivityFeedback, *, updated_at: datetime
    ) -> None:
        cursor = await self._db.execute(
            "UPDATE activity_feedback SET planned_workout_id = ?, session_rpe = ?, "
            "perceived_difficulty = ?, enjoyment = ?, discomfort_notes = ?, "
            "notes = ?, updated_at = ? WHERE id = ?",
            (
                feedback.planned_workout_id,
                feedback.session_rpe,
                feedback.perceived_difficulty,
                feedback.enjoyment,
                feedback.discomfort_notes,
                feedback.notes,
                _iso(updated_at),
                feedback.id,
            ),
        )
        if cursor.rowcount == 0:
            raise NotFoundError(f"activity feedback {feedback.id} not found")

    async def _get_activity_feedback_view(self, feedback_id: int) -> ActivityFeedbackView | None:
        cursor = await self._db.execute(
            f"{self._ACTIVITY_FEEDBACK_SELECT} WHERE f.id = ?", (feedback_id,)
        )
        row = await cursor.fetchone()
        if row is None:
            return None
        return _row_to_activity_feedback_view(row)

    @_serialized_read
    async def get_activity_feedback(self, feedback_id: int) -> ActivityFeedbackView | None:
        return await self._get_activity_feedback_view(feedback_id)

    @_serialized_read
    async def list_activity_feedback(
        self,
        *,
        activity_source: str | None = None,
        external_activity_id: str | None = None,
        planned_workout_id: int | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[ActivityFeedbackView]:
        clauses: list[str] = []
        params: list[Any] = []
        if activity_source is not None:
            clauses.append("f.activity_source = ?")
            params.append(activity_source)
        if external_activity_id is not None:
            clauses.append("f.external_activity_id = ?")
            params.append(external_activity_id)
        if planned_workout_id is not None:
            clauses.append("f.planned_workout_id = ?")
            params.append(planned_workout_id)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        params.extend([int(limit), int(offset)])
        cursor = await self._db.execute(
            f"{self._ACTIVITY_FEEDBACK_SELECT} {where} "
            "ORDER BY f.created_at DESC, f.id DESC LIMIT ? OFFSET ?",
            params,
        )
        rows = await cursor.fetchall()
        return [_row_to_activity_feedback_view(row) for row in rows]

    # ------------------------------------------------------------------
    # Athlete profile and temporary constraints
    # ------------------------------------------------------------------

    @_serialized_read
    async def get_athlete_profile(self) -> AthleteProfile | None:
        """Return the singleton profile and its effective-dated configuration."""
        cursor = await self._db.execute("SELECT * FROM athlete_profile WHERE id = 1")
        row = await cursor.fetchone()
        if row is None:
            return None
        zones_cursor = await self._db.execute(
            "SELECT * FROM athlete_profile_zones WHERE profile_id = 1 ORDER BY position, id"
        )
        zones = [_row_to_zone(r) for r in await zones_cursor.fetchall()]
        refs_cursor = await self._db.execute(
            "SELECT * FROM athlete_profile_hrv_references "
            "WHERE profile_id = 1 ORDER BY position, id"
        )
        hrv_references = [_row_to_hrv_reference(r) for r in await refs_cursor.fetchall()]
        return _row_to_athlete_profile(row, zones=zones, hrv_references=hrv_references)

    @_serialized_write
    async def save_athlete_profile(
        self,
        profile: AthleteProfile,
        *,
        expected_version: int | None = None,
    ) -> AthleteProfile:
        """Replace the singleton profile and children under one transaction.

        Supplying ``expected_version`` enforces optimistic concurrency.
        Explicit empty/null values are stored as-is; no athlete values are
        defaulted by the repository.
        """
        now = datetime.now(tz=UTC)
        await self._begin_write()
        try:
            cursor = await self._db.execute("SELECT version FROM athlete_profile WHERE id = 1")
            row = await cursor.fetchone()
            if row is None:
                raise NotFoundError("athlete profile id=1 not found")
            current_version = int(row["version"])
            if expected_version is not None and expected_version != current_version:
                raise ConflictError(
                    "athlete profile version conflict: "
                    f"expected {expected_version}, current {current_version}"
                )
            next_version = current_version + 1
            availability_json = json.dumps(
                [
                    {
                        "day": window.day,
                        "min_duration_s": window.min_duration_s,
                        "max_duration_s": window.max_duration_s,
                    }
                    for window in profile.availability
                ],
                separators=(",", ":"),
            )
            coaching_json = json.dumps(
                {
                    "conservative_progression": (
                        profile.coaching_preferences.conservative_progression
                    ),
                    "planning_detail": profile.coaching_preferences.planning_detail,
                },
                separators=(",", ":"),
            )
            await self._db.execute(
                "UPDATE athlete_profile SET "
                "version = ?, primary_sport = ?, secondary_sports = ?, "
                "terrain_preferences = ?, preferred_long_run_days = ?, "
                "available_days = ?, availability = ?, strength_equipment = ?, "
                "coaching_preferences = ?, updated_at = ? WHERE id = 1",
                (
                    next_version,
                    profile.primary_sport,
                    json.dumps(profile.secondary_sports, separators=(",", ":")),
                    json.dumps(profile.terrain_preferences, separators=(",", ":")),
                    json.dumps(profile.preferred_long_run_days, separators=(",", ":")),
                    json.dumps(profile.available_days, separators=(",", ":")),
                    availability_json,
                    json.dumps(profile.strength_equipment, separators=(",", ":")),
                    coaching_json,
                    _iso(now),
                ),
            )
            await self._db.execute("DELETE FROM athlete_profile_zones WHERE profile_id = 1")
            for position, zone in enumerate(profile.zones):
                await self._db.execute(
                    "INSERT INTO athlete_profile_zones ("
                    "profile_id, position, zone_type, method, unit, lower_bound, "
                    "upper_bound, source, effective_date, description"
                    ") VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        position,
                        zone.zone_type,
                        zone.method,
                        zone.unit,
                        zone.lower_bound,
                        zone.upper_bound,
                        zone.source,
                        zone.effective_date.isoformat(),
                        zone.description,
                    ),
                )
            await self._db.execute(
                "DELETE FROM athlete_profile_hrv_references WHERE profile_id = 1"
            )
            for position, reference in enumerate(profile.hrv_references):
                await self._db.execute(
                    "INSERT INTO athlete_profile_hrv_references ("
                    "profile_id, position, source, unit, measurement_type, reference_kind, "
                    "lower_bound, upper_bound, effective_date, description"
                    ") VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        position,
                        reference.source,
                        reference.unit,
                        reference.measurement_type,
                        reference.reference_kind,
                        reference.lower_bound,
                        reference.upper_bound,
                        reference.effective_date.isoformat(),
                        reference.description,
                    ),
                )
            await self._db.commit()
        except BaseException:
            await self._db.rollback()
            raise
        saved = await self.get_athlete_profile()
        if saved is None:
            raise NotFoundError("athlete profile id=1 not found")
        return saved

    @_serialized_read
    async def get_training_constraint(self, constraint_id: int) -> TrainingConstraint | None:
        cursor = await self._db.execute(
            "SELECT * FROM training_constraints WHERE id = ?", (constraint_id,)
        )
        row = await cursor.fetchone()
        if row is None:
            return None
        return _row_to_training_constraint(row)

    @_serialized_write
    async def save_training_constraint(
        self,
        constraint: TrainingConstraint,
        *,
        expected_version: int | None = None,
    ) -> TrainingConstraint:
        """Create or update a temporary constraint transactionally."""
        now = datetime.now(tz=UTC)
        start_date = constraint.start_date
        end_date = constraint.end_date
        assert start_date is not None and end_date is not None
        await self._begin_write()
        try:
            if constraint.id is None:
                cursor = await self._db.execute(
                    "INSERT INTO training_constraints ("
                    "constraint_type, scope, notes, start_date, end_date, archived_at, "
                    "version, created_at, updated_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?)",
                    (
                        constraint.constraint_type,
                        constraint.scope,
                        constraint.notes,
                        start_date.isoformat(),
                        end_date.isoformat(),
                        _iso(constraint.archived_at),
                        _iso(now),
                        _iso(now),
                    ),
                )
                assert cursor.lastrowid is not None
                constraint_id = int(cursor.lastrowid)
            else:
                constraint_id = int(constraint.id)
                cursor = await self._db.execute(
                    "SELECT version, archived_at FROM training_constraints WHERE id = ?",
                    (constraint_id,),
                )
                row = await cursor.fetchone()
                if row is None:
                    raise NotFoundError(f"training constraint id={constraint_id} not found")
                if row["archived_at"] is not None:
                    raise ValueError(f"training constraint id={constraint_id} is archived")
                current_version = int(row["version"])
                if expected_version is not None and expected_version != current_version:
                    raise ConflictError(
                        "training constraint version conflict: "
                        f"expected {expected_version}, current {current_version}"
                    )
                # ``archived_at`` is owned by archive_training_constraint: a
                # stale patch must not clear a concurrent archive.
                await self._db.execute(
                    "UPDATE training_constraints SET constraint_type = ?, scope = ?, "
                    "notes = ?, start_date = ?, end_date = ?, "
                    "version = ?, updated_at = ? WHERE id = ?",
                    (
                        constraint.constraint_type,
                        constraint.scope,
                        constraint.notes,
                        start_date.isoformat(),
                        end_date.isoformat(),
                        current_version + 1,
                        _iso(now),
                        constraint_id,
                    ),
                )
            await self._db.commit()
        except BaseException:
            await self._db.rollback()
            raise
        saved = await self.get_training_constraint(constraint_id)
        if saved is None:
            raise NotFoundError(f"training constraint id={constraint_id} not found")
        return saved

    @_serialized_write
    async def archive_training_constraint(
        self,
        constraint_id: int,
        *,
        expected_version: int | None = None,
    ) -> TrainingConstraint:
        """Archive a constraint, preserving it and bumping its version once."""
        now = datetime.now(tz=UTC)
        await self._begin_write()
        try:
            cursor = await self._db.execute(
                "SELECT version, archived_at FROM training_constraints WHERE id = ?",
                (constraint_id,),
            )
            row = await cursor.fetchone()
            if row is None:
                raise NotFoundError(f"training constraint id={constraint_id} not found")
            current_version = int(row["version"])
            if expected_version is not None and expected_version != current_version:
                raise ConflictError(
                    "training constraint version conflict: "
                    f"expected {expected_version}, current {current_version}"
                )
            if row["archived_at"] is None:
                await self._db.execute(
                    "UPDATE training_constraints SET archived_at = ?, version = ?, "
                    "updated_at = ? WHERE id = ?",
                    (_iso(now), current_version + 1, _iso(now), constraint_id),
                )
            await self._db.commit()
        except BaseException:
            await self._db.rollback()
            raise
        saved = await self.get_training_constraint(constraint_id)
        if saved is None:
            raise NotFoundError(f"training constraint id={constraint_id} not found")
        return saved

    @_serialized_read
    async def list_training_constraints(
        self,
        *,
        as_of: date,
        include_archived: bool = False,
        limit: int = 50,
        offset: int = 0,
    ) -> list[TrainingConstraint]:
        """List constraints covering an athlete-local day.

        Archived constraints are hidden unless explicitly requested.
        """
        clauses = ["start_date <= ?", "end_date >= ?"]
        params: list[Any] = [as_of.isoformat(), as_of.isoformat()]
        if not include_archived:
            clauses.append("archived_at IS NULL")
        where = " AND ".join(clauses)
        cursor = await self._db.execute(
            f"SELECT * FROM training_constraints WHERE {where} "
            "ORDER BY start_date, id LIMIT ? OFFSET ?",
            [*params, int(limit), int(offset)],
        )
        rows = await cursor.fetchall()
        return [_row_to_training_constraint(r) for r in rows]
