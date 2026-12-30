"""MCP-independent read use cases for application consumers.

Category validation draws from ``pacebase.domain.activity_categories``:
``VALID_CATEGORIES`` is a frozenset of ``CATEGORY_ORDER``, so the approved
categories and the error message text are always consistent with the
domain classifier.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta, tzinfo
from typing import Any, Protocol

from pacebase.analytics.history import (
    VALID_GROUP_BY,
    AthleteSummaryResult,
    PeriodTrainingSummaryResult,
    RollingTrainingSummaryResult,
    TrainingHistoryResult,
    calculate_athlete_summary,
    calculate_period_summary,
    calculate_rolling_summaries,
    calculate_training_history,
)
from pacebase.analytics.intraday import intraday_statistics
from pacebase.analytics.recovery import WINDOW_DAYS, RecoveryResult, calculate_recovery
from pacebase.analytics.recovery_quality import (
    RecoveryQualityResult,
    calculate_recovery_quality,
)
from pacebase.analytics.trail_readiness import (
    SessionLoadContextResult,
    TrailRaceReadinessResult,
    TrainingContext,
    calculate_session_load_context,
    calculate_trail_race_readiness,
    calculate_training_context,
)
from pacebase.analytics.volume import VolumeResult, calculate_garmin_summary, calculate_volume
from pacebase.domain.activity_categories import CATEGORY_ORDER
from pacebase.domain.entities import (
    Activity,
    ActivityStream,
    DailyWellness,
    DatasetCoverage,
    DatasetSyncAttempt,
)
from pacebase.domain.errors import NotFoundError
from pacebase.domain.measurements import ACTIVITY_METRICS, WELLNESS_METRICS

MAX_DAYS = 3650
DEFAULT_ROLLING_WINDOWS: tuple[int, ...] = (7, 28)
MAX_ROLLING_WINDOWS = 10
RACE_HORIZON_MIN_DAYS = 1
RACE_HORIZON_MAX_DAYS = 62
OBSERVATION_WINDOW_DAYS = 28

VALID_CATEGORIES: frozenset[str] = frozenset(CATEGORY_ORDER)


class _Reader(Protocol):
    """Protocol that bundles every reader method the QueryService uses."""

    async def list_recent(
        self, since: datetime, sport: str | None = None
    ) -> Sequence[Activity]: ...

    async def list_range(self, start: datetime, end: datetime) -> Sequence[Activity]: ...

    async def get_activity_by_id(self, activity_id: int) -> Activity | None: ...

    async def get_activity_by_source(self, source: str, external_id: str) -> Activity | None: ...

    async def read_details(self, kind: str, start: str, end: str) -> dict[str, dict[str, Any]]: ...

    async def sport_detail(
        self, external_id: str, sport: str | None, offset: int, limit: int
    ) -> dict[str, Any]: ...
    async def sport_vo2max(self, start: date, end: date) -> list[dict[str, Any]]: ...

    async def fit_detail(self, external_id: str, offset: int, limit: int) -> dict[str, Any]: ...
    async def zone_comparison(self, external_id: str, tz: Any) -> dict[str, Any]: ...

    async def get_streams(self, activity_id: int) -> list[ActivityStream]: ...

    async def list_wellness_range(self, start: date, end: date) -> Sequence[DailyWellness]: ...

    async def latest_activity_start_time(self, *, on_or_before: datetime) -> datetime | None: ...

    async def latest_wellness_date(self, *, on_or_before: date) -> date | None: ...

    async def latest_dataset_attempt(
        self, dataset: str, *, request_kind: str | None = None
    ) -> DatasetSyncAttempt | None: ...

    async def latest_clean_dataset_attempt(
        self, dataset: str, *, request_kind: str | None = None
    ) -> DatasetSyncAttempt | None: ...

    async def list_clean_coverage(
        self, dataset: str, *, timezone: tzinfo | None = None
    ) -> Sequence[DatasetCoverage]: ...


@dataclass(frozen=True, kw_only=True)
class RecentActivitiesResult:
    """Recent activities listing with period metadata.

    ``category`` echoes the requested derived category (or ``None`` when
    the caller did not filter by category).
    """

    schema_version: str = "3.0"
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

    schema_version: str = "3.0"
    activity: Activity | None = None
    garmin_detail: dict[str, Any] | None = None
    streams: list[ActivityStream] = field(default_factory=list)


@dataclass(frozen=True, kw_only=True)
class WellnessRangeResult:
    """Daily wellness records within a date range."""

    schema_version: str = "3.0"
    start: date | None = None
    end: date | None = None
    wellness: list[DailyWellness] = field(default_factory=list)


@dataclass(frozen=True, kw_only=True)
class TrainingSummaryResult:
    """Aggregated training metrics over a date range."""

    schema_version: str = "3.0"
    start: date | None = None
    end: date | None = None
    volume: VolumeResult | None = None
    garmin: dict[str, dict[str, dict[str, float | int | None]]] = field(default_factory=dict)


@dataclass(frozen=True, kw_only=True)
class TrainingReadinessResult:
    """Combined recovery status and athlete-local training context.

    Frozen, facts-only wrapper. ``insufficient_data`` is true when
    either recovery reports insufficient data or training context
    reports missing required data.
    """

    schema_version: str = "3.0"
    recovery: RecoveryResult
    training_context: TrainingContext
    insufficient_data: bool


@dataclass(frozen=True, kw_only=True)
class ObservationQuality:
    """As-of observation freshness and missingness for one dataset."""

    dataset: str
    window_days: int = OBSERVATION_WINDOW_DAYS
    observed_record_count: int = 0
    last_observed_date: date | None = None
    age_days: int | None = None
    freshness: str = "unknown"
    missing_field_counts: dict[str, int] = field(default_factory=dict)
    source: str | None = None
    warnings: list[str] = field(default_factory=list)
    covered_days: int | None = None
    observed_days_within_coverage: int | None = None
    gap_days: int | None = None


@dataclass(frozen=True, kw_only=True)
class DatasetOperationalQuality:
    """Current sync metadata for one dataset.

    This is deliberately separate from as-of observations: historical
    queries may show today's operational state without implying that it
    describes the historical assessment date.
    """

    dataset: str
    status: str = "unknown"
    last_attempt: DatasetSyncAttempt | None = None
    last_scheduled_attempt: DatasetSyncAttempt | None = None
    last_clean: DatasetSyncAttempt | None = None
    last_scheduled_clean: DatasetSyncAttempt | None = None
    coverage: list[DatasetCoverage] = field(default_factory=list)
    covered_through: date | None = None


@dataclass(frozen=True, kw_only=True)
class DataQualityResult:
    """Additive data-quality contract with as-of observations and metadata."""

    schema_version: str = "3.0"
    as_of: date | None = None
    timezone: str | None = None
    observations: dict[str, ObservationQuality] = field(default_factory=dict)
    operational: dict[str, DatasetOperationalQuality] = field(default_factory=dict)
    operational_metadata_is_current: bool = True


class QueryService:
    """Read-side application service consumed by MCP and tests."""

    def __init__(
        self,
        *,
        repository: _Reader,
        tz: Any = None,
        source: str = "intervals",
    ) -> None:
        self._source = source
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

    async def _activity_range(
        self, start_day: date, end_day: date, *, tz: Any = None
    ) -> Sequence[Activity]:
        """Return activities between ``start_day`` and ``end_day`` (inclusive).

        Anchors athlete-local day boundaries in the supplied ``tz`` (when given)
        or the configured timezone (or UTC when unset), then converts to UTC so
        the repository comparison uses instants rather than lexicographic ISO
        strings. Sole activity-range logic for the trail-readiness use cases.
        """
        effective_tz = tz if tz is not None else self._tz
        effective_tz = effective_tz if effective_tz is not None else UTC
        start_dt = datetime.combine(start_day, datetime.min.time())
        end_dt = datetime.combine(end_day, datetime.max.time())
        start_dt = start_dt.replace(tzinfo=effective_tz)
        end_dt = end_dt.replace(tzinfo=effective_tz)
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
        detail = None
        if self._source == "garmin" and activity.source == "garmin":
            key = activity.external_id
            detail = (await self._repository.read_details("activity_detail", key, key)).get(key)
        return ActivityResult(activity=activity, streams=list(streams), garmin_detail=detail)

    @property
    def supports_run_execution(self) -> bool:
        return self._source == "garmin"

    async def sport_detail(self, activity_id: int, offset: int, limit: int) -> dict[str, Any]:
        from pacebase.application.garmin_repair import detail_sport

        if not 1 <= limit <= 1000 or not 0 <= offset < 2**63:
            raise ValueError("Invalid sample page")
        activity = await self._repository.get_activity_by_id(activity_id)
        if activity is None or activity.source != "garmin":
            raise NotFoundError("Garmin activity not found")
        sport = detail_sport(activity)
        return {
            "schema_version": "3.0",
            "activity_id": activity_id,
            "sport": sport or activity.category,
            "parent_external_id": activity.parent_external_id,
            **await self._repository.sport_detail(activity.external_id, sport, offset, limit),
        }

    async def sport_vo2max(self, start: date, end: date) -> dict[str, Any]:
        if not 0 <= (end - start).days < 366:
            raise ValueError("Expected 1 to 366 inclusive days")
        return {
            "schema_version": "3.0",
            "unit": "mL/kg/min",
            "measurements": await self._repository.sport_vo2max(start, end),
        }

    async def run_execution(
        self, activity_id: int, offset: int = 0, limit: int = 200
    ) -> dict[str, Any]:
        from pacebase.analytics.workouts import compare_workout

        if not 1 <= limit <= 1000 or not 0 <= offset < 2**63:
            raise ValueError("Expected a nonnegative offset and a limit between 1 and 1000")
        activity = await self._repository.get_activity_by_id(activity_id)
        if (
            not self.supports_run_execution
            or activity is None
            or activity.source != "garmin"
            or activity.category != "running"
        ):
            raise NotFoundError("Recorded run not found")
        key = activity.external_id
        fit = await self._repository.fit_detail(key, offset, limit)
        projection = (await self._repository.read_details("activity_workout", key, key)).get(key)
        return {
            "schema_version": "3.0",
            "activity_id": activity_id,
            "provider_type": activity.provider_type,
            "fit": fit,
            "zones": await self._repository.zone_comparison(key, self._tz or UTC),
            "workout_fetched": projection is not None,
            "execution": compare_workout(projection or {}, fit),
        }

    async def intraday(self, *, start: date, end: date) -> dict[str, Any]:
        if not 0 <= (end - start).days < 7:
            raise ValueError("Intraday requests must cover one to seven days")
        if self._source != "garmin":
            return {}
        rows = await self._repository.read_details(
            "wellness_detail", start.isoformat(), end.isoformat()
        )
        return {
            day: {**data, "statistics": intraday_statistics(data)} for day, data in rows.items()
        }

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
        wellness = await self._repository.list_wellness_range(
            max(start, end - timedelta(days=27)), end
        )
        garmin = calculate_garmin_summary(
            list(activities), list(wellness), end_day=end, tz=self._tz
        )
        return TrainingSummaryResult(start=start, end=end, volume=volume, garmin=garmin)

    @staticmethod
    def _validate_bounded_range(start: date, end: date) -> None:
        if start > end:
            raise ValueError(f"start must be <= end (got {start} > {end})")
        if (end - start).days + 1 > MAX_DAYS:
            raise ValueError(f"date range must be at most {MAX_DAYS} days")

    async def _activity_coverage(self) -> Sequence[DatasetCoverage]:
        return await self._repository.list_clean_coverage("activities", timezone=self._tz)

    async def period_training_summary(
        self, *, start: date, end: date, tz: Any = None
    ) -> PeriodTrainingSummaryResult:
        """Return exact inclusive aggregates for ``[start, end]``.

        Unlike the legacy ``training_summary``, totals cover exactly the
        requested period and never imply a truncated rolling window. ``tz``
        optionally overrides the configured timezone for boundary anchoring.
        """
        self._validate_bounded_range(start, end)
        effective_tz = tz if tz is not None else self._tz
        activities = await self._activity_range(start, end, tz=tz)
        coverage = await self._activity_coverage()
        summary = calculate_period_summary(
            [self._activity_to_dict(a) for a in activities],
            start=start,
            end=end,
            coverage=coverage,
            tz=effective_tz,
        )
        return PeriodTrainingSummaryResult(summary=summary)

    async def period_activities(
        self, *, start: date, end: date, tz: Any = None
    ) -> Sequence[Activity]:
        """Return whole activities in the inclusive athlete-local period.

        Used by deterministic benchmark progress; callers must not treat the
        result as coverage evidence or as a complete real-world record. ``tz``
        optionally overrides the configured timezone for boundary anchoring.
        """
        self._validate_bounded_range(start, end)
        return await self._activity_range(start, end, tz=tz)

    async def get_activity_by_source(self, source: str, external_id: str) -> Activity | None:
        """Return one stored activity by stable provider identity, if present."""
        return await self._repository.get_activity_by_source(source, external_id)

    async def rolling_training_summary(
        self,
        *,
        as_of: date | None = None,
        windows: Sequence[int] | None = None,
    ) -> RollingTrainingSummaryResult:
        """Return complete trailing windows ending at ``as_of``.

        Each window includes exactly ``window`` calendar days, independently
        of any caller-supplied start date. At most 10 distinct windows are
        accepted; duplicate values are rejected.
        """
        if as_of is None:
            as_of = self._today()
        requested_windows = list(windows) if windows is not None else list(DEFAULT_ROLLING_WINDOWS)
        if not requested_windows:
            raise ValueError("windows must contain at least one value")
        if len(requested_windows) > MAX_ROLLING_WINDOWS:
            raise ValueError(f"windows must contain at most {MAX_ROLLING_WINDOWS} values")
        if len(set(requested_windows)) != len(requested_windows):
            raise ValueError("windows must not contain duplicates")
        for window in requested_windows:
            if not (1 <= window <= MAX_DAYS):
                raise ValueError(f"window must be in 1..{MAX_DAYS}, got {window}")
        longest = max(requested_windows)
        start = as_of - timedelta(days=longest - 1)
        self._validate_bounded_range(start, as_of)
        activities = await self._activity_range(start, as_of)
        coverage = await self._activity_coverage()
        periods = calculate_rolling_summaries(
            [self._activity_to_dict(a) for a in activities],
            as_of=as_of,
            windows=requested_windows,
            coverage=coverage,
            tz=self._tz,
        )
        return RollingTrainingSummaryResult(as_of=as_of, windows=periods)

    async def training_history(
        self,
        *,
        start: date,
        end: date,
        group_by: str = "calendar_week",
    ) -> TrainingHistoryResult:
        """Return a Monday/week or calendar-month time series.

        Empty buckets are included. Boundary buckets are marked partial;
        coverage status separates zero provider-recorded activities in
        clean covered source windows from unknown.
        """
        self._validate_bounded_range(start, end)
        if group_by not in VALID_GROUP_BY:
            raise ValueError(f"group_by must be one of {sorted(VALID_GROUP_BY)}, got {group_by!r}")
        activities = await self._activity_range(start, end)
        coverage = await self._activity_coverage()
        periods = calculate_training_history(
            [self._activity_to_dict(a) for a in activities],
            start=start,
            end=end,
            group_by=group_by,
            coverage=coverage,
            tz=self._tz,
        )
        return TrainingHistoryResult(start=start, end=end, group_by=group_by, periods=periods)

    async def athlete_summary(
        self,
        *,
        as_of: date | None = None,
        lookback_days: int = 365,
    ) -> AthleteSummaryResult:
        """Return a compact deterministic history summary for the lookback.

        Weekly statistics use only complete covered calendar weeks. The
        sustained four-week value is the highest *consecutive* four-week
        block, and longest-run windows are only reported when fully covered.
        Recovery quality is reused unchanged.
        """
        if as_of is None:
            as_of = self._today()
        if not (1 <= lookback_days <= MAX_DAYS):
            raise ValueError(f"lookback_days must be in 1..{MAX_DAYS}, got {lookback_days}")
        start = as_of - timedelta(days=lookback_days - 1)
        activities = await self._activity_range(start, as_of)
        coverage = await self._activity_coverage()
        recovery = await self.recovery_quality(day=as_of)
        return calculate_athlete_summary(
            [self._activity_to_dict(a) for a in activities],
            as_of=as_of,
            lookback_days=lookback_days,
            coverage=coverage,
            recovery=recovery,
            tz=self._tz,
        )

    async def recovery_status(self, *, day: date | None = None) -> RecoveryResult:
        if day is None:
            day = self._today()
        cutoff = day - timedelta(days=WINDOW_DAYS - 1)
        wellness = await self._repository.list_wellness_range(cutoff, day)
        wellness_dicts = [
            {
                "date": w.date,
                "resting_hr": w.resting_hr,
                "hrv": w.hrv,
                "hrv_type": w.hrv_type,
                "sleep_duration": w.sleep_duration,
                "metrics": w.metrics,
            }
            for w in wellness
        ]
        return calculate_recovery(wellness_dicts, today=day, tz=self._tz)

    async def recovery_quality(self, *, day: date | None = None) -> RecoveryQualityResult:
        """Return versioned per-metric quality without mixing HRV types."""
        if day is None:
            day = self._today()
        cutoff = day - timedelta(days=WINDOW_DAYS - 1)
        wellness = await self._repository.list_wellness_range(cutoff, day)
        wellness_dicts = [
            {
                "date": w.date,
                "resting_hr": w.resting_hr,
                "hrv": w.hrv,
                "hrv_type": w.hrv_type,
                "sleep_duration": w.sleep_duration,
            }
            for w in wellness
        ]
        hrv_references: Sequence[Any] = ()
        get_profile = getattr(self._repository, "get_athlete_profile", None)
        if get_profile is not None:
            profile = await get_profile()
            if profile is not None:
                hrv_references = profile.hrv_references
        return calculate_recovery_quality(
            wellness_dicts,
            today=day,
            timezone_name=self._timezone_name(),
            hrv_references=hrv_references,
        )

    async def data_quality(self, *, as_of: date | None = None) -> DataQualityResult:
        """Return as-of observation quality plus clearly separate sync metadata."""
        if as_of is None:
            as_of = self._today()

        operational = {
            "wellness": await self._operational_quality("wellness"),
            "activities": await self._operational_quality("activities"),
        }

        window_start = as_of - timedelta(days=OBSERVATION_WINDOW_DAYS - 1)
        wellness_window = list(await self._repository.list_wellness_range(window_start, as_of))
        activities_window = list(await self._activity_range(window_start, as_of))

        latest_wellness = await self._repository.latest_wellness_date(on_or_before=as_of)
        wellness_coverage = operational["wellness"].coverage
        covered_days = self._coverage_day_count(wellness_coverage, as_of)
        observed_days_within_coverage = await self._observed_wellness_days(wellness_coverage, as_of)
        gap_days = (
            covered_days - observed_days_within_coverage
            if covered_days is not None and observed_days_within_coverage is not None
            else None
        )
        wellness_observation = self._wellness_observation_quality(
            wellness_window,
            latest_wellness=latest_wellness,
            as_of=as_of,
            operational=operational["wellness"],
            covered_days=covered_days,
            observed_days_within_coverage=observed_days_within_coverage,
            gap_days=gap_days,
        )

        activity_end = datetime.combine(as_of, datetime.max.time())
        tz = self._tz if self._tz is not None else UTC
        activity_end_utc = activity_end.replace(tzinfo=tz).astimezone(UTC)
        latest_activity = await self._repository.latest_activity_start_time(
            on_or_before=activity_end_utc
        )
        activity_observation = self._activity_observation_quality(
            activities_window,
            latest_activity=latest_activity,
            as_of=as_of,
            operational=operational["activities"],
        )

        return DataQualityResult(
            as_of=as_of,
            timezone=self._timezone_name(),
            observations={
                "wellness": wellness_observation,
                "activities": activity_observation,
            },
            operational=operational,
        )

    async def _operational_quality(self, dataset: str) -> DatasetOperationalQuality:
        last_attempt = await self._repository.latest_dataset_attempt(dataset)
        last_scheduled_attempt = await self._repository.latest_dataset_attempt(
            dataset, request_kind="scheduled"
        )
        last_clean = await self._repository.latest_clean_dataset_attempt(dataset)
        last_scheduled_clean = await self._repository.latest_clean_dataset_attempt(
            dataset, request_kind="scheduled"
        )
        coverage = list(await self._repository.list_clean_coverage(dataset, timezone=self._tz))
        if last_attempt is None:
            status = "unknown"
        else:
            status = last_attempt.outcome or "interrupted"
        covered_through = max((c.end for c in coverage if c.end is not None), default=None)
        return DatasetOperationalQuality(
            dataset=dataset,
            status=status,
            last_attempt=last_attempt,
            last_scheduled_attempt=last_scheduled_attempt,
            last_clean=last_clean,
            last_scheduled_clean=last_scheduled_clean,
            coverage=coverage,
            covered_through=covered_through,
        )

    @staticmethod
    def _coverage_day_count(coverage: list[DatasetCoverage], as_of: date) -> int | None:
        if not coverage:
            return None
        total = 0
        for interval in coverage:
            if interval.start is None or interval.end is None:
                continue
            end = min(interval.end, as_of)
            if interval.start <= end:
                total += (end - interval.start).days + 1
        return total

    async def _observed_wellness_days(
        self, coverage: list[DatasetCoverage], as_of: date
    ) -> int | None:
        if not coverage:
            return None
        starts = [c.start for c in coverage if c.start is not None]
        if not starts:
            return None
        start = min(starts)
        if start > as_of:
            return 0
        wellness = await self._repository.list_wellness_range(start, as_of)
        observed = 0
        for record in wellness:
            if record.date is None:
                continue
            if any(
                interval.start is not None
                and interval.end is not None
                and interval.start <= record.date <= min(interval.end, as_of)
                for interval in coverage
            ):
                observed += 1
        return observed

    def _wellness_observation_quality(
        self,
        wellness: list[DailyWellness],
        *,
        latest_wellness: date | None,
        as_of: date,
        operational: DatasetOperationalQuality,
        covered_days: int | None,
        observed_days_within_coverage: int | None,
        gap_days: int | None,
    ) -> ObservationQuality:
        age_days = (as_of - latest_wellness).days if latest_wellness is not None else None
        fields = (
            "resting_hr",
            "hrv",
            "sleep_duration",
            "sleep_score",
            "stress",
            "weight",
            "vo2max",
        )
        missing = {
            name: sum(1 for record in wellness if getattr(record, name) is None) for name in fields
        }
        missing.update(
            {key: sum(row.metrics.get(key) is None for row in wellness) for key in WELLNESS_METRICS}
        )
        warnings: list[str] = []
        if latest_wellness is None:
            warnings.append("no_wellness_records")
        if operational.last_attempt is None:
            warnings.append("dataset_metadata_unknown")
        elif operational.status == "failed":
            warnings.append("latest_attempt_failed")
        elif operational.status == "partial":
            warnings.append("latest_attempt_partial")
        elif operational.status == "interrupted":
            warnings.append("latest_attempt_interrupted")
        if any(count > 0 for count in missing.values()):
            warnings.append("wellness_fields_missing")
        return ObservationQuality(
            dataset="wellness",
            observed_record_count=len(wellness),
            last_observed_date=latest_wellness,
            age_days=age_days,
            freshness=self._date_freshness(age_days),
            missing_field_counts=missing,
            source=self._source if wellness or latest_wellness is not None else None,
            warnings=warnings,
            covered_days=covered_days,
            observed_days_within_coverage=observed_days_within_coverage,
            gap_days=gap_days,
        )

    def _activity_observation_quality(
        self,
        activities: list[Activity],
        *,
        latest_activity: datetime | None,
        as_of: date,
        operational: DatasetOperationalQuality,
    ) -> ObservationQuality:
        latest_date: date | None = None
        if latest_activity is not None:
            tz = self._tz if self._tz is not None else UTC
            latest_date = latest_activity.astimezone(tz).date()
        age_days = (as_of - latest_date).days if latest_date is not None else None
        fields = ("distance", "duration", "elevation_gain", "average_hr")
        missing = {
            name: sum(1 for activity in activities if getattr(activity, name) is None)
            for name in fields
        }
        missing.update(
            {
                key: sum(row.metrics.get(key) is None for row in activities)
                for key in ACTIVITY_METRICS
            }
        )
        warnings: list[str] = []
        if operational.last_attempt is None:
            warnings.append("dataset_metadata_unknown")
            freshness = "unknown"
        else:
            if operational.status == "failed":
                warnings.append("latest_attempt_failed")
            elif operational.status == "partial":
                warnings.append("latest_attempt_partial")
            elif operational.status == "interrupted":
                warnings.append("latest_attempt_interrupted")
            covers_as_of = any(
                c.start is not None and c.end is not None and c.start <= as_of <= c.end
                for c in operational.coverage
            )
            if covers_as_of:
                freshness = "fresh"
            elif operational.covered_through is not None and operational.covered_through < as_of:
                freshness = self._date_freshness((as_of - operational.covered_through).days)
                warnings.append("coverage_does_not_reach_as_of")
            elif operational.coverage:
                # Known coverage starts after the requested historical day:
                # neither fresh nor proven missing.
                freshness = "unknown"
                warnings.extend(["coverage_starts_after_as_of", "coverage_does_not_reach_as_of"])
            else:
                # Absence of records is not evidence of a rest day without
                # a clean completed request covering the requested day.
                freshness = "unknown"
                warnings.append("no_clean_coverage")
        return ObservationQuality(
            dataset="activities",
            observed_record_count=len(activities),
            last_observed_date=latest_date,
            age_days=age_days,
            freshness=freshness,
            missing_field_counts=missing,
            source=activities[0].source if activities else None,
            warnings=warnings,
        )

    @staticmethod
    def _date_freshness(age_days: int | None) -> str:
        if age_days is None:
            return "missing"
        if age_days <= 0:
            return "fresh"
        if age_days == 1:
            return "delayed"
        return "stale"

    def _timezone_name(self) -> str | None:
        if self._tz is None:
            return None
        key = getattr(self._tz, "key", None)
        return key if isinstance(key, str) else str(self._tz)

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
        recovery = await self.recovery_status(day=day)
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
            "training_load": activity.metrics.get("garmin_training_load"),
        }
