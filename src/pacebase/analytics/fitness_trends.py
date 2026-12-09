"""Fitness trends and personal benchmarks from transparent comparable cohorts.

This module is pure: it accepts normalized activity dictionaries and calendar
input, and never touches SQL, streams, provider clients or an MCP transport.

Input contract
--------------
Each activity dictionary mirrors the normalized ``Activity`` fields
(``source``, ``external_id``, ``activity_type``, ``start_time``, ``distance``
metres, ``duration`` seconds, ``elevation_gain`` metres, ``average_hr``,
``average_pace`` seconds per kilometre, ``average_speed`` metres per second).
The current Intervals mapper always sets ``average_pace=None`` and populates
``average_speed``; pace therefore prefers a finite positive reported
``average_pace`` and otherwise derives ``1000 / average_speed``. The chosen
source is reported per window (``pace_source_counts``) and per benchmark
(``pace_source``) so a derived pace is never passed off as provider-reported.

``hr_coverage_ratio`` (0..1, optional) is the reported fraction of activity
duration with valid HR samples. It is *coverage only*, never evidence that the
effort was steady. Steady intensity requires a separate explicit
``steady_intensity_verified`` boolean supplied by the caller, and callers may
set it only when a documented method established a steady aerobic effort
(stream-based checks in
:mod:`pacebase.analytics.workout_analysis` exclude warm-up, cool-down and
interruptions and reject excessive pace/HR variability). This module treats
that boolean as an assertion; it does not validate the underlying method.
Callers must not fabricate either field, and activities without stream evidence
must omit them so the cohort stays unknown.

A cohort can claim sufficient evidence only when every contributing activity
has ``steady_intensity_verified is True``, known ``hr_coverage_ratio``, and
both window coverage medians reach ``MIN_HR_COVERAGE_RATIO``, in addition to
the sample and HR-comparability requirements. Missing or non-boolean
verification yields ``steady_intensity_evidence_unknown``; explicit ``False``
yields ``steady_intensity_not_verified``; missing coverage yields
``hr_coverage_unknown``; low coverage yields
``hr_coverage_below_threshold``. HR coverage is a necessary sampling
prerequisite, not proof of steadiness.

Trend method (``cohort_median_pace_at_comparable_effort_v3``)
------------------------------------------------------------
Activities inside the requested date range are grouped into *cohorts* that
share the same sport category, normalized raw ``activity_type`` (so ``run``,
``trailrun`` and ``treadmill`` never mix), reported-ascent terrain bucket and
duration bucket. The range is split at its calendar midpoint into an earlier
and a later window. Within each cohort and window the module reports the
median pace, median absolute deviation, median average HR, median HR coverage,
pace source counts, and sample size. Direction of change compares the medians:

- ``faster``: later median pace is at least 1% lower than earlier median pace.
- ``slower``: later median pace is at least 1% higher.
- ``unchanged``: the relative shift is smaller than that, including a
  zero-variance cohort where every pace is identical.

A comparison is labelled sufficient evidence only when both windows hold the
minimum number of qualifying activities, median average HR differs by no more
than 3 bpm, every activity supplies ``steady_intensity_verified=True``, every
activity has known HR coverage, and both window medians reach the coverage
threshold. Sample counts, dispersion, selection criteria, insufficient-evidence
reasons and unavailable adjustments are always returned. This is an
uncontrolled observational comparison, not a causal fitness claim and not a
fitted regression.

Separately, each cohort exposes a ``verified_steady_subset`` projection built
only from samples explicitly marked ``steady_intensity_verified=True`` with
known HR coverage at or above the threshold. The full-population windows and
their conservative gates are unchanged; the subset never replaces them. It is
evaluated only when both halves contain enough verified steady samples and
holds the same HR-comparability requirement. Its population window copies keep
eligible, non-steady and unknown counts visible, and its limitations state that
the subset is not representative of the complete cohort. A subset can therefore
support a direction for comparable steady sessions while the mixed cohort stays
insufficient, but that direction is never claimed for the full population or as
causal fitness improvement.

Deliberate limitations
----------------------
- No weather, route identity, surface, gradient profile, interval structure,
  cadence or power data is stored in these activity summaries, so none is
  inferred. Unknown conditions stay explicit via ``unavailable_adjustments``.
- Raw ``activity_type`` separates run/trailrun/treadmill, but stored data does
  not encode road versus trail beyond that string, and never encodes route
  identity. Reported ascent per kilometre is only a coarse terrain proxy; a
  missing elevation yields the ``unknown`` terrain bucket rather than a
  fabricated flat bucket.
- HR coverage at or above the threshold is only a sampling prerequisite.
  Steady intensity is never inferred from coverage or average HR; it requires
  the caller's explicit ``steady_intensity_verified`` assertion. Unknown
  evidence always means an insufficient result.
- The pooled legacy ``analytics/efficiency.py`` pace-versus-HR slope remains
  separately documented as confounded by terrain, duration and workout type.

Personal benchmark method (``provider_activity_summary_distance_bands_v3``)
--------------------------------------------------------------------------
Benchmarks are inferred whole-activity efforts for running only, separated by
normalized raw ``activity_type`` so ``run``, ``trailrun`` and ``treadmill``
never compete for one benchmark. An optional ``activity_type`` filter narrows
to one type. For standard nominal distances (5 km, 10 km, half marathon,
marathon) the fastest reported average pace among activities whose reported
total distance is at or above the nominal distance and within 3% above it is
returned with full provenance.
Under-distance activities are excluded rather than relabelled as the nominal
distance, and no lower tolerance band exists because a shorter effort cannot
establish a nominal-distance benchmark without segment extraction. These are
*inferred* whole-activity efforts, not measured-track certifications and not
GPS segment bests. No distance or duration interpolation and no stream
processing are performed, so segment bests and measured-track distinctions are
reported as unsupported rather than approximated. No race-time prediction is
produced.

Explicitly confirmed race results are reported separately in
``official_benchmarks``. A caller supplies already-linked result records; this
module does not match activities. Only ``finished`` results with a positive
reported elapsed time and distance qualify. The distance basis is
``official_event_distance`` only when the caller says the goal stored an
official event distance; otherwise it is ``goal_effective_distance`` and is
never presented as official. The fastest result per nominal band is selected,
with explicit goal/result provenance. No finish time is predicted.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, tzinfo
from statistics import median
from typing import Any

from pacebase.domain.activity_categories import (
    CATEGORY_ORDER,
    ActivityCategory,
    category_for_activity_type,
)

SCHEMA_VERSION = "1.0"
FITNESS_TREND_METHOD = "cohort_median_pace_at_comparable_effort_v3"
VERIFIED_STEADY_SUBSET_METHOD = "explicit_verified_steady_subset_v1"
PERSONAL_BEST_METHOD = "provider_activity_summary_distance_bands_v3"
CONFIRMED_BENCHMARK_METHOD = "linked_race_result_confirmed_benchmarks_v1"

MIN_COHORT_SAMPLE = 3
HR_COMPARABILITY_BPM = 3.0
MIN_HR_COVERAGE_RATIO = 0.90
DIRECTION_THRESHOLD_RATIO = 0.01
# The verified-steady subset may only support a direction when stream-budget
# sampling left a defensible share of each window's steady evidence known.
# Below the minimum known share, or with too large a gap between windows, the
# sampled subset is too incomplete or too asymmetric to compare.
MIN_KNOWN_STEADY_SHARE = 0.50
MAX_SUBSET_SAMPLING_ASYMMETRY = 0.34
DURATION_BUCKET_SHORT_MAX_S = 45 * 60
DURATION_BUCKET_MEDIUM_MAX_S = 90 * 60
TERRAIN_FLAT_MAX_M_PER_KM = 10.0
TERRAIN_ROLLING_MAX_M_PER_KM = 30.0
BENCHMARK_DISTANCE_TOLERANCE_RATIO = 0.03
BENCHMARK_DISTANCES_M: tuple[tuple[str, float], ...] = (
    ("5k", 5000.0),
    ("10k", 10000.0),
    ("half_marathon", 21097.5),
    ("marathon", 42195.0),
)

PACE_SOURCE_REPORTED = "average_pace"
PACE_SOURCE_DERIVED = "average_speed"

TERRAIN_FLAT = "flat"
TERRAIN_ROLLING = "rolling"
TERRAIN_HILLY = "hilly"
TERRAIN_UNKNOWN = "unknown"

DURATION_SHORT = "short"
DURATION_MEDIUM = "medium"
DURATION_LONG = "long"

DIRECTION_FASTER = "faster"
DIRECTION_SLOWER = "slower"
DIRECTION_UNCHANGED = "unchanged"

STEADY_EVIDENCE_VERIFIED = "caller_verified_steady_intensity"
STEADY_EVIDENCE_NOT_VERIFIED = "not_verified"
STEADY_EVIDENCE_UNKNOWN = "unknown"
STEADY_EVIDENCE_HR_COVERAGE_UNKNOWN = "hr_coverage_unknown"
STEADY_EVIDENCE_COVERAGE_BELOW_THRESHOLD = "coverage_below_threshold"

REASON_NO_QUALIFYING_COHORTS = "no_qualifying_cohorts"
REASON_COHORTS_INSUFFICIENT = "cohorts_insufficient_evidence"
REASON_INSUFFICIENT_EARLIER_SAMPLES = "insufficient_earlier_samples"
REASON_INSUFFICIENT_LATER_SAMPLES = "insufficient_later_samples"
REASON_MEDIAN_HR_NOT_COMPARABLE = "median_hr_not_comparable"
REASON_STEADY_INTENSITY_UNKNOWN = "steady_intensity_evidence_unknown"
REASON_STEADY_INTENSITY_NOT_VERIFIED = "steady_intensity_not_verified"
REASON_HR_COVERAGE_UNKNOWN = "hr_coverage_unknown"
REASON_HR_COVERAGE_BELOW_THRESHOLD = "hr_coverage_below_threshold"
REASON_SUBSET_SAMPLING_INCOMPLETE = "verified_steady_sampling_incomplete"
REASON_SUBSET_SAMPLING_ASYMMETRIC = "verified_steady_sampling_asymmetric"
VERIFIED_STEADY_COVERAGE_INELIGIBLE = "verified_steady_coverage_ineligible_excluded"

FITNESS_LIMITATIONS: tuple[str, ...] = (
    "uncontrolled observational comparison; change is not attributed to fitness",
    "no regression fit; direction is a median pace shift between two windows",
    "raw activity_type separates run/trailrun/treadmill but not road versus trail",
    "reported ascent per km is only a terrain proxy; routes are not identified",
    (
        "hr_coverage_ratio is a sampling prerequisite supplied by the caller; it "
        "is not evidence that an effort was steady"
    ),
    (
        "steady_intensity_verified is a caller assertion from a documented stream "
        "variability method; it is only populated when stored streams support it"
    ),
    "route, weather, surface and gradient profile are not stored and not inferred",
    "average HR only; no power or pace variability adjustment",
)

UNAVAILABLE_ADJUSTMENTS: tuple[str, ...] = (
    "weather",
    "route_identity",
    "surface",
    "gradient_profile",
    "interval_structure",
)

VERIFIED_STEADY_SUBSET_LIMITATIONS: tuple[str, ...] = (
    (
        "the subset contains only activities explicitly verified steady by the "
        "caller and with known HR coverage at or above the threshold"
    ),
    (
        "the subset is not representative of the complete cohort; non-steady and "
        "unknown activities are excluded and disclosed by count"
    ),
    (
        "uncontrolled observational comparison within the subset; pace change is "
        "not attributed to fitness"
    ),
    (
        "budget-skipped or stream-unavailable activities remain unknown and can "
        "still hide comparable steady sessions"
    ),
    (
        "a direction is withheld when too little of either window's steady evidence "
        "was observed or the two windows were sampled too asymmetrically"
    ),
)

BENCHMARK_LIMITATIONS: tuple[str, ...] = (
    "whole-activity totals only; no distance or duration interpolation",
    "reported provider distance may differ from measured course distance",
    (
        "distance bands require distance at or above nominal and within 3% above it; "
        "under-distance efforts are excluded rather than relabelled"
    ),
    (
        "confirmed benchmarks come only from explicit race-result links with a "
        "finished status and reported elapsed time; no activity is auto-matched"
    ),
    (
        "a confirmed result's distance is official only when the goal stores an "
        "official event distance; an effective GPX or legacy-unknown distance is "
        "reported as such"
    ),
    "no race-time prediction and no guarantee of future performance",
)

UNSUPPORTED_BENCHMARKS: tuple[str, ...] = (
    "official_benchmark_requires_explicit_race_result_link_and_reported_elapsed_time",
    "segment_bests_require_activity_streams",
    "measured_track_distance_not_distinguishable_from_gps_distance",
)


@dataclass(frozen=True, kw_only=True)
class FitnessTrendFilters:
    """Optional activity filters applied before cohort construction.

    ``category`` must be one of the approved domain sport categories.
    ``activity_type`` is matched case-insensitively after trimming against the
    raw normalized type, so ``run`` does not select ``trailrun``. Duration
    bounds are inclusive seconds and exclude activities with no reported
    duration.
    """

    category: str | None = None
    activity_type: str | None = None
    min_duration_s: int | None = None
    max_duration_s: int | None = None


@dataclass(frozen=True, kw_only=True)
class CohortWindowStats:
    """Deterministic summary of one cohort within one half of the range.

    ``pace_source_counts`` records how many paces were provider-reported
    (``average_pace``) versus derived from ``average_speed``. Coverage fields
    stay ``None``/zero when no activity supplied ``hr_coverage_ratio``.
    ``steady_verified_sample_count`` and ``steady_unknown_sample_count``
    separate explicit verification from missing evidence.
    ``steady_verified_eligible_sample_count`` counts only verified samples that
    also have known HR coverage at or above ``MIN_HR_COVERAGE_RATIO``; verified
    samples below that bar stay in ``steady_verified_sample_count`` but cannot
    enter the qualified subset.
    """

    label: str
    start_date: date | None = None
    end_date: date | None = None
    sample_size: int = 0
    median_pace_s_per_km: float | None = None
    pace_mad_s_per_km: float | None = None
    pace_source_counts: dict[str, int] = field(default_factory=dict)
    median_hr_bpm: float | None = None
    hr_mad_bpm: float | None = None
    covered_sample_count: int = 0
    median_hr_coverage_ratio: float | None = None
    steady_verified_sample_count: int = 0
    steady_verified_eligible_sample_count: int = 0
    steady_non_verified_sample_count: int = 0
    steady_unknown_sample_count: int = 0


@dataclass(frozen=True, kw_only=True)
class VerifiedSteadySubset:
    """Explicitly qualified projection over verified steady sessions only.

    This projection never replaces the full-population windows. It includes
    only samples with ``steady_intensity_verified is True`` and still requires
    known HR coverage at or above ``MIN_HR_COVERAGE_RATIO``, the minimum sample
    in both windows and comparable median HR. ``population_*`` windows preserve
    the complete cohort counts so excluded non-steady and unknown sessions stay
    visible. ``steady_verified_eligible_sample_count`` is the verified count
    that also has coverage at or above the threshold; the difference from
    ``steady_verified_sample_count`` is surfaced as
    ``coverage_ineligible_sample_count`` with an explicit warning. Direction is
    an observational within-subset comparison, never a claim about the full
    cohort or causal fitness change.
    """

    method: str = VERIFIED_STEADY_SUBSET_METHOD
    selection_criteria: tuple[str, ...] = ()
    population_earlier: CohortWindowStats
    population_later: CohortWindowStats
    earlier: CohortWindowStats
    later: CohortWindowStats
    coverage_ineligible_sample_count: int = 0
    pace_change_s_per_km: float | None = None
    pace_change_ratio: float | None = None
    direction: str | None = None
    sufficient_evidence: bool = False
    insufficient_reasons: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    limitations: tuple[str, ...] = VERIFIED_STEADY_SUBSET_LIMITATIONS


@dataclass(frozen=True, kw_only=True)
class CohortComparison:
    """Earlier-versus-later comparison for one comparable cohort.

    ``pace_change_s_per_km`` is ``later - earlier``: negative means the later
    window was faster. Values are reported whenever both medians exist, but
    ``sufficient_evidence`` gates interpretation. ``terrain_basis`` records
    whether the terrain bucket came from reported ascent or missing elevation.
    ``steady_intensity_evidence`` is one of ``caller_verified_steady_intensity``,
    ``not_verified``, ``unknown``, ``hr_coverage_unknown`` or
    ``coverage_below_threshold``. ``insufficient_reasons`` is empty only when
    the comparison is supported by the data.
    """

    category: ActivityCategory
    activity_type: str
    terrain: str
    terrain_basis: str
    duration_bucket: str
    selection_criteria: tuple[str, ...]
    earlier: CohortWindowStats
    later: CohortWindowStats
    pace_change_s_per_km: float | None = None
    pace_change_ratio: float | None = None
    direction: str | None = None
    steady_intensity_evidence: str = STEADY_EVIDENCE_UNKNOWN
    sufficient_evidence: bool = False
    insufficient_reasons: tuple[str, ...] = ()
    verified_steady_subset: VerifiedSteadySubset | None = None


@dataclass(frozen=True, kw_only=True)
class FitnessTrendsResult:
    """Versioned, explainable fitness-trend response.

    ``undated_activity_count`` counts activities without a usable start time
    that therefore cannot be placed in a window; they are not silently
    attributed to the requested range. The ``steady_evidence_*`` counters
    separate attempted stream reads from successful evaluations, unavailable
    evidence, budget-skipped activities and filter/scope exclusions so a bound
    never silently drops work.
    """

    schema_version: str = SCHEMA_VERSION
    method: str = FITNESS_TREND_METHOD
    start: date | None = None
    end: date | None = None
    observed_start: date | None = None
    observed_end: date | None = None
    comparison_split_date: date | None = None
    min_sample_per_window: int = MIN_COHORT_SAMPLE
    cohorts: list[CohortComparison] = field(default_factory=list)
    excluded_activity_count: int = 0
    undated_activity_count: int = 0
    future_activity_excluded_count: int = 0
    sufficient_evidence: bool = False
    insufficient_reasons: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    steady_evidence_method: str | None = None
    steady_evidence_attempted_read_count: int = 0
    steady_evidence_evaluated_activity_count: int = 0
    steady_evidence_unavailable_activity_count: int = 0
    steady_evidence_budget_skipped_activity_count: int = 0
    steady_evidence_out_of_scope_activity_count: int = 0
    steady_evidence_sampling_fraction: float | None = None
    steady_evidence_warnings: tuple[str, ...] = ()
    limitations: tuple[str, ...] = FITNESS_LIMITATIONS
    unavailable_adjustments: tuple[str, ...] = UNAVAILABLE_ADJUSTMENTS


@dataclass(frozen=True, kw_only=True)
class PersonalBest:
    """Inferred best whole-activity running effort for one nominal distance.

    ``official_result`` is ``None`` because this pure input has no race-result
    linkage; it never means "confirmed unofficial". ``distance_basis`` states
    that the distance is a provider activity total, not a measured course or
    an extracted segment. ``pace_source`` names the reported or derived pace
    input. ``candidate_count`` is the number of activities inside the band
    before the fastest was selected. ``source`` is the provider source name.
    """

    distance_label: str
    target_distance_m: float
    tolerance_ratio: float
    activity_id: int | None = None
    external_id: str | None = None
    source: str | None = None
    activity_type: str | None = None
    start_time: datetime | None = None
    distance_m: float | None = None
    duration_s: int | None = None
    pace_s_per_km: float | None = None
    pace_source: str | None = None
    average_hr: int | None = None
    candidate_count: int = 0
    evidence_type: str = "inferred"
    distance_basis: str = "provider_reported_activity_total"
    segment_derived: bool = False
    official_result: bool | None = None


@dataclass(frozen=True, kw_only=True)
class ConfirmedBenchmark:
    """An explicitly reported or official race result inside a nominal band.

    ``distance_basis`` distinguishes a caller-supplied official event distance
    from the goal's effective distance. A goal whose effective distance came
    from a GPX override or unverifiable legacy value is still user-confirmed as
    a *result*, but its distance is not called official.
    """

    distance_label: str
    target_distance_m: float
    tolerance_ratio: float
    goal_id: int
    event: str
    race_date: date | None = None
    result_id: int | None = None
    elapsed_time_s: int | None = None
    distance_m: float | None = None
    distance_basis: str = "goal_effective_distance"
    pace_s_per_km: float | None = None
    completion_status: str = "finished"
    goal_category: str | None = None
    official_result_label: str | None = None
    source: str | None = None
    evidence_type: str = "official_user_confirmed"


@dataclass(frozen=True, kw_only=True)
class PersonalBestsResult:
    """Versioned personal benchmark response with explicit provenance."""

    schema_version: str = SCHEMA_VERSION
    method: str = PERSONAL_BEST_METHOD
    category: ActivityCategory = "running"
    start: date | None = None
    end: date | None = None
    observed_start: date | None = None
    observed_end: date | None = None
    distance_tolerance_ratio: float = BENCHMARK_DISTANCE_TOLERANCE_RATIO
    stream_data_used: bool = False
    future_activity_excluded_count: int = 0
    future_result_excluded_count: int = 0
    warnings: tuple[str, ...] = ()
    benchmarks: list[PersonalBest] = field(default_factory=list)
    official_benchmarks: list[ConfirmedBenchmark] = field(default_factory=list)
    confirmed_benchmarks_method: str = CONFIRMED_BENCHMARK_METHOD
    unsupported: tuple[str, ...] = UNSUPPORTED_BENCHMARKS
    limitations: tuple[str, ...] = BENCHMARK_LIMITATIONS


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _require_aware(value: Any, label: str) -> datetime:
    if not isinstance(value, datetime):
        raise TypeError(f"{label} must be a datetime, got {type(value).__name__}")
    if value.tzinfo is None:
        raise ValueError(f"{label} is naive (no tzinfo); tz-aware datetime required")
    return value


def _local_date(value: datetime, tz: tzinfo | None) -> date:
    if tz is None:
        return value.date()
    return value.astimezone(tz).date()


def _finite_float(value: Any) -> float | None:
    """Return a finite float or ``None``; reject bool, NaN and infinities."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number):
        return None
    return number


