"""Application service for coaching-v2 Phase 3 analytics and progress reporting.

This service is the integration layer between persisted Pacebase evidence and
the standalone deterministic analytics modules. It performs I/O only through
the repository reader protocol, then delegates every calculation to those
modules. It never fabricates steady-effort suitability, zone definitions,
streams, weather/route context, or a calibrated race probability. It also owns
one explicit write: linking a caller-confirmed race result to a goal. That write
never mutates the goal or matches an activity automatically.

The progress-report read composes history, adherence, goal progress, intensity
and benchmark evidence without adding a second calculator; unsupported or
missing sections carry explicit reasons instead of fabricated values.

Units follow the domain entities and the analytics modules: metres, seconds,
seconds per kilometre, metres per second, beats per minute, and athlete-local
calendar dates in the configured timezone.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from typing import Any, Final, Protocol, cast

from pacebase.analytics.coaching_context import MAX_ACTIVE_GOALS
from pacebase.analytics.fitness_trends import (
    MIN_COHORT_SAMPLE,
    FitnessTrendFilters,
    FitnessTrendsResult,
    PersonalBestsResult,
    activity_is_in_fitness_trend_scope,
    calculate_fitness_trends,
    calculate_personal_bests,
)
from pacebase.analytics.intensity_distribution_v2 import (
    IntensityDistribution,
    ZoneTime,
    calculate_activity_intensity_distribution,
)
from pacebase.analytics.plan_adherence import MAX_ADHERENCE_WINDOW_DAYS
from pacebase.analytics.progress_report_v2 import (
    REASON_ADHERENCE_NO_ACTIVE_PLAN,
    REASON_ADHERENCE_SERVICE_UNAVAILABLE,
    REASON_ADHERENCE_TIMEZONE_REQUIRED,
    REASON_ADHERENCE_UNAVAILABLE,
    REASON_ADHERENCE_WINDOW_EXCEEDS_LIMIT,
    REASON_CURRENT_NOT_OBSERVED,
    REASON_NO_ACTIVE_GOALS,
    ProgressReport,
    build_progress_report,
)
from pacebase.analytics.race_preparation_evidence_v2 import (
    PREPARATION_HISTORY_HORIZON_DAYS,
    SUPPORTED_RACE_TERRAINS,
    RacePreparationEvidence,
    calculate_race_preparation_evidence,
)
from pacebase.analytics.race_route_analysis import (
    DerivedRouteMetrics,
    InvalidRouteGeometryError,
    OfficialCourseMetrics,
    RouteAnalysisResult,
    RouteGeometry,
    analyze_route,
)
from pacebase.analytics.workout_analysis import (
    COMPARABLE_CANDIDATE_LIMIT,
    COMPARABLE_LOOKBACK_DAYS,
    REASON_DECOUPLING_ACTIVITY_ROUTE_EVIDENCE_UNAVAILABLE,
    STEADY_EVIDENCE_METHOD,
    ComparableActivities,
    SteadyStateSuitability,
    WorkoutAnalysis,
    analyze_workout,
    calculate_comparable_activities,
    compare_planned_vs_actual,
    evaluate_steady_state_evidence,
    linked_workout_info,
)
from pacebase.domain.activity_categories import CATEGORY_ORDER, is_running_activity_type
from pacebase.domain.entities import (
    Activity,
    ActivityStream,
    AthleteProfile,
    DatasetCoverage,
    Goal,
    PlannedWorkout,
    RaceResult,
    TrainingPlan,
    apply_race_result_patch,
)
from pacebase.domain.errors import GpxTooLargeError, NotFoundError
from pacebase.domain.plan_revisions import plan_from_snapshot

MAX_DAYS = 3650
# Steady-state evidence requires a stream read per activity. Bound that work
# hard, and allocate it fairly across the earlier/later comparison windows so a
# newest-first repository order cannot starve one half. Unused earlier/later
# budget is not transferred, and every skipped activity stays unverified with
# an explicit count and warning.
STEADY_EVIDENCE_MAX_READS_PER_WINDOW = 150
STEADY_EVIDENCE_WARNING_BUDGET = "steady_evidence_read_budget_exhausted"
STEADY_EVIDENCE_WARNING_SAMPLED_SUBSET = "steady_evidence_sampled_subset"
STEADY_EVIDENCE_WARNING_UNAVAILABLE = "steady_evidence_not_evaluated_for_some_activities"
VALID_GROUP_BY: frozenset[str] = frozenset(
    {"none", "calendar_day", "calendar_week", "calendar_month"}
)
INTENSITY_SCHEMA_VERSION = "1.0"
INTENSITY_METHOD = "time_weighted_stream_zone_aggregation_v1"
# Stream reads are the expensive part of an intensity report. Bound them hard
# and deterministically so a long range cannot issue unbounded queries; every
# activity beyond the bound is excluded with an explicit count and reason.
INTENSITY_MAX_STREAM_READS = 500
REASON_INTENSITY_STREAM_READ_BUDGET = "intensity_stream_read_budget_exhausted"
REASON_INTENSITY_STREAM_NOT_READ = "stream_read_budget_excluded"
INTENSITY_STREAM_SELECTION_BASIS = "evenly_spaced_running_activities"
REASON_ACTIVE_GOALS_TRUNCATED = "active_goals_truncated"
REASON_GOAL_HISTORY_EXCEEDS_LOOKBACK = "goal_history_exceeds_lookback"
REASON_REPORT_PERIOD_NOT_YET_OBSERVED = "report_period_not_yet_observed"
REASON_REQUESTED_RANGE_NOT_YET_OBSERVED = "requested_range_not_yet_observed"
REASON_FUTURE_DATED_EVIDENCE_EXCLUDED = "future_dated_evidence_excluded"
RACE_COURSE_SCHEMA_VERSION = "1.0"
RACE_RETROSPECTIVE_SCHEMA_VERSION = "1.0"
RACE_RETROSPECTIVE_METHOD = "race_retrospective_v1"


def race_result_fingerprint(
    *,
    goal_id: int,
    completion_status: str,
    elapsed_time_s: int | None,
    official_result: str | None,
    notes: str | None,
    source: str,
    recorded_at: datetime | None,
    is_primary: bool,
) -> str:
    """Canonical fingerprint for a reported-only creation retry."""
    payload: dict[str, Any] = {
        "goal_id": goal_id,
        "completion_status": completion_status,
        "elapsed_time_s": elapsed_time_s,
        "official_result": official_result,
        "notes": notes,
        "source": source,
        # Normalize to UTC so the same instant written with a different offset
        # is recognized as an identical retry instead of a conflicting request.
        "recorded_at": (
            recorded_at.astimezone(UTC).isoformat() if recorded_at is not None else None
        ),
        "is_primary": is_primary,
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# Effective goal measurement attribution for the race-course read. The stored
# `distance_source`/`ascent_source` describe where the effective value came
# from; the attribution additionally distinguishes a value that the *current*
# GPX can explain from one retained from an earlier route (legacy-compatible
# replacement/clear behavior) and from a current GPX that cannot be parsed.
ATTRIBUTION_OFFICIAL: Final = "official"
ATTRIBUTION_CURRENT_GPX: Final = "current_gpx"
ATTRIBUTION_RETAINED_GPX_HISTORY: Final = "retained_gpx_history"
ATTRIBUTION_GPX_UNVERIFIABLE: Final = "gpx_unverifiable"
ATTRIBUTION_LEGACY_UNKNOWN: Final = "legacy_unknown"
ATTRIBUTION_NOT_RECORDED: Final = "not_recorded"
OFFICIAL_COURSE_SOURCE: Final = "goal_official_distance_ascent_fields"

# Decoupling is opt-in only. The caller supplies an explicit suitability
# object whose shape is validated here; it is an attestation, not evidence
# Pacebase can verify from stored activity data.
DECOUPLING_SUITABILITY_KEYS: Final = frozenset(
    {"source", "steady_effort", "homogeneous_terrain", "no_intervals"}
)
MAX_DECOUPLING_SOURCE_CHARS: Final = 200

INTENSITY_LIMITATIONS: tuple[str, ...] = (
    (
        "Time in zones is not a session classification and is never inferred from "
        "average heart rate or average pace."
    ),
    (
        "Streams are retained only for running activities; other sports usually "
        "have no time-based distribution."
    ),
    (
        "Zone definitions are effective-dated; changing definitions within one group "
        "are reported as separate distributions instead of being merged."
    ),
    ("Unobserved and unclassified time stays visible and is never assigned to a zone."),
    ("Median sample interval is per-activity and is not aggregated across activities."),
    (
        "Stream reads are bounded per report; activities beyond the bound are excluded "
        "with an explicit count and reason rather than silently included."
    ),
)


def _evenly_spaced_indices(total: int, limit: int) -> list[int]:
    """Return up to ``limit`` deterministic indices spread across ``total`` items.

    Used by bounded stream-read budgets so selection does not favour the oldest
    or newest rows. A single allowed read chooses the middle item.
    """
    if total <= 0 or limit <= 0:
        return []
    if total <= limit:
        return list(range(total))
    if limit == 1:
        return [total // 2]
    return sorted({round(index * (total - 1) / (limit - 1)) for index in range(limit)})


def _accepts_tz_kwarg(method: Any) -> bool:
    """Return whether ``method`` can take an optional ``tz`` keyword.

    Older adherence readers keep working; they simply cannot align their
    boundaries with the caller's timezone.
    """
    try:
        parameters = inspect.signature(method).parameters
    except TypeError, ValueError:
        # Uninspectable callables are treated conservatively: never pass a
        # keyword their signature cannot be shown to accept.
        return False
    return "tz" in parameters or any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in parameters.values()
    )


class _PerformanceReader(Protocol):
    """Repository readers required by the performance read service."""

    async def get_activity_by_id(self, activity_id: int) -> Activity | None: ...

    async def get_activity_by_source(self, source: str, external_id: str) -> Activity | None: ...

    async def get_streams(self, activity_id: int) -> list[ActivityStream]: ...

    async def list_range(self, start: datetime, end: datetime) -> Sequence[Activity]: ...

    async def list_range_bounded(
        self, start: datetime, end: datetime, *, limit: int
    ) -> tuple[Sequence[Activity], bool]: ...

    async def find_workout_for_activity(
        self, activity_source: str, external_activity_id: str
    ) -> PlannedWorkout | None: ...

    async def list_activity_feedback(
        self,
        *,
        activity_source: str | None = None,
        external_activity_id: str | None = None,
        planned_workout_id: int | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> Sequence[Any]: ...

    async def list_clean_coverage(
        self, dataset: str, *, timezone: tzinfo | None = None
    ) -> Sequence[DatasetCoverage]: ...

    async def list_goals(
        self,
        *,
        status: str | None = None,
        goal_type: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> Sequence[Goal]: ...

    async def get_active_plan(self) -> TrainingPlan | None: ...

    async def get_athlete_profile(self) -> AthleteProfile | None: ...

    async def get_goal(self, goal_id: int) -> Goal | None: ...

    async def save_race_result(self, result: RaceResult) -> RaceResult: ...

    async def apply_race_result_patch(
        self,
        *,
        goal_id: int,
        result_id: int | None = None,
        activity_source: str | None = None,
        external_activity_id: str | None = None,
        apply: Any,
        idempotency_key: str | None = None,
        request_fingerprint: str | None = None,
    ) -> RaceResult: ...

    async def list_race_results(
        self, goal_id: int, *, include_invalidated: bool = False
    ) -> list[RaceResult]: ...

    async def list_race_results_in_range(
        self, *, start: date, end: date
    ) -> Sequence[tuple[Goal, RaceResult]]: ...

    async def list_plans_for_goal(self, goal_id: int) -> list[TrainingPlan]: ...

    async def list_plan_revisions(
        self,
        plan_id: int,
        *,
        limit: int = 50,
        offset: int = 0,
    ) -> list[Any]: ...

    async def get_plan_revision(self, plan_id: int, revision: int) -> Any: ...


class _PlanAdherenceLike(Protocol):
    """Historical plan-adherence read used by the retrospective.

    ``get_plan_adherence`` accepts an explicit ``tz`` override. The performance
    service passes its own athlete timezone so adherence day boundaries match
    the rest of the read instead of silently depending on the reader's default.
    """

    async def get_plan_adherence(
        self,
        plan_id: int,
        *,
        start: date,
        end: date,
        revision: int | None = None,
        as_of: date | None = None,
        tz: Any | None = None,
    ) -> Any: ...


class _ActivityFeedbackLike(Protocol):
    """Local activity-feedback read used by the retrospective."""

    async def list_activity_feedback(
        self,
        *,
        activity_source: str | None = None,
        external_activity_id: str | None = None,
        planned_workout_id: int | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> Any: ...


class _GpxSegmentParser(Protocol):
    """Parser capability required for race-course geometry."""

    def parse_geometry(self, raw_xml: str) -> RouteGeometry: ...


@dataclass(frozen=True, kw_only=True)
class IntensityDistributionGroup:
    """One calendar bucket with aggregated distributions."""

    start_date: date
    end_date: date
    activity_count: int
    stream_budget_excluded_activity_count: int = 0
    distributions: tuple[IntensityDistribution, ...] = ()


@dataclass(frozen=True, kw_only=True)
class IntensityDistributionReport:
    """Aggregated time-in-zone report with explicit provenance and gaps.

    ``groups`` contain only buckets with at least one considered activity.
    A group can contain multiple ``distributions`` when sport, metric or the
    effective zone family changes within the bucket; those are never merged.
    ``stream_read_count``/``stream_budget_excluded_activity_count`` describe the
    bounded, evenly spaced running-activity stream selection; every considered
    activity still contributes its window duration and missingness.
    """

    schema_version: str = INTENSITY_SCHEMA_VERSION
    method: str = INTENSITY_METHOD
    start: date | None = None
    end: date | None = None
    observed_start: date | None = None
    observed_end: date | None = None
    sport: str | None = None
    group_by: str = "calendar_week"
    zone_method: str | None = None
    timezone: str | None = None
    groups: tuple[IntensityDistributionGroup, ...] = ()
    activity_count: int = 0
    excluded_activity_count: int = 0
    future_activity_excluded_count: int = 0
    stream_read_count: int = 0
    stream_budget_excluded_activity_count: int = 0
    stream_selection_basis: str = INTENSITY_STREAM_SELECTION_BASIS
    missing_data: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    limitations: tuple[str, ...] = INTENSITY_LIMITATIONS


@dataclass(frozen=True, kw_only=True)
class StoredCourseComparison:
    """Stored goal measurement versus derived GPX value.

    Stored goal values are not labeled official because Pacebase does not
    persist whether they came from the event or a GPX override.
    """

    metric: str
    stored_value: float
    derived_value: float | None
    difference: float | None
    percent_difference: float | None


@dataclass(frozen=True, kw_only=True)
class RaceCourseAnalysisResult:
    """Bounded race-course analysis plus explicit goal and GPX provenance.

    ``course`` is ``None`` when the goal has no usable stored GPX route.
    ``stored_distance_m``/``stored_ascent_m`` are the legacy *effective* goal
    measurements and keep ``stored_measurement_provenance='unknown_not_official'``
    for compatibility. ``official_distance_m``/``official_ascent_m`` echo the
    separately persisted caller-supplied official values whenever non-null;
    the embedded course keeps them separate from derived geometry.
    ``stored_*_source`` echoes the persisted effective-value source and
    ``stored_*_attribution`` says whether the current GPX can explain it,
    whether it is retained from an earlier GPX, or whether it is unverifiable.
    """

    schema_version: str = RACE_COURSE_SCHEMA_VERSION
    goal_id: int = 0
    event: str = ""
    goal_type: str = "race"
    target_date: date | None = None
    priority: str | None = None
    terrain: str | None = None
    category: str | None = None
    stored_distance_m: float | None = None
    stored_ascent_m: float | None = None
    stored_measurement_provenance: str = "unknown_not_official"
    official_distance_m: float | None = None
    official_ascent_m: float | None = None
    official_measurement_provenance: str = "not_recorded"
    stored_distance_source: str | None = None
    stored_ascent_source: str | None = None
    stored_distance_attribution: str = ATTRIBUTION_NOT_RECORDED
    stored_ascent_attribution: str = ATTRIBUTION_NOT_RECORDED
    gpx_provenance: str | None = None
    geometry_provenance: str | None = None
    course: RouteAnalysisResult | None = None
    stored_vs_derived: tuple[StoredCourseComparison, ...] = ()
    segments_included: bool = False
    missing_data: tuple[str, ...] = ()
    limitations: tuple[str, ...] = ()


@dataclass(frozen=True, kw_only=True)
class RaceResultActivity:
    """Recorded activity resolved from an explicit race-result link."""

    activity_source: str
    external_activity_id: str
    activity_id: int | None = None
    activity_type: str | None = None
    start_time: datetime | None = None
    distance_m: float | None = None
    duration_s: int | None = None
    elevation_gain_m: float | None = None


@dataclass(frozen=True, kw_only=True)
class PlanAdherenceSummary:
    """Bounded historical adherence evidence for one linked preparation plan."""

    plan_id: int
    title: str
    window_start: date
    window_end: date
    as_of: date
    current_revision: int | None = None
    totals: dict[str, Any] = field(default_factory=dict)
    coverage: dict[str, Any] = field(default_factory=dict)
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True, kw_only=True)
class RaceRetrospective:
    """Goal, actual result, as-of preparation and linked feedback evidence.

    Expected goal values and actual results stay separate. The selected result
    is only populated when exactly one result is explicit or one result is
    marked primary; multiple unmarked recordings remain unselected. No goal is
    completed automatically and no success probability is produced.
    """

    schema_version: str = RACE_RETROSPECTIVE_SCHEMA_VERSION
    method: str = RACE_RETROSPECTIVE_METHOD
    goal_id: int = 0
    event: str = ""
    goal_type: str = "race"
    goal_status: str = "active"
    race_date: date | None = None
    priority: str | None = None
    terrain: str | None = None
    category: str | None = None
    target_time_s: int | None = None
    expected_distance_m: float | None = None
    expected_ascent_m: float | None = None
    course: RaceCourseAnalysisResult | None = None
    results: tuple[RaceResult, ...] = ()
    selected_result: RaceResult | None = None
    selected_result_reason: str | None = None
    result_activities: tuple[RaceResultActivity, ...] = ()
    preparation_as_of_date: date | None = None
    plan_history_cutoff: datetime | None = None
    preparation: RacePreparationEvidence | None = None
    plan_adherence: tuple[PlanAdherenceSummary, ...] = ()
    feedback: tuple[Any, ...] = ()
    missing_data: tuple[str, ...] = ()
    limitations: tuple[str, ...] = ()


@dataclass
class _ZoneAggregate:
    template: IntensityDistribution
    known_seconds: float = 0.0
    unclassified_seconds: float = 0.0
    invalid_seconds: float = 0.0
    unobserved_seconds: float = 0.0
    observed_seconds: float = 0.0
    total_seconds: float = 0.0
    sample_count: int = 0
    seconds_by_band: list[float] = field(default_factory=list)
    missing_data: set[str] = field(default_factory=set)
    budget_excluded: bool = False


class PerformanceService:
    """Read service for workout, intensity, trend, benchmark and course analytics."""

    def __init__(
        self,
        *,
        repository: _PerformanceReader,
        gpx_parser: _GpxSegmentParser,
        tz: Any = None,
        plan_adherence_service: _PlanAdherenceLike | None = None,
        activity_feedback_service: _ActivityFeedbackLike | None = None,
    ) -> None:
        self._repository = repository
        self._gpx_parser = gpx_parser
        self._tz = tz
        self._plan_adherence_service = plan_adherence_service
        self._activity_feedback_service = activity_feedback_service

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _now(self) -> datetime:
        return (
            datetime.now(tz=UTC).astimezone(self._tz)
            if self._tz is not None
            else datetime.now(tz=UTC)
        )

    def _today(self) -> date:
        return self._now().date()

    def _local_date(self, value: datetime) -> date:
        # Persisted activities are normalized to UTC by the repository, so with
        # no configured timezone the source history contract effectively uses
        # UTC dates. Keep the service fetch and bucketing on that same UTC
        # convention instead of assuming an original provider offset survived.
        tz = self._tz if self._tz is not None else UTC
        return value.astimezone(tz).date()

    def _timezone_name(self) -> str | None:
        if self._tz is None:
            return None
        key = getattr(self._tz, "key", None)
        return key if isinstance(key, str) else str(self._tz)

    def _local_day_start(self, day: date) -> datetime:
        """Return local midnight at the start of ``day``."""
        tz = self._tz if self._tz is not None else UTC
        return datetime.combine(day, time.min, tzinfo=tz)

    def _date_bounds(self, start: date, end: date) -> tuple[datetime, datetime]:
        # Persisted timestamps are UTC-normalized, so a missing configured
        # timezone means UTC day boundaries in both the fetch and the pure
        # history aggregation. Do not widen the window: analytics that trust
        # the loaded range (for example the ``none`` intensity bucket) would
        # otherwise include out-of-range rows.
        tz = self._tz if self._tz is not None else UTC
        start_dt = datetime.combine(start, time.min, tzinfo=tz).astimezone(UTC)
        end_dt = datetime.combine(end, time.max, tzinfo=tz).astimezone(UTC)
        return start_dt, end_dt

    def _validate_range(self, start: date, end: date) -> None:
        if start > end:
            raise ValueError(f"start must be <= end (got {start} > {end})")
        if (end - start).days + 1 > MAX_DAYS:
            raise ValueError(f"date range must be at most {MAX_DAYS} days")

    async def _activities(self, start: date, end: date) -> Sequence[Activity]:
        start_dt, end_dt = self._date_bounds(start, end)
        return await self._repository.list_range(start_dt, end_dt)

    @staticmethod
    def _clip_coverage(
        coverage: Sequence[DatasetCoverage], cutoff: date
    ) -> tuple[list[DatasetCoverage], bool]:
        """Clip clean coverage so future days can never look observed."""
        clipped: list[DatasetCoverage] = []
        trimmed = False
        for interval in coverage:
            if interval.start is None or interval.end is None:
                continue
            if interval.start > cutoff:
                trimmed = True
                continue
            end = interval.end
            if end > cutoff:
                end = cutoff
                trimmed = True
            clipped.append(DatasetCoverage(dataset=interval.dataset, start=interval.start, end=end))
        return clipped, trimmed

    def _is_observable_activity(self, activity: Activity, cutoff: date) -> bool:
        start_time = activity.start_time
        if not isinstance(start_time, datetime) or start_time.tzinfo is None:
            # Preserve the history contract's own validation for missing or
            # naive start times; only filter well-formed timestamps.
            return True
        return self._local_date(start_time) <= cutoff

    def _is_future_activity(self, activity: Activity, today: date) -> bool:
        """Return ``True`` only for a well-formed activity dated after today.

        A missing or naive timestamp is not evidence of future-dated data; the
        history contract reports it separately.
        """
        start_time = activity.start_time
        if not isinstance(start_time, datetime) or start_time.tzinfo is None:
            return False
        return self._local_date(start_time) > today

    @staticmethod
    def _activity_summary(activity: Activity) -> dict[str, Any]:
        return {
            "id": activity.id,
            "source": activity.source,
            "external_id": activity.external_id,
            "activity_type": activity.activity_type,
            "start_time": activity.start_time,
            "distance": activity.distance,
            "duration": activity.duration,
            "elevation_gain": activity.elevation_gain,
            "average_hr": activity.average_hr,
            "average_pace": activity.average_pace,
            "average_speed": activity.average_speed,
            "training_load": activity.metrics.get("garmin_training_load"),
        }

    @staticmethod
    def _stored_comparisons(
        *,
        stored_distance_m: float | None,
        stored_ascent_m: float | None,
        derived: DerivedRouteMetrics,
    ) -> tuple[StoredCourseComparison, ...]:
        """Compare stored goal values with derived geometry without official claims."""
        comparisons: list[StoredCourseComparison] = []
        for metric, stored_value, derived_value in (
            ("distance_m", stored_distance_m, derived.distance_m),
            ("ascent_m", stored_ascent_m, derived.elevation_gain_m),
        ):
            if stored_value is None:
                continue
            if derived_value is None:
                comparisons.append(
                    StoredCourseComparison(
                        metric=metric,
                        stored_value=stored_value,
                        derived_value=None,
                        difference=None,
                        percent_difference=None,
                    )
                )
                continue
            difference = derived_value - stored_value
            percent: float | None = None
            if stored_value != 0.0:
                candidate = (difference / stored_value) * 100.0
                if math.isfinite(candidate):
                    percent = candidate
            comparisons.append(
                StoredCourseComparison(
                    metric=metric,
                    stored_value=stored_value,
                    derived_value=derived_value,
                    difference=difference,
                    percent_difference=percent,
                )
            )
        return tuple(comparisons)

    @staticmethod
    def _official_metrics(goal: Goal) -> OfficialCourseMetrics | None:
        """Return caller-supplied official measurements, never inferred ones."""
        if goal.official_distance_m is None and goal.official_ascent_m is None:
            return None
        return OfficialCourseMetrics(
            distance_m=goal.official_distance_m,
            ascent_m=goal.official_ascent_m,
            source=OFFICIAL_COURSE_SOURCE,
        )

    @staticmethod
    def _effective_distance_attribution(
        *,
        source: str | None,
        value: float | None,
        gpx_present: bool,
        course: RouteAnalysisResult | None,
    ) -> str:
        if value is None or source is None:
            return ATTRIBUTION_NOT_RECORDED
        if source == "official":
            return ATTRIBUTION_OFFICIAL
        if source == "legacy_unknown":
            return ATTRIBUTION_LEGACY_UNKNOWN
        if source != "gpx":
            return ATTRIBUTION_NOT_RECORDED
        if not gpx_present:
            return ATTRIBUTION_RETAINED_GPX_HISTORY
        if course is None:
            # The current stored XML cannot be parsed, so it cannot explain
            # the effective value either way.
            return ATTRIBUTION_GPX_UNVERIFIABLE
        if course.derived.distance_m <= 0.0 and value > 0.0:
            # Typed updates ignore a zero-length parsed distance and keep the
            # previous effective value.
            return ATTRIBUTION_RETAINED_GPX_HISTORY
        return ATTRIBUTION_CURRENT_GPX

    @staticmethod
    def _effective_ascent_attribution(
        *,
        source: str | None,
        value: float | None,
        gpx_present: bool,
        course: RouteAnalysisResult | None,
    ) -> str:
        if value is None or source is None:
            return ATTRIBUTION_NOT_RECORDED
        if source == "official":
            return ATTRIBUTION_OFFICIAL
        if source == "legacy_unknown":
            return ATTRIBUTION_LEGACY_UNKNOWN
        if source != "gpx":
            return ATTRIBUTION_NOT_RECORDED
        if not gpx_present:
            return ATTRIBUTION_RETAINED_GPX_HISTORY
        if course is None:
            return ATTRIBUTION_GPX_UNVERIFIABLE
        if course.derived.elevation_gain_m is None:
            # Compatibility: replacing or clearing an elevation-less GPX keeps
            # an earlier effective ascent. It is not a claim about this route.
            return ATTRIBUTION_RETAINED_GPX_HISTORY
        return ATTRIBUTION_CURRENT_GPX

    @staticmethod
    def _validated_decoupling_suitability(
        value: Mapping[str, object] | None,
    ) -> SteadyStateSuitability | None:
        """Validate the explicit decoupling opt-in object.

        ``None`` means the caller did not opt in. When supplied, the object
        must carry exactly the documented keys, a non-empty bounded source and
        all three confirmations set to boolean ``True``. The source is a
        caller attestation; Pacebase does not verify it from stored data.
        """
        if value is None:
            return None
        if not isinstance(value, Mapping):
            raise TypeError("decoupling_suitability must be an object or null")
        keys = set(value)
        if keys != DECOUPLING_SUITABILITY_KEYS:
            raise ValueError(
                f"decoupling_suitability must contain exactly {sorted(DECOUPLING_SUITABILITY_KEYS)}"
            )
        source = value.get("source")
        if not isinstance(source, str) or not source.strip():
            raise ValueError("decoupling_suitability.source must be a non-empty string")
        source = source.strip()
        if len(source) > MAX_DECOUPLING_SOURCE_CHARS:
            raise ValueError(
                "decoupling_suitability.source must be at most "
                f"{MAX_DECOUPLING_SOURCE_CHARS} characters"
            )
        for name in ("steady_effort", "homogeneous_terrain", "no_intervals"):
            if value.get(name) is not True:
                raise ValueError(
                    f"decoupling_suitability.{name} must be boolean true; "
                    "do not opt in without concrete evidence"
                )
        return SteadyStateSuitability(
            source=source,
            steady_effort=True,
            homogeneous_terrain=True,
            no_intervals=True,
        )

    # ------------------------------------------------------------------
    # Workout analysis
    # ------------------------------------------------------------------

    async def activity_analysis(
        self,
        *,
        activity_id: int,
        include_segments: bool = False,
        decoupling_suitability: Mapping[str, object] | None = None,
    ) -> WorkoutAnalysis:
        """Analyse one stored activity, its retained streams and linked context.

        Time in zones is computed only from persisted streams and effective
        athlete zones with sufficient coverage. Comparable historical
        activities use a bounded lookback and descriptive criteria. The linked
        planned workout, planned-versus-actual values and local feedback are
        read from stored evidence only; nothing is matched by date or distance
        and no session is labelled successful.

        Aerobic decoupling is opt-in. With no ``decoupling_suitability`` the
        result keeps ``decoupling: null``. A supplied suitability object is
        validated for shape, a bounded non-empty source and three explicit
        confirmations; it is a caller attestation, not terrain evidence
        Pacebase derives. No goal GPX is consulted, so an unrelated stored
        course can never make a run look flat or on-course. Even with the
        opt-in, the documented stream variability and duration gates still
        apply.
        """
        suitability = self._validated_decoupling_suitability(decoupling_suitability)
        activity = await self._repository.get_activity_by_id(activity_id)
        if activity is None:
            raise NotFoundError(f"activity id={activity_id} not found")
        streams = await self._repository.get_streams(activity_id)
        profile = await self._repository.get_athlete_profile()
        zones = profile.zones if profile is not None else []
        local_date: date | None = None
        if isinstance(activity.start_time, datetime) and activity.start_time.tzinfo is not None:
            local_date = self._local_date(activity.start_time)
        comparables = await self._comparable_activities(activity)
        analysis = analyze_workout(
            activity,
            streams,
            include_segments=include_segments,
            steady_state_suitability=suitability,
            zones=zones,
            local_date=local_date,
            comparables=comparables,
        )
        if (
            suitability is None
            and is_running_activity_type(activity.activity_type)
            and {"hr", "pace"} <= {stream.type for stream in streams}
        ):
            analysis = replace(
                analysis,
                eligibility=replace(
                    analysis.eligibility,
                    reasons=tuple(
                        dict.fromkeys(
                            (
                                *analysis.eligibility.reasons,
                                REASON_DECOUPLING_ACTIVITY_ROUTE_EVIDENCE_UNAVAILABLE,
                            )
                        )
                    ),
                ),
            )
        workout, workout_status = await self._linked_workout(activity)
        planned_vs_actual = (
            compare_planned_vs_actual(workout, analysis.summary) if workout is not None else None
        )
        feedback, feedback_status = await self._activity_feedback(activity)
        return replace(
            analysis,
            linked_workout=linked_workout_info(workout) if workout is not None else None,
            linked_workout_status=workout_status,
            planned_vs_actual=planned_vs_actual,
            feedback=feedback,
            feedback_status=feedback_status,
        )

    async def _comparable_activities(self, activity: Activity) -> ComparableActivities:
        """Load a bounded, same-sport historical candidate window."""
        start_time = activity.start_time
        if not isinstance(start_time, datetime) or start_time.tzinfo is None:
            return calculate_comparable_activities(activity, [])
        window_start = start_time - timedelta(days=COMPARABLE_LOOKBACK_DAYS)
        candidates, truncated = await self._repository.list_range_bounded(
            window_start,
            start_time,
            limit=COMPARABLE_CANDIDATE_LIMIT,
        )
        return calculate_comparable_activities(
            activity,
            candidates,
            candidate_window_truncated=truncated,
        )

    async def _linked_workout(self, activity: Activity) -> tuple[PlannedWorkout | None, str]:
        """Return the explicitly linked planned workout, if one exists."""
        lookup = getattr(self._repository, "find_workout_for_activity", None)
        if lookup is None:
            return None, "lookup_unavailable"
        workout = await lookup(activity.source, activity.external_id)
        if workout is None:
            return None, "not_linked"
        return workout, "linked"

    async def _activity_feedback(self, activity: Activity) -> tuple[tuple[object, ...], str]:
        """Return local feedback for the stable activity identity, bounded."""
        lookup: Any = None
        if self._activity_feedback_service is not None:
            lookup = self._activity_feedback_service.list_activity_feedback
        else:
            lookup = getattr(self._repository, "list_activity_feedback", None)
        if lookup is None:
            return (), "lookup_unavailable"
        views = await lookup(
            activity_source=activity.source,
            external_activity_id=activity.external_id,
            limit=50,
        )
        records = tuple(views)
        return records, "recorded" if records else "not_recorded"

    # ------------------------------------------------------------------
    # Intensity distribution
    # ------------------------------------------------------------------

    async def intensity_distribution(
        self,
        *,
        start: date,
        end: date,
        sport: str | None = None,
        group_by: str = "calendar_week",
        method: str | None = None,
    ) -> IntensityDistributionReport:
        """Aggregate time-weighted stream distributions over stored activities.

        ``sport`` accepts a domain category or an exact raw provider type.
        ``method`` selects a compatible zone-method family; when omitted the
        analytics selector uses the latest compatible effective family.
        Observation stops at the athlete-local current day: future-dated
        activities are counted and excluded, and requested/observed bounds are
        both returned. A wholly future request safely returns an empty report.
        """
        self._validate_range(start, end)
        if group_by not in VALID_GROUP_BY:
            raise ValueError(f"group_by must be one of {sorted(VALID_GROUP_BY)}, got {group_by!r}")
        if sport is not None and (not isinstance(sport, str) or not sport.strip()):
            raise ValueError("sport must be a non-empty string or null")
        if method is not None and (not isinstance(method, str) or not method.strip()):
            raise ValueError("method must be a non-empty string or null")

        activities = list(await self._activities(start, end))
        filtered = [activity for activity in activities if self._matches_sport(activity, sport)]

        today = self._today()
        observed_start = start if start <= today else None
        observed_end = min(end, today) if observed_start is not None else None
        # For a wholly future request there is no observed bucket range; the
        # safe outcome is an explicit empty report, never a fabricated window.
        bucket_start = observed_start if observed_start is not None else start
        bucket_end = observed_end if observed_end is not None else end

        profile = await self._repository.get_athlete_profile()
        zones = profile.zones if profile is not None else []

        buckets: dict[tuple[date, date], list[IntensityDistribution]] = {}
        bucket_budget: dict[tuple[date, date], int] = {}
        excluded = 0
        budget_excluded = 0
        future_excluded = 0
        stream_reads = 0
        missing: set[str] = set()
        considered = 0

        eligible: list[tuple[Activity, date]] = []
        for activity in filtered:
            if activity.start_time is None:
                excluded += 1
                missing.add("activity_start_time_missing")
                continue
            if activity.start_time.tzinfo is None or activity.start_time.utcoffset() is None:
                excluded += 1
                missing.add("activity_start_time_not_timezone_aware")
                continue
            local_date = self._local_date(activity.start_time)
            if local_date > today:
                future_excluded += 1
                continue
            eligible.append((activity, local_date))
        eligible.sort(key=lambda item: (item[0].start_time, item[0].id or 0, item[0].external_id))

        # Only run activities retain streams. Select an evenly spread subset of
        # running activities for stream reads so a long range is not biased
        # toward its oldest rows. Non-running and unselected activities are
        # still aggregated with no streams, keeping their duration and
        # missingness visible rather than dropping them.
        runnable = [item for item in eligible if item[0].category == "running"]
        selected_indices = set(_evenly_spaced_indices(len(runnable), INTENSITY_MAX_STREAM_READS))
        selected_activity_ids = {id(runnable[index][0]) for index in selected_indices}

        for activity, local_date in eligible:
            streams: Sequence[ActivityStream] = []
            stream_not_read = False
            if activity.category == "running" and activity.id:
                if id(activity) not in selected_activity_ids:
                    budget_excluded += 1
                    stream_not_read = True
                    missing.add(REASON_INTENSITY_STREAM_READ_BUDGET)
                else:
                    stream_reads += 1
                    streams = await self._repository.get_streams(activity.id)
            bucket = self._bucket(local_date, bucket_start, bucket_end, group_by)
            distribution = self._activity_distribution(
                activity,
                streams,
                zones=zones,
                local_date=local_date,
                zone_method=method,
                stream_not_read=stream_not_read,
            )
            buckets.setdefault(bucket, []).append(distribution)
            if stream_not_read:
                bucket_budget[bucket] = bucket_budget.get(bucket, 0) + 1
            considered += 1

        groups: list[IntensityDistributionGroup] = []
        for bucket, distributions in sorted(buckets.items()):
            aggregated = self._aggregate_distributions(distributions)
            excluded_in_bucket = bucket_budget.get(bucket, 0)
            if excluded_in_bucket:
                # A bucket that contains unread runs can never present its
                # sampled coverage as full-population coverage, even for a
                # different metric/sport distribution key in that bucket.
                aggregated = tuple(
                    replace(distribution, coverage=None) for distribution in aggregated
                )
            groups.append(
                IntensityDistributionGroup(
                    start_date=bucket[0],
                    end_date=bucket[1],
                    activity_count=len(distributions),
                    stream_budget_excluded_activity_count=excluded_in_bucket,
                    distributions=aggregated,
                )
            )
        group_tuple = tuple(groups)

        if profile is None or not profile.zones:
            missing.add("athlete_zones_not_configured")
        if considered == 0:
            missing.add("no_matching_activities")
        warnings: list[str] = []
        if future_excluded:
            warnings.append(REASON_FUTURE_DATED_EVIDENCE_EXCLUDED)
        if observed_start is None:
            warnings.append(REASON_REQUESTED_RANGE_NOT_YET_OBSERVED)
            missing.add(REASON_REQUESTED_RANGE_NOT_YET_OBSERVED)

        return IntensityDistributionReport(
            start=start,
            end=end,
            observed_start=observed_start,
            observed_end=observed_end,
            sport=sport,
            group_by=group_by,
            zone_method=method,
            timezone=self._timezone_name(),
            groups=group_tuple,
            activity_count=considered,
            excluded_activity_count=excluded,
            future_activity_excluded_count=future_excluded,
            stream_read_count=stream_reads,
            stream_budget_excluded_activity_count=budget_excluded,
            missing_data=tuple(sorted(missing)),
            warnings=tuple(warnings),
        )

    @staticmethod
    def _matches_sport(activity: Activity, sport: str | None) -> bool:
        if sport is None:
            return True
        requested = sport.strip()
        if requested in CATEGORY_ORDER:
            return activity.category == requested
        return activity.activity_type.strip().lower() == requested.lower()

    def _bucket(self, local_date: date, start: date, end: date, group_by: str) -> tuple[date, date]:
        """Return the inclusive bucket bounds clipped to the observed range.

        Calendar weeks and months are aligned to the calendar, but their
        displayed bounds are clipped to ``[start, end]`` (the observed range).
        An unclipped calendar end could otherwise imply coverage of future or
        not-yet-observed days even though their evidence is already excluded.
        """
        if group_by == "none":
            return start, end
        if group_by == "calendar_day":
            return local_date, local_date
        if group_by == "calendar_month":
            month_start = local_date.replace(day=1)
            if month_start.month == 12:
                next_month = month_start.replace(year=month_start.year + 1, month=1)
            else:
                next_month = month_start.replace(month=month_start.month + 1)
            return max(month_start, start), min(next_month - timedelta(days=1), end)
        week_start = local_date - timedelta(days=local_date.weekday())
        return max(week_start, start), min(week_start + timedelta(days=6), end)

    def _activity_distribution(
        self,
        activity: Activity,
        streams: Sequence[ActivityStream],
        *,
        zones: Sequence[Any],
        local_date: date,
        zone_method: str | None,
        stream_not_read: bool = False,
    ) -> IntensityDistribution:
        hr_stream = [
            (cast(datetime, stream.timestamp), stream.value)
            for stream in streams
            if stream.type == "hr"
        ]
        pace_stream = [
            (cast(datetime, stream.timestamp), stream.value)
            for stream in streams
            if stream.type == "pace"
        ]
        window_start: datetime | None = None
        window_end: datetime | None = None
        if (
            activity.start_time is not None
            and activity.duration is not None
            and activity.duration > 0
        ):
            window_start = activity.start_time
            window_end = activity.start_time + timedelta(seconds=activity.duration)
        distribution = calculate_activity_intensity_distribution(
            sport=activity.activity_type or "other",
            as_of=local_date,
            zones=zones,
            hr_stream=hr_stream,
            pace_stream=pace_stream,
            window_start=window_start,
            window_end=window_end,
            sample_end=window_end,
            zone_method=zone_method,
        )
        if not stream_not_read:
            return distribution
        # The stream was not read because of the bounded budget, which is not
        # the same as a genuinely absent stream. Mark that distinctly and
        # suppress single-activity coverage; aggregation suppresses coverage for
        # the affected distribution as well.
        missing = tuple(
            sorted(
                (set(distribution.missing_data) - {"no_stream"})
                | {REASON_INTENSITY_STREAM_NOT_READ}
            )
        )
        return replace(distribution, coverage=None, missing_data=missing)

    def _aggregate_distributions(
        self, distributions: Sequence[IntensityDistribution]
    ) -> tuple[IntensityDistribution, ...]:
        aggregates: dict[tuple[object, ...], _ZoneAggregate] = {}
        for distribution in distributions:
            bands = tuple(
                (zone.lower_bound, zone.upper_bound, zone.unit, zone.description)
                for zone in distribution.zone_times
            )
            key = (
                distribution.sport,
                distribution.metric,
                distribution.zone_type,
                distribution.zone_method,
                distribution.zone_source,
                distribution.zone_effective_date,
                distribution.unit,
                distribution.coverage_basis,
                bands,
            )
            aggregate = aggregates.get(key)
            if aggregate is None:
                aggregate = _ZoneAggregate(
                    template=distribution,
                    seconds_by_band=[0.0] * len(distribution.zone_times),
                    missing_data=set(distribution.missing_data),
                )
                aggregates[key] = aggregate
            else:
                aggregate.missing_data.update(distribution.missing_data)
            if REASON_INTENSITY_STREAM_NOT_READ in distribution.missing_data:
                aggregate.budget_excluded = True
            aggregate.known_seconds += distribution.known_seconds
            aggregate.unclassified_seconds += distribution.unclassified_seconds
            aggregate.invalid_seconds += distribution.invalid_seconds
            aggregate.unobserved_seconds += distribution.unobserved_seconds
            aggregate.observed_seconds += distribution.observed_seconds
            aggregate.total_seconds += distribution.total_seconds
            aggregate.sample_count += distribution.sample_count
            for index, zone in enumerate(distribution.zone_times):
                aggregate.seconds_by_band[index] += zone.seconds

        output: list[IntensityDistribution] = []
        for aggregate in aggregates.values():
            template = aggregate.template
            known = aggregate.known_seconds
            total = aggregate.total_seconds
            output.append(
                IntensityDistribution(
                    schema_version=template.schema_version,
                    method=template.method,
                    sport=template.sport,
                    metric=template.metric,
                    zone_type=template.zone_type,
                    zone_method=template.zone_method,
                    zone_source=template.zone_source,
                    zone_effective_date=template.zone_effective_date,
                    unit=template.unit,
                    insufficient_data=known <= 0,
                    known_seconds=known,
                    unclassified_seconds=aggregate.unclassified_seconds,
                    invalid_seconds=aggregate.invalid_seconds,
                    unobserved_seconds=aggregate.unobserved_seconds,
                    observed_seconds=aggregate.observed_seconds,
                    total_seconds=total,
                    coverage=(
                        None
                        if aggregate.budget_excluded
                        else (known / total)
                        if total > 0
                        else None
                    ),
                    coverage_basis=template.coverage_basis,
                    sample_count=aggregate.sample_count,
                    median_sample_interval_seconds=None,
                    zone_times=tuple(
                        ZoneTime(
                            zone_index=zone.zone_index,
                            lower_bound=zone.lower_bound,
                            upper_bound=zone.upper_bound,
                            unit=zone.unit,
                            description=zone.description,
                            seconds=aggregate.seconds_by_band[index],
                            fraction_of_known=(
                                aggregate.seconds_by_band[index] / known if known > 0 else None
                            ),
                        )
                        for index, zone in enumerate(template.zone_times)
                    ),
                    missing_data=tuple(sorted(aggregate.missing_data)),
                )
            )
        return tuple(
            sorted(
                output,
                key=lambda item: (
                    item.sport or "",
                    item.metric or "",
                    item.zone_type or "",
                    item.zone_effective_date or date.min,
                ),
            )
        )

    # ------------------------------------------------------------------
    # Fitness trends and personal benchmarks
    # ------------------------------------------------------------------

    async def fitness_trends(
        self,
        *,
        start: date,
        end: date,
        category: str | None = None,
        activity_type: str | None = None,
        min_duration_s: int | None = None,
        max_duration_s: int | None = None,
        min_sample_per_window: int = MIN_COHORT_SAMPLE,
    ) -> FitnessTrendsResult:
        """Compare comparable cohorts using bounded, fairly allocated streams.

        Steady intensity and HR coverage come from persisted HR/pace streams via
        the documented stream variability gate. Filters are applied before any
        stream read. The range is split at the same calendar midpoint as the
        cohort calculation, and each half gets an independent hard read budget.
        Each half selects an evenly spread deterministic subset; sampled-out
        candidates remain in the population as unknown evidence, so containing
        cohorts are conservatively insufficient and disclosed through counts
        and warnings. Non-running, filtered, undated
        and metrics-incomplete activities consume no reads and are counted as
        out of evidence scope. Observation stops at the athlete-local current
        day: future-dated activities are excluded before any read, the split is
        the midpoint of the observed interval, and requested/observed bounds and
        future counts are returned. Each cohort also carries a separate
        ``verified_steady_subset`` projection that never relaxes the
        full-population gates. The result remains an uncontrolled observational
        comparison.
        """
        self._validate_range(start, end)
        filters = (
            FitnessTrendFilters(
                category=category,
                activity_type=activity_type,
                min_duration_s=min_duration_s,
                max_duration_s=max_duration_s,
            )
            if any(
                value is not None
                for value in (category, activity_type, min_duration_s, max_duration_s)
            )
            else None
        )
        activities = await self._activities(start, end)
        today = self._today()
        observed_start = start if start <= today else None
        observed_end = min(end, today) if observed_start is not None else None
        future_excluded = sum(
            1 for activity in activities if self._is_future_activity(activity, today)
        )
        active_activities = [
            activity for activity in activities if not self._is_future_activity(activity, today)
        ]
        rows = [self._activity_summary(activity) for activity in active_activities]

        warnings: list[str] = []
        if future_excluded:
            warnings.append(REASON_FUTURE_DATED_EVIDENCE_EXCLUDED)

        if observed_start is None:
            # A wholly future range is not an error, but it has no observed
            # window to split and must never fabricate a comparison.
            result = calculate_fitness_trends(
                [],
                start=start,
                end=end,
                filters=filters,
                tz=self._tz,
                min_sample_per_window=min_sample_per_window,
            )
            warnings.append(REASON_REQUESTED_RANGE_NOT_YET_OBSERVED)
            return replace(
                result,
                comparison_split_date=None,
                observed_start=None,
                observed_end=None,
                future_activity_excluded_count=future_excluded,
                warnings=tuple(warnings),
            )
        assert observed_end is not None

        split = observed_start + timedelta(days=(observed_end - observed_start).days // 2)
        windows: dict[str, list[tuple[tuple[Any, ...], Activity, dict[str, Any]]]] = {
            "earlier": [],
            "later": [],
        }
        out_of_scope = 0
        for activity, row in zip(active_activities, rows, strict=True):
            if not self._is_fitness_trend_candidate(activity, row, filters):
                out_of_scope += 1
                continue
            assert isinstance(activity.start_time, datetime)
            local_date = self._local_date(activity.start_time)
            label = "earlier" if local_date <= split else "later"
            key = (activity.start_time, activity.id or 0, activity.external_id)
            windows[label].append((key, activity, row))

        attempted = 0
        evaluated = 0
        unavailable = 0
        budget_skipped = 0
        for label in ("earlier", "later"):
            candidates = sorted(windows[label], key=lambda item: item[0])
            indices = _evenly_spaced_indices(len(candidates), STEADY_EVIDENCE_MAX_READS_PER_WINDOW)
            selected = [candidates[index] for index in indices]
            budget_skipped += len(candidates) - len(selected)
            for _, activity, row in selected:
                assert activity.id is not None
                attempted += 1
                streams = await self._repository.get_streams(activity.id)
                evidence = evaluate_steady_state_evidence(activity, streams)
                if not evidence.evaluated:
                    unavailable += 1
                    continue
                row["hr_coverage_ratio"] = evidence.hr_coverage_ratio
                row["steady_intensity_verified"] = evidence.steady_intensity_verified
                evaluated += 1

        # Sampled-out candidates stay in the population with unknown evidence.
        # Their presence makes the containing cohort conservatively insufficient
        # instead of silently removing activities or cohorts. Cohorts report
        # their full sample size and unknown counts, so a sampled subset cannot
        # masquerade as complete coverage. The separate verified-steady subset
        # is an explicitly qualified projection, not a replacement population.
        result = calculate_fitness_trends(
            rows,
            start=observed_start,
            end=observed_end,
            filters=filters,
            tz=self._tz,
            min_sample_per_window=min_sample_per_window,
        )
        limitations = result.limitations
        steady_warnings: list[str] = []
        if unavailable:
            steady_warnings.append(STEADY_EVIDENCE_WARNING_UNAVAILABLE)
        if budget_skipped:
            steady_warnings.extend(
                (STEADY_EVIDENCE_WARNING_BUDGET, STEADY_EVIDENCE_WARNING_SAMPLED_SUBSET)
            )
        if unavailable or budget_skipped:
            limitations = (
                *limitations,
                (
                    "steady evidence is evaluated from an evenly spread subset of at most "
                    f"{STEADY_EVIDENCE_MAX_READS_PER_WINDOW} activities per earlier/later "
                    "comparison window; sampled-out activities remain in the population as "
                    "unknown evidence, so any cohort containing one is conservatively "
                    "insufficient and the verified-steady subset is limited to evaluated "
                    "sessions"
                ),
            )
        sampling_denominator = attempted + budget_skipped
        sampling_fraction = attempted / sampling_denominator if sampling_denominator > 0 else None
        return replace(
            result,
            start=start,
            end=end,
            observed_start=observed_start,
            observed_end=observed_end,
            future_activity_excluded_count=future_excluded,
            warnings=tuple(warnings),
            steady_evidence_method=STEADY_EVIDENCE_METHOD,
            steady_evidence_attempted_read_count=attempted,
            steady_evidence_evaluated_activity_count=evaluated,
            steady_evidence_unavailable_activity_count=unavailable,
            steady_evidence_budget_skipped_activity_count=budget_skipped,
            steady_evidence_out_of_scope_activity_count=out_of_scope,
            steady_evidence_sampling_fraction=sampling_fraction,
            steady_evidence_warnings=tuple(steady_warnings),
            limitations=limitations,
        )

    @staticmethod
    def _is_fitness_trend_candidate(
        activity: Activity,
        row: dict[str, Any],
        filters: FitnessTrendFilters | None,
    ) -> bool:
        """Return whether a stream read could support this cohort activity.

        Applied before any read so filters, sport, undated rows and missing
        cohort metrics never consume the bounded evidence budget.
        """
        if activity.id is None or activity.category != "running":
            return False
        if not isinstance(activity.start_time, datetime) or activity.start_time.tzinfo is None:
            return False
        if not activity_is_in_fitness_trend_scope(row, filters):
            return False
        duration = activity.duration
        if isinstance(duration, bool) or not isinstance(duration, int) or duration <= 0:
            return False
        if not PerformanceService._positive_finite(activity.distance):
            return False
        if not PerformanceService._positive_finite(activity.average_hr):
            return False
        return PerformanceService._positive_finite(
            activity.average_pace
        ) or PerformanceService._positive_finite(activity.average_speed)

    @staticmethod
    def _positive_finite(value: object) -> bool:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return False
        number = float(value)
        return math.isfinite(number) and number > 0

    async def personal_bests(
        self,
        *,
        start: date,
        end: date,
        activity_type: str | None = None,
    ) -> PersonalBestsResult:
        """Return inferred and explicitly confirmed running benchmarks.

        Inferred benchmarks are range-scoped whole-activity provider totals.
        Separately, explicit race-result links for race goals dated inside the
        range supply user-confirmed official/competition benchmarks. Only a
        ``finished`` result with a reported elapsed time qualifies; nothing is
        auto-matched by date or distance. A confirmed result uses the goal's
        official event distance when present, otherwise the effective goal
        distance is labelled as such and never called official. A race goal
        must store category ``running``; unknown categories are excluded from a
        running-only benchmark list. Observation stops at the athlete-local
        current day: future-dated activities and race results are counted and
        excluded, requested/observed bounds are returned, and later-entered
        historical results remain current knowledge rather than invented as-of
        state.
        """
        self._validate_range(start, end)
        today = self._today()
        observed_start = start if start <= today else None
        observed_end = min(end, today) if observed_start is not None else None
        activities = await self._activities(start, end)
        future_activity_excluded = sum(
            1 for activity in activities if self._is_future_activity(activity, today)
        )
        observed_activities = [
            activity for activity in activities if self._is_observable_activity(activity, today)
        ]
        confirmed_results: list[dict[str, object]] = []
        future_result_excluded = 0
        for goal, race_result in await self._repository.list_race_results_in_range(
            start=start, end=end
        ):
            if race_result.invalidated_at is not None:
                continue
            if goal.target_date is not None and goal.target_date > today:
                # A recorded future race outcome is current knowledge, not
                # evidence observed by today; never let it lift a benchmark.
                future_result_excluded += 1
                continue
            official_distance = goal.official_distance_m
            distance: float | None
            if official_distance is not None and official_distance > 0:
                distance = official_distance
                distance_basis = "official_event_distance"
            else:
                distance = goal.distance_m
                distance_basis = "goal_effective_distance"
            confirmed_results.append(
                {
                    "goal_id": goal.id,
                    "event": goal.event,
                    "race_date": goal.target_date,
                    "goal_category": goal.category,
                    "distance_m": distance,
                    "distance_basis": distance_basis,
                    "result_id": race_result.id,
                    "elapsed_time_s": race_result.elapsed_time_s,
                    "completion_status": race_result.completion_status,
                    "official_result_label": race_result.official_result,
                    "source": race_result.source,
                }
            )
        warnings: list[str] = []
        if future_activity_excluded or future_result_excluded:
            warnings.append(REASON_FUTURE_DATED_EVIDENCE_EXCLUDED)
        if observed_start is None:
            warnings.append(REASON_REQUESTED_RANGE_NOT_YET_OBSERVED)
            end_for_calculation = end
        else:
            assert observed_end is not None
            end_for_calculation = observed_end
        bests = calculate_personal_bests(
            [self._activity_summary(activity) for activity in observed_activities],
            category="running",
            activity_type=activity_type,
            start=start,
            end=end_for_calculation,
            tz=self._tz,
            confirmed_results=confirmed_results,
        )
        return replace(
            bests,
            start=start,
            end=end,
            observed_start=observed_start,
            observed_end=observed_end,
            future_activity_excluded_count=future_activity_excluded,
            future_result_excluded_count=future_result_excluded,
            warnings=tuple(warnings),
        )

    # ------------------------------------------------------------------
    # Monthly and seasonal progress reporting
    # ------------------------------------------------------------------

    async def progress_report(
        self,
        *,
        start: date,
        end: date,
        comparison_start: date | None = None,
        comparison_end: date | None = None,
        as_of: date | None = None,
    ) -> ProgressReport:
        """Compose one deterministic monthly or seasonal progress report.

        Observed evidence comes from the existing Phase 1 history summary, the
        Phase 2 plan-adherence and goal-progress contracts, time-weighted
        intensity distribution and inferred personal benchmarks. All
        calculations stay in the analytics modules; this method only loads
        persisted rows through the repository and forwards them.

        ``as_of`` defaults to ``end``, but observation never extends past the
        athlete-local current day. A requested current period that extends beyond
        today is capped at today: future-dated activities and future coverage are
        never treated as observed, the period is marked partial, and an explicit
        ``report_period_not_yet_observed`` warning is added. An explicit future
        ``as_of`` is also capped, but a report whose requested period already
        ends on or before today is fully observed. A future-only comparison is
        reported through ``comparison_status`` instead of that report-level
        warning. ``future_dated_evidence_excluded`` names dropped activity or
        coverage rows dated after today. A wholly future current report is not
        an error: the current summary is ``None`` with
        ``current_period_not_observed`` rather than fabricated zeros or
        comparison totals. Activities after the observation cutoff never
        contribute. ``comparison_*`` must be supplied together; a malformed or
        inverted pair raises, while a well-formed but non-comparable period
        returns an explicit verdict on the report.

        Adherence is composed only when the report window fits the adherence
        contract, an athlete timezone is configured, an active plan exists and
        a plan-adherence service is wired. Otherwise the section carries a
        distinct explicit reason. The report passes its own athlete timezone to
        the injected plan-adherence reader, so adherence day boundaries and
        activity/coverage fetches match the current and comparison periods and
        goals; readers without the optional ``tz`` keyword keep their prior
        behavior. Intensity covers the observed current window. Benchmarks cover
        each observed window independently: the current period and/or an
        observed comparison period, even when the current period is wholly
        unobserved; they are inferred whole-activity bests, not a statistical
        trend, and the report's comparison verdict gates interpretation.
        """
        self._validate_range(start, end)
        if (comparison_start is None) != (comparison_end is None):
            raise ValueError("comparison_start and comparison_end must be supplied together")
        if comparison_start is not None and comparison_end is not None:
            if comparison_start > comparison_end:
                raise ValueError("comparison_start must be on or before comparison_end")
            if (comparison_end - comparison_start).days + 1 > MAX_DAYS:
                raise ValueError(f"date range must be at most {MAX_DAYS} days")

        today = self._today()
        if as_of is None:
            requested_as_of = end
            explicit_as_of = False
        else:
            requested_as_of = as_of
            explicit_as_of = True
        if type(requested_as_of) is not date:
            raise TypeError(f"as_of must be a date, got {type(requested_as_of).__name__}")
        if explicit_as_of and requested_as_of < start:
            raise ValueError("as_of must be on or after start")

        # Observation never includes future days, even when the caller asks for
        # a future ``as_of``. Cap at the athlete-local current day so future
        # activities, future coverage and future goal/activity windows are not
        # treated as observed. A requested report period whose end lies beyond
        # today is disclosed through warnings instead of being used as an
        # observation cutoff.
        observation_cutoff = min(requested_as_of, today)
        requested_end = end
        if comparison_end is not None and comparison_end > requested_end:
            requested_end = comparison_end
        # Base the future state on the requested period end rather than only on
        # a future ``as_of``: ``as_of`` equal to today with a future ``end``
        # still clips the period and must be disclosed.
        future_requested = requested_end > today

        fetched_goals = list(
            await self._repository.list_goals(status="active", limit=MAX_ACTIVE_GOALS + 1)
        )
        goals_truncated = len(fetched_goals) > MAX_ACTIVE_GOALS
        goals = fetched_goals[:MAX_ACTIVE_GOALS]
        raw_coverage = list(
            await self._repository.list_clean_coverage("activities", timezone=self._tz)
        )
        coverage, _ = self._clip_coverage(raw_coverage, observation_cutoff)
        # Future coverage is measured against the athlete-local current day,
        # not only the (possibly earlier) explicit ``as_of`` cutoff.
        _, coverage_future_trimmed = self._clip_coverage(raw_coverage, today)

        # Goal windows can extend beyond the report window: recurring goals are
        # anchored to the calendar week/month containing ``start`` and one-off
        # goals use their stored effective start. Load a superset so the goal
        # contract never undercounts from rows the report alone would skip.
        # One-off goals whose window starts before the bounded lookback are not
        # composed; silently loading an arbitrary history or silently
        # undercounting would both misrepresent them.
        recurring_periods = {"calendar_week", "calendar_month"}
        measurable_goal_types = {"volume", "consistency", "performance"}
        goal_window_floor = start - timedelta(days=MAX_DAYS)
        admissible_goals: list[Goal] = []
        excluded_goal_history: list[int] = []
        for goal in goals:
            if (
                goal.goal_type in measurable_goal_types
                and goal.period not in recurring_periods
                and goal.effective_start is not None
                and goal.effective_start < goal_window_floor
            ):
                excluded_goal_history.append(goal.id or 0)
            else:
                admissible_goals.append(goal)
        goals = admissible_goals

        load_start = start
        if comparison_start is not None:
            load_start = min(load_start, comparison_start)
        if any(goal.period in recurring_periods for goal in goals):
            # Covers the calendar week/month bucket that contains ``start``.
            load_start = min(load_start, start - timedelta(days=31))
        for goal in goals:
            if goal.period not in recurring_periods and goal.effective_start is not None:
                load_start = min(load_start, goal.effective_start)
        loaded_activities: Sequence[Activity] = []
        # Loading through ``requested_end`` (rather than only the observation
        # cutoff) lets us detect future-dated activity rows that the history
        # filter will exclude; they never contribute to any observed total.
        load_end = max(observation_cutoff, requested_end)
        if load_start <= load_end:
            loaded_activities = await self._activities(load_start, load_end)
        activities = [
            activity
            for activity in loaded_activities
            if self._is_observable_activity(activity, observation_cutoff)
        ]
        future_activities_excluded = any(
            self._is_future_activity(activity, today) for activity in loaded_activities
        )

        adherence_payload: dict[str, Any] | None = None
        adherence_reason: str | None = None
        if observation_cutoff < start:
            adherence_reason = REASON_CURRENT_NOT_OBSERVED
        elif self._tz is None:
            adherence_reason = REASON_ADHERENCE_TIMEZONE_REQUIRED
        elif (end - start).days + 1 > MAX_ADHERENCE_WINDOW_DAYS:
            adherence_reason = REASON_ADHERENCE_WINDOW_EXCEEDS_LIMIT
        else:
            plan = await self._repository.get_active_plan()
            if plan is None or plan.id is None:
                adherence_reason = REASON_ADHERENCE_NO_ACTIVE_PLAN
            elif self._plan_adherence_service is None:
                adherence_reason = REASON_ADHERENCE_SERVICE_UNAVAILABLE
            else:
                try:
                    adherence_kwargs: dict[str, Any] = {
                        "start": start,
                        "end": end,
                        "as_of": observation_cutoff,
                    }
                    if _accepts_tz_kwarg(self._plan_adherence_service.get_plan_adherence):
                        adherence_kwargs["tz"] = self._tz
                    result = await self._plan_adherence_service.get_plan_adherence(
                        plan.id, **adherence_kwargs
                    )
                except NotFoundError, TypeError, ValueError:
                    adherence_reason = REASON_ADHERENCE_UNAVAILABLE
                else:
                    payload = getattr(result, "payload", result)
                    if isinstance(payload, Mapping):
                        adherence_payload = dict(payload)
                    else:
                        adherence_reason = REASON_ADHERENCE_UNAVAILABLE

        observed_end = min(end, observation_cutoff)
        intensity_payload: dict[str, Any] | None = None
        benchmarks_payload: dict[str, Any] | None = None
        benchmark_entries: dict[str, Any] = {}
        if observed_end >= start:
            intensity_payload = asdict(
                await self.intensity_distribution(
                    start=start,
                    end=observed_end,
                    group_by="none",
                )
            )
            benchmark_entries["current"] = {
                "start": start.isoformat(),
                "end": observed_end.isoformat(),
                "personal_bests": asdict(await self.personal_bests(start=start, end=observed_end)),
            }
        if comparison_start is not None and comparison_end is not None:
            comparison_observed_end = min(comparison_end, observation_cutoff)
            if comparison_observed_end >= comparison_start:
                benchmark_entries["comparison"] = {
                    "start": comparison_start.isoformat(),
                    "end": comparison_observed_end.isoformat(),
                    "personal_bests": asdict(
                        await self.personal_bests(
                            start=comparison_start,
                            end=comparison_observed_end,
                        )
                    ),
                }
        if benchmark_entries:
            benchmarks_payload = benchmark_entries

        report = build_progress_report(
            activities,
            start=start,
            end=end,
            coverage=coverage,
            tz=self._tz,
            as_of=observation_cutoff,
            comparison_start=comparison_start,
            comparison_end=comparison_end,
            goals=goals,
            goal_period_start=start,
            adherence_payload=adherence_payload,
            adherence_reason=adherence_reason,
            intensity=intensity_payload,
            benchmarks=benchmarks_payload,
        )
        extra_warnings: set[str] = set()
        if goals_truncated:
            extra_warnings.add(REASON_ACTIVE_GOALS_TRUNCATED)
        for goal_id in excluded_goal_history:
            extra_warnings.add(f"{REASON_GOAL_HISTORY_EXCEEDS_LOOKBACK}:{goal_id}")
        if end > today:
            # The current report period itself is not yet fully observed. A
            # future comparison is disclosed through comparison_status instead.
            extra_warnings.add(REASON_REPORT_PERIOD_NOT_YET_OBSERVED)
        if future_requested and (coverage_future_trimmed or future_activities_excluded):
            extra_warnings.add(REASON_FUTURE_DATED_EVIDENCE_EXCLUDED)
        if extra_warnings:
            report = replace(
                report,
                warnings=tuple(sorted({*report.warnings, *extra_warnings})),
            )
        if excluded_goal_history and not goals and REASON_NO_ACTIVE_GOALS in report.warnings:
            # Active goals exist but were excluded by the lookback bound. Do not
            # claim there are no active goals; the per-goal lookback warning is
            # the accurate disclosure.
            report = replace(
                report,
                warnings=tuple(
                    warning for warning in report.warnings if warning != REASON_NO_ACTIVE_GOALS
                ),
            )
        return report

    # ------------------------------------------------------------------
    # Race course analysis
    # ------------------------------------------------------------------

    async def race_course_analysis(
        self, *, goal_id: int, include_segments: bool = False
    ) -> RaceCourseAnalysisResult:
        """Analyse a stored race goal's GPX geometry with bounded summaries.

        Raw XML and coordinates are never returned. The legacy effective
        ``distance_m``/``ascent_m`` are compared with derived values and keep
        their existing ``unknown_not_official`` compatibility label. Separately
        persisted caller-supplied official measurements are echoed as official
        and passed to the analytics module, which compares them with derived
        geometry without overwriting either. Effective-value attribution
        distinguishes a value explained by the current GPX from one retained
        from an earlier GPX after a clear/elevation-less replacement. The
        parser's existing size and XML safety limits apply; oversized input is
        reported distinctly. ``include_segments`` is enforced here, not only by
        the MCP serializer.
        """
        goal = await self._repository.get_goal(goal_id)
        if goal is None:
            raise NotFoundError(f"goal id={goal_id} not found")

        official = self._official_metrics(goal)
        gpx_xml = goal.gpx_xml
        gpx_present = gpx_xml is not None and bool(gpx_xml.strip())
        base = RaceCourseAnalysisResult(
            goal_id=goal.id or goal_id,
            event=goal.event,
            goal_type=goal.goal_type,
            target_date=goal.target_date,
            priority=goal.priority,
            terrain=goal.terrain,
            category=goal.category,
            stored_distance_m=goal.distance_m,
            stored_ascent_m=goal.ascent_m,
            official_distance_m=goal.official_distance_m,
            official_ascent_m=goal.official_ascent_m,
            official_measurement_provenance=(
                "caller_supplied_official" if official is not None else "not_recorded"
            ),
            stored_distance_source=goal.distance_source,
            stored_ascent_source=goal.ascent_source,
            stored_distance_attribution=self._effective_distance_attribution(
                source=goal.distance_source,
                value=goal.distance_m,
                gpx_present=gpx_present,
                course=None,
            ),
            stored_ascent_attribution=self._effective_ascent_attribution(
                source=goal.ascent_source,
                value=goal.ascent_m,
                gpx_present=gpx_present,
                course=None,
            ),
            segments_included=include_segments,
            limitations=(
                (
                    "Stored effective distance/ascent keep the legacy "
                    "unknown_not_official compatibility label; use the separate "
                    "official fields and effective-source/attribution fields for "
                    "provenance."
                ),
                (
                    "Surface, technicality, weather and aid stations are not "
                    "inferred from GPX geometry."
                ),
            ),
        )
        if not gpx_present:
            return replace(base, missing_data=("gpx_missing",))

        with_gpx = replace(base, gpx_provenance="goal_stored_gpx_xml")
        assert gpx_xml is not None
        try:
            geometry = self._gpx_parser.parse_geometry(gpx_xml)
        except GpxTooLargeError:
            return replace(with_gpx, missing_data=("gpx_oversized",))
        except TypeError, ValueError:
            return replace(with_gpx, missing_data=("gpx_unusable",))

        with_geometry = replace(
            with_gpx,
            geometry_provenance="safe_gpx_parser_segment_preserving",
        )
        try:
            course = analyze_route(geometry, official=official)
        except InvalidRouteGeometryError:
            return replace(with_geometry, missing_data=("invalid_route_geometry",))
        if not include_segments:
            course = replace(course, segments=())
        return replace(
            with_geometry,
            course=course,
            stored_distance_attribution=self._effective_distance_attribution(
                source=goal.distance_source,
                value=goal.distance_m,
                gpx_present=True,
                course=course,
            ),
            stored_ascent_attribution=self._effective_ascent_attribution(
                source=goal.ascent_source,
                value=goal.ascent_m,
                gpx_present=True,
                course=course,
            ),
            stored_vs_derived=self._stored_comparisons(
                stored_distance_m=goal.distance_m,
                stored_ascent_m=goal.ascent_m,
                derived=course.derived,
            ),
        )

    # ------------------------------------------------------------------
    # Race preparation, explicit result linkage and retrospective
    # ------------------------------------------------------------------

    async def race_preparation_evidence(self, *, goal_id: int) -> RacePreparationEvidence:
        """Return race-specific preparation evidence for one stored race goal.

        The assessment date is the athlete-local current day. A far-future race
        keeps its measured context but every dimension is reported as
        ``not_assessed`` by the analytics module. A past race reports
        ``event_passed`` rather than inventing readiness. No finish probability
        or combined score is produced.
        """
        goal = await self._require_race_goal(goal_id)
        assert goal.id is not None
        results = await self._repository.list_race_results(goal.id)
        excluded = {
            (result.activity_source, result.external_activity_id)
            for result in results
            if result.activity_source is not None and result.external_activity_id is not None
        }
        return await self._race_preparation_for_goal(
            goal,
            assessment_date=self._today(),
            excluded_identities=excluded,
        )

    async def link_race_result(
        self,
        *,
        goal_id: int,
        result_id: int | None = None,
        activity_id: int | None = None,
        completion_status: str | None = None,
        elapsed_time_s: int | None = None,
        official_result: str | None = None,
        notes: str | None = None,
        source: str | None = None,
        recorded_at: datetime | None = None,
        is_primary: bool | None = None,
        idempotency_key: str | None = None,
    ) -> RaceResult:
        """Link an explicit actual result to one race goal.

        Linkage is caller-driven only: no activity is matched by date,
        distance or type. Linking a recorded activity is idempotent for that
        goal and stable ``(source, external_id)`` identity. Re-linking an
        existing activity preserves every unspecified field instead of
        resetting it to a default; pass a value to change it and pass
        ``is_primary=False`` to clear primary status. The goal status is not
        changed.

        The patch is merged into the latest committed row inside one
        transaction, so concurrent disjoint corrections keep both updates and a
        concurrently soft-deleted or retyped goal is rejected. Primary flags
        clear the previous primary for the goal in that same transaction.

        A reported-only result (no activity reference) can be corrected by
        passing its ``result_id``. The id must belong to ``goal_id`` and
        unspecified fields are preserved, so a reported result is updated in
        place instead of inserting a duplicate row. An activity-linked result
        can also be corrected by id; when ``activity_id`` is also supplied it
        must resolve to the same stable identity already linked to that result.
        Attaching, replacing or unlinking an activity identity, and explicit
        null clears, use :meth:`correct_race_result`; retraction uses
        :meth:`retract_race_result`.

        ``idempotency_key`` is accepted only for a new reported-only result. An
        identical retry returns the row created by that key in its current
        state instead of inserting a duplicate; reusing the key with a
        different request is rejected with ``ConflictError``.
        """
        goal = await self._require_race_goal(goal_id)
        assert goal.id is not None
        goal_identifier = goal.id
        if result_id is not None and (
            isinstance(result_id, bool) or not isinstance(result_id, int) or result_id <= 0
        ):
            raise ValueError(f"result_id must be a positive integer or None, got {result_id!r}")
        activity: Activity | None = None
        if activity_id is not None:
            if (
                isinstance(activity_id, bool)
                or not isinstance(activity_id, int)
                or activity_id <= 0
            ):
                raise ValueError(
                    f"activity_id must be a positive integer or None, got {activity_id!r}"
                )
            activity = await self._repository.get_activity_by_id(activity_id)
            if activity is None:
                raise NotFoundError(f"activity id={activity_id} not found")
        if completion_status is not None and (
            not isinstance(completion_status, str) or not completion_status.strip()
        ):
            raise ValueError("completion_status must be a non-empty string or null")
        if recorded_at is not None and recorded_at.tzinfo is None:
            raise ValueError("recorded_at must be a timezone-aware datetime")
        if idempotency_key is not None:
            if not isinstance(idempotency_key, str) or not idempotency_key.strip():
                raise ValueError("idempotency_key must be a non-blank string")
            if result_id is not None or activity is not None:
                raise ValueError("idempotency keys apply only to new reported-only race results")

        effective_completion = (
            completion_status.strip().lower() if isinstance(completion_status, str) else "unknown"
        )
        effective_source = source if source is not None else "manual"
        effective_primary = is_primary if is_primary is not None else False

        changes: dict[str, object] = {}
        if isinstance(completion_status, str):
            changes["completion_status"] = effective_completion
        if elapsed_time_s is not None:
            changes["elapsed_time_s"] = elapsed_time_s
        if official_result is not None:
            changes["official_result"] = official_result
        if notes is not None:
            changes["notes"] = notes
        if source is not None:
            changes["source"] = source
        if recorded_at is not None:
            changes["recorded_at"] = recorded_at
        if is_primary is not None:
            changes["is_primary"] = is_primary

        def apply(latest: RaceResult | None) -> RaceResult:
            # The audit instant is captured here, inside the write lock, so two
            # corrections can never record a corrected_at that goes backwards
            # relative to the row they actually merged into.
            now = datetime.now(tz=UTC)
            if latest is not None:
                # Identity and retraction are re-checked against the row read
                # under the write lock, never against a pre-transaction snapshot.
                if latest.invalidated_at is not None:
                    raise NotFoundError(
                        f"race result id={latest.id} not found for goal id={goal_identifier}"
                    )
                if activity is not None and (
                    latest.activity_source != activity.source
                    or latest.external_activity_id != activity.external_id
                ):
                    if latest.activity_source is None or latest.external_activity_id is None:
                        raise ValueError(
                            "result_id refers to a reported-only result; use "
                            "correct_race_result to attach the activity"
                        )
                    raise ValueError("result_id is already linked to a different activity identity")
                if not changes:
                    return latest
                merged = apply_race_result_patch(latest, changes)
                if merged == latest:
                    # An identical relink is not a correction; keep the stored
                    # correction audit and updated_at untouched.
                    return latest
                return replace(merged, corrected_at=now)
            return RaceResult(
                goal_id=goal_identifier,
                activity_source=activity.source if activity is not None else None,
                external_activity_id=activity.external_id if activity is not None else None,
                completion_status=effective_completion,
                elapsed_time_s=elapsed_time_s,
                official_result=official_result,
                notes=notes,
                source=effective_source,
                recorded_at=recorded_at or now,
                is_primary=effective_primary,
            )

        fingerprint: str | None = None
        if idempotency_key is not None:
            fingerprint = race_result_fingerprint(
                goal_id=goal_identifier,
                completion_status=effective_completion,
                elapsed_time_s=elapsed_time_s,
                official_result=official_result,
                notes=notes,
                source=effective_source,
                recorded_at=recorded_at,
                is_primary=effective_primary,
            )
        return await self._repository.apply_race_result_patch(
            goal_id=goal_identifier,
            result_id=result_id,
            activity_source=activity.source if activity is not None else None,
            external_activity_id=activity.external_id if activity is not None else None,
            apply=apply,
            idempotency_key=idempotency_key,
            request_fingerprint=fingerprint,
        )

    async def correct_race_result(
        self,
        *,
        goal_id: int,
        result_id: int,
        patch: Mapping[str, object],
        reason: str | None = None,
    ) -> RaceResult:
        """Correct one explicit result with explicit omission versus null.

        Omitted keys keep their stored value; a present ``None`` clears
        ``elapsed_time_s``, ``official_result`` or ``notes``. ``activity_id`` is
        a mutable link field: an integer attaches or replaces the recorded
        activity after validating that it exists, and ``None`` unlinks it. The
        corrected record must still carry an activity reference or a reported
        outcome. A supplied reason is stored as the latest correction reason and
        the correction instant is always recorded. The merge re-reads the latest
        row under one transaction, so concurrent disjoint corrections are kept.
        A retracted result cannot be corrected.
        """
        goal = await self._require_race_goal(goal_id)
        assert goal.id is not None
        if isinstance(result_id, bool) or not isinstance(result_id, int) or result_id <= 0:
            raise ValueError(f"result_id must be a positive integer, got {result_id!r}")
        if not isinstance(patch, Mapping):
            raise TypeError(f"patch must be a mapping, got {patch!r}")
        if not patch:
            raise ValueError("patch must contain at least one field")
        if reason is not None and (not isinstance(reason, str) or not reason.strip()):
            raise ValueError("reason must be a non-blank string or null")
        reason_text = reason.strip() if isinstance(reason, str) else None

        changes = dict(patch)
        reserved = {"activity_source", "external_activity_id"} & set(changes)
        if reserved:
            # The raw identity pair would bypass activity existence validation
            # and the public link contract.
            raise ValueError(
                "activity_source and external_activity_id are reserved; use activity_id"
            )
        if "activity_id" in changes:
            raw_activity_id = changes.pop("activity_id")
            if raw_activity_id is None:
                changes["activity_source"] = None
                changes["external_activity_id"] = None
            else:
                if (
                    isinstance(raw_activity_id, bool)
                    or not isinstance(raw_activity_id, int)
                    or raw_activity_id <= 0
                ):
                    raise ValueError(
                        f"activity_id must be a positive integer or null, got {raw_activity_id!r}"
                    )
                activity = await self._repository.get_activity_by_id(raw_activity_id)
                if activity is None:
                    raise NotFoundError(f"activity id={raw_activity_id} not found")
                changes["activity_source"] = activity.source
                changes["external_activity_id"] = activity.external_id

        existing = next(
            (
                result
                for result in await self._repository.list_race_results(goal.id)
                if result.id == result_id
            ),
            None,
        )
        if existing is None:
            raise NotFoundError(f"race result id={result_id} not found for goal id={goal.id}")

        def apply(latest: RaceResult | None) -> RaceResult:
            if latest is None:
                raise NotFoundError(f"race result id={result_id} not found for goal id={goal.id}")
            if latest.invalidated_at is not None:
                raise NotFoundError(f"race result id={result_id} not found for goal id={goal.id}")
            updated = apply_race_result_patch(latest, changes)
            # Capture the audit instant inside the lock so a delayed correction
            # cannot store a corrected_at older than a correction it merged on
            # top of.
            now = datetime.now(tz=UTC)
            return replace(
                updated,
                corrected_at=now,
                correction_reason=(
                    reason_text if reason_text is not None else updated.correction_reason
                ),
            )

        return await self._repository.apply_race_result_patch(
            goal_id=goal.id,
            result_id=result_id,
            apply=apply,
        )

    async def retract_race_result(
        self,
        *,
        goal_id: int,
        result_id: int,
        reason: str,
    ) -> RaceResult:
        """Retract one explicit result without deleting it or its activity.

        A non-blank reason is required and stored with the retraction instant.
        The row remains as historical evidence, is cleared of primary status and
        is excluded from retrospective selection, benchmark and preparation
        consumers. Retracting an already retracted result is a no-op that keeps
        the original reason. A missing or cross-goal id is rejected.
        """
        goal = await self._require_race_goal(goal_id)
        assert goal.id is not None
        if isinstance(result_id, bool) or not isinstance(result_id, int) or result_id <= 0:
            raise ValueError(f"result_id must be a positive integer, got {result_id!r}")
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("reason must be a non-blank string")
        reason_text = reason.strip()

        existing = next(
            (
                result
                for result in await self._repository.list_race_results(
                    goal.id, include_invalidated=True
                )
                if result.id == result_id
            ),
            None,
        )
        if existing is None:
            raise NotFoundError(f"race result id={result_id} not found for goal id={goal.id}")

        def apply(latest: RaceResult | None) -> RaceResult:
            if latest is None:
                raise NotFoundError(f"race result id={result_id} not found for goal id={goal.id}")
            if latest.invalidated_at is not None:
                return latest
            # Capture the retraction instant inside the lock so contention
            # cannot record an invalidated_at older than the row it retracts.
            now = datetime.now(tz=UTC)
            return replace(
                latest,
                invalidated_at=now,
                invalidation_reason=reason_text,
                is_primary=False,
                updated_at=now,
            )

        return await self._repository.apply_race_result_patch(
            goal_id=goal.id,
            result_id=result_id,
            apply=apply,
        )

    async def race_retrospective(self, *, goal_id: int) -> RaceRetrospective:
        """Return goal, course, explicit actual result and as-of preparation.

        Preparation evidence is recomputed from stored activities as of the
        race date, not from an archived readiness snapshot. Linked plan
        adherence uses stored revisions on or before that date when available.
        Both preparation and adherence read the *current* activity rows, so
        later imports, edits or deletions can change the reported history, and
        linked plans come from the current goal-plan links rather than a
        historical link record. If a historical plan or goal state cannot be
        reconstructed, a limitation or missing-data code says so. No automatic
        result match is made and no success probability is calibrated.
        """
        goal = await self._require_race_goal(goal_id)
        assert goal.id is not None
        today = self._today()
        race_date = goal.target_date
        if race_date is None or race_date > today:
            assessment_date = today
        else:
            # Race-day and post-race activities are not preparation evidence.
            # Without a race start bound, use the last full pre-race day.
            assessment_date = race_date - timedelta(days=1)
        course = await self.race_course_analysis(goal_id=goal.id, include_segments=False)
        all_results = await self._repository.list_race_results(goal.id, include_invalidated=True)
        results = tuple(result for result in all_results if result.invalidated_at is None)
        selected_result, reason = self._select_race_result(results)
        excluded_result_identities = {
            (result.activity_source, result.external_activity_id)
            for result in results
            if result.activity_source is not None and result.external_activity_id is not None
        }

        missing: set[str] = set()
        if race_date is not None and race_date > today:
            # The race has not happened. Include every revision created up to
            # now, not merely up to midnight at the start of today.
            plan_history_cutoff: datetime | None = self._now()
        elif race_date is not None:
            plan_history_cutoff = self._local_day_start(race_date)
        else:
            plan_history_cutoff = None
        limitations: list[str] = [
            "goal metadata is the current stored goal; historical goal edits are not retained",
            (
                "preparation evidence uses the last full pre-race day for a past race, "
                "otherwise the current day; it is not the readiness view the athlete saw then"
            ),
            (
                "preparation and adherence evidence is recomputed from current stored "
                "activity rows, so later imports, edits or deletions can change the "
                "historical evidence this retrospective reports"
            ),
            (
                "preparation source coverage is reconstructed from currently recorded "
                "clean activity sync intervals; it is not the synchronization state on "
                "race day, and later imports can change both observations and coverage"
            ),
            (
                "linked plans come from current goal-plan links, not a historical link "
                "record; a plan linked after the race can appear and a removed link can "
                "disappear"
            ),
            (
                "plan adherence uses the newest immutable revision created strictly "
                "before its cutoff: local midnight at the start of race day for a past "
                "or today's race because the race start time is unknown, and the "
                "current instant for a future race so earlier revisions from today are "
                "included; absent earlier history is reported, not invented"
            ),
            "a single event or small history does not calibrate success probabilities",
            "no finish-time, completion, medical or injury-risk claim is produced",
            (
                "retracted results remain listed as historical evidence in results, but "
                "they are excluded from selection, preparation-activity exclusion, feedback "
                "collection and benchmark consumers"
            ),
        ]

        if race_date is None:
            missing.add("race_date_missing")
        elif race_date > today:
            missing.add("race_not_yet_occurred")

        preparation: RacePreparationEvidence | None = None
        if race_date is not None:
            preparation = await self._race_preparation_for_goal(
                goal,
                assessment_date=assessment_date,
                excluded_identities=excluded_result_identities,
            )

        result_activities: list[RaceResultActivity] = []
        for result in results:
            if result.activity_source is None or result.external_activity_id is None:
                continue
            activity = await self._repository.get_activity_by_source(
                result.activity_source, result.external_activity_id
            )
            if activity is None:
                missing.add("linked_result_activity_not_found")
                continue
            result_activities.append(
                RaceResultActivity(
                    activity_source=result.activity_source,
                    external_activity_id=result.external_activity_id,
                    activity_id=activity.id,
                    activity_type=activity.activity_type,
                    start_time=activity.start_time,
                    distance_m=activity.distance,
                    duration_s=activity.duration,
                    elevation_gain_m=activity.elevation_gain,
                )
            )

        plan_adherence, plan_missing = await self._plan_adherence_summaries(
            goal_id=goal.id,
            race_date=race_date,
            fallback_date=today,
            history_cutoff=plan_history_cutoff,
        )
        missing.update(plan_missing)

        feedback, feedback_missing = await self._result_feedback(result_activities)
        missing.update(feedback_missing)

        return RaceRetrospective(
            goal_id=goal.id,
            event=goal.event,
            goal_type=goal.goal_type,
            goal_status=goal.status,
            race_date=race_date,
            priority=goal.priority,
            terrain=goal.terrain,
            category=goal.category,
            target_time_s=goal.target_time_s,
            expected_distance_m=goal.distance_m,
            expected_ascent_m=goal.ascent_m,
            course=course,
            results=tuple(all_results),
            selected_result=selected_result,
            selected_result_reason=reason,
            result_activities=tuple(result_activities),
            preparation_as_of_date=assessment_date,
            plan_history_cutoff=plan_history_cutoff,
            preparation=preparation,
            plan_adherence=plan_adherence,
            feedback=feedback,
            missing_data=tuple(sorted(missing)),
            limitations=tuple(limitations),
        )

    async def _require_race_goal(self, goal_id: int) -> Goal:
        if isinstance(goal_id, bool) or not isinstance(goal_id, int) or goal_id <= 0:
            raise ValueError(f"goal_id must be a positive integer, got {goal_id!r}")
        goal = await self._repository.get_goal(goal_id)
        if goal is None:
            raise NotFoundError(f"goal id={goal_id} not found")
        if goal.goal_type != "race":
            raise ValueError(f"goal id={goal_id} is not a race goal")
        return goal

    async def _race_preparation_for_goal(
        self,
        goal: Goal,
        *,
        assessment_date: date,
        excluded_identities: set[tuple[str, str]] | None = None,
    ) -> RacePreparationEvidence:
        if goal.target_date is None:
            raise ValueError(f"race goal id={goal.id} has no target_date")
        terrain = goal.terrain.strip().lower() if isinstance(goal.terrain, str) else None
        if not terrain:
            terrain = None
        recognized_terrain = terrain if terrain in SUPPORTED_RACE_TERRAINS else None
        category = goal.category.strip().lower() if isinstance(goal.category, str) else None
        if not category:
            category = None
        distance = goal.distance_m if goal.distance_m is not None and goal.distance_m > 0 else None
        start_day = assessment_date - timedelta(days=PREPARATION_HISTORY_HORIZON_DAYS - 1)
        activities = [
            activity
            for activity in await self._activities(start_day, assessment_date)
            if excluded_identities is None or activity.identity not in excluded_identities
        ]
        raw_coverage = list(
            await self._repository.list_clean_coverage("activities", timezone=self._tz)
        )
        coverage, _ = self._clip_coverage(raw_coverage, assessment_date)
        result = calculate_race_preparation_evidence(
            activities,
            race_date=goal.target_date,
            assessment_date=assessment_date,
            race_distance_m=distance,
            race_ascent_m=goal.ascent_m,
            race_terrain=recognized_terrain,
            race_category=category,
            source_coverage=coverage,
            race_goal_id=goal.id,
            tz=self._tz,
        )
        if terrain is not None and recognized_terrain is None:
            result = replace(
                result,
                missing_data=tuple(
                    sorted({*result.missing_data, "goal_terrain_not_road_or_trail"})
                ),
            )
        return result

    @staticmethod
    def _select_race_result(
        results: Sequence[RaceResult],
    ) -> tuple[RaceResult | None, str | None]:
        valid = [result for result in results if result.invalidated_at is None]
        if not valid:
            return None, "no_explicit_result_linked"
        primary = [result for result in valid if result.is_primary]
        if len(primary) == 1:
            return primary[0], None
        if len(valid) == 1:
            return valid[0], None
        return None, "multiple_results_without_primary"

    async def _plan_adherence_summaries(
        self,
        *,
        goal_id: int,
        race_date: date | None,
        fallback_date: date,
        history_cutoff: datetime | None = None,
    ) -> tuple[tuple[PlanAdherenceSummary, ...], set[str]]:
        missing: set[str] = set()
        plans = await self._repository.list_plans_for_goal(goal_id)
        if not plans:
            missing.add("no_linked_plan")
            return (), missing
        if self._plan_adherence_service is None:
            missing.add("plan_adherence_service_unavailable")
            return (), missing

        summaries: list[PlanAdherenceSummary] = []
        # A retrospective for a future race has not happened yet. Its as-of
        # context is today and its revision cutoff is "now", never the future
        # race date, or a plan revision created between today and race day
        # could be selected as if it were pre-race history. "Now" also includes
        # revisions created earlier today, which a midnight cutoff would lose.
        future_race = race_date is not None and race_date > fallback_date
        effective_race_date = min(race_date, fallback_date) if race_date is not None else None
        as_of = effective_race_date if effective_race_date is not None else fallback_date
        if history_cutoff is not None:
            cutoff = history_cutoff
        elif future_race:
            cutoff = self._now()
        elif effective_race_date is not None:
            cutoff = self._local_day_start(effective_race_date)
        else:
            cutoff = None
        for plan in plans:
            if plan.id is None or not plan.weeks:
                missing.add("linked_plan_has_no_weeks")
                continue
            if plan.current_revision == 0:
                # A legacy, unaudited plan has no plan state recorded before the
                # race. Reusing live rows would invent history.
                missing.add("plan_adherence_history_unavailable")
                continue
            if cutoff is None:
                missing.add("plan_adherence_history_unavailable")
                continue
            revision = await self._latest_plan_revision_before_cutoff(plan.id, cutoff)
            if revision is None:
                missing.add("plan_revision_not_before_race_day_cutoff")
                continue
            try:
                record = await self._repository.get_plan_revision(plan.id, revision)
            except NotFoundError:
                missing.add("plan_adherence_history_unavailable")
                continue
            snapshot = getattr(record, "snapshot", None)
            if snapshot is None:
                missing.add("plan_adherence_history_unavailable")
                continue
            try:
                historical_plan = plan_from_snapshot(snapshot)
            except KeyError, TypeError, ValueError:
                missing.add("plan_adherence_history_unavailable")
                continue
            starts = [
                week.week_start for week in historical_plan.weeks if week.week_start is not None
            ]
            if not starts:
                missing.add("linked_plan_has_no_weeks")
                continue
            start = min(starts)
            end = max(week_start + timedelta(days=6) for week_start in starts)
            if race_date is not None and race_date < start:
                missing.add("linked_plan_starts_after_race")
                continue
            if race_date is not None and race_date < end:
                end = race_date
            if (end - start).days + 1 > 366:
                missing.add("linked_plan_window_too_long")
                continue
            adherence_kwargs: dict[str, Any] = {
                "start": start,
                "end": end,
                "revision": revision,
                "as_of": as_of,
            }
            if _accepts_tz_kwarg(self._plan_adherence_service.get_plan_adherence):
                adherence_kwargs["tz"] = self._tz
            result = await self._plan_adherence_service.get_plan_adherence(
                plan.id, **adherence_kwargs
            )
            payload = getattr(result, "payload", result)
            if not isinstance(payload, dict):
                missing.add("plan_adherence_payload_unavailable")
                continue
            comparison = payload.get("comparison") or {}
            window = payload.get("window") or {}
            raw_totals = payload.get("totals")
            totals = raw_totals if isinstance(raw_totals, dict) else {}
            raw_coverage = payload.get("coverage")
            coverage = raw_coverage if isinstance(raw_coverage, dict) else {}
            summaries.append(
                PlanAdherenceSummary(
                    plan_id=plan.id,
                    title=historical_plan.title,
                    window_start=start,
                    window_end=end,
                    as_of=as_of,
                    current_revision=(
                        comparison.get("current_revision") if isinstance(comparison, dict) else None
                    ),
                    totals=totals,
                    coverage=coverage,
                    warnings=tuple(payload.get("warnings") or ()),
                )
            )
            if isinstance(window, dict) and window.get("as_of") is None:
                missing.add("plan_adherence_as_of_unavailable")
        return tuple(summaries), missing

    async def _latest_plan_revision_before_cutoff(
        self,
        plan_id: int,
        cutoff: datetime,
    ) -> int | None:
        """Return the newest revision created strictly before ``cutoff``.

        Revision rows are newest first. The caller supplies the cutoff: for a
        past or today's race it is local midnight at the start of race day
        because the race start time is unknown, so a later same-day revision is
        post-race; for a future race it is the current instant, so revisions
        created earlier today still count while later ones cannot. ``None``
        means no snapshot can reconstruct the plan before the cutoff; callers
        must not fall back to live rows.
        """
        offset = 0
        while True:
            page = await self._repository.list_plan_revisions(plan_id, limit=100, offset=offset)
            if not page:
                return None
            for revision in page:
                created_at = getattr(revision, "created_at", None)
                if created_at is None:
                    continue
                if created_at < cutoff:
                    return int(revision.revision)
            if len(page) < 100:
                return None
            offset += len(page)

    async def _result_feedback(
        self, activities: Sequence[RaceResultActivity]
    ) -> tuple[tuple[Any, ...], set[str]]:
        if not activities:
            return (), set()
        if self._activity_feedback_service is None:
            return (), {"activity_feedback_service_unavailable"}
        feedback: list[Any] = []
        seen: set[object] = set()
        for activity in activities:
            views = await self._activity_feedback_service.list_activity_feedback(
                activity_source=activity.activity_source,
                external_activity_id=activity.external_activity_id,
                limit=50,
            )
            for view in views:
                identity = getattr(view, "id", None)
                marker = identity if identity is not None else id(view)
                if marker in seen:
                    continue
                seen.add(marker)
                feedback.append(view)
        return tuple(feedback), set()
