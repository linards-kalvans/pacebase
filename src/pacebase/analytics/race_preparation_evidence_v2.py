"""Individual race-preparation evidence dimensions for a specific race goal.

This is a deterministic, pure analytics component for coaching-v2 section 3.2.
It is standalone for later application/MCP integration: it accepts stored
``Activity`` domain entities plus explicit race metadata and never reads SQL,
provider clients, streams or an MCP transport.

What it returns
---------------
Individual, independently nullable evidence dimensions (no combined score and
no success probability):

- ``distance_exposure`` — the longest single recent run versus the race
  distance, together with that same session's duration and ascent.
- ``elevation_exposure`` — the largest single-session ascent versus the race
  ascent, together with that same session's distance and duration.
- ``recent_volume`` — a 28-day running-distance window total with a per-week
  breakdown, an active-week count and a distance-measured-week count, so a
  single large week or a week of unknown-distance runs is not mistaken for
  sustained volume. Weeks are rolling seven-day buckets ending on the
  assessment date, not calendar weeks.
- ``terrain_specificity`` — recent sessions whose raw activity type matches the
  race terrain (``trailrun`` for trail, ``run`` for road), with a bounded
  newest-first snapshot list. Terrain matches without a reported distance are
  still visible; only measurable sessions can support distance-specific
  thresholds.
- ``preparation_history`` — earliest/latest session inside the explicit recent
  history horizon, history span, total running sessions and
  race-distance-equivalent session count. The equivalent count is ``None``
  when the race distance is unknown, never fabricated as zero.

Each dimension reports its own coverage. ``source_coverage`` separately
reports clean activity-sync interval coverage for the 28/90/180-day windows;
negative or partial conclusions are withheld when missing days or a missing
metric could reverse them, while supported positive evidence is retained.
``primary_limiter`` names the weakest applicable dimension (or ``None``);
``missing_data`` lists data gaps; ``limitations`` states what the module cannot
know.

Running applicability
---------------------
The module is running-specific. ``race_category`` must be supplied; only an
explicit ``"running"`` produces preparation labels. A non-running category is
reported as ``not_applicable`` and an unknown category as ``unknown``. Both
retain measured values but mark every dimension ``not_applicable`` and return
no limiter. Unknown is never promoted to running.

Session coherence
-----------------
Historical maxima are never combined across sessions. Distance exposure uses
one session's distance and reports that session's own duration and ascent.
Elevation exposure uses one session's ascent and reports that session's own
distance and duration. Terrain specificity claims ``supported`` only when a
single comparable session satisfies every applicable threshold (distance and,
for trail races with a known positive ascent, ascent). Two different sessions
cannot be added together to fake one qualifying session.

Road versus trail
-----------------
The race terrain must be supplied explicitly as ``"road"``, ``"trail"`` or
``None`` (unknown). The module never infers race surface from activity types.
Activity terrain is derived only from the raw provider type: ``trailrun`` is
trail, ``run`` is road, and every other running type (including ``treadmill``)
is terrain-unknown. Unknown terrain is reported as a data gap rather than
guessed. A trail race does not reuse a road-only distance claim, and a road
race does not receive trail-specific ascent evidence.

Horizon policy
--------------
Assessments are only produced for races occurring on or after the assessment
date and no more than ``RACE_PREPARATION_HORIZON_DAYS`` (112 days) later. A
race further in the future returns ``assessment_state="deferred_far_future"``:
measured historical values and coverage are still included for planning
context, but every dimension is marked ``not_assessed`` and no limiter is
declared. A race before the assessment date returns
``assessment_state="event_passed"`` with the same suppression. Goals remain
retrievable elsewhere; this module never fabricates readiness for them.

Windows and aggregation
-----------------------
- Evidence lookback for per-session maxima and terrain comparability is the
  90 athlete-local dates ending on, and including, the assessment date.
- Recent volume uses four rolling seven-day buckets:
  ``[D-27, D-21]``, ``[D-20, D-14]``, ``[D-13, D-7]`` and ``[D-6, D]``, where
  ``D`` is the assessment date. These are not calendar weeks; the oldest
  boundary date ``D-28`` is excluded.
- Preparation history is bounded by
  ``PREPARATION_HISTORY_HORIZON_DAYS`` (180 days) so very old sessions cannot
  establish current preparation. Sessions before that horizon are ignored.
- Distance and elevation sums are accumulated in a deterministic numeric order
  so reversing caller input cannot change floating-point totals.

Deliberate limitations
----------------------
- No finish time, completion, medical safety or injury-avoidance prediction.
- Reported ascent is only a coarse exposure proxy. Surface, technicality,
  weather, aid stations and downhill readiness are not stored or inferred.
- Expected race duration is not predicted, so a long-run duration is reported
  for context but never compared with a target finish time.
- Missing provider metrics stay ``None``; they are never defaulted to zero.
- Windows are athlete-local calendar dates, inclusive of the assessment date.
- Only activities dated on or before the assessment date are used.
- Preparation history is a bounded recent window, not the athlete's full
  lifetime history.
- When the race distance is unknown, terrain specificity cannot reach
  ``supported`` from ascent alone; it reports at most ``partial``.
- ``primary_limiter`` is derived only from ``not_supported``/``partial``
  dimensions. Missing evidence is not ranked as a performance limiter.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, tzinfo

from pacebase.domain.activity_categories import is_running_activity_type
from pacebase.domain.entities import Activity, DatasetCoverage

SCHEMA_VERSION = "1.0"
METHOD = "race_preparation_evidence_v2_individual_dimensions"

# Assessment states and dimension labels.
STATE_ASSESSED = "assessed"
STATE_DEFERRED_FAR_FUTURE = "deferred_far_future"
STATE_EVENT_PASSED = "event_passed"

ASSESSMENT_SUPPORTED = "supported"
ASSESSMENT_PARTIAL = "partial"
ASSESSMENT_NOT_SUPPORTED = "not_supported"
ASSESSMENT_INSUFFICIENT = "insufficient_evidence"
ASSESSMENT_NOT_APPLICABLE = "not_applicable"
ASSESSMENT_NOT_ASSESSED = "not_assessed"

# Running-specific applicability. The module never promotes an unknown or
# non-running race category to running.
APPLICABILITY_APPLICABLE = "applicable"
APPLICABILITY_NOT_APPLICABLE = "not_applicable"
APPLICABILITY_UNKNOWN = "unknown"

# Source interval coverage, kept separate from per-dimension metric coverage.
SOURCE_COVERAGE_COMPLETE = "complete"
SOURCE_COVERAGE_PARTIAL = "partial"
SOURCE_COVERAGE_UNKNOWN = "unknown"
SOURCE_COVERAGE_BASIS = "current_reconstruction"

# Terrain tokens. Race terrain is explicit input; activity terrain is derived.
RACE_TERRAIN_ROAD = "road"
RACE_TERRAIN_TRAIL = "trail"
SUPPORTED_RACE_TERRAINS = frozenset({RACE_TERRAIN_ROAD, RACE_TERRAIN_TRAIL})
ACTIVITY_TERRAIN_TRAILRUN = "trailrun"
ACTIVITY_TERRAIN_RUN = "run"

# Windows and bounds.
EVIDENCE_LOOKBACK_DAYS = 90
RECENT_VOLUME_WINDOW_DAYS = 28
RECENT_VOLUME_WEEKS = 4
RACE_PREPARATION_HORIZON_DAYS = 112
PREPARATION_HISTORY_HORIZON_DAYS = 180
MAX_COMPARABLE_SESSIONS = 5

# Distance and elevation exposure thresholds (ratio to the race value).
DISTANCE_SUPPORTED_RATIO = 0.75
DISTANCE_PARTIAL_RATIO = 0.5
ELEVATION_SUPPORTED_RATIO = 0.75
ELEVATION_PARTIAL_RATIO = 0.5

# Terrain-specific same-session thresholds.
TERRAIN_SUPPORTED_DISTANCE_RATIO = 0.5
TERRAIN_PARTIAL_DISTANCE_RATIO = 0.25
TERRAIN_SUPPORTED_ASCENT_RATIO = 0.5
TERRAIN_PARTIAL_ASCENT_RATIO = 0.25

# Recent sustained volume thresholds.
RECENT_VOLUME_SUPPORTED_RATIO = 1.0
RECENT_VOLUME_PARTIAL_RATIO = 0.6
RECENT_VOLUME_MIN_MEASURED_WEEKS = 3

# Preparation history thresholds.
PREP_HISTORY_SUPPORTED_DAYS = 56
PREP_HISTORY_PARTIAL_DAYS = 28
PREP_HISTORY_SUPPORTED_SESSIONS = 12
PREP_HISTORY_PARTIAL_SESSIONS = 6
RACE_EQUIVALENT_DISTANCE_RATIO = 0.75

# Deterministic limiter precedence.
_DIMENSION_ORDER: tuple[str, ...] = (
    "distance_exposure",
    "elevation_exposure",
    "recent_volume",
    "terrain_specificity",
    "preparation_history",
)

MISSING_ACTIVITY_START_TIME = "activity_start_time_missing"
MISSING_RACE_DISTANCE = "race_distance_unknown"
MISSING_RACE_ELEVATION = "race_elevation_unknown"
MISSING_RACE_TERRAIN = "race_terrain_unknown"
MISSING_NO_LOOKBACK_RUNS = "no_running_sessions_in_lookback"
MISSING_RUN_DISTANCE = "run_distance_missing_or_unusable"
MISSING_RUN_ELEVATION = "run_elevation_missing_or_unusable"
MISSING_RUN_DURATION = "run_duration_missing_or_unusable"
MISSING_NO_COMPARABLE_TERRAIN = "no_comparable_terrain_sessions"
MISSING_RACE_CATEGORY_UNKNOWN = "race_category_unknown"
MISSING_RACE_CATEGORY_NOT_RUNNING = "race_category_not_running"
MISSING_SOURCE_COVERAGE_PARTIAL = "activity_sync_coverage_partial"
MISSING_SOURCE_COVERAGE_UNKNOWN = "activity_sync_coverage_unknown"
MISSING_ASSESSMENT_SUPPRESSED = "incomplete_coverage_suppressed_assessment"

# Source interval windows reported alongside the metric-only dimension
# coverage. These are the recent-volume, evidence-lookback and preparation
# history horizons.
SOURCE_COVERAGE_WINDOWS: tuple[int, ...] = (
    RECENT_VOLUME_WINDOW_DAYS,
    EVIDENCE_LOOKBACK_DAYS,
    PREPARATION_HISTORY_HORIZON_DAYS,
)

_SOURCE_COVERAGE_LIMITATION = (
    "source interval coverage is a current reconstruction from currently "
    "recorded clean activity sync requests; it is neither an as-of race-day "
    "record nor proof that no runs were missing, and later imports can change it"
)
_NOT_APPLICABLE_LIMITATION = (
    "running-specific preparation evidence is not applicable to a non-running "
    "race goal; observed values are retained without running preparation labels"
)
_UNKNOWN_CATEGORY_LIMITATION = (
    "the race category is unknown; running-specific preparation labels are "
    "withheld until the goal is explicitly categorized as running"
)

LIMITATIONS: tuple[str, ...] = (
    "individual dimensions are evidence summaries, not a success probability",
    "no finish-time, completion, medical or injury-risk claim is produced",
    "historical maxima are never combined across sessions; each dimension reports its own session",
    "road/trail evidence derives only from explicit race terrain and raw activity type",
    "treadmill and other non-road/non-trail running types provide no terrain-specific evidence",
    (
        "reported ascent is a coarse exposure proxy; surface, technicality, weather, "
        "aid stations and downhill readiness are not inferred"
    ),
    "expected race duration is not predicted; session duration is reported without a target-time ratio",
    "missing provider metrics remain null and are never imputed as zero",
    (
        "windows use athlete-local calendar dates; the assessment date is included and "
        "the oldest boundary date is excluded"
    ),
    "only activities dated on or before the assessment date are used",
)

_DEFERRED_LIMITATION = (
    "race is beyond the preparation horizon; no readiness assessment or limiter is forced"
)
_EVENT_PASSED_LIMITATION = (
    "race date precedes the assessment date; readiness is not assessed for a past event"
)


@dataclass(frozen=True, kw_only=True)
class Coverage:
    """Coverage for one dimension.

    ``qualifying_sessions`` is the dimension's relevant denominator: lookback
    runs in each exposure or volume dimension's window, and sessions whose derived
    terrain matches the race terrain for terrain specificity. Known sessions of
    another terrain are not counted as missing terrain metrics.
    ``sessions_with_metric`` is how many qualifying sessions supplied every
    metric the dimension needs; for a trail race with a known positive ascent
    that means both distance and ascent. ``metric_coverage_ratio`` is
    ``sessions_with_metric / qualifying_sessions`` or ``None`` when the
    denominator is zero or the needed metrics cannot be matched (for example
    unknown race terrain).
    """

    window_days: int | None
    window_start: date | None
    window_end: date | None
    qualifying_sessions: int
    sessions_with_metric: int
    metric_coverage_ratio: float | None


@dataclass(frozen=True, kw_only=True)
class SourceWindowCoverage:
    """Clean source interval coverage for one preparation window.

    This is deliberately separate from :class:`Coverage`, which only counts
    retrieved sessions that supplied a metric. ``covered_days`` comes from
    recorded clean activity sync requests, ``unknown_days`` is the remainder,
    and ``basis`` discloses that the figure is a current reconstruction rather
    than an as-of race-day record.
    """

    window_days: int
    window_start: date
    window_end: date
    covered_days: int
    unknown_days: int
    total_days: int
    status: str
    basis: str = SOURCE_COVERAGE_BASIS


@dataclass(frozen=True, kw_only=True)
class SessionSnapshot:
    """Deterministic summary of the single session supporting one dimension."""

    activity_date: date
    activity_type: str
    terrain_class: str | None
    distance_m: float | None
    duration_s: int | None
    ascent_m: float | None
    source: str
    external_id: str


@dataclass(frozen=True, kw_only=True)
class DistanceExposure:
    """Longest single recent run versus the race distance."""

    assessment: str
    race_distance_m: float | None
    longest_distance_m: float | None
    distance_ratio: float | None
    longest_session: SessionSnapshot | None
    coverage: Coverage


@dataclass(frozen=True, kw_only=True)
class ElevationExposure:
    """Largest single-session ascent versus the race ascent.

    ``applicable`` is ``False`` when the race ascent is unknown or explicitly
    zero. The supporting session's distance and duration come from the same
    session as the ascent.
    """

    assessment: str
    applicable: bool
    race_ascent_m: float | None
    max_session_ascent_m: float | None
    ascent_ratio: float | None
    supporting_session: SessionSnapshot | None
    coverage: Coverage


@dataclass(frozen=True, kw_only=True)
class RecentVolume:
    """Sustained 28-day running volume with a rolling per-week breakdown.

    ``weekly_distance_m`` holds ``RECENT_VOLUME_WEEKS`` rolling seven-day
    buckets from oldest to newest, ending on the assessment date: ``[D-27,
    D-21]``, ``[D-20, D-14]``, ``[D-13, D-7]`` and ``[D-6, D]``. They are not
    calendar weeks. An entry is ``None`` when no run in that bucket reported
    distance. ``active_week_count`` counts buckets containing at least one run,
    even when its distance is missing. ``measured_week_count`` counts buckets
    with at least one usable distance; only measured weeks can satisfy the
    sustained-volume threshold, so unknown-distance runs cannot falsely support
    it. ``race_distance_ratio`` is the window total divided by the race distance
    when both are known.
    """

    assessment: str
    window_total_distance_m: float | None
    weekly_distance_m: tuple[float | None, ...]
    active_week_count: int
    measured_week_count: int
    race_distance_ratio: float | None
    coverage: Coverage


@dataclass(frozen=True, kw_only=True)
class TerrainSpecificity:
    """Comparable recent sessions that match the explicit race terrain.

    ``comparable_sessions`` is bounded and newest first. A ``supported``
    assessment requires one session satisfying every applicable threshold at
    once; ``coherent_qualifying_session`` is that session and is ``None``
    otherwise.
    """

    assessment: str
    race_terrain: str | None
    comparable_session_count: int
    comparable_sessions: tuple[SessionSnapshot, ...]
    coherent_qualifying_session: SessionSnapshot | None
    coverage: Coverage


@dataclass(frozen=True, kw_only=True)
class PreparationHistory:
    """Recent preparation history inside an explicit bounded horizon.

    Only sessions within ``PREPARATION_HISTORY_HORIZON_DAYS`` of the
    assessment date are counted, so old sessions cannot establish current
    preparation. ``race_distance_equivalent_sessions`` is ``None`` when the
    race distance is unknown; it is never fabricated as zero.
    """

    assessment: str
    earliest_session_date: date | None
    latest_session_date: date | None
    history_span_days: int | None
    total_running_sessions: int
    race_distance_equivalent_sessions: int | None
    coverage: Coverage


@dataclass(frozen=True, kw_only=True)
class RacePreparationEvidence:
    """Versioned, deterministic race-preparation evidence response."""

    schema_version: str = SCHEMA_VERSION
    method: str = METHOD
    race_goal_id: int | None = None
    race_date: date | None = None
    assessment_date: date | None = None
    days_until_race: int | None = None
    horizon_days: int = RACE_PREPARATION_HORIZON_DAYS
    assessment_state: str = STATE_ASSESSED
    race_distance_m: float | None = None
    race_ascent_m: float | None = None
    race_terrain: str | None = None
    race_category: str | None = None
    category_applicability: str = APPLICABILITY_UNKNOWN
    distance_exposure: DistanceExposure | None = None
    elevation_exposure: ElevationExposure | None = None
    recent_volume: RecentVolume | None = None
    terrain_specificity: TerrainSpecificity | None = None
    preparation_history: PreparationHistory | None = None
    source_coverage: tuple[SourceWindowCoverage, ...] = ()
    source_coverage_basis: str = SOURCE_COVERAGE_BASIS
    primary_limiter: str | None = None
    missing_data: tuple[str, ...] = ()
    limitations: tuple[str, ...] = LIMITATIONS


@dataclass(frozen=True, kw_only=True)
class _DatedActivity:
    """An in-scope running activity with derived, typed metrics."""

    activity: Activity
    local_date: date
    terrain_class: str | None
    distance_m: float | None
    duration_s: int | None
    ascent_m: float | None


# ---------------------------------------------------------------------------
# Input validation and normalization
# ---------------------------------------------------------------------------


def _finite_float(value: object) -> float | None:
    """Return a finite float, else ``None`` (rejects bool, NaN, infinities)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number):
        return None
    return number