def _positive_float(value: Any) -> float | None:
    number = _finite_float(value)
    if number is None or number <= 0:
        return None
    return number


def _positive_int(value: Any) -> int | None:
    number = _finite_float(value)
    if number is None or number <= 0 or number != int(number):
        return None
    return int(number)


def _non_negative_float(value: Any) -> float | None:
    number = _finite_float(value)
    if number is None or number < 0:
        return None
    return number


def _coverage_ratio(value: Any) -> float | None:
    number = _finite_float(value)
    if number is None or not 0.0 <= number <= 1.0:
        return None
    return number


def _normalized_activity_type(activity: dict[str, Any]) -> str:
    raw = activity.get("activity_type")
    if not isinstance(raw, str) or not raw.strip():
        return "unknown"
    return raw.strip().lower()


def _derive_pace(activity: dict[str, Any]) -> tuple[float | None, str | None]:
    """Return pace in seconds per km and its source, preferring reported pace."""
    reported = _positive_float(activity.get("average_pace"))
    if reported is not None:
        return reported, PACE_SOURCE_REPORTED
    speed = _positive_float(activity.get("average_speed"))
    if speed is None:
        return None, None
    derived = 1000.0 / speed
    if not math.isfinite(derived) or derived <= 0:
        return None, None
    return derived, PACE_SOURCE_DERIVED


