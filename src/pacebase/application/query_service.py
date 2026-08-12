"""MCP-independent read use cases for application consumers."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any, Protocol

from pacebase.analytics.recovery import RecoveryResult, calculate_recovery
from pacebase.analytics.volume import VolumeResult, calculate_volume
from pacebase.domain.entities import (
    Activity,
    ActivityStream,
    DailyWellness,
)
from pacebase.domain.errors import NotFoundError

MAX_DAYS = 3650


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
    """Recent activities listing with period metadata."""

    schema_version: str = "1.0"
    period_days: int = 0
    sport: str | None = None
    activities: list[Activity] = field(default_factory=list)


@dataclass(frozen=True, kw_only=True)
class ActivityResult:
    """Single activity detail with optional streams."""

    schema_version: str = "1.0"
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

    schema_version: str = "1.0"
    start: date | None = None
    end: date | None = None
    volume: VolumeResult | None = None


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

    # ------------------------------------------------------------------
    # Use cases
    # ------------------------------------------------------------------

    async def recent_activities(
        self, *, days: int, sport: str | None = None
    ) -> RecentActivitiesResult:
        if not (1 <= days <= MAX_DAYS):
            raise ValueError(f"days must be in 1..{MAX_DAYS}, got {days}")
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
        activities = activities[:days]
        return RecentActivitiesResult(
            period_days=days,
            sport=sport,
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

    @staticmethod
    def _activity_to_dict(activity: Activity) -> dict[str, Any]:
        return {
            "start_time": activity.start_time,
            "activity_type": activity.activity_type,
            "distance": activity.distance,
            "duration": activity.duration,
        }