def _positive_float(value: object) -> float | None:
    number = _finite_float(value)
    if number is None or number <= 0:
        return None
    return number


def _non_negative_float(value: object) -> float | None:
    number = _finite_float(value)
    if number is None or number < 0:
        return None
    return number


def _positive_int(value: object) -> int | None:
    number = _finite_float(value)
    if number is None or number <= 0 or number != int(number):
        return None
    return int(number)


def _require_date(value: object, label: str) -> date:
    if type(value) is not date:
        raise ValueError(f"{label} must be a date, got {value!r}")
    return value


def _normalize_race_terrain(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError(f"race_terrain must be a string or None, got {type(value).__name__}")
    token = value.strip().lower()
    if not token:
        return None
    if token not in SUPPORTED_RACE_TERRAINS:
        raise ValueError(
            f"race_terrain must be one of {sorted(SUPPORTED_RACE_TERRAINS)} or None, got {value!r}"
        )
    return token


def _activity_terrain_class(activity_type: str) -> str | None:
    """Derive activity terrain from the raw provider type only.

    ``trailrun`` is trail, ``run`` is road, and every other running type
    (including ``treadmill``) is unknown. No other inference is performed.
    """
    normalized = activity_type.strip().lower()
    if normalized == ACTIVITY_TERRAIN_TRAILRUN:
        return RACE_TERRAIN_TRAIL
    if normalized == ACTIVITY_TERRAIN_RUN:
        return RACE_TERRAIN_ROAD
    return None


def _local_date(activity: Activity, tz: tzinfo | None) -> date | None:
    """Return the athlete-local date, ``None`` when undated, reject naive datetimes."""
    start = activity.start_time
    if start is None:
        return None
    if not isinstance(start, datetime):
        raise TypeError(f"activity start_time must be a datetime, got {type(start).__name__}")
    if start.tzinfo is None:
        raise ValueError("activity start_time is naive (no tzinfo); tz-aware datetime required")
    return start.date() if tz is None else start.astimezone(tz).date()


def _within_window(local_date: date, end_day: date, days: int) -> bool:
    """True for ``end_day - days < local_date <= end_day``."""
    cutoff = end_day - timedelta(days=days)
    return cutoff < local_date <= end_day


# ---------------------------------------------------------------------------
# Source interval coverage and applicability
# ---------------------------------------------------------------------------


def _normalize_race_category(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError(f"race_category must be a string or None, got {type(value).__name__}")
    token = value.strip().lower()
    return token or None


def _category_applicability(race_category: str | None) -> str:
    if race_category is None:
        return APPLICABILITY_UNKNOWN
    if race_category == "running":
        return APPLICABILITY_APPLICABLE
    return APPLICABILITY_NOT_APPLICABLE


def _merge_source_intervals(
    coverage: Sequence[DatasetCoverage],
) -> list[tuple[date, date]]:
    intervals = [
        (item.start, item.end)
        for item in coverage
        if item.start is not None and item.end is not None
    ]
    intervals.sort()
    merged: list[tuple[date, date]] = []
    for start, end in intervals:
        if start > end:
            continue
        if merged and start <= merged[-1][1] + timedelta(days=1):
            previous_start, previous_end = merged[-1]
            merged[-1] = (previous_start, max(previous_end, end))
        else:
            merged.append((start, end))
    return merged


def _build_source_windows(
    coverage: Sequence[DatasetCoverage],
    assessment_day: date,
) -> tuple[SourceWindowCoverage, ...]:
    merged = _merge_source_intervals(coverage)
    windows: list[SourceWindowCoverage] = []
    for window_days in SOURCE_COVERAGE_WINDOWS:
        window_start = assessment_day - timedelta(days=window_days - 1)
        window_end = assessment_day
        covered = 0
        for start, end in merged:
            overlap_start = max(start, window_start)
            overlap_end = min(end, window_end)
            if overlap_start <= overlap_end:
                covered += (overlap_end - overlap_start).days + 1
        total_days = window_days
        covered = min(covered, total_days)
        unknown = total_days - covered
        if covered == 0:
            status = SOURCE_COVERAGE_UNKNOWN
        elif unknown == 0:
            status = SOURCE_COVERAGE_COMPLETE
        else:
            status = SOURCE_COVERAGE_PARTIAL
        windows.append(
            SourceWindowCoverage(
                window_days=window_days,
                window_start=window_start,
                window_end=window_end,
                covered_days=covered,
                unknown_days=unknown,
                total_days=total_days,
                status=status,
            )
        )
    return tuple(windows)


def _metric_complete(coverage: Coverage) -> bool:
    ratio = coverage.metric_coverage_ratio
    return ratio is not None and ratio >= 1.0 - 1e-12


def _suppressed_assessment(
    assessment: str,
    *,
    metric_complete: bool,
    source_complete: bool,
) -> str:
    """Downgrade a negative/partial conclusion when missing input could reverse it.

    Supported evidence is retained: an observed long run or sustained volume
    stays valid even when other days are unknown. Only ``not_supported`` and
    ``partial`` conclusions are withheld, because an unsynchronized day or a
    missing metric value could turn them into a stronger result.
    """
    if assessment not in (ASSESSMENT_NOT_SUPPORTED, ASSESSMENT_PARTIAL):
        return assessment
    if metric_complete and source_complete:
        return assessment
    return ASSESSMENT_INSUFFICIENT


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _coverage(
    *,
    window_days: int | None,
    window_start: date | None,
    window_end: date | None,
    qualifying_sessions: int,
    sessions_with_metric: int,
    ratio_known: bool = True,
) -> Coverage:
    if not ratio_known or qualifying_sessions <= 0:
        ratio: float | None = None
    else:
        ratio = sessions_with_metric / qualifying_sessions
    return Coverage(
        window_days=window_days,
        window_start=window_start,
        window_end=window_end,
        qualifying_sessions=qualifying_sessions,
        sessions_with_metric=sessions_with_metric,
        metric_coverage_ratio=ratio,
    )


def _snapshot(item: _DatedActivity) -> SessionSnapshot:
    return SessionSnapshot(
        activity_date=item.local_date,
        activity_type=item.activity.activity_type,
        terrain_class=item.terrain_class,
        distance_m=item.distance_m,
        duration_s=item.duration_s,
        ascent_m=item.ascent_m,
        source=item.activity.source,
        external_id=item.activity.external_id,
    )


def _desc_key(item: _DatedActivity) -> tuple[int, float, str, str]:
    """Deterministic newest-first ordering key; higher sorts first."""
    return (
        item.local_date.toordinal(),
        item.distance_m if item.distance_m is not None else -1.0,
        item.activity.source,
        item.activity.external_id,
    )


def _sorted_sum(values: list[float]) -> float:
    """Sum values in deterministic numeric order.

    Sorting removes caller input order from floating-point accumulation, so
    the same activity set always produces the same total.
    """
    return math.fsum(sorted(values))


def _assess_ratio(
    ratio: float | None,
    *,
    supported_ratio: float,
    partial_ratio: float,
) -> str:
    if ratio is None:
        return ASSESSMENT_INSUFFICIENT
    if ratio >= supported_ratio:
        return ASSESSMENT_SUPPORTED
    if ratio >= partial_ratio:
        return ASSESSMENT_PARTIAL
    return ASSESSMENT_NOT_SUPPORTED


# ---------------------------------------------------------------------------
# Dimension builders
# ---------------------------------------------------------------------------


def _build_distance_exposure(
    lookback: list[_DatedActivity],
    *,
    race_distance_m: float | None,
    assessment_day: date,
) -> DistanceExposure:
    qualifying = len(lookback)
    measured = [item for item in lookback if item.distance_m is not None]
    coverage = _coverage(
        window_days=EVIDENCE_LOOKBACK_DAYS,
        window_start=assessment_day - timedelta(days=EVIDENCE_LOOKBACK_DAYS - 1),
        window_end=assessment_day,
        qualifying_sessions=qualifying,
        sessions_with_metric=len(measured),
    )
    longest: _DatedActivity | None = None
    if measured:
        longest = max(
            measured,
            key=lambda item: (
                item.distance_m if item.distance_m is not None else -1.0,
                *_desc_key(item),
            ),
        )

    longest_distance = longest.distance_m if longest is not None else None
    ratio: float | None = None
    if longest_distance is not None and race_distance_m is not None:
        ratio = longest_distance / race_distance_m

    return DistanceExposure(
        assessment=_assess_ratio(
            ratio,
            supported_ratio=DISTANCE_SUPPORTED_RATIO,
            partial_ratio=DISTANCE_PARTIAL_RATIO,
        ),
        race_distance_m=race_distance_m,
        longest_distance_m=longest_distance,
        distance_ratio=ratio,
        longest_session=_snapshot(longest) if longest is not None else None,
        coverage=coverage,
    )


def _build_elevation_exposure(
    lookback: list[_DatedActivity],
    *,
    race_ascent_m: float | None,
    assessment_day: date,
) -> ElevationExposure:
    qualifying = len(lookback)
    measured = [item for item in lookback if item.ascent_m is not None]
    coverage = _coverage(
        window_days=EVIDENCE_LOOKBACK_DAYS,
        window_start=assessment_day - timedelta(days=EVIDENCE_LOOKBACK_DAYS - 1),
        window_end=assessment_day,
        qualifying_sessions=qualifying,
        sessions_with_metric=len(measured),
    )

    highest: _DatedActivity | None = None
    if measured:
        highest = max(
            measured,
            key=lambda item: (
                item.ascent_m if item.ascent_m is not None else -1.0,
                *_desc_key(item),
            ),
        )
    max_ascent = highest.ascent_m if highest is not None else None

    if race_ascent_m is None:
        # Keep the observed ascent and its session visible; only the ratio and
        # assessment are unavailable because the race reference is unknown.
        return ElevationExposure(
            assessment=ASSESSMENT_INSUFFICIENT,
            applicable=False,
            race_ascent_m=None,
            max_session_ascent_m=max_ascent,
            ascent_ratio=None,
            supporting_session=_snapshot(highest) if highest is not None else None,
            coverage=coverage,
        )

    if race_ascent_m == 0:
        return ElevationExposure(
            assessment=ASSESSMENT_NOT_APPLICABLE,
            applicable=False,
            race_ascent_m=0.0,
            max_session_ascent_m=max_ascent,
            ascent_ratio=None,
            supporting_session=None,
            coverage=coverage,
        )

    ratio: float | None = None
    if max_ascent is not None:
        ratio = max_ascent / race_ascent_m

    return ElevationExposure(
        assessment=_assess_ratio(
            ratio,
            supported_ratio=ELEVATION_SUPPORTED_RATIO,
            partial_ratio=ELEVATION_PARTIAL_RATIO,
        ),
        applicable=True,
        race_ascent_m=race_ascent_m,
        max_session_ascent_m=max_ascent,
        ascent_ratio=ratio,
        supporting_session=_snapshot(highest) if highest is not None else None,
        coverage=coverage,
    )


def _build_recent_volume(
    volume_window: list[_DatedActivity],
    *,
    race_distance_m: float | None,
    assessment_day: date,
    source_complete: bool = False,
) -> RecentVolume:
    qualifying = len(volume_window)
    measured = [item for item in volume_window if item.distance_m is not None]
    coverage = _coverage(
        window_days=RECENT_VOLUME_WINDOW_DAYS,
        window_start=assessment_day - timedelta(days=RECENT_VOLUME_WINDOW_DAYS - 1),
        window_end=assessment_day,
        qualifying_sessions=qualifying,
        sessions_with_metric=len(measured),
    )

    weekly_distance: list[float | None] = []
    active_weeks = 0
    measured_weeks = 0
    for index in range(RECENT_VOLUME_WEEKS):
        week_start = assessment_day - timedelta(days=RECENT_VOLUME_WINDOW_DAYS - 1 - 7 * index)
        week_end = week_start + timedelta(days=6)
        bucket = [item for item in volume_window if week_start <= item.local_date <= week_end]
        if bucket:
            active_weeks += 1
        distances = [item.distance_m for item in bucket if item.distance_m is not None]
        weekly_distance.append(_sorted_sum(distances) if distances else None)
        if distances:
            measured_weeks += 1

    distances_all = [item.distance_m for item in volume_window if item.distance_m is not None]
    if distances_all:
        window_total: float | None = _sorted_sum(distances_all)
    elif not volume_window and source_complete:
        # Complete clean source coverage and no stored runs is a genuine rest
        # period, not an unknown gap. Missing provider metrics still stay None.
        window_total = 0.0
    else:
        window_total = None

    ratio: float | None = None
    if window_total is not None and race_distance_m is not None:
        ratio = window_total / race_distance_m

    if ratio is None:
        assessment = ASSESSMENT_INSUFFICIENT
    elif ratio < RECENT_VOLUME_PARTIAL_RATIO:
        assessment = ASSESSMENT_NOT_SUPPORTED
    elif ratio < RECENT_VOLUME_SUPPORTED_RATIO or measured_weeks < RECENT_VOLUME_MIN_MEASURED_WEEKS:
        assessment = ASSESSMENT_PARTIAL
    else:
        assessment = ASSESSMENT_SUPPORTED

    return RecentVolume(
        assessment=assessment,
        window_total_distance_m=window_total,
        weekly_distance_m=tuple(weekly_distance),
        active_week_count=active_weeks,
        measured_week_count=measured_weeks,
        race_distance_ratio=ratio,
        coverage=coverage,
    )


def _terrain_session_supported(
    item: _DatedActivity,
    *,
    race_distance_m: float | None,
    ascent_reference_m: float | None,
) -> tuple[bool, bool]:
    """Return ``(meets_all_supported, meets_any_partial)`` for one session.

    A ``supported`` result requires every applicable reference (distance and,
    for trail races with known ascent, ascent) to pass for this same session.
    """
    supported_checks: list[bool] = []
    partial_checks: list[bool] = []

    if race_distance_m is not None:
        distance = item.distance_m
        if distance is None:
            supported_checks.append(False)
            partial_checks.append(False)
        else:
            supported_checks.append(distance >= TERRAIN_SUPPORTED_DISTANCE_RATIO * race_distance_m)
            partial_checks.append(distance >= TERRAIN_PARTIAL_DISTANCE_RATIO * race_distance_m)

    if ascent_reference_m is not None:
        ascent = item.ascent_m
        if ascent is None:
            supported_checks.append(False)
            partial_checks.append(False)
        else:
            supported_checks.append(ascent >= TERRAIN_SUPPORTED_ASCENT_RATIO * ascent_reference_m)
            partial_checks.append(ascent >= TERRAIN_PARTIAL_ASCENT_RATIO * ascent_reference_m)

    supported = bool(supported_checks) and all(supported_checks)
    partial = any(partial_checks)
    return supported, partial


def _build_terrain_specificity(
    lookback: list[_DatedActivity],
    *,
    race_terrain: str | None,
    race_distance_m: float | None,
    race_ascent_m: float | None,
    assessment_day: date,
) -> TerrainSpecificity:
    window_start = assessment_day - timedelta(days=EVIDENCE_LOOKBACK_DAYS - 1)
    window_end = assessment_day

    if race_terrain is None:
        coverage = _coverage(
            window_days=EVIDENCE_LOOKBACK_DAYS,
            window_start=window_start,
            window_end=window_end,
            qualifying_sessions=0,
            sessions_with_metric=0,
            ratio_known=False,
        )
        return TerrainSpecificity(
            assessment=ASSESSMENT_INSUFFICIENT,
            race_terrain=None,
            comparable_session_count=0,
            comparable_sessions=(),
            coherent_qualifying_session=None,
            coverage=coverage,
        )

    ascent_reference: float | None = None
    if race_terrain == RACE_TERRAIN_TRAIL and race_ascent_m is not None and race_ascent_m > 0:
        ascent_reference = race_ascent_m
    needs_distance = race_distance_m is not None
    needs_ascent = ascent_reference is not None

    def _has_required_metrics(item: _DatedActivity) -> bool:
        return not (
            (needs_distance and item.distance_m is None) or (needs_ascent and item.ascent_m is None)
        )

    terrain_matches = [item for item in lookback if item.terrain_class == race_terrain]
    terrain_matches.sort(key=_desc_key, reverse=True)
    metric_complete_matches = [item for item in terrain_matches if _has_required_metrics(item)]
    measurable = [item for item in terrain_matches if item.distance_m is not None]
    coverage = _coverage(
        window_days=EVIDENCE_LOOKBACK_DAYS,
        window_start=window_start,
        window_end=window_end,
        qualifying_sessions=len(terrain_matches),
        sessions_with_metric=len(metric_complete_matches),
        ratio_known=(needs_distance or needs_ascent),
    )

    snapshots = tuple(_snapshot(item) for item in terrain_matches[:MAX_COMPARABLE_SESSIONS])

    if not terrain_matches:
        return TerrainSpecificity(
            assessment=ASSESSMENT_INSUFFICIENT,
            race_terrain=race_terrain,
            comparable_session_count=0,
            comparable_sessions=(),
            coherent_qualifying_session=None,
            coverage=coverage,
        )

    if race_distance_m is None:
        # Distance specificity cannot be established. Ascent-only observations
        # may still support a partial terrain claim, never a supported one.
        ascent_observations = [item for item in terrain_matches if item.ascent_m is not None]
        if ascent_reference is None or not ascent_observations:
            return TerrainSpecificity(
                assessment=ASSESSMENT_INSUFFICIENT,
                race_terrain=race_terrain,
                comparable_session_count=len(terrain_matches),
                comparable_sessions=snapshots,
                coherent_qualifying_session=None,
                coverage=coverage,
            )
        max_ascent = max(
            ascent_observations,
            key=lambda item: (
                item.ascent_m if item.ascent_m is not None else -1.0,
                *_desc_key(item),
            ),
        ).ascent_m
        assessment = (
            ASSESSMENT_PARTIAL
            if max_ascent is not None
            and max_ascent >= TERRAIN_PARTIAL_ASCENT_RATIO * ascent_reference
            else ASSESSMENT_NOT_SUPPORTED
        )
        return TerrainSpecificity(
            assessment=assessment,
            race_terrain=race_terrain,
            comparable_session_count=len(terrain_matches),
            comparable_sessions=snapshots,
            coherent_qualifying_session=None,
            coverage=coverage,
        )

    if not measurable:
        # Terrain matches exist, but no usable distance means the distance
        # criterion cannot be assessed. This is a metric gap, not poor volume.
        return TerrainSpecificity(
            assessment=ASSESSMENT_INSUFFICIENT,
            race_terrain=race_terrain,
            comparable_session_count=len(terrain_matches),
            comparable_sessions=snapshots,
            coherent_qualifying_session=None,
            coverage=coverage,
        )

    supported_sessions: list[_DatedActivity] = []
    any_partial = False
    for item in terrain_matches:
        supported, partial = _terrain_session_supported(
            item,
            race_distance_m=race_distance_m,
            ascent_reference_m=ascent_reference,
        )
        if partial:
            any_partial = True
        if supported:
            supported_sessions.append(item)

    coherent: _DatedActivity | None = None
    if supported_sessions:
        coherent = max(supported_sessions, key=_desc_key)
        assessment = ASSESSMENT_SUPPORTED
    elif any_partial:
        assessment = ASSESSMENT_PARTIAL
    else:
        assessment = ASSESSMENT_NOT_SUPPORTED

    return TerrainSpecificity(
        assessment=assessment,
        race_terrain=race_terrain,
        comparable_session_count=len(terrain_matches),
        comparable_sessions=snapshots,
        coherent_qualifying_session=_snapshot(coherent) if coherent is not None else None,
        coverage=coverage,
    )


def _build_preparation_history(
    history: list[_DatedActivity],
    *,
    race_distance_m: float | None,
    history_window_start: date,
    assessment_day: date,
) -> PreparationHistory:
    total = len(history)
    with_distance = [item for item in history if item.distance_m is not None]

    earliest: date | None = None
    latest: date | None = None
    span_days: int | None = None
    if history:
        dates = [item.local_date for item in history]
        earliest = min(dates)
        latest = max(dates)
        span_days = (latest - earliest).days

    equivalent_sessions: int | None = None
    if race_distance_m is not None:
        threshold = RACE_EQUIVALENT_DISTANCE_RATIO * race_distance_m
        equivalent_sessions = sum(
            1
            for item in with_distance
            if item.distance_m is not None and item.distance_m >= threshold
        )

    if total == 0:
        assessment = ASSESSMENT_INSUFFICIENT
    elif (
        span_days is not None
        and span_days >= PREP_HISTORY_SUPPORTED_DAYS
        and total >= PREP_HISTORY_SUPPORTED_SESSIONS
    ):
        assessment = ASSESSMENT_SUPPORTED
    elif (
        span_days is not None
        and span_days >= PREP_HISTORY_PARTIAL_DAYS
        and total >= PREP_HISTORY_PARTIAL_SESSIONS
    ):
        assessment = ASSESSMENT_PARTIAL
    else:
        assessment = ASSESSMENT_NOT_SUPPORTED

    coverage = _coverage(
        window_days=PREPARATION_HISTORY_HORIZON_DAYS,
        window_start=history_window_start,
        window_end=assessment_day,
        qualifying_sessions=total,
        sessions_with_metric=len(with_distance),
    )

    return PreparationHistory(
        assessment=assessment,
        earliest_session_date=earliest,
        latest_session_date=latest,
        history_span_days=span_days,
        total_running_sessions=total,
        race_distance_equivalent_sessions=equivalent_sessions,
        coverage=coverage,
    )


def _primary_limiter(
    dimensions: dict[str, str],
) -> str | None:
    """Return the weakest performance dimension, never a data-gap label.

    ``insufficient_evidence``/``not_applicable``/``not_assessed`` are excluded:
    unknown data must not be reported as poor preparation. Only an explicit
    ``not_supported`` or ``partial`` assessment can become the limiter.
    """
    for name in _DIMENSION_ORDER:
        if dimensions[name] == ASSESSMENT_NOT_SUPPORTED:
            return name
    for name in _DIMENSION_ORDER:
        if dimensions[name] == ASSESSMENT_PARTIAL:
            return name
    return None


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def calculate_race_preparation_evidence(
    activities: Sequence[Activity],
    *,
    race_date: date,
    assessment_date: date,
    race_distance_m: float | None,
    race_ascent_m: float | None = None,
    race_terrain: str | None = None,
    race_category: str | None = None,
    source_coverage: Sequence[DatasetCoverage] | None = None,
    race_goal_id: int | None = None,
    tz: tzinfo | None = None,
) -> RacePreparationEvidence:
    """Return deterministic individual race-preparation evidence dimensions.

    ``race_distance_m`` may be ``None`` when race distance is unknown; the
    corresponding dimension becomes ``insufficient_evidence`` rather than
    guessing. ``race_ascent_m`` distinguishes ``None`` (unknown) from ``0.0``
    (explicitly flat). ``race_terrain`` must be ``"road"``, ``"trail"`` or
    ``None``; unknown terrain is reported, never inferred.

    The evidence is running-specific. ``race_category`` must be supplied by a
    caller that knows the goal category; only an explicit ``"running"``
    produces running preparation labels. A non-running category yields
    ``category_applicability="not_applicable"`` and an unknown category yields
    ``"unknown"``; both suppress every dimension label and the limiter while
    retaining measured values for retrieval. Unknown is never promoted to
    running.

    ``source_coverage`` is the clean activity sync interval list for the
    assessment windows. It is reported separately from per-dimension metric
    coverage as 28/90/180-day source windows. Negative or partial conclusions
    are downgraded to ``insufficient_evidence`` when a window is not fully
    covered or a relevant metric is missing, because an unobserved run could
    reverse them. Supported positive evidence is kept. ``None`` (or an empty
    sequence) means source coverage is unknown; unknown windows do not support
    a negative conclusion. An undated running input is likewise treated as
    possibly-reversing evidence because it cannot be placed in a window.

    Activities with a naive ``start_time`` raise ``ValueError``. Undated
    running activities are excluded and reported in ``missing_data``. The
    function is pure and deterministic for a given input and timezone.
    """
    race_date = _require_date(race_date, "race_date")
    assessment_date = _require_date(assessment_date, "assessment_date")

    if race_goal_id is not None and (
        isinstance(race_goal_id, bool) or not isinstance(race_goal_id, int) or race_goal_id <= 0
    ):
        raise ValueError(f"race_goal_id must be a positive integer or None, got {race_goal_id!r}")

    if race_distance_m is not None:
        distance = _finite_float(race_distance_m)
        if distance is None or distance <= 0:
            raise ValueError(f"race_distance_m must be positive, got {race_distance_m!r}")
        race_distance_m = distance

    if race_ascent_m is not None:
        ascent = _non_negative_float(race_ascent_m)
        if ascent is None:
            raise ValueError(f"race_ascent_m must be non-negative, got {race_ascent_m!r}")
        race_ascent_m = ascent

    normalized_terrain = _normalize_race_terrain(race_terrain)
    normalized_category = _normalize_race_category(race_category)
    applicability = _category_applicability(normalized_category)
    source_windows = _build_source_windows(source_coverage or (), assessment_date)
    source_status_by_days = {window.window_days: window.status for window in source_windows}

    running_inputs = [
        activity for activity in activities if is_running_activity_type(activity.activity_type)
    ]

    missing: set[str] = set()
    has_undated_running = False
    dated: list[_DatedActivity] = []
    for activity in running_inputs:
        local_date = _local_date(activity, tz)
        if local_date is None:
            has_undated_running = True
            missing.add(MISSING_ACTIVITY_START_TIME)
            continue
        dated.append(
            _DatedActivity(
                activity=activity,
                local_date=local_date,
                terrain_class=_activity_terrain_class(activity.activity_type),
                distance_m=_positive_float(activity.distance),
                duration_s=_positive_int(activity.duration),
                ascent_m=_non_negative_float(activity.elevation_gain),
            )
        )

    lookback = [
        item
        for item in dated
        if _within_window(item.local_date, assessment_date, EVIDENCE_LOOKBACK_DAYS)
    ]
    volume_window = [
        item
        for item in dated
        if _within_window(item.local_date, assessment_date, RECENT_VOLUME_WINDOW_DAYS)
    ]
    history_window_start = assessment_date - timedelta(days=PREPARATION_HISTORY_HORIZON_DAYS - 1)
    history = [item for item in dated if history_window_start <= item.local_date <= assessment_date]

    if race_distance_m is None:
        missing.add(MISSING_RACE_DISTANCE)
    if race_ascent_m is None:
        missing.add(MISSING_RACE_ELEVATION)
    if normalized_terrain is None:
        missing.add(MISSING_RACE_TERRAIN)
    if not lookback:
        missing.add(MISSING_NO_LOOKBACK_RUNS)
    if any(item.distance_m is None for item in lookback):
        missing.add(MISSING_RUN_DISTANCE)
    if (
        race_ascent_m is not None
        and race_ascent_m > 0
        and any(item.ascent_m is None for item in lookback)
    ):
        missing.add(MISSING_RUN_ELEVATION)
    if any(item.duration_s is None for item in lookback):
        missing.add(MISSING_RUN_DURATION)

    distance_exposure = _build_distance_exposure(
        lookback,
        race_distance_m=race_distance_m,
        assessment_day=assessment_date,
    )
    elevation_exposure = _build_elevation_exposure(
        lookback,
        race_ascent_m=race_ascent_m,
        assessment_day=assessment_date,
    )
    recent_volume = _build_recent_volume(
        volume_window,
        race_distance_m=race_distance_m,
        assessment_day=assessment_date,
        source_complete=(
            source_status_by_days.get(RECENT_VOLUME_WINDOW_DAYS) == SOURCE_COVERAGE_COMPLETE
            and not has_undated_running
        ),
    )
    terrain_specificity = _build_terrain_specificity(
        lookback,
        race_terrain=normalized_terrain,
        race_distance_m=race_distance_m,
        race_ascent_m=race_ascent_m,
        assessment_day=assessment_date,
    )
    preparation_history = _build_preparation_history(
        history,
        race_distance_m=race_distance_m,
        history_window_start=history_window_start,
        assessment_day=assessment_date,
    )

    suppressed_any = False
    if applicability == APPLICABILITY_APPLICABLE:

        def _source_complete(window_days: int) -> bool:
            return source_status_by_days.get(window_days) == SOURCE_COVERAGE_COMPLETE

        def _gate(assessment: str, *, window_days: int, metric_complete: bool) -> str:
            return _suppressed_assessment(
                assessment,
                metric_complete=metric_complete and not has_undated_running,
                source_complete=_source_complete(window_days),
            )

        gated = _gate(
            distance_exposure.assessment,
            window_days=EVIDENCE_LOOKBACK_DAYS,
            metric_complete=_metric_complete(distance_exposure.coverage),
        )
        if gated != distance_exposure.assessment:
            suppressed_any = True
            distance_exposure = replace(distance_exposure, assessment=gated)

        gated = _gate(
            elevation_exposure.assessment,
            window_days=EVIDENCE_LOOKBACK_DAYS,
            metric_complete=_metric_complete(elevation_exposure.coverage),
        )
        if gated != elevation_exposure.assessment:
            suppressed_any = True
            elevation_exposure = replace(elevation_exposure, assessment=gated)

        # No stored runs in a fully covered volume window is a genuine rest
        # period, so the zero total established by the builder is a complete
        # metric for gating purposes.
        gated = _gate(
            recent_volume.assessment,
            window_days=RECENT_VOLUME_WINDOW_DAYS,
            metric_complete=(not volume_window) or _metric_complete(recent_volume.coverage),
        )
        if gated != recent_volume.assessment:
            suppressed_any = True
            recent_volume = replace(recent_volume, assessment=gated)

        gated = _gate(
            terrain_specificity.assessment,
            window_days=EVIDENCE_LOOKBACK_DAYS,
            metric_complete=_metric_complete(terrain_specificity.coverage),
        )
        if gated != terrain_specificity.assessment:
            suppressed_any = True
            terrain_specificity = replace(terrain_specificity, assessment=gated)

        # The preparation-history label depends on session count and span, not
        # on a distance value, so a missing distance metric cannot reverse it.
        gated = _gate(
            preparation_history.assessment,
            window_days=PREPARATION_HISTORY_HORIZON_DAYS,
            metric_complete=True,
        )
        if gated != preparation_history.assessment:
            suppressed_any = True
            preparation_history = replace(preparation_history, assessment=gated)

    statuses = {window.status for window in source_windows}
    if SOURCE_COVERAGE_UNKNOWN in statuses:
        missing.add(MISSING_SOURCE_COVERAGE_UNKNOWN)
    elif SOURCE_COVERAGE_PARTIAL in statuses:
        missing.add(MISSING_SOURCE_COVERAGE_PARTIAL)
    if suppressed_any:
        missing.add(MISSING_ASSESSMENT_SUPPRESSED)

    if (
        normalized_terrain is not None
        and terrain_specificity.comparable_session_count == 0
        and lookback
    ):
        missing.add(MISSING_NO_COMPARABLE_TERRAIN)

    days_until_race = (race_date - assessment_date).days
    if days_until_race < 0:
        assessment_state = STATE_EVENT_PASSED
    elif days_until_race > RACE_PREPARATION_HORIZON_DAYS:
        assessment_state = STATE_DEFERRED_FAR_FUTURE
    else:
        assessment_state = STATE_ASSESSED

    primary_limiter: str | None = None
    limitations: tuple[str, ...] = LIMITATIONS
    if assessment_state == STATE_ASSESSED:
        primary_limiter = _primary_limiter(
            {
                "distance_exposure": distance_exposure.assessment,
                "elevation_exposure": elevation_exposure.assessment,
                "recent_volume": recent_volume.assessment,
                "terrain_specificity": terrain_specificity.assessment,
                "preparation_history": preparation_history.assessment,
            }
        )
    else:
        # Measured values and coverage remain for planning context, but no
        # readiness label or limiter is forced for a non-assessable event.
        distance_exposure = replace(distance_exposure, assessment=ASSESSMENT_NOT_ASSESSED)
        elevation_exposure = replace(elevation_exposure, assessment=ASSESSMENT_NOT_ASSESSED)
        recent_volume = replace(recent_volume, assessment=ASSESSMENT_NOT_ASSESSED)
        terrain_specificity = replace(terrain_specificity, assessment=ASSESSMENT_NOT_ASSESSED)
        preparation_history = replace(preparation_history, assessment=ASSESSMENT_NOT_ASSESSED)
        limitations = LIMITATIONS + (
            (
                _EVENT_PASSED_LIMITATION
                if assessment_state == STATE_EVENT_PASSED
                else _DEFERRED_LIMITATION
            ),
        )

    limitations = limitations + (_SOURCE_COVERAGE_LIMITATION,)

    if applicability != APPLICABILITY_APPLICABLE:
        # Keep observed measurements readable, but never emit a running
        # preparation label or limiter for a non-running or uncategorized goal.
        distance_exposure = replace(distance_exposure, assessment=ASSESSMENT_NOT_APPLICABLE)
        elevation_exposure = replace(elevation_exposure, assessment=ASSESSMENT_NOT_APPLICABLE)
        recent_volume = replace(recent_volume, assessment=ASSESSMENT_NOT_APPLICABLE)
        terrain_specificity = replace(terrain_specificity, assessment=ASSESSMENT_NOT_APPLICABLE)
        preparation_history = replace(preparation_history, assessment=ASSESSMENT_NOT_APPLICABLE)
        primary_limiter = None
        if applicability == APPLICABILITY_NOT_APPLICABLE:
            missing.add(MISSING_RACE_CATEGORY_NOT_RUNNING)
            limitations = limitations + (_NOT_APPLICABLE_LIMITATION,)
        else:
            missing.add(MISSING_RACE_CATEGORY_UNKNOWN)
            limitations = limitations + (_UNKNOWN_CATEGORY_LIMITATION,)

    return RacePreparationEvidence(
        race_goal_id=race_goal_id,
        race_date=race_date,
        assessment_date=assessment_date,
        days_until_race=days_until_race,
        assessment_state=assessment_state,
        race_distance_m=race_distance_m,
        race_ascent_m=race_ascent_m,
        race_terrain=normalized_terrain,
        race_category=normalized_category,
        category_applicability=applicability,
        distance_exposure=distance_exposure,
        elevation_exposure=elevation_exposure,
        recent_volume=recent_volume,
        terrain_specificity=terrain_specificity,
        preparation_history=preparation_history,
        source_coverage=source_windows,
        source_coverage_basis=SOURCE_COVERAGE_BASIS,
        primary_limiter=primary_limiter,
        missing_data=tuple(sorted(missing)),
        limitations=limitations,
    )