def _median_or_none(values: Sequence[float]) -> float | None:
    if not values:
        return None
    return float(median(values))


def _median_absolute_deviation(values: Sequence[float]) -> float | None:
    center = _median_or_none(values)
    if center is None:
        return None
    return float(median([abs(value - center) for value in values]))


def _duration_bucket(duration_s: float) -> str:
    if duration_s <= DURATION_BUCKET_SHORT_MAX_S:
        return DURATION_SHORT
    if duration_s <= DURATION_BUCKET_MEDIUM_MAX_S:
        return DURATION_MEDIUM
    return DURATION_LONG


def _terrain_bucket(elevation_gain_m: float | None, distance_m: float) -> str:
    if elevation_gain_m is None:
        return TERRAIN_UNKNOWN
    ascent_per_km = elevation_gain_m / (distance_m / 1000.0)
    if ascent_per_km <= TERRAIN_FLAT_MAX_M_PER_KM:
        return TERRAIN_FLAT
    if ascent_per_km <= TERRAIN_ROLLING_MAX_M_PER_KM:
        return TERRAIN_ROLLING
    return TERRAIN_HILLY


def _validate_filters(filters: FitnessTrendFilters | None) -> None:
    if filters is None:
        return
    if filters.category is not None:
        if not isinstance(filters.category, str):
            raise TypeError("category filter must be a string")
        if filters.category not in CATEGORY_ORDER:
            raise ValueError(f"unknown category filter: {filters.category!r}")
    if filters.activity_type is not None:
        if not isinstance(filters.activity_type, str):
            raise TypeError("activity_type filter must be a string")
        if not filters.activity_type.strip():
            raise ValueError("activity_type filter must not be blank")
    for name, bound in (
        ("min_duration_s", filters.min_duration_s),
        ("max_duration_s", filters.max_duration_s),
    ):
        if bound is None:
            continue
        if isinstance(bound, bool) or not isinstance(bound, int):
            raise TypeError(f"{name} must be an integer")
        if bound < 0:
            raise ValueError(f"{name} must be non-negative")
    if (
        filters.min_duration_s is not None
        and filters.max_duration_s is not None
        and filters.min_duration_s > filters.max_duration_s
    ):
        raise ValueError("min_duration_s must not exceed max_duration_s")


