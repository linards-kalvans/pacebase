"""MCP-independent read use cases for application consumers.

Category validation draws from ``pacebase.domain.activity_categories``:
``VALID_CATEGORIES`` is a frozenset of ``CATEGORY_ORDER``, so the approved
categories and the error message text are always consistent with the
domain classifier.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any, Protocol

from pacebase.analytics.recovery import RecoveryResult, calculate_recovery
from pacebase.analytics.trail_readiness import (
    SessionLoadContextResult,
    TrailRaceReadinessResult,
    TrainingContext,
    calculate_session_load_context,
    calculate_trail_race_readiness,
    calculate_training_context,
)
from pacebase.analytics.volume import VolumeResult, calculate_volume
from pacebase.domain.activity_categories import CATEGORY_ORDER
from pacebase.domain.entities import (
    Activity,
    ActivityStream,
    DailyWellness,
)
from pacebase.domain.errors import NotFoundError

MAX_DAYS = 3650
RACE_HORIZON_MIN_DAYS = 1
RACE_HORIZON_MAX_DAYS = 62

VALID_CATEGORIES: frozenset[str] = frozenset(CATEGORY_ORDER)


class _Reader(Protocol):
    """Protocol that bundles every reader method the QueryService uses."""

    async def list_recent(
        self, since: datetime, sport: str | None = None
    ) -> Sequence[Activity]: ...

    async def list_range(self, start: datetime, end: datetime) -> Sequence[Activity]: ...

    async def get_activity_by_id(self, activity_id: int) -> Activity | None: ...

    async def get_streams(self, activity_id: int) -> list[ActivityStream]: ...

    async def list_wellness_range(self, start: date, end: date) -> Sequence[DailyWellness]: ...

    async def list_wellness_recent(self, since: date) -> Sequence[DailyWellness]: ...


@dataclass(frozen=True, kw_only=True)
class RecentActivitiesResult:
    """Recent activities listing with period metadata.

    ``category`` echoes the requested derived category (or ``None`` when
    the caller did not filter by category).
    """

    schema_version: str = "1.1"
    period_days: int = 0
    sport: str | None = None
    category: str | None = None
    activities: list[Activity] = field(default_factory=list)


@dataclass(frozen=True, kw_only=True)
class ActivityResult:
    """Single activity detail with optional streams.

    ``activity`` carries the raw ``activity_type`` plus a derived
    ``category`` property; the canonical projection is unchanged.
    """

    schema_version: str = "1.1"
    activity: Activity | None = None
    streams: list[ActivityStream] = field(default_factory=list)


@dataclass(frozen=True, kw_only=True)
class WellnessRangeResult:
    """Daily wellness records within a date range."""

    schema_version: str = "1.0"
    start: date | None = None
    end: date | None = None
    wellness: list[DailyWellness] = field(default_factory=list)


@dataclass(frozen=True, kw_only=True)
class TrainingSummaryResult:
    """Aggregated training metrics over a date range."""

    schema_version: str = "2.0"
    start: date | None = None
    end: date | None = None
    volume: VolumeResult | None = None


@dataclass(frozen=True, kw_only=True)
class TrainingReadinessResult:
    """Combined recovery status and athlete-local training context.

    Frozen, facts-only wrapper. ``insufficient_data`` is true when
    either recovery reports insufficient data or training context
    reports missing required data.
    """

    schema_version: str = "1.2"
    recovery: RecoveryResult
    training_context: TrainingContext
    insufficient_data: bool


class QueryService:
    """Read-side application service consumed by MCP and tests."""

    def __init__(
        self,
        *,
        repository: _Reader,
        tz: Any = None,
    ) -> None:
        self._repository = repository
        self._tz = tz

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _now(self) -> datetime:
        if self._tz is None:
            return datetime.now(tz=UTC)
        try:
            return datetime.now(tz=UTC).astimezone(self._tz)
        except ValueError, TypeError:
            return datetime.now(tz=UTC)

    def _today(self) -> date:
        return self._now().date()

    async def _activity_range(self, start_day: date, end_day: date) -> Sequence[Activity]:
        """Return activities between ``start_day`` and ``end_day`` (inclusive).

        Anchors athlete-local day boundaries in the configured timezone
        (or UTC when unset), then converts to UTC so the repository
        comparison uses instants rather than lexicographic ISO strings.
        Sole activity-range logic for the trail-readiness use cases.
        """
        start_dt = datetime.combine(start_day, datetime.min.time())
        end_dt = datetime.combine(end_day, datetime.max.time())
        tz = self._tz if self._tz is not None else UTC
        start_dt = start_dt.replace(tzinfo=tz)
        end_dt = end_dt.replace(tzinfo=tz)
        start_utc = start_dt.astimezone(UTC)
        end_utc = end_dt.astimezone(UTC)
        return await self._repository.list_range(start_utc, end_utc)

    # ------------------------------------------------------------------
    # Use cases
    # ------------------------------------------------------------------

    async def recent_activities(
        self,
        *,
        days: int,
        sport: str | None = None,
        category: str | None = None,
    ) -> RecentActivitiesResult:
        """Return activities inside the trailing ``days`` window.

        ``sport`` is an exact raw-type repository filter. ``category``
        is a derived filter applied after the date fetch; both filters
        combine with ``AND`` semantics. ``category`` must be one of the
        six approved values or ``ValueError`` is raised before any
        repository call.
        """
        if not (1 <= days <= MAX_DAYS):
            raise ValueError(f"days must be in 1..{MAX_DAYS}, got {days}")
        if category is not None and category not in VALID_CATEGORIES:
            raise ValueError(
                f"category must be one of {sorted(VALID_CATEGORIES)}, got {category!r}"
            )
        today = self._today()
        start = today - timedelta(days=days - 1)
        start_dt = datetime.combine(start, datetime.min.time())
        # Anchor the athlete-local boundary instant in the configured
        # timezone, then convert to UTC so it matches the canonical
        # storage representation used by ``SQLiteRepository``. Without
        # this conversion, lexicographic ISO comparison in SQL could
        # exclude activities whose source timestamp has a different
        # UTC offset (e.g. an athlete-local midnight vs an already-UTC
        # stored ``start_time``).
        if self._tz is not None:
            start_dt = start_dt.replace(tzinfo=self._tz)
        start_dt = start_dt.astimezone(UTC)
        activities = list(await self._repository.list_recent(start_dt, sport=sport))
        if category is not None:
            activities = [a for a in activities if a.category == category]
        return RecentActivitiesResult(
            period_days=days,
            sport=sport,
            category=category,
            activities=list(activities),
        )

    async def activity(self, *, activity_id: int, include_streams: bool) -> ActivityResult:
        activity = await self._repository.get_activity_by_id(activity_id)
        if activity is None:
            raise NotFoundError(f"activity id={activity_id} not found")
        streams: list[ActivityStream] = []
        if include_streams:
            streams = await self._repository.get_streams(activity_id)
        return ActivityResult(activity=activity, streams=list(streams))

    async def daily_wellness(self, *, start: date, end: date) -> WellnessRangeResult:
        if start > end:
            raise ValueError(f"start must be <= end (got {start} > {end})")
        wellness = await self._repository.list_wellness_range(start, end)
        return WellnessRangeResult(start=start, end=end, wellness=list(wellness))

    async def training_summary(self, *, start: date, end: date) -> TrainingSummaryResult:
        if start > end:
            raise ValueError(f"start must be <= end (got {start} > {end})")
        start_dt = datetime.combine(start, datetime.min.time())
        end_dt = datetime.combine(end, datetime.max.time())
        if self._tz is not None:
            start_dt = start_dt.replace(tzinfo=self._tz)
            end_dt = end_dt.replace(tzinfo=self._tz)
        start_dt = start_dt.astimezone(UTC)
        end_dt = end_dt.astimezone(UTC)
        activities = await self._repository.list_range(start_dt, end_dt)
        activities_dicts = [self._activity_to_dict(a) for a in activities]
        volume = calculate_volume(activities_dicts, end_day=end, tz=self._tz)
        return TrainingSummaryResult(start=start, end=end, volume=volume)

    async def recovery_status(self, *, day: date | None = None) -> RecoveryResult:
        if day is None:
            day = self._today()
        cutoff = day - timedelta(days=27)
        wellness = await self._repository.list_wellness_recent(cutoff)
        wellness_dicts = [
            {
                "date": w.date,
                "resting_hr": w.resting_hr,
                "hrv": w.hrv,
                "sleep_duration": w.sleep_duration,
            }
            for w in wellness
        ]
        return calculate_recovery(wellness_dicts, today=day, tz=self._tz)

    async def trail_race_readiness(
        self, *, race_date: date, distance_m: float, elevation_gain_m: float
    ) -> TrailRaceReadinessResult:
        assessment_day = self._today()
        horizon_days = (race_date - assessment_day).days
        if not (RACE_HORIZON_MIN_DAYS <= horizon_days <= RACE_HORIZON_MAX_DAYS):
            raise ValueError(
                f"race_date must be {RACE_HORIZON_MIN_DAYS}..{RACE_HORIZON_MAX_DAYS} "
                f"days ahead of assessment day, got {horizon_days}"
            )
        if distance_m <= 0:
            raise ValueError(f"distance_m must be positive, got {distance_m}")
        if elevation_gain_m < 0:
            raise ValueError(f"elevation_gain_m must be non-negative, got {elevation_gain_m}")
        start_day = assessment_day - timedelta(days=89)
        activities = await self._activity_range(start_day, assessment_day)
        activities_dicts = [self._activity_to_dict(a) for a in activities]
        return calculate_trail_race_readiness(
            activities_dicts,
            race_distance_m=distance_m,
            race_elevation_gain_m=elevation_gain_m,
            assessment_day=assessment_day,
            tz=self._tz,
        )

    async def training_readiness(self, *, day: date | None = None) -> TrainingReadinessResult:
        if day is None:
            day = self._today()
        start_day = day - timedelta(days=27)
        activities = await self._activity_range(start_day, day)
        wellness = await self._repository.list_wellness_recent(start_day)
        wellness_dicts = [
            {
                "date": w.date,
                "resting_hr": w.resting_hr,
                "hrv": w.hrv,
                "sleep_duration": w.sleep_duration,
            }
            for w in wellness
        ]
        recovery = calculate_recovery(wellness_dicts, today=day, tz=self._tz)
        activities_dicts = [self._activity_to_dict(a) for a in activities]
        training_context = calculate_training_context(
            activities_dicts, assessment_day=day, tz=self._tz
        )
        insufficient = bool(recovery.insufficient_data or training_context.missing_data)
        return TrainingReadinessResult(
            recovery=recovery,
            training_context=training_context,
            insufficient_data=insufficient,
        )

    async def assess_session_load(
        self,
        *,
        activity_type: str,
        distance_m: float | None,
        duration_s: int | None,
        elevation_gain_m: float | None,
        planned_week_run_distance_m: float | None,
        day: date | None = None,
    ) -> SessionLoadContextResult:
        if day is None:
            day = self._today()
        if distance_m is None and duration_s is None and elevation_gain_m is None:
            raise ValueError("at least one of distance_m, duration_s, elevation_gain_m must be set")
        if distance_m is not None and distance_m < 0:
            raise ValueError(f"distance_m must be non-negative, got {distance_m}")
        if elevation_gain_m is not None and elevation_gain_m < 0:
            raise ValueError(f"elevation_gain_m must be non-negative, got {elevation_gain_m}")
        if planned_week_run_distance_m is not None and planned_week_run_distance_m < 0:
            raise ValueError(
                f"planned_week_run_distance_m must be non-negative, "
                f"got {planned_week_run_distance_m}"
            )
        if duration_s is not None and duration_s <= 0:
            raise ValueError(f"duration_s must be positive, got {duration_s}")
        start_day = day - timedelta(days=89)
        activities = await self._activity_range(start_day, day)
        activities_dicts = [self._activity_to_dict(a) for a in activities]
        return calculate_session_load_context(
            activities_dicts,
            activity_type=activity_type,
            distance_m=distance_m,
            duration_s=duration_s,
            elevation_gain_m=elevation_gain_m,
            planned_week_run_distance_m=planned_week_run_distance_m,
            assessment_day=day,
            tz=self._tz,
        )

    @staticmethod
    def _activity_to_dict(activity: Activity) -> dict[str, Any]:
        return {
            "start_time": activity.start_time,
            "activity_type": activity.activity_type,
            "distance": activity.distance,
            "duration": activity.duration,
            "elevation_gain": activity.elevation_gain,
            "training_load": activity.training_load,
        }