def _passes_filters(activity: dict[str, Any], filters: FitnessTrendFilters | None) -> bool:
    if filters is None:
        return True
    if (
        filters.category is not None
        and category_for_activity_type(activity.get("activity_type")) != filters.category
    ):
        return False
    if (
        filters.activity_type is not None
        and _normalized_activity_type(activity) != filters.activity_type.strip().lower()
    ):
        return False
    duration = _positive_int(activity.get("duration"))
    if duration is None:
        return filters.min_duration_s is None and filters.max_duration_s is None
    if filters.min_duration_s is not None and duration < filters.min_duration_s:
        return False
    if filters.max_duration_s is not None:
        return duration <= filters.max_duration_s
    return True


def activity_is_in_fitness_trend_scope(
    activity: dict[str, Any], filters: FitnessTrendFilters | None = None
) -> bool:
    """Return whether an activity can enter a cohort under the active filters.

    This is the same filter predicate used by :func:`calculate_fitness_trends`.
    Application layers applying bounded stream evidence must use it before
    spending a read on an activity that the cohort calculation would exclude.
    """
    return _passes_filters(activity, filters)


@dataclass(frozen=True, kw_only=True)
class _CohortSample:
    local_date: date
    category: ActivityCategory
    activity_type: str
    terrain: str
    duration_bucket: str
    pace_s_per_km: float
    pace_source: str
    average_hr: float
    duration_s: int
    hr_coverage_ratio: float | None
    steady_intensity_verified: bool | None


@dataclass(frozen=True, kw_only=True)
class _CohortKey:
    category: ActivityCategory
    activity_type: str
    terrain: str
    duration_bucket: str


_TERRAIN_ORDER = (TERRAIN_FLAT, TERRAIN_ROLLING, TERRAIN_HILLY, TERRAIN_UNKNOWN)
_DURATION_ORDER = (DURATION_SHORT, DURATION_MEDIUM, DURATION_LONG)


def _sort_key(key: _CohortKey) -> tuple[int, str, int, int]:
    return (
        CATEGORY_ORDER.index(key.category),
        key.activity_type,
        _TERRAIN_ORDER.index(key.terrain),
        _DURATION_ORDER.index(key.duration_bucket),
    )


def _is_verified_steady_eligible(sample: _CohortSample) -> bool:
    """Return whether a sample meets the advertised verified-steady subset contract.

    Both conditions are required: an explicit caller steady verification and a
    known HR coverage ratio at or above the threshold. Steady verification alone
    is never enough to enter the qualified subset.
    """
    return (
        sample.steady_intensity_verified is True
        and sample.hr_coverage_ratio is not None
        and sample.hr_coverage_ratio >= MIN_HR_COVERAGE_RATIO
    )


def _collect_samples(
    activities: list[dict[str, Any]],
    *,
    start: date,
    end: date,
    filters: FitnessTrendFilters | None,
    tz: tzinfo | None,
) -> tuple[list[_CohortSample], int, int]:
    samples: list[_CohortSample] = []
    excluded = 0
    undated = 0
    for activity in activities:
        raw_start = activity.get("start_time")
        if raw_start is None:
            undated += 1
            continue
        local_date = _local_date(_require_aware(raw_start, "activity start_time"), tz)
        if not (start <= local_date <= end):
            continue
        if not _passes_filters(activity, filters):
            excluded += 1
            continue
        pace, pace_source = _derive_pace(activity)
        hr = _positive_float(activity.get("average_hr"))
        distance = _positive_float(activity.get("distance"))
        duration = _positive_int(activity.get("duration"))
        if (
            pace is None
            or pace_source is None
            or hr is None
            or distance is None
            or duration is None
        ):
            excluded += 1
            continue
        elevation = _non_negative_float(activity.get("elevation_gain"))
        raw_steady = activity.get("steady_intensity_verified")
        steady_verified = raw_steady if isinstance(raw_steady, bool) else None
        samples.append(
            _CohortSample(
                local_date=local_date,
                category=category_for_activity_type(activity.get("activity_type")),
                activity_type=_normalized_activity_type(activity),
                terrain=_terrain_bucket(elevation, distance),
                duration_bucket=_duration_bucket(duration),
                pace_s_per_km=pace,
                pace_source=pace_source,
                average_hr=hr,
                duration_s=duration,
                hr_coverage_ratio=_coverage_ratio(activity.get("hr_coverage_ratio")),
                steady_intensity_verified=steady_verified,
            )
        )
    return samples, excluded, undated


def _window_stats(
    label: str,
    window_samples: list[_CohortSample],
    *,
    window_start: date,
    window_end: date,
) -> CohortWindowStats:
    paces = [sample.pace_s_per_km for sample in window_samples]
    hrs = [sample.average_hr for sample in window_samples]
    coverages = [
        sample.hr_coverage_ratio
        for sample in window_samples
        if sample.hr_coverage_ratio is not None
    ]
    pace_source_counts: dict[str, int] = {}
    for sample in window_samples:
        pace_source_counts[sample.pace_source] = pace_source_counts.get(sample.pace_source, 0) + 1
    steady_verified = sum(
        1 for sample in window_samples if sample.steady_intensity_verified is True
    )
    steady_verified_eligible = sum(
        1 for sample in window_samples if _is_verified_steady_eligible(sample)
    )
    steady_non_verified = sum(
        1 for sample in window_samples if sample.steady_intensity_verified is False
    )
    steady_unknown = sum(1 for sample in window_samples if sample.steady_intensity_verified is None)
    return CohortWindowStats(
        label=label,
        start_date=window_start,
        end_date=window_end,
        sample_size=len(window_samples),
        median_pace_s_per_km=_median_or_none(paces),
        pace_mad_s_per_km=_median_absolute_deviation(paces),
        pace_source_counts=pace_source_counts,
        median_hr_bpm=_median_or_none(hrs),
        hr_mad_bpm=_median_absolute_deviation(hrs),
        covered_sample_count=len(coverages),
        median_hr_coverage_ratio=_median_or_none(coverages),
        steady_verified_sample_count=steady_verified,
        steady_verified_eligible_sample_count=steady_verified_eligible,
        steady_non_verified_sample_count=steady_non_verified,
        steady_unknown_sample_count=steady_unknown,
    )


def _select_criteria(key: _CohortKey) -> tuple[str, ...]:
    return (
        f"category={key.category}",
        f"activity_type={key.activity_type}",
        f"terrain_bucket={key.terrain} (reported ascent per km; unknown when absent)",
        f"duration_bucket={key.duration_bucket}",
        "positive reported or speed-derived average pace, distance, duration and average HR",
        (
            "sufficient evidence requires caller-verified steady intensity and known "
            "hr_coverage_ratio at or above the threshold"
        ),
    )


def _terrain_basis(terrain: str) -> str:
    if terrain == TERRAIN_UNKNOWN:
        return "elevation_gain_unavailable"
    return "reported_elevation_gain_per_km"


def _steady_evidence(earlier: CohortWindowStats, later: CohortWindowStats) -> tuple[str, list[str]]:
    reasons: list[str] = []
    if earlier.sample_size == 0 or later.sample_size == 0:
        return STEADY_EVIDENCE_UNKNOWN, reasons
    if earlier.steady_unknown_sample_count > 0 or later.steady_unknown_sample_count > 0:
        reasons.append(REASON_STEADY_INTENSITY_UNKNOWN)
        return STEADY_EVIDENCE_UNKNOWN, reasons
    if (
        earlier.steady_verified_sample_count < earlier.sample_size
        or later.steady_verified_sample_count < later.sample_size
    ):
        reasons.append(REASON_STEADY_INTENSITY_NOT_VERIFIED)
        return STEADY_EVIDENCE_NOT_VERIFIED, reasons
    if (
        earlier.covered_sample_count < earlier.sample_size
        or later.covered_sample_count < later.sample_size
    ):
        reasons.append(REASON_HR_COVERAGE_UNKNOWN)
        return STEADY_EVIDENCE_HR_COVERAGE_UNKNOWN, reasons
    if (
        earlier.median_hr_coverage_ratio is None
        or later.median_hr_coverage_ratio is None
        or earlier.median_hr_coverage_ratio < MIN_HR_COVERAGE_RATIO
        or later.median_hr_coverage_ratio < MIN_HR_COVERAGE_RATIO
    ):
        reasons.append(REASON_HR_COVERAGE_BELOW_THRESHOLD)
        return STEADY_EVIDENCE_COVERAGE_BELOW_THRESHOLD, reasons
    return STEADY_EVIDENCE_VERIFIED, reasons


def _subset_selection_criteria(key: _CohortKey, min_sample_per_window: int) -> tuple[str, ...]:
    return (
        f"category={key.category}",
        f"activity_type={key.activity_type}",
        f"terrain_bucket={key.terrain} (reported ascent per km; unknown when absent)",
        f"duration_bucket={key.duration_bucket}",
        "steady_intensity_verified=true from the caller's documented stream variability gate",
        "known hr_coverage_ratio at or above the threshold",
        f"at least {min_sample_per_window} eligible verified steady activities in each half",
        "non-steady, unknown and coverage-ineligible sessions are excluded and counted",
    )


def _known_steady_share(population: CohortWindowStats) -> float | None:
    """Return the share of a window whose steady evidence was actually known.

    Budget-skipped and stream-unavailable sessions stay in the population with
    unknown steady evidence. A low share means the verified subset was drawn
    from a small, possibly biased slice rather than the cohort.
    """
    if population.sample_size <= 0:
        return None
    known = population.steady_verified_sample_count + population.steady_non_verified_sample_count
    return known / population.sample_size


def _verified_steady_subset(
    key: _CohortKey,
    cohort_samples: list[_CohortSample],
    *,
    population_earlier: CohortWindowStats,
    population_later: CohortWindowStats,
    start: date,
    split: date,
    end: date,
    min_sample_per_window: int,
) -> VerifiedSteadySubset:
    earlier_samples = [
        sample
        for sample in cohort_samples
        if sample.local_date <= split and _is_verified_steady_eligible(sample)
    ]
    later_samples = [
        sample
        for sample in cohort_samples
        if sample.local_date > split and _is_verified_steady_eligible(sample)
    ]
    earlier = _window_stats("earlier", earlier_samples, window_start=start, window_end=split)
    later = _window_stats(
        "later", later_samples, window_start=split + timedelta(days=1), window_end=end
    )

    reasons: list[str] = []
    if earlier.sample_size < min_sample_per_window:
        reasons.append(REASON_INSUFFICIENT_EARLIER_SAMPLES)
    if later.sample_size < min_sample_per_window:
        reasons.append(REASON_INSUFFICIENT_LATER_SAMPLES)
    earlier_share = _known_steady_share(population_earlier)
    later_share = _known_steady_share(population_later)
    if earlier_share is not None and later_share is not None:
        # A direction from a sampled subset is only defensible when enough of
        # each window's steady evidence was observed and both windows were
        # sampled similarly. Severe incompleteness or asymmetry can otherwise
        # turn an unrepresentative slice into a confident-looking direction.
        if min(earlier_share, later_share) < MIN_KNOWN_STEADY_SHARE:
            reasons.append(REASON_SUBSET_SAMPLING_INCOMPLETE)
        if abs(earlier_share - later_share) > MAX_SUBSET_SAMPLING_ASYMMETRY:
            reasons.append(REASON_SUBSET_SAMPLING_ASYMMETRIC)
    if (
        earlier.median_hr_bpm is not None
        and later.median_hr_bpm is not None
        and abs(later.median_hr_bpm - earlier.median_hr_bpm) > HR_COMPARABILITY_BPM
    ):
        reasons.append(REASON_MEDIAN_HR_NOT_COMPARABLE)

    coverage_ineligible = (
        population_earlier.steady_verified_sample_count
        - population_earlier.steady_verified_eligible_sample_count
    ) + (
        population_later.steady_verified_sample_count
        - population_later.steady_verified_eligible_sample_count
    )
    warnings = (VERIFIED_STEADY_COVERAGE_INELIGIBLE,) if coverage_ineligible > 0 else ()

    pace_change: float | None = None
    pace_change_ratio: float | None = None
    direction: str | None = None
    if earlier.median_pace_s_per_km is not None and later.median_pace_s_per_km is not None:
        pace_change = later.median_pace_s_per_km - earlier.median_pace_s_per_km
        pace_change_ratio = pace_change / earlier.median_pace_s_per_km
        if abs(pace_change_ratio) < DIRECTION_THRESHOLD_RATIO:
            direction = DIRECTION_UNCHANGED
        elif pace_change_ratio < 0:
            direction = DIRECTION_FASTER
        else:
            direction = DIRECTION_SLOWER

    sufficient = not reasons
    return VerifiedSteadySubset(
        selection_criteria=_subset_selection_criteria(key, min_sample_per_window),
        population_earlier=population_earlier,
        population_later=population_later,
        earlier=earlier,
        later=later,
        coverage_ineligible_sample_count=coverage_ineligible,
        pace_change_s_per_km=pace_change,
        pace_change_ratio=pace_change_ratio,
        direction=direction if sufficient else None,
        sufficient_evidence=sufficient,
        insufficient_reasons=tuple(reasons),
        warnings=warnings,
    )


def _compare_cohort(
    key: _CohortKey,
    cohort_samples: list[_CohortSample],
    *,
    start: date,
    split: date,
    end: date,
    min_sample_per_window: int,
) -> CohortComparison:
    earlier_samples = [sample for sample in cohort_samples if sample.local_date <= split]
    later_samples = [sample for sample in cohort_samples if sample.local_date > split]
    earlier = _window_stats("earlier", earlier_samples, window_start=start, window_end=split)
    later = _window_stats(
        "later", later_samples, window_start=split + timedelta(days=1), window_end=end
    )

    reasons: list[str] = []
    if earlier.sample_size < min_sample_per_window:
        reasons.append(REASON_INSUFFICIENT_EARLIER_SAMPLES)
    if later.sample_size < min_sample_per_window:
        reasons.append(REASON_INSUFFICIENT_LATER_SAMPLES)

    steady_evidence, steady_reasons = _steady_evidence(earlier, later)
    reasons.extend(steady_reasons)

    pace_change: float | None = None
    pace_change_ratio: float | None = None
    direction: str | None = None
    if earlier.median_pace_s_per_km is not None and later.median_pace_s_per_km is not None:
        pace_change = later.median_pace_s_per_km - earlier.median_pace_s_per_km
        pace_change_ratio = pace_change / earlier.median_pace_s_per_km
        if abs(pace_change_ratio) < DIRECTION_THRESHOLD_RATIO:
            direction = DIRECTION_UNCHANGED
        elif pace_change_ratio < 0:
            direction = DIRECTION_FASTER
        else:
            direction = DIRECTION_SLOWER

    if (
        earlier.median_hr_bpm is not None
        and later.median_hr_bpm is not None
        and abs(later.median_hr_bpm - earlier.median_hr_bpm) > HR_COMPARABILITY_BPM
    ):
        reasons.append(REASON_MEDIAN_HR_NOT_COMPARABLE)

    sufficient = not reasons
    return CohortComparison(
        category=key.category,
        activity_type=key.activity_type,
        terrain=key.terrain,
        terrain_basis=_terrain_basis(key.terrain),
        duration_bucket=key.duration_bucket,
        selection_criteria=_select_criteria(key),
        earlier=earlier,
        later=later,
        pace_change_s_per_km=pace_change,
        pace_change_ratio=pace_change_ratio,
        direction=direction if sufficient else None,
        steady_intensity_evidence=steady_evidence,
        sufficient_evidence=sufficient,
        insufficient_reasons=tuple(reasons),
        verified_steady_subset=_verified_steady_subset(
            key,
            cohort_samples,
            population_earlier=earlier,
            population_later=later,
            start=start,
            split=split,
            end=end,
            min_sample_per_window=min_sample_per_window,
        ),
    )


# ---------------------------------------------------------------------------
# Public calculations
# ---------------------------------------------------------------------------


def calculate_fitness_trends(
    activities: list[dict[str, Any]],
    *,
    start: date,
    end: date,
    filters: FitnessTrendFilters | None = None,
    tz: tzinfo | None = None,
    min_sample_per_window: int = MIN_COHORT_SAMPLE,
) -> FitnessTrendsResult:
    """Compare comparable cohorts between the earlier and later half of a range.

    ``start`` and ``end`` are inclusive athlete-local calendar dates. The
    midpoint is ``start + (end - start) // 2`` days; the earlier window ends
    at that date and the later window begins the following day, so every
    in-range date belongs to exactly one window. Naive activity start times
    raise ``ValueError``; non-datetime start times raise ``TypeError``.

    ``steady_intensity_verified`` and ``hr_coverage_ratio`` are required for a
    sufficient steady-intensity claim; coverage alone is never treated as
    steadiness evidence. Activities without a start time increment
    ``undated_activity_count`` and are never assigned a window.
    """
    if start > end:
        raise ValueError("start must not be after end")
    if min_sample_per_window < 1:
        raise ValueError("min_sample_per_window must be at least 1")
    _validate_filters(filters)

    split = start + timedelta(days=(end - start).days // 2)
    samples, excluded, undated = _collect_samples(
        activities, start=start, end=end, filters=filters, tz=tz
    )

    grouped: dict[_CohortKey, list[_CohortSample]] = {}
    for sample in samples:
        key = _CohortKey(
            category=sample.category,
            activity_type=sample.activity_type,
            terrain=sample.terrain,
            duration_bucket=sample.duration_bucket,
        )
        grouped.setdefault(key, []).append(sample)

    cohorts = [
        _compare_cohort(
            key,
            grouped[key],
            start=start,
            split=split,
            end=end,
            min_sample_per_window=min_sample_per_window,
        )
        for key in sorted(grouped, key=_sort_key)
    ]

    if not cohorts:
        overall_reasons: tuple[str, ...] = (REASON_NO_QUALIFYING_COHORTS,)
    elif not any(cohort.sufficient_evidence for cohort in cohorts):
        overall_reasons = (REASON_COHORTS_INSUFFICIENT,)
    else:
        overall_reasons = ()

    return FitnessTrendsResult(
        start=start,
        end=end,
        comparison_split_date=split,
        min_sample_per_window=min_sample_per_window,
        cohorts=cohorts,
        excluded_activity_count=excluded,
        undated_activity_count=undated,
        sufficient_evidence=any(cohort.sufficient_evidence for cohort in cohorts),
        insufficient_reasons=overall_reasons,
    )


def _benchmark_candidates(
    activities: list[dict[str, Any]],
    *,
    category: ActivityCategory,
    activity_type: str | None,
    start: date | None,
    end: date | None,
    tz: tzinfo | None,
) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    for activity in activities:
        if category_for_activity_type(activity.get("activity_type")) != category:
            continue
        normalized_type = _normalized_activity_type(activity)
        if activity_type is not None and normalized_type != activity_type:
            continue
        raw_start = activity.get("start_time")
        if raw_start is not None:
            local_date = _local_date(_require_aware(raw_start, "activity start_time"), tz)
            if start is not None and local_date < start:
                continue
            if end is not None and local_date > end:
                continue
        elif start is not None or end is not None:
            continue
        distance = _positive_float(activity.get("distance"))
        duration = _positive_int(activity.get("duration"))
        pace, pace_source = _derive_pace(activity)
        if distance is None or duration is None or pace is None or pace_source is None:
            continue
        candidates.append(
            {
                "activity": activity,
                "activity_type": normalized_type,
                "distance": distance,
                "duration": duration,
                "pace": pace,
                "pace_source": pace_source,
            }
        )
    return candidates


def _validate_tolerance_ratio(value: float) -> None:
    number = _finite_float(value)
    if number is None or not 0.0 <= number < 1.0:
        raise ValueError("distance_tolerance_ratio must be a finite value in [0, 1)")


def _validate_activity_type_filter(value: str | None) -> None:
    if value is None:
        return
    if not isinstance(value, str):
        raise TypeError("activity_type must be a string")
    if not value.strip():
        raise ValueError("activity_type must not be blank")


def _confirmed_benchmarks(
    records: Sequence[Mapping[str, Any]] | None,
    *,
    start: date | None,
    end: date | None,
    distance_tolerance_ratio: float,
) -> list[ConfirmedBenchmark]:
    """Return the best comparable-pace confirmed result per nominal band.

    Only explicit ``finished`` results with a positive reported elapsed time
    and distance are considered. Running-only scope requires a goal category
    that is exactly ``running`` (case-insensitive); missing or other category
    values are excluded rather than assumed and the goal is not modified.
    Within one nominal band, results
    are ranked by pace, not raw elapsed time, because band members can have
    different measured distances. No activity is matched and no distance is
    interpolated.
    """
    if records is None:
        return []
    grouped: dict[str, list[ConfirmedBenchmark]] = {}
    for record in records:
        if not isinstance(record, Mapping):
            raise TypeError("confirmed results must be mappings")
        goal_category = record.get("goal_category")
        if not isinstance(goal_category, str) or goal_category.strip().lower() != "running":
            # An unknown or non-running goal category is not proven running, so
            # it cannot enter a running-only benchmark list.
            continue
        status = record.get("completion_status")
        if not isinstance(status, str) or status.strip().lower() != "finished":
            continue
        elapsed = _positive_int(record.get("elapsed_time_s"))
        distance = _positive_float(record.get("distance_m"))
        race_date = record.get("race_date")
        if elapsed is None or distance is None or type(race_date) is not date:
            continue
        if start is not None and race_date < start:
            continue
        if end is not None and race_date > end:
            continue
        goal_id = _positive_int(record.get("goal_id"))
        if goal_id is None:
            continue
        event_value = record.get("event")
        event = event_value if isinstance(event_value, str) else ""
        basis_value = record.get("distance_basis")
        distance_basis = (
            basis_value
            if basis_value in {"official_event_distance", "goal_effective_distance"}
            else "goal_effective_distance"
        )
        result_id = _positive_int(record.get("result_id"))
        source_value = record.get("source")
        source = source_value if isinstance(source_value, str) else None
        official_label_value = record.get("official_result_label")
        official_label = official_label_value if isinstance(official_label_value, str) else None
        category_value = record.get("goal_category")
        category = category_value if isinstance(category_value, str) else None
        pace = elapsed / (distance / 1000.0)
        if not math.isfinite(pace):
            # Extreme but finite inputs can overflow the pace division. Never
            # publish a non-finite benchmark.
            continue
        for label, target in BENCHMARK_DISTANCES_M:
            upper = target * (1.0 + distance_tolerance_ratio)
            if not target <= distance <= upper:
                continue
            grouped.setdefault(label, []).append(
                ConfirmedBenchmark(
                    distance_label=label,
                    target_distance_m=target,
                    tolerance_ratio=distance_tolerance_ratio,
                    goal_id=goal_id,
                    event=event,
                    race_date=race_date,
                    result_id=result_id,
                    elapsed_time_s=elapsed,
                    distance_m=distance,
                    distance_basis=distance_basis,
                    pace_s_per_km=pace,
                    completion_status="finished",
                    goal_category=category,
                    official_result_label=official_label,
                    source=source,
                )
            )
    best: list[ConfirmedBenchmark] = []
    for label, candidates in grouped.items():
        # A nominal band can contain different measured distances. Rank by
        # comparable pace, not raw elapsed time, so a slightly longer course is
        # not ranked by simply finishing later in wall-clock seconds.
        fastest = min(
            candidates,
            key=lambda item: (
                item.pace_s_per_km if item.pace_s_per_km is not None else math.inf,
                (item.distance_m or 0.0) - item.target_distance_m,
                item.goal_id,
                item.result_id or 0,
            ),
        )
        best.append(fastest)
    best.sort(key=lambda item: (item.target_distance_m, item.goal_id, item.result_id or 0))
    return best


def calculate_personal_bests(
    activities: list[dict[str, Any]],
    *,
    category: str = "running",
    activity_type: str | None = None,
    start: date | None = None,
    end: date | None = None,
    tz: tzinfo | None = None,
    distance_tolerance_ratio: float = BENCHMARK_DISTANCE_TOLERANCE_RATIO,
    confirmed_results: Sequence[Mapping[str, Any]] | None = None,
) -> PersonalBestsResult:
    """Return inferred and explicitly confirmed best efforts for standard distances.

    Only running activities are supported; any other ``category`` raises
    ``ValueError``. Inferred benchmarks are separated by normalized raw
    ``activity_type`` so run, trailrun and treadmill never compete; an optional
    ``activity_type`` string narrows the result to one type. Only activities
    with positive finite reported distance, strictly integral duration and a
    reported or speed-derived average pace qualify. When ``start``/``end`` are
    supplied they are inclusive athlete-local dates and activities without a
    start time are ignored. A nominal distance band accepts activities whose
    reported distance is at or above the nominal distance and no more than
    ``distance_tolerance_ratio`` above it; the fastest average pace wins, with
    distance error then external id as deterministic tie-breakers. No
    interpolation, stream segment extraction or time prediction is performed.

    ``confirmed_results`` carries explicitly linked race results supplied by
    the caller. Only ``finished`` rows with a reported elapsed time and distance
    from a running goal produce ``official_benchmarks``; the best comparable
    pace per band wins, not raw elapsed time. A result's ``distance_basis``
    distinguishes an official event distance from the goal's effective value.
    No activity is auto-matched.
    """
    if not isinstance(category, str) or category != "running":
        raise ValueError("personal pace benchmarks are supported only for running")
    if start is not None and end is not None and start > end:
        raise ValueError("start must not be after end")
    _validate_tolerance_ratio(distance_tolerance_ratio)
    _validate_activity_type_filter(activity_type)
    normalized_type_filter = activity_type.strip().lower() if activity_type is not None else None

    typed_category: ActivityCategory = "running"
    candidates = _benchmark_candidates(
        activities,
        category=typed_category,
        activity_type=normalized_type_filter,
        start=start,
        end=end,
        tz=tz,
    )

    grouped: dict[str, list[dict[str, Any]]] = {}
    for candidate in candidates:
        grouped.setdefault(candidate["activity_type"], []).append(candidate)

    benchmarks: list[PersonalBest] = []
    for benchmark_type in sorted(grouped):
        type_candidates = grouped[benchmark_type]
        for label, target in BENCHMARK_DISTANCES_M:
            upper = target * (1.0 + distance_tolerance_ratio)
            in_band = [
                candidate
                for candidate in type_candidates
                if target <= candidate["distance"] <= upper
            ]
            if not in_band:
                continue
            best = min(
                in_band,
                key=lambda candidate: (
                    candidate["pace"],
                    candidate["distance"] - target,
                    str(candidate["activity"].get("external_id") or ""),
                ),
            )
            activity = best["activity"]
            raw_hr = activity.get("average_hr")
            source = activity.get("source")
            benchmarks.append(
                PersonalBest(
                    distance_label=label,
                    target_distance_m=target,
                    tolerance_ratio=distance_tolerance_ratio,
                    activity_id=(
                        activity.get("id") if isinstance(activity.get("id"), int) else None
                    ),
                    external_id=(
                        activity.get("external_id")
                        if isinstance(activity.get("external_id"), str)
                        else None
                    ),
                    source=source if isinstance(source, str) else None,
                    activity_type=benchmark_type,
                    start_time=(
                        activity.get("start_time")
                        if isinstance(activity.get("start_time"), datetime)
                        else None
                    ),
                    distance_m=best["distance"],
                    duration_s=best["duration"],
                    pace_s_per_km=best["pace"],
                    pace_source=best["pace_source"],
                    average_hr=(int(raw_hr) if _finite_float(raw_hr) is not None else None),
                    candidate_count=len(in_band),
                )
            )

    return PersonalBestsResult(
        category=typed_category,
        distance_tolerance_ratio=distance_tolerance_ratio,
        benchmarks=benchmarks,
        official_benchmarks=_confirmed_benchmarks(
            confirmed_results,
            start=start,
            end=end,
            distance_tolerance_ratio=distance_tolerance_ratio,
        ),
    )
