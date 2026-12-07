"""Deterministic individual workout summary and stream analysis.

This is a pure analytics module. It consumes an :class:`Activity` and the
already-persisted :class:`ActivityStream` samples returned by the activity
repository; it performs no I/O and never calls a provider.

Units and semantics
-------------------
* ``Activity.duration`` is treated as elapsed provider duration (seconds).
  Moving time is not inferred when the provider does not expose it.
* ``Activity.distance`` and ``Activity.elevation_gain`` are metres.
* ``Activity.average_pace`` and every ``"pace"`` stream value are seconds per
  kilometre. A ``"pace"`` stream value is the instantaneous left-anchored
  sample for the interval that follows it.
* ``Activity.average_speed`` and all calculated speeds are metres per second.
* Heart-rate values are beats per minute.

Stream calculations
-------------------
Streams are aligned by exact timestamp only. No interpolation or nearest
neighbour filling is performed, because either would invent measurements.
Variable sample spacing is handled by time-weighting every interval with its
actual duration.

An interval between adjacent samples longer than ``gap_threshold_s`` is
treated as an unobserved sampling gap. A gap may be a pause, a sensor dropout,
or merely sparse sampling; stored domain data cannot distinguish them. Its
duration is reported as excluded unobserved time and is not included in
covered duration, time-weighted averages, distance, segments, or decoupling.
Missing samples are therefore visible as reduced coverage, not silently
interpolated.

Aerobic decoupling
------------------
Decoupling is never inferred from workout type alone. The module cannot prove
steady effort, interval absence, or terrain homogeneity from stored activity
and stream fields. It emits a decoupling estimate only when the caller passes
:class:`SteadyStateSuitability` with an explicit non-empty evidence source and
all suitability flags established. Otherwise decoupling stays ``None`` with
``decoupling_suitability_not_established``.

When suitability is explicitly established:

* intervals longer than ``gap_threshold_s`` are omitted;
* the first and last ``warmup_fraction``/``cooldown_fraction`` of covered
  time are omitted;
* the remaining window must itself reach ``decoupling_min_duration_s``;
* the remaining window is split into two equal-time halves;
* for each half, efficiency is ``(distance_m / time_s) / mean_hr_bpm``;
* ``decoupling_percent = (first_efficiency - second_efficiency) /
  first_efficiency * 100``.

Positive decoupling therefore means the second half produced less speed per
beat than the first half. This is a descriptive calculation, not a diagnosis.
Callers must not establish suitability from guessed intent or terrain. The
result reports ``suitability_trust='caller_attested_not_verified'``: Pacebase
validates the evidence shape but does not verify the claim from stored data.

Data quality and eligibility
----------------------------
Each optional result is independently nullable and every rejection is paired
with a stable reason code. The summary is always available even when streams
are absent. Missing provider metrics remain ``None`` and are listed in
``missing_fields``; they are never replaced with zero.

``StreamDataQuality.missing`` reports absent raw inputs. ``inapplicable``
reports optional outputs that were not emitted because of missing data,
unsupported conditions, or unestablished suitability.

This module does not label a workout successful, diagnose overtraining,
predict injury, prescribe training, or calculate a calibrated probability.
"""

from __future__ import annotations

import math
import statistics
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from itertools import pairwise
from typing import Final

from pacebase.analytics.intensity_distribution_v2 import (
    IntensityDistribution,
    calculate_activity_intensity_distribution,
)
from pacebase.domain.activity_categories import is_running_activity_type
from pacebase.domain.entities import Activity, ActivityStream, PlannedWorkout, TrainingZone

SCHEMA_VERSION: Final = "1.0"
METHOD: Final = "workout_analysis_v1"
DECOUPLING_METHOD: Final = "speed_hr_efficiency_halves_v1"
DECOUPLING_SIGN_CONVENTION: Final = "positive_means_second_half_lower_efficiency"

# Stable reason codes. Values are part of the response contract.
REASON_UNSUPPORTED_SPORT: Final = "unsupported_sport_for_streams"
REASON_NO_STREAMS: Final = "no_streams"
REASON_MISSING_HR_STREAM: Final = "missing_hr_stream"
REASON_MISSING_PACE_STREAM: Final = "missing_pace_stream"
REASON_NO_VALID_HR_SAMPLES: Final = "no_valid_hr_samples"
REASON_NO_VALID_PACE_SAMPLES: Final = "no_valid_pace_samples"
REASON_INVALID_HR_SAMPLES: Final = "invalid_hr_samples"
REASON_INVALID_PACE_SAMPLES: Final = "invalid_pace_samples"
REASON_HR_OUTSIDE_CONFIGURED_BOUNDS: Final = "hr_outside_configured_bounds"
REASON_INVALID_STREAM_TIMESTAMPS: Final = "invalid_stream_timestamps"
REASON_DUPLICATE_STREAM_TIMESTAMPS: Final = "duplicate_stream_timestamps"
REASON_NON_MONOTONIC_STREAM_TIMESTAMPS: Final = "non_monotonic_stream_timestamps"
REASON_INSUFFICIENT_HR_SAMPLES: Final = "insufficient_hr_samples"
REASON_INSUFFICIENT_PACE_SAMPLES: Final = "insufficient_pace_samples"
REASON_INSUFFICIENT_HR_DURATION: Final = "insufficient_hr_duration"
REASON_INSUFFICIENT_PACE_DURATION: Final = "insufficient_pace_duration"
REASON_PACE_NUMERICALLY_UNUSABLE: Final = "pace_numerically_unusable"
REASON_STREAMS_MISALIGNED: Final = "stream_timestamps_misaligned"
REASON_INSUFFICIENT_ALIGNED_SAMPLES: Final = "insufficient_aligned_samples"
REASON_INSUFFICIENT_DECOUPLING_DURATION: Final = "insufficient_decoupling_duration"
REASON_DECOUPLING_SUITABILITY_NOT_ESTABLISHED: Final = "decoupling_suitability_not_established"
REASON_DECOUPLING_NOT_IDENTIFIABLE: Final = "decoupling_not_identifiable"

# The suitability object is caller-supplied. Pacebase validates its shape but
# cannot verify terrain, intent or interval absence from the stored activity
# trace, so every emitted result states that trust level explicitly.
SUITABILITY_TRUST_CALLER_ATTESTED: Final = "caller_attested_not_verified"

# Decoupling eligibility evidence (coaching-v2 section 2.1). Activity rows carry
# no route geometry and streams carry no elevation samples. A stored goal GPX
# cannot be tied to the recorded activity trace, so the integration cannot
# establish course identity or terrain homogeneity. Without an explicit caller
# opt-in, decoupling stays unavailable in the application read. The pure module
# still accepts explicit caller evidence; the application validates its shape
# and reports the attestation trust level rather than presenting it as verified.
REASON_DECOUPLING_ACTIVITY_ROUTE_EVIDENCE_UNAVAILABLE: Final = (
    "decoupling_activity_route_evidence_unavailable"
)
REASON_FOREIGN_STREAM_IDS_IGNORED: Final = "foreign_activity_stream_ids_ignored"
REASON_SEGMENTS_EXCEED_RESOURCE_LIMIT: Final = "segments_exceed_resource_limit"

# Per-activity time-in-zone availability (coaching-v2 section 2.1). Time in
# zones is emitted only from persisted streams and effective athlete zones with
# enough known, observed time. Aggregate HR or pace can never produce it.
INTENSITY_MIN_COVERAGE_RATIO: Final = 0.80
REASON_INTENSITY_SUPPORTED_SPORT_ONLY: Final = "intensity_stream_sport_unsupported"
REASON_INTENSITY_ZONE_DEFINITION_UNAVAILABLE: Final = "intensity_zone_definition_unavailable"
REASON_INTENSITY_COVERAGE_BELOW_THRESHOLD: Final = "intensity_coverage_below_threshold"
REASON_INTENSITY_NO_KNOWN_TIME: Final = "intensity_no_known_time"

# Comparable historical activities (coaching-v2 section 2.1). The cohort is
# deliberately descriptive: medians over a bounded lookback, never a
# cherry-picked best performance.
COMPARABLE_LOOKBACK_DAYS: Final = 180
COMPARABLE_CANDIDATE_LIMIT: Final = 500
COMPARABLE_MAX_ITEMS: Final = 10
COMPARABLE_MIN_SAMPLE: Final = 3
COMPARABLE_DISTANCE_TOLERANCE_RATIO: Final = 0.15
COMPARABLE_DURATION_TOLERANCE_RATIO: Final = 0.20
COMPARABLE_ASCENT_PER_KM_TOLERANCE_M: Final = 10.0
REASON_COMPARABLES_TARGET_METRICS_MISSING: Final = "target_metrics_missing_for_comparison"
REASON_COMPARABLES_INSUFFICIENT: Final = "insufficient_comparable_samples"
REASON_COMPARABLES_ELEVATION_UNKNOWN: Final = "comparable_elevation_unknown"
REASON_COMPARABLES_CANDIDATE_WINDOW_TRUNCATED: Final = "comparable_candidate_window_truncated"

# Steady-state evidence (coaching-v2 section 2.3). This is a documented stream
# variability gate. It establishes that a session was broadly steady at a
# comparable effort; it does not establish terrain homogeneity, intent or an
# aerobic-training effect.
STEADY_EVIDENCE_METHOD: Final = "stream_variability_gate_v1"
STEADY_MIN_COVERAGE_RATIO: Final = 0.90
STEADY_MIN_ALIGNED_SAMPLES: Final = 60
STEADY_MIN_ANALYZED_DURATION_S: Final = 1200.0
STEADY_MIN_ALIGNMENT_RATIO: Final = 0.90
STEADY_PACE_COEFFICIENT_OF_VARIATION_MAX: Final = 0.08
STEADY_HR_COEFFICIENT_OF_VARIATION_MAX: Final = 0.05
REASON_STEADY_NOT_EVALUABLE: Final = "steady_evidence_not_evaluable"
REASON_STEADY_MISSING_PREREQUISITES: Final = "steady_evidence_prerequisites_missing"
REASON_STEADY_HR_COVERAGE_BELOW_THRESHOLD: Final = "steady_hr_coverage_below_threshold"
REASON_STEADY_PACE_COVERAGE_BELOW_THRESHOLD: Final = "steady_pace_coverage_below_threshold"
REASON_STEADY_INSUFFICIENT_ALIGNED_SAMPLES: Final = "steady_insufficient_aligned_samples"
REASON_STEADY_INSUFFICIENT_DURATION: Final = "steady_insufficient_analyzed_duration"
REASON_STEADY_STREAMS_MISALIGNED: Final = "steady_streams_misaligned"
REASON_STEADY_PACE_VARIABILITY: Final = "steady_pace_variability_exceeds_threshold"
REASON_STEADY_HR_VARIABILITY: Final = "steady_hr_variability_exceeds_threshold"

WARNING_GAPS_EXCLUDED: Final = "sampling_gaps_excluded_from_stream_time"
WARNING_INVALID_SAMPLES_REJECTED: Final = "invalid_stream_samples_rejected"
WARNING_PARTIAL_ALIGNMENT: Final = "partial_stream_alignment"
WARNING_STREAM_DISTANCE_DIFFERS: Final = "stream_distance_differs_from_activity_distance"
WARNING_STREAM_DURATION_EXCEEDS_ACTIVITY: Final = "stream_duration_exceeds_activity_duration"
WARNING_PACE_SPEED_MISMATCH: Final = "provider_pace_and_speed_mismatch"
WARNING_UNKNOWN_STREAM_TYPES: Final = "unsupported_stream_types_ignored"
WARNING_HR_EXCEEDS_RECORDED_MAX: Final = "hr_samples_exceed_recorded_max"
WARNING_SEGMENTS_INCOMPLETE: Final = "segments_do_not_cover_activity_distance"

LIMITATIONS: Final[tuple[str, ...]] = (
    "Streams are persisted only for running activities; other sports have summary-only analysis.",
    "The summary reports provider values and does not infer moving time from elapsed time.",
    "Streams are aligned by exact timestamp only; no interpolation or nearest-neighbour filling is used.",
    "Gaps larger than gap_threshold_s are excluded as unobserved time, not proven pauses, so stream distance and duration can be lower than provider totals.",
    "Intervals, workout intent, terrain, weather, and heat are not inferred by this module from stored activity fields.",
    "Decoupling is emitted only when the caller explicitly establishes steady-state and terrain suitability from concrete evidence; otherwise it is unavailable with a reason.",
    "Decoupling is descriptive, is not steady-state proof, and must not be used as a diagnosis or readiness score.",
    "HR sample limits are optional caller-supplied bounds, not built-in physiological thresholds.",
    "No workout success label, injury prediction, training prescription, or calibrated race probability is produced.",
)


@dataclass(frozen=True, kw_only=True)
class WorkoutAnalysisOptions:
    """Documented thresholds controlling stream analysis eligibility.

    Defaults are intentionally conservative for steady workout interpretation.
    ``gap_threshold_s`` is strict: an interval is treated as an unobserved gap
    only when it is greater than this value. A gap is not proof of a pause.

    ``hr_bounds_bpm`` is optional caller-supplied validation, not a built-in
    physiological claim. ``max_segments`` is a resource guard against extreme
    pace-derived distances, not a workout interpretation threshold.
    """

    gap_threshold_s: float = 60.0
    minimum_stream_samples: int = 10
    minimum_stream_duration_s: float = 300.0
    split_distance_m: float = 1000.0
    max_segments: int = 1000
    decoupling_min_duration_s: float = 1200.0
    decoupling_min_aligned_samples: int = 30
    warmup_fraction: float = 0.10
    cooldown_fraction: float = 0.10
    pace_speed_tolerance: float = 0.02
    hr_bounds_bpm: tuple[float, float] | None = None

    def __post_init__(self) -> None:
        if not math.isfinite(self.gap_threshold_s) or self.gap_threshold_s <= 0:
            raise ValueError("gap_threshold_s must be a positive finite number")
        if self.minimum_stream_samples < 2:
            raise ValueError("minimum_stream_samples must be at least 2")
        if not math.isfinite(self.minimum_stream_duration_s) or self.minimum_stream_duration_s < 0:
            raise ValueError("minimum_stream_duration_s must be a non-negative finite number")
        if not math.isfinite(self.split_distance_m) or self.split_distance_m <= 0:
            raise ValueError("split_distance_m must be a positive finite number")
        if self.max_segments < 1:
            raise ValueError("max_segments must be at least 1")
        if not math.isfinite(self.decoupling_min_duration_s) or self.decoupling_min_duration_s < 0:
            raise ValueError("decoupling_min_duration_s must be a non-negative finite number")
        if self.decoupling_min_aligned_samples < 2:
            raise ValueError("decoupling_min_aligned_samples must be at least 2")
        for name, value in (
            ("warmup_fraction", self.warmup_fraction),
            ("cooldown_fraction", self.cooldown_fraction),
        ):
            if not math.isfinite(value) or not (0 <= value < 1):
                raise ValueError(f"{name} must be in [0, 1)")
        if self.warmup_fraction + self.cooldown_fraction >= 1:
            raise ValueError("warmup_fraction + cooldown_fraction must be less than 1")
        if self.hr_bounds_bpm is not None:
            if len(self.hr_bounds_bpm) != 2:
                raise ValueError("hr_bounds_bpm must contain exactly (low, high)")
            low, high = self.hr_bounds_bpm
            if not math.isfinite(low) or not math.isfinite(high) or low <= 0 or high <= low:
                raise ValueError("hr_bounds_bpm must be a positive finite (low, high) pair")
        if not math.isfinite(self.pace_speed_tolerance) or self.pace_speed_tolerance < 0:
            raise ValueError("pace_speed_tolerance must be a non-negative finite number")


@dataclass(frozen=True, kw_only=True)
class SteadyStateSuitability:
    """Explicit caller evidence that a run is suitable for decoupling.

    The analytics module cannot infer workout intent, interval absence, or
    terrain homogeneity from stored activity fields. A caller must provide
    non-empty ``source`` evidence plus all three flags. The source should name
    the concrete evidence (for example a linked steady long-run plan plus a
    route/gradient assessment), not a guess.
    """

    source: str
    steady_effort: bool = False
    homogeneous_terrain: bool = False
    no_intervals: bool = False

    @property
    def established(self) -> bool:
        """Return true only when source and every suitability flag are present."""
        return (
            isinstance(self.source, str)
            and bool(self.source.strip())
            and self.steady_effort
            and self.homogeneous_terrain
            and self.no_intervals
        )


@dataclass(frozen=True, kw_only=True)
class WorkoutSummary:
    """Provider-reported summary plus explicit missingness and provenance."""

    activity_id: int | None = None
    source: str = ""
    external_id: str = ""
    activity_type: str = ""
    category: str = "other"
    start_time: datetime | None = None
    distance_m: float | None = None
    elapsed_duration_s: int | None = None
    elevation_gain_m: float | None = None
    average_pace_s_per_km: float | None = None
    average_speed_mps: float | None = None
    average_hr_bpm: int | None = None
    max_hr_bpm: int | None = None
    training_load: float | None = None
    perceived_effort: int | None = None
    pace_source: str | None = None
    speed_source: str | None = None
    missing_fields: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True, kw_only=True)
class StreamCoverage:
    """Sample counts, timing, and unobserved-gap accounting for one stream."""

    stream_type: str
    sample_count: int = 0
    valid_sample_count: int = 0
    rejected_sample_count: int = 0
    start_time: datetime | None = None
    end_time: datetime | None = None
    recorded_span_s: float | None = None
    covered_duration_s: float | None = None
    gap_count: int = 0
    gap_duration_s: float = 0.0
    min_interval_s: float | None = None
    max_interval_s: float | None = None
    median_interval_s: float | None = None


@dataclass(frozen=True, kw_only=True)
class HrStreamAnalysis:
    """Time-weighted HR statistics over valid, non-gap intervals."""

    coverage: StreamCoverage
    time_weighted_average_bpm: float | None = None
    min_bpm: float | None = None
    max_bpm: float | None = None


@dataclass(frozen=True, kw_only=True)
class PaceStreamAnalysis:
    """Time-weighted pace and pace-derived distance over valid intervals."""

    coverage: StreamCoverage
    time_weighted_average_pace_s_per_km: float | None = None
    average_speed_mps: float | None = None
    distance_m: float | None = None


@dataclass(frozen=True, kw_only=True)
class WorkoutSegment:
    """One pace-derived segment, usually a kilometre.

    ``partial`` is true for the final segment when total stream distance is
    not an exact multiple of ``split_distance_m``.
    """

    index: int
    distance_m: float
    duration_s: float
    average_pace_s_per_km: float | None = None
    average_speed_mps: float | None = None
    partial: bool = False


@dataclass(frozen=True, kw_only=True)
class DecouplingResult:
    """Descriptive speed-to-HR efficiency change between two time halves."""

    method: str = DECOUPLING_METHOD
    sign_convention: str = DECOUPLING_SIGN_CONVENTION
    suitability_source: str | None = None
    suitability_trust: str = SUITABILITY_TRUST_CALLER_ATTESTED
    aligned_sample_count: int = 0
    analyzed_duration_s: float = 0.0
    warmup_excluded_s: float = 0.0
    cooldown_excluded_s: float = 0.0
    first_half_duration_s: float = 0.0
    second_half_duration_s: float = 0.0
    first_half_efficiency_mps_per_bpm: float | None = None
    second_half_efficiency_mps_per_bpm: float | None = None
    decoupling_percent: float | None = None


@dataclass(frozen=True, kw_only=True)
class WorkoutEligibility:
    """Which independently nullable analyses the stored data supports."""

    summary: bool = True
    hr: bool = False
    pace: bool = False
    segments: bool = False
    decoupling: bool = False
    intensity: bool = False
    comparables: bool = False
    reasons: tuple[str, ...] = ()


@dataclass(frozen=True, kw_only=True)
class StreamDataQuality:
    """Aggregate stream presence, alignment, coverage, and missingness.

    ``missing`` lists absent raw inputs. ``inapplicable`` lists optional
    outputs that were not emitted because required data, conditions, or
    suitability were not established.
    """

    streams_provided: int = 0
    ignored_stream_count: int = 0
    has_hr_stream: bool = False
    has_pace_stream: bool = False
    aligned_sample_count: int = 0
    alignment_ratio: float | None = None
    stream_covered_duration_s: float | None = None
    activity_duration_s: int | None = None
    activity_duration_coverage_ratio: float | None = None
    stream_distance_m: float | None = None
    activity_distance_m: float | None = None
    distance_coverage_ratio: float | None = None
    intensity_coverage_ratio: float | None = None
    missing: tuple[str, ...] = ()
    inapplicable: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True, kw_only=True)
class ComparableActivity:
    """One bounded historical activity matching the comparison criteria.

    ``items`` is not a best-performance list; it is ordered newest first and
    truncated for payload bounds.
    """

    activity_id: int | None = None
    external_id: str = ""
    start_time: datetime | None = None
    distance_m: float | None = None
    duration_s: int | None = None
    pace_s_per_km: float | None = None
    average_hr_bpm: int | None = None
    elevation_gain_m: float | None = None


@dataclass(frozen=True, kw_only=True)
class ComparableActivities:
    """Descriptive historical cohort with explicit criteria and sample size.

    The median summaries are reported only from activities that match every
    criterion. ``sample_size`` is the comparable count; ``candidate_count`` is
    the number of same-sport/type activities in the bounded lookback before
    the distance, duration and terrain filters.
    """

    criteria: tuple[str, ...] = ()
    lookback_days: int = COMPARABLE_LOOKBACK_DAYS
    candidate_count: int = 0
    comparable_count: int = 0
    sample_size: int = 0
    sufficient_evidence: bool = False
    median_pace_s_per_km: float | None = None
    pace_mad_s_per_km: float | None = None
    median_average_hr_bpm: float | None = None
    items: tuple[ComparableActivity, ...] = ()
    candidate_window_truncated: bool = False
    insufficient_reasons: tuple[str, ...] = ()


@dataclass(frozen=True, kw_only=True)
class LinkedWorkoutInfo:
    """Projection of the planned workout explicitly linked to an activity."""

    workout_id: int | None = None
    plan_id: int | None = None
    week_start: date | None = None
    scheduled_date: date | None = None
    sport: str = ""
    workout_type: str = ""
    purpose: str | None = None
    description: str | None = None
    priority: str = "normal"
    status: str = "planned"
    link_method: str | None = None
    planned_distance_min_m: float | None = None
    planned_distance_max_m: float | None = None
    planned_duration_min_s: int | None = None
    planned_duration_max_s: int | None = None
    planned_ascent_min_m: float | None = None
    planned_ascent_max_m: float | None = None
    intensity_method: str | None = None
    intensity_unit: str | None = None
    intensity_min: float | None = None
    intensity_max: float | None = None


@dataclass(frozen=True, kw_only=True)
class PlannedVersusActual:
    """Objective planned-versus-actual comparison without a success label."""

    planned_workout_id: int | None = None
    sport: str = ""
    workout_type: str = ""
    actual_distance_m: float | None = None
    planned_distance_min_m: float | None = None
    planned_distance_max_m: float | None = None
    actual_duration_s: int | None = None
    planned_duration_min_s: int | None = None
    planned_duration_max_s: int | None = None
    actual_elevation_gain_m: float | None = None
    planned_ascent_min_m: float | None = None
    planned_ascent_max_m: float | None = None
    distance_within_planned_range: bool | None = None
    duration_within_planned_range: bool | None = None
    missing: tuple[str, ...] = ()


@dataclass(frozen=True, kw_only=True)
class SteadyStateEvidence:
    """Stream-derived steady-intensity gate and HR coverage.

    ``steady_intensity_verified`` is ``None`` when the stored data cannot
    evaluate steadiness, ``False`` when the stream evidence fails a gate, and
    ``True`` only when every gate passes. ``hr_coverage_ratio`` is coverage
    only and never steady evidence by itself. The gate does not establish
    terrain homogeneity, workout intent or an aerobic-training effect.
    """

    method: str = STEADY_EVIDENCE_METHOD
    evaluated: bool = False
    steady_intensity_verified: bool | None = None
    hr_coverage_ratio: float | None = None
    aligned_sample_count: int = 0
    alignment_ratio: float | None = None
    analyzed_duration_s: float = 0.0
    pace_coefficient_of_variation: float | None = None
    hr_coefficient_of_variation: float | None = None
    reasons: tuple[str, ...] = ()


@dataclass(frozen=True, kw_only=True)
class WorkoutAnalysis:
    """Complete deterministic analysis result with nullable independent parts."""

    summary: WorkoutSummary
    eligibility: WorkoutEligibility
    data_quality: StreamDataQuality
    hr_coverage: StreamCoverage | None = None
    pace_coverage: StreamCoverage | None = None
    hr: HrStreamAnalysis | None = None
    pace: PaceStreamAnalysis | None = None
    segments: tuple[WorkoutSegment, ...] = ()
    segments_requested: bool = False
    segments_total_distance_m: float | None = None
    segments_complete: bool | None = None
    decoupling: DecouplingResult | None = None
    intensity: IntensityDistribution | None = None
    comparables: ComparableActivities | None = None
    linked_workout: LinkedWorkoutInfo | None = None
    linked_workout_status: str = "not_evaluated"
    planned_vs_actual: PlannedVersusActual | None = None
    feedback: tuple[object, ...] = ()
    feedback_status: str = "not_evaluated"
    schema_version: str = SCHEMA_VERSION
    method: str = METHOD
    limitations: tuple[str, ...] = LIMITATIONS


@dataclass(frozen=True, kw_only=True)
class _Sample:
    timestamp: datetime
    value: float


@dataclass(frozen=True, kw_only=True)
class _Interval:
    start: datetime
    end: datetime
    duration_s: float
    value: float
    is_gap: bool


@dataclass(frozen=True, kw_only=True)
class _PairedInterval:
    start: datetime
    end: datetime
    duration_s: float
    hr: float
    pace: float
    is_gap: bool


@dataclass(frozen=True, kw_only=True)
class _PreparedStream:
    stream_type: str
    raw_count: int
    samples: tuple[_Sample, ...]
    coverage: StreamCoverage
    reasons: tuple[str, ...]
    order_valid: bool
    invalid_value_count: int
    invalid_timestamp_count: int
    out_of_bounds_count: int = 0


def _finite(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number):
        return None
    return number


def _positive(value: object) -> float | None:
    number = _finite(value)
    if number is None or number <= 0:
        return None
    return number


def _non_negative(value: object) -> float | None:
    number = _finite(value)
    if number is None or number < 0:
        return None
    return number


def _positive_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value


def _dedupe(values: Iterable[str]) -> tuple[str, ...]:
    seen: set[str] = set()
    ordered: list[str] = []
    for value in values:
        if value not in seen:
            seen.add(value)
            ordered.append(value)
    return tuple(ordered)


def pace_s_per_km_to_speed_mps(pace_s_per_km: float) -> float:
    """Convert seconds per kilometre to metres per second.

    Raises ``ValueError`` for zero, negative, or non-finite input.
    """
    number = _finite(pace_s_per_km)
    if number is None or number <= 0:
        raise ValueError("pace_s_per_km must be a positive finite number")
    return 1000.0 / number


def speed_mps_to_pace_s_per_km(speed_mps: float) -> float:
    """Convert metres per second to seconds per kilometre.

    Raises ``ValueError`` for zero, negative, or non-finite input.
    """
    number = _finite(speed_mps)
    if number is None or number <= 0:
        raise ValueError("speed_mps must be a positive finite number")
    return 1000.0 / number


def summarize_activity(
    activity: Activity,
    *,
    options: WorkoutAnalysisOptions | None = None,
) -> WorkoutSummary:
    """Return a provider-faithful summary with explicit missing fields.

    Pace and speed are converted between their canonical units when exactly
    one of the two is reported. Missing values are never rewritten as zero.
    Both are reported when present; a small inconsistency is surfaced as a
    warning instead of being silently corrected.
    """
    resolved = options or WorkoutAnalysisOptions()

    distance = _positive(activity.distance)
    duration = _positive_int(activity.duration)
    elevation = _non_negative(activity.elevation_gain)
    pace = _positive(activity.average_pace)
    speed = _positive(activity.average_speed)
    average_hr = _positive_int(activity.average_hr)
    max_hr = _positive_int(activity.max_hr)
    training_load = _non_negative(activity.training_load)
    perceived_effort = _positive_int(activity.perceived_effort)

    pace_source = "provider" if pace is not None else None
    speed_source = "provider" if speed is not None else None
    warnings: list[str] = []

    if pace is None and speed is not None:
        pace = speed_mps_to_pace_s_per_km(speed)
        pace_source = "derived_from_average_speed"
    elif speed is None and pace is not None:
        speed = pace_s_per_km_to_speed_mps(pace)
        speed_source = "derived_from_average_pace"

    if pace is not None and speed is not None:
        expected_speed = pace_s_per_km_to_speed_mps(pace)
        relative_difference = abs(expected_speed - speed) / speed
        if relative_difference > resolved.pace_speed_tolerance:
            warnings.append(WARNING_PACE_SPEED_MISMATCH)

    fields = {
        "distance_m": distance,
        "elapsed_duration_s": duration,
        "elevation_gain_m": elevation,
        "average_pace_s_per_km": pace,
        "average_speed_mps": speed,
        "average_hr_bpm": average_hr,
        "max_hr_bpm": max_hr,
        "training_load": training_load,
        "perceived_effort": perceived_effort,
    }
    missing = tuple(name for name, value in fields.items() if value is None)

    return WorkoutSummary(
        activity_id=activity.id,
        source=activity.source,
        external_id=activity.external_id,
        activity_type=activity.activity_type,
        category=activity.category,
        start_time=activity.start_time,
        distance_m=distance,
        elapsed_duration_s=duration,
        elevation_gain_m=elevation,
        average_pace_s_per_km=pace,
        average_speed_mps=speed,
        average_hr_bpm=average_hr,
        max_hr_bpm=max_hr,
        training_load=training_load,
        perceived_effort=perceived_effort,
        pace_source=pace_source,
        speed_source=speed_source,
        missing_fields=missing,
        warnings=tuple(warnings),
    )


def _invalid_sample_reason(stream_type: str) -> str:
    return REASON_INVALID_HR_SAMPLES if stream_type == "hr" else REASON_INVALID_PACE_SAMPLES


def _intervals(samples: Sequence[_Sample], gap_threshold_s: float) -> tuple[_Interval, ...]:
    intervals: list[_Interval] = []
    for current, following in pairwise(samples):
        duration = (following.timestamp - current.timestamp).total_seconds()
        intervals.append(
            _Interval(
                start=current.timestamp,
                end=following.timestamp,
                duration_s=duration,
                value=current.value,
                is_gap=duration > gap_threshold_s,
            )
        )
    return tuple(intervals)


def _coverage(
    *,
    stream_type: str,
    raw_count: int,
    samples: Sequence[_Sample],
    invalid_value_count: int,
    invalid_timestamp_count: int,
    order_valid: bool,
    gap_threshold_s: float,
) -> StreamCoverage:
    rejected = invalid_value_count + invalid_timestamp_count
    if not order_valid or not samples:
        return StreamCoverage(
            stream_type=stream_type,
            sample_count=raw_count,
            valid_sample_count=len(samples),
            rejected_sample_count=rejected,
        )

    intervals = _intervals(samples, gap_threshold_s)
    durations = [interval.duration_s for interval in intervals]
    covered = sum(interval.duration_s for interval in intervals if not interval.is_gap)
    gaps = [interval.duration_s for interval in intervals if interval.is_gap]
    return StreamCoverage(
        stream_type=stream_type,
        sample_count=raw_count,
        valid_sample_count=len(samples),
        rejected_sample_count=rejected,
        start_time=samples[0].timestamp,
        end_time=samples[-1].timestamp,
        recorded_span_s=(samples[-1].timestamp - samples[0].timestamp).total_seconds(),
        covered_duration_s=covered,
        gap_count=len(gaps),
        gap_duration_s=sum(gaps),
        min_interval_s=min(durations) if durations else None,
        max_interval_s=max(durations) if durations else None,
        median_interval_s=statistics.median(durations) if durations else None,
    )


def _prepare_stream(
    streams: Sequence[ActivityStream],
    stream_type: str,
    options: WorkoutAnalysisOptions,
) -> _PreparedStream:
    raw = [stream for stream in streams if stream.type == stream_type]
    samples: list[_Sample] = []
    invalid_value_count = 0
    invalid_timestamp_count = 0
    out_of_bounds_count = 0

    for stream in raw:
        value = _positive(stream.value)
        if value is None:
            invalid_value_count += 1
            continue
        if stream_type == "hr" and options.hr_bounds_bpm is not None:
            low, high = options.hr_bounds_bpm
            if not (low <= value <= high):
                invalid_value_count += 1
                out_of_bounds_count += 1
                continue
        if stream_type == "pace" and not math.isfinite(1000.0 / value):
            invalid_value_count += 1
            continue
        timestamp = stream.timestamp
        if timestamp is None or timestamp.tzinfo is None:
            invalid_timestamp_count += 1
            continue
        samples.append(_Sample(timestamp=timestamp, value=value))

    reasons: list[str] = []
    if invalid_value_count > out_of_bounds_count:
        reasons.append(_invalid_sample_reason(stream_type))
    if out_of_bounds_count:
        reasons.append(REASON_HR_OUTSIDE_CONFIGURED_BOUNDS)
    if invalid_timestamp_count:
        reasons.append(REASON_INVALID_STREAM_TIMESTAMPS)

    order_valid = True
    for current, following in pairwise(samples):
        if following.timestamp == current.timestamp:
            reasons.append(REASON_DUPLICATE_STREAM_TIMESTAMPS)
            order_valid = False
            break
        if following.timestamp < current.timestamp:
            reasons.append(REASON_NON_MONOTONIC_STREAM_TIMESTAMPS)
            order_valid = False
            break

    coverage = _coverage(
        stream_type=stream_type,
        raw_count=len(raw),
        samples=samples,
        invalid_value_count=invalid_value_count,
        invalid_timestamp_count=invalid_timestamp_count,
        order_valid=order_valid,
        gap_threshold_s=options.gap_threshold_s,
    )
    return _PreparedStream(
        stream_type=stream_type,
        raw_count=len(raw),
        samples=tuple(samples),
        coverage=coverage,
        reasons=_dedupe(reasons),
        order_valid=order_valid,
        invalid_value_count=invalid_value_count,
        invalid_timestamp_count=invalid_timestamp_count,
        out_of_bounds_count=out_of_bounds_count,
    )


def _metric_ready(
    prepared: _PreparedStream,
    options: WorkoutAnalysisOptions,
    *,
    sample_reason: str,
    duration_reason: str,
) -> tuple[bool, tuple[str, ...]]:
    reasons: list[str] = []
    if not prepared.order_valid:
        return False, ()
    if len(prepared.samples) < options.minimum_stream_samples:
        reasons.append(sample_reason)
    covered = prepared.coverage.covered_duration_s
    if covered is None or covered <= 0 or covered < options.minimum_stream_duration_s:
        reasons.append(duration_reason)
    return not reasons, _dedupe(reasons)


def _analyze_hr(
    prepared: _PreparedStream, options: WorkoutAnalysisOptions
) -> HrStreamAnalysis | None:
    weighted: list[tuple[float, float]] = [
        (interval.value, interval.duration_s)
        for interval in _intervals(prepared.samples, options.gap_threshold_s)
        if not interval.is_gap
    ]
    total_time = sum(duration for _, duration in weighted)
    if total_time <= 0:
        return None
    average = sum(value * duration for value, duration in weighted) / total_time
    values = [sample.value for sample in prepared.samples]
    return HrStreamAnalysis(
        coverage=prepared.coverage,
        time_weighted_average_bpm=average,
        min_bpm=min(values) if values else None,
        max_bpm=max(values) if values else None,
    )


def _analyze_pace(
    prepared: _PreparedStream,
    options: WorkoutAnalysisOptions,
) -> PaceStreamAnalysis | None:
    weighted: list[tuple[float, float]] = [
        (interval.value, interval.duration_s)
        for interval in _intervals(prepared.samples, options.gap_threshold_s)
        if not interval.is_gap
    ]
    total_time = sum(duration for _, duration in weighted)
    if total_time <= 0:
        return None
    distance = sum(duration * 1000.0 / pace for pace, duration in weighted)
    if not math.isfinite(distance) or distance <= 0:
        return None
    average_pace = total_time / (distance / 1000.0)
    average_speed = distance / total_time
    if not math.isfinite(average_pace) or not math.isfinite(average_speed):
        return None
    return PaceStreamAnalysis(
        coverage=prepared.coverage,
        time_weighted_average_pace_s_per_km=average_pace,
        average_speed_mps=average_speed,
        distance_m=distance,
    )


def _segment(index: int, distance: float, duration: float, target: float) -> WorkoutSegment:
    return WorkoutSegment(
        index=index,
        distance_m=distance,
        duration_s=duration,
        average_pace_s_per_km=(duration / (distance / 1000.0)) if distance > 0 else None,
        average_speed_mps=(distance / duration) if duration > 0 else None,
        partial=distance < target - 1e-9,
    )


def _build_segments(
    intervals: Sequence[_Interval],
    target_distance_m: float,
) -> tuple[WorkoutSegment, ...]:
    segments: list[WorkoutSegment] = []
    index = 0
    accumulated_distance = 0.0
    accumulated_duration = 0.0

    for interval in intervals:
        if interval.is_gap:
            continue
        speed = pace_s_per_km_to_speed_mps(interval.value)
        remaining_distance = speed * interval.duration_s
        while remaining_distance > 1e-9:
            to_boundary = target_distance_m - accumulated_distance
            take = min(remaining_distance, to_boundary)
            if take <= 0:
                segments.append(
                    _segment(index, accumulated_distance, accumulated_duration, target_distance_m)
                )
                index += 1
                accumulated_distance = 0.0
                accumulated_duration = 0.0
                continue
            take_time = take / speed
            accumulated_distance += take
            accumulated_duration += take_time
            remaining_distance -= take
            if accumulated_distance >= target_distance_m - 1e-9:
                segments.append(
                    _segment(index, accumulated_distance, accumulated_duration, target_distance_m)
                )
                index += 1
                accumulated_distance = 0.0
                accumulated_duration = 0.0

    if accumulated_distance > 1e-9:
        segments.append(
            _segment(index, accumulated_distance, accumulated_duration, target_distance_m)
        )
    return tuple(segments)


def _aligned_pairs(
    hr: _PreparedStream,
    pace: _PreparedStream,
) -> tuple[tuple[tuple[datetime, float, float], ...], float | None]:
    if not hr.samples or not pace.samples or not hr.order_valid or not pace.order_valid:
        return (), None
    hr_by_time = {sample.timestamp: sample.value for sample in hr.samples}
    pace_by_time = {sample.timestamp: sample.value for sample in pace.samples}
    union = set(hr_by_time) | set(pace_by_time)
    common = sorted(set(hr_by_time) & set(pace_by_time))
    ratio = (len(common) / len(union)) if union else None
    pairs = tuple(
        (timestamp, hr_by_time[timestamp], pace_by_time[timestamp]) for timestamp in common
    )
    return pairs, ratio


def _paired_intervals(
    pairs: Sequence[tuple[datetime, float, float]],
    gap_threshold_s: float,
) -> tuple[_PairedInterval, ...]:
    intervals: list[_PairedInterval] = []
    for (start, hr, pace), (end, _, _) in pairwise(pairs):
        duration = (end - start).total_seconds()
        intervals.append(
            _PairedInterval(
                start=start,
                end=end,
                duration_s=duration,
                hr=hr,
                pace=pace,
                is_gap=duration > gap_threshold_s,
            )
        )
    return tuple(intervals)


def _decoupling(
    pairs: Sequence[tuple[datetime, float, float]],
    options: WorkoutAnalysisOptions,
    suitability_source: str,
) -> DecouplingResult | None:
    intervals = _paired_intervals(pairs, options.gap_threshold_s)
    usable = [interval for interval in intervals if not interval.is_gap]
    total = sum(interval.duration_s for interval in usable)
    if total <= 0:
        return None

    warmup = total * options.warmup_fraction
    cooldown = total * options.cooldown_fraction
    window_start = warmup
    window_end = total - cooldown
    if window_end - window_start < options.decoupling_min_duration_s:
        return None
    midpoint = (window_start + window_end) / 2.0

    first_time = first_distance = first_hr_time = 0.0
    second_time = second_distance = second_hr_time = 0.0

    cursor = 0.0
    for interval in usable:
        start = cursor
        end = cursor + interval.duration_s
        cursor = end
        overlap_start = max(start, window_start)
        overlap_end = min(end, window_end)
        if overlap_end <= overlap_start:
            continue
        speed = pace_s_per_km_to_speed_mps(interval.pace)

        left_end = min(overlap_end, midpoint)
        if left_end > overlap_start:
            left = left_end - overlap_start
            first_time += left
            first_distance += speed * left
            first_hr_time += interval.hr * left
        right_start = max(overlap_start, midpoint)
        if overlap_end > right_start:
            right = overlap_end - right_start
            second_time += right
            second_distance += speed * right
            second_hr_time += interval.hr * right

    if first_time <= 0 or second_time <= 0:
        return None
    first_hr = first_hr_time / first_time
    second_hr = second_hr_time / second_time
    if first_hr <= 0 or second_hr <= 0:
        return None
    first_efficiency = (first_distance / first_time) / first_hr
    second_efficiency = (second_distance / second_time) / second_hr
    if first_efficiency <= 0:
        return None

    return DecouplingResult(
        suitability_source=suitability_source,
        aligned_sample_count=len(pairs),
        analyzed_duration_s=window_end - window_start,
        warmup_excluded_s=warmup,
        cooldown_excluded_s=cooldown,
        first_half_duration_s=first_time,
        second_half_duration_s=second_time,
        first_half_efficiency_mps_per_bpm=first_efficiency,
        second_half_efficiency_mps_per_bpm=second_efficiency,
        decoupling_percent=(first_efficiency - second_efficiency) / first_efficiency * 100.0,
    )


def _ratio(numerator: float | None, denominator: float | None) -> float | None:
    if numerator is None or denominator is None or denominator <= 0:
        return None
    return numerator / denominator


def _activity_pace_s_per_km(activity: Activity) -> float | None:
    """Return a positive pace from the reported pace or average speed."""
    pace = _positive(activity.average_pace)
    if pace is not None:
        return pace
    speed = _positive(activity.average_speed)
    if speed is None:
        return None
    derived = 1000.0 / speed
    return derived if math.isfinite(derived) and derived > 0 else None


def _ascent_per_km(activity: Activity) -> float | None:
    distance = _positive(activity.distance)
    elevation = _non_negative(activity.elevation_gain)
    if distance is None or elevation is None:
        return None
    return elevation / (distance / 1000.0)


def linked_workout_info(workout: PlannedWorkout) -> LinkedWorkoutInfo:
    """Project a linked planned workout without changing any stored state."""
    return LinkedWorkoutInfo(
        workout_id=workout.id,
        plan_id=workout.plan_id,
        week_start=workout.week_start,
        scheduled_date=workout.scheduled_date,
        sport=workout.sport,
        workout_type=workout.workout_type,
        purpose=workout.purpose,
        description=workout.description,
        priority=workout.priority,
        status=workout.status,
        link_method=workout.link_method,
        planned_distance_min_m=workout.distance_min_m,
        planned_distance_max_m=workout.distance_max_m,
        planned_duration_min_s=workout.duration_min_s,
        planned_duration_max_s=workout.duration_max_s,
        planned_ascent_min_m=workout.ascent_min_m,
        planned_ascent_max_m=workout.ascent_max_m,
        intensity_method=workout.intensity_method,
        intensity_unit=workout.intensity_unit,
        intensity_min=workout.intensity_min,
        intensity_max=workout.intensity_max,
    )


def _within_range(value: float | None, low: float | None, high: float | None) -> bool | None:
    if value is None:
        return None
    if low is None and high is None:
        return None
    lower = low if low is not None else high
    upper = high if high is not None else low
    assert lower is not None and upper is not None
    return lower <= value <= upper


def compare_planned_vs_actual(
    workout: PlannedWorkout,
    summary: WorkoutSummary,
) -> PlannedVersusActual:
    """Compare a linked planned workout with reported actual values.

    This reports objective range membership only. It never labels the session a
    success, a failure or a plan violation, and a missing target stays ``None``.
    """
    missing: list[str] = []
    if summary.distance_m is None:
        missing.append("actual_distance_m")
    if summary.elapsed_duration_s is None:
        missing.append("actual_duration_s")
    if summary.elevation_gain_m is None:
        missing.append("actual_elevation_gain_m")
    if workout.distance_min_m is None and workout.distance_max_m is None:
        missing.append("planned_distance_range")
    if workout.duration_min_s is None and workout.duration_max_s is None:
        missing.append("planned_duration_range")
    if workout.ascent_min_m is None and workout.ascent_max_m is None:
        missing.append("planned_ascent_range")
    return PlannedVersusActual(
        planned_workout_id=workout.id,
        sport=workout.sport,
        workout_type=workout.workout_type,
        actual_distance_m=summary.distance_m,
        planned_distance_min_m=workout.distance_min_m,
        planned_distance_max_m=workout.distance_max_m,
        actual_duration_s=summary.elapsed_duration_s,
        planned_duration_min_s=workout.duration_min_s,
        planned_duration_max_s=workout.duration_max_s,
        actual_elevation_gain_m=summary.elevation_gain_m,
        planned_ascent_min_m=workout.ascent_min_m,
        planned_ascent_max_m=workout.ascent_max_m,
        distance_within_planned_range=_within_range(
            summary.distance_m, workout.distance_min_m, workout.distance_max_m
        ),
        duration_within_planned_range=_within_range(
            float(summary.elapsed_duration_s) if summary.elapsed_duration_s is not None else None,
            float(workout.duration_min_s) if workout.duration_min_s is not None else None,
            float(workout.duration_max_s) if workout.duration_max_s is not None else None,
        ),
        missing=tuple(missing),
    )


def _comparable_criteria() -> tuple[str, ...]:
    return (
        f"same sport category and normalized activity_type within a {COMPARABLE_LOOKBACK_DAYS}-day lookback",
        (
            "reported distance within "
            f"±{COMPARABLE_DISTANCE_TOLERANCE_RATIO * 100:.0f}% of the target activity"
        ),
        (
            "reported duration within "
            f"±{COMPARABLE_DURATION_TOLERANCE_RATIO * 100:.0f}% of the target activity"
        ),
        (
            "reported ascent per kilometre within "
            f"±{COMPARABLE_ASCENT_PER_KM_TOLERANCE_M:.0f} m/km of the target activity; "
            "unknown elevation is not compared"
        ),
        "positive reported or speed-derived pace; the target activity itself is excluded",
        (
            f"at least {COMPARABLE_MIN_SAMPLE} comparable activities are required; medians, "
            "not a best performance, are reported"
        ),
    )


def calculate_comparable_activities(
    target: Activity,
    candidates: Sequence[Activity],
    *,
    lookback_days: int = COMPARABLE_LOOKBACK_DAYS,
    candidate_window_truncated: bool = False,
) -> ComparableActivities:
    """Return a bounded, descriptive historical cohort for one activity.

    The target and candidates are normalized domain activities. Candidates must
    already be bounded by the caller; this function applies deterministic
    comparability criteria and never selects a best performance. Only medians
    and a newest-first bounded item list are reported.
    """
    criteria = _comparable_criteria()
    target_start = target.start_time
    target_distance = _positive(target.distance)
    target_duration = _positive_int(target.duration)
    target_hr = _positive_int(target.average_hr)
    target_ascent = _ascent_per_km(target)

    reasons: list[str] = []
    if candidate_window_truncated:
        reasons.append(REASON_COMPARABLES_CANDIDATE_WINDOW_TRUNCATED)
    if (
        not isinstance(target_start, datetime)
        or target_start.tzinfo is None
        or target_distance is None
        or target_duration is None
        or target_hr is None
        or target_ascent is None
    ):
        return ComparableActivities(
            criteria=criteria,
            lookback_days=lookback_days,
            candidate_count=0,
            comparable_count=0,
            sample_size=0,
            sufficient_evidence=False,
            candidate_window_truncated=candidate_window_truncated,
            insufficient_reasons=tuple(
                sorted({*reasons, REASON_COMPARABLES_TARGET_METRICS_MISSING})
            ),
        )

    window_start = target_start - timedelta(days=lookback_days)
    target_type = target.activity_type.strip().lower()
    comparable: list[Activity] = []
    candidate_count = 0
    elevation_unavailable = False

    for candidate in candidates:
        if candidate.identity == target.identity:
            continue
        if candidate.category != target.category:
            continue
        if candidate.activity_type.strip().lower() != target_type:
            continue
        candidate_start = candidate.start_time
        if (
            not isinstance(candidate_start, datetime)
            or candidate_start.tzinfo is None
            or candidate_start >= target_start
            or candidate_start < window_start
        ):
            continue
        candidate_count += 1
        distance = _positive(candidate.distance)
        duration = _positive_int(candidate.duration)
        if distance is None or duration is None:
            continue
        if abs(distance - target_distance) > target_distance * COMPARABLE_DISTANCE_TOLERANCE_RATIO:
            continue
        if abs(duration - target_duration) > target_duration * COMPARABLE_DURATION_TOLERANCE_RATIO:
            continue
        ascent = _ascent_per_km(candidate)
        if ascent is None:
            elevation_unavailable = True
            continue
        if abs(ascent - target_ascent) > COMPARABLE_ASCENT_PER_KM_TOLERANCE_M:
            continue
        if _activity_pace_s_per_km(candidate) is None:
            continue
        comparable.append(candidate)

    if elevation_unavailable:
        reasons.append(REASON_COMPARABLES_ELEVATION_UNKNOWN)
    paces = [pace for pace in (_activity_pace_s_per_km(item) for item in comparable) if pace]
    hrs = [hr for hr in (_positive_int(item.average_hr) for item in comparable) if hr is not None]
    sample_size = len(comparable)
    if sample_size < COMPARABLE_MIN_SAMPLE:
        reasons.append(REASON_COMPARABLES_INSUFFICIENT)

    ordered = sorted(
        comparable,
        key=lambda item: item.start_time or window_start,
        reverse=True,
    )[:COMPARABLE_MAX_ITEMS]
    items = tuple(
        ComparableActivity(
            activity_id=item.id,
            external_id=item.external_id,
            start_time=item.start_time,
            distance_m=_positive(item.distance),
            duration_s=_positive_int(item.duration),
            pace_s_per_km=_activity_pace_s_per_km(item),
            average_hr_bpm=_positive_int(item.average_hr),
            elevation_gain_m=_non_negative(item.elevation_gain),
        )
        for item in ordered
    )

    median_pace = statistics.median(paces) if paces else None
    pace_mad = (
        statistics.median([abs(pace - median_pace) for pace in paces])
        if paces and median_pace is not None
        else None
    )
    return ComparableActivities(
        criteria=criteria,
        lookback_days=lookback_days,
        candidate_count=candidate_count,
        comparable_count=sample_size,
        sample_size=sample_size,
        sufficient_evidence=sample_size >= COMPARABLE_MIN_SAMPLE,
        median_pace_s_per_km=median_pace,
        pace_mad_s_per_km=pace_mad,
        median_average_hr_bpm=statistics.median(hrs) if hrs else None,
        items=items,
        candidate_window_truncated=candidate_window_truncated,
        insufficient_reasons=tuple(sorted(set(reasons))),
    )


def _weighted_coefficient_of_variation(
    values: Sequence[tuple[float, float]],
) -> float | None:
    total_weight = sum(weight for _, weight in values)
    if total_weight <= 0:
        return None
    mean = sum(value * weight for value, weight in values) / total_weight
    if not math.isfinite(mean) or mean <= 0:
        return None
    variance = sum(weight * (value - mean) ** 2 for value, weight in values) / total_weight
    if not math.isfinite(variance) or variance < 0:
        return None
    return math.sqrt(variance) / mean


def _window_values(
    intervals: Sequence[_PairedInterval],
    *,
    warmup_fraction: float,
    cooldown_fraction: float,
) -> tuple[list[tuple[float, float]], list[tuple[float, float]], float]:
    """Return duration-weighted (pace, hr) values inside the analyzed window."""
    usable = [interval for interval in intervals if not interval.is_gap]
    total = sum(interval.duration_s for interval in usable)
    if total <= 0:
        return [], [], 0.0
    window_start = total * warmup_fraction
    window_end = total - total * cooldown_fraction
    pace_values: list[tuple[float, float]] = []
    hr_values: list[tuple[float, float]] = []
    cursor = 0.0
    analyzed = 0.0
    for interval in usable:
        start = cursor
        end = cursor + interval.duration_s
        cursor = end
        overlap_start = max(start, window_start)
        overlap_end = min(end, window_end)
        if overlap_end <= overlap_start:
            continue
        duration = overlap_end - overlap_start
        pace_values.append((interval.pace, duration))
        hr_values.append((interval.hr, duration))
        analyzed += duration
    return pace_values, hr_values, analyzed


def evaluate_steady_state_evidence(
    activity: Activity,
    streams: Sequence[ActivityStream],
    *,
    options: WorkoutAnalysisOptions | None = None,
) -> SteadyStateEvidence:
    """Evaluate documented steady-intensity evidence from stored streams.

    The gate requires both HR and pace streams with valid, strictly ordered
    timestamps, at least :data:`STEADY_MIN_ALIGNMENT_RATIO` exact-timestamp
    alignment, HR coverage and pace coverage of at least
    :data:`STEADY_MIN_COVERAGE_RATIO` of the reported duration, at least
    :data:`STEADY_MIN_ANALYZED_DURATION_S` seconds
    after excluding warm-up, cool-down and sampling gaps, and duration-weighted
    pace/HR coefficients of variation at or below the documented thresholds.
    Interval or highly variable sessions therefore fail rather than being
    labelled steady.

    ``steady_intensity_verified`` stays ``None`` when the stored data cannot be
    evaluated at all and is ``False`` when it fails a gate. Terrain
    homogeneity, intent and training effect are never inferred.
    """
    resolved = options or WorkoutAnalysisOptions()
    is_running = is_running_activity_type(activity.activity_type)
    accepted_streams = (
        [stream for stream in streams if stream.activity_id in (0, activity.id)]
        if activity.id is not None
        else list(streams)
    )
    hr_prepared = _prepare_stream(accepted_streams, "hr", resolved)
    pace_prepared = _prepare_stream(accepted_streams, "pace", resolved)
    reasons: list[str] = []

    duration = _positive_int(activity.duration)
    if (
        not is_running
        or activity.start_time is None
        or activity.start_time.tzinfo is None
        or duration is None
        or not accepted_streams
    ):
        reasons.append(REASON_STEADY_MISSING_PREREQUISITES)
        return SteadyStateEvidence(
            evaluated=False,
            steady_intensity_verified=None,
            reasons=tuple(reasons),
        )

    if hr_prepared.raw_count == 0:
        reasons.append(REASON_MISSING_HR_STREAM)
    if pace_prepared.raw_count == 0:
        reasons.append(REASON_MISSING_PACE_STREAM)
    coverage = _ratio(hr_prepared.coverage.covered_duration_s, float(duration))
    if coverage is not None:
        coverage = min(1.0, coverage)
    pace_coverage = _ratio(pace_prepared.coverage.covered_duration_s, float(duration))
    if pace_coverage is not None:
        pace_coverage = min(1.0, pace_coverage)
    if (
        not hr_prepared.samples
        or not pace_prepared.samples
        or not hr_prepared.order_valid
        or not pace_prepared.order_valid
    ):
        reasons.append(REASON_STEADY_NOT_EVALUABLE)
        return SteadyStateEvidence(
            evaluated=False,
            steady_intensity_verified=None,
            hr_coverage_ratio=coverage,
            reasons=tuple(sorted(set(reasons))),
        )

    pairs, alignment_ratio = _aligned_pairs(hr_prepared, pace_prepared)
    pace_values, hr_values, analyzed = _window_values(
        _paired_intervals(pairs, resolved.gap_threshold_s),
        warmup_fraction=resolved.warmup_fraction,
        cooldown_fraction=resolved.cooldown_fraction,
    )
    pace_cv = _weighted_coefficient_of_variation(pace_values)
    hr_cv = _weighted_coefficient_of_variation(hr_values)

    verified = True
    if coverage is None or coverage < STEADY_MIN_COVERAGE_RATIO:
        reasons.append(REASON_STEADY_HR_COVERAGE_BELOW_THRESHOLD)
        verified = False
    if pace_coverage is None or pace_coverage < STEADY_MIN_COVERAGE_RATIO:
        reasons.append(REASON_STEADY_PACE_COVERAGE_BELOW_THRESHOLD)
        verified = False
    if alignment_ratio is None or alignment_ratio < STEADY_MIN_ALIGNMENT_RATIO:
        reasons.append(REASON_STEADY_STREAMS_MISALIGNED)
        verified = False
    if len(pairs) < STEADY_MIN_ALIGNED_SAMPLES:
        reasons.append(REASON_STEADY_INSUFFICIENT_ALIGNED_SAMPLES)
        verified = False
    if analyzed < STEADY_MIN_ANALYZED_DURATION_S:
        reasons.append(REASON_STEADY_INSUFFICIENT_DURATION)
        verified = False
    if pace_cv is None or pace_cv > STEADY_PACE_COEFFICIENT_OF_VARIATION_MAX:
        reasons.append(REASON_STEADY_PACE_VARIABILITY)
        verified = False
    if hr_cv is None or hr_cv > STEADY_HR_COEFFICIENT_OF_VARIATION_MAX:
        reasons.append(REASON_STEADY_HR_VARIABILITY)
        verified = False

    return SteadyStateEvidence(
        evaluated=True,
        steady_intensity_verified=verified,
        hr_coverage_ratio=coverage,
        aligned_sample_count=len(pairs),
        alignment_ratio=alignment_ratio,
        analyzed_duration_s=analyzed,
        pace_coefficient_of_variation=pace_cv,
        hr_coefficient_of_variation=hr_cv,
        reasons=tuple(sorted(set(reasons))),
    )


def _intensity_reasons(distribution: IntensityDistribution) -> list[str]:
    reasons: list[str] = []
    blocking = {
        "no_effective_zones",
        "inconsistent_zone_set",
        "ambiguous_zone_definition",
        "invalid_zone_bands",
        "overlapping_zone_bands",
    }
    if any(code in distribution.missing_data for code in blocking):
        reasons.append(REASON_INTENSITY_ZONE_DEFINITION_UNAVAILABLE)
    if distribution.known_seconds <= 0:
        reasons.append(REASON_INTENSITY_NO_KNOWN_TIME)
    if distribution.coverage is None or distribution.coverage < INTENSITY_MIN_COVERAGE_RATIO:
        reasons.append(REASON_INTENSITY_COVERAGE_BELOW_THRESHOLD)
    return reasons


def _activity_intensity(
    activity: Activity,
    hr_prepared: _PreparedStream,
    pace_prepared: _PreparedStream,
    *,
    zones: Sequence[TrainingZone],
    local_date: date | None,
) -> tuple[IntensityDistribution | None, float | None, list[str], bool]:
    """Compute time in zones only when streams, zones and coverage support it."""
    if not zones:
        return None, None, [REASON_INTENSITY_ZONE_DEFINITION_UNAVAILABLE], False
    start_time = activity.start_time
    duration = _positive_int(activity.duration)
    if local_date is None or start_time is None or start_time.tzinfo is None or duration is None:
        return None, None, [REASON_INTENSITY_NO_KNOWN_TIME], False

    window_end = start_time + timedelta(seconds=duration)
    distribution = calculate_activity_intensity_distribution(
        sport=activity.activity_type or "other",
        as_of=local_date,
        zones=zones,
        hr_stream=[(sample.timestamp, sample.value) for sample in hr_prepared.samples],
        pace_stream=[(sample.timestamp, sample.value) for sample in pace_prepared.samples],
        window_start=start_time,
        window_end=window_end,
        sample_end=window_end,
    )
    reasons = _intensity_reasons(distribution)
    if "unsupported_sport" in distribution.missing_data:
        reasons.append(REASON_INTENSITY_SUPPORTED_SPORT_ONLY)
    suitable = (
        distribution.known_seconds > 0
        and distribution.coverage is not None
        and distribution.coverage >= INTENSITY_MIN_COVERAGE_RATIO
        and not set(reasons)
    )
    return (
        (distribution if suitable else None),
        distribution.coverage,
        sorted(set(reasons)),
        suitable,
    )


def analyze_workout(
    activity: Activity,
    streams: Sequence[ActivityStream],
    *,
    include_segments: bool = False,
    steady_state_suitability: SteadyStateSuitability | None = None,
    options: WorkoutAnalysisOptions | None = None,
    zones: Sequence[TrainingZone] = (),
    local_date: date | None = None,
    comparables: ComparableActivities | None = None,
) -> WorkoutAnalysis:
    """Analyze one activity and its already-loaded streams deterministically.

    ``streams`` may be the repository's flat ``ActivityStream`` records.
    Records with a non-zero ``activity_id`` different from ``activity.id`` are
    ignored with an explicit reason. The result always contains a summary.
    HR, pace, segments, intensity and decoupling are independently
    ``None``/empty with reason codes when data is missing, invalid, misaligned,
    below the configured thresholds, or suitability is not explicitly
    established.

    ``zones`` are the athlete's effective-dated training zones and
    ``local_date`` is the athlete-local activity date. Time in zones is emitted
    only from persisted HR/pace streams when a compatible zone family is
    effective and coverage reaches :data:`INTENSITY_MIN_COVERAGE_RATIO`.
    Aggregate HR or pace never produces it.

    Decoupling is never emitted from activity type alone. Pass
    :class:`SteadyStateSuitability` only with concrete evidence of steady
    effort, homogeneous terrain, and no intervals.
    """
    resolved = options or WorkoutAnalysisOptions()
    summary = summarize_activity(activity, options=resolved)
    is_running = is_running_activity_type(activity.activity_type)
    activity_duration = summary.elapsed_duration_s
    activity_distance = summary.distance_m

    ignored_stream_count = 0
    if activity.id is not None:
        accepted_streams = [stream for stream in streams if stream.activity_id in (0, activity.id)]
        ignored_stream_count = len(streams) - len(accepted_streams)
    else:
        accepted_streams = list(streams)

    requested_types = {stream.type for stream in accepted_streams}
    unknown_types = requested_types - {"hr", "pace"}
    hr_prepared = _prepare_stream(accepted_streams, "hr", resolved)
    pace_prepared = _prepare_stream(accepted_streams, "pace", resolved)

    reasons: list[str] = []
    warnings: list[str] = []

    if not is_running:
        reasons.append(REASON_UNSUPPORTED_SPORT)
    if not streams:
        reasons.append(REASON_NO_STREAMS)
    if ignored_stream_count:
        reasons.append(REASON_FOREIGN_STREAM_IDS_IGNORED)
    if unknown_types:
        warnings.append(WARNING_UNKNOWN_STREAM_TYPES)

    reasons.extend(hr_prepared.reasons)
    reasons.extend(pace_prepared.reasons)

    hr_ready = False
    pace_ready = False
    hr_analysis: HrStreamAnalysis | None = None
    pace_analysis: PaceStreamAnalysis | None = None

    if is_running:
        if hr_prepared.raw_count == 0:
            reasons.append(REASON_MISSING_HR_STREAM)
        elif not hr_prepared.samples:
            reasons.append(REASON_NO_VALID_HR_SAMPLES)
        else:
            hr_ready, hr_reasons = _metric_ready(
                hr_prepared,
                resolved,
                sample_reason=REASON_INSUFFICIENT_HR_SAMPLES,
                duration_reason=REASON_INSUFFICIENT_HR_DURATION,
            )
            reasons.extend(hr_reasons)
            if hr_ready:
                hr_analysis = _analyze_hr(hr_prepared, resolved)

        if pace_prepared.raw_count == 0:
            reasons.append(REASON_MISSING_PACE_STREAM)
        elif not pace_prepared.samples:
            reasons.append(REASON_NO_VALID_PACE_SAMPLES)
        else:
            pace_ready, pace_reasons = _metric_ready(
                pace_prepared,
                resolved,
                sample_reason=REASON_INSUFFICIENT_PACE_SAMPLES,
                duration_reason=REASON_INSUFFICIENT_PACE_DURATION,
            )
            reasons.extend(pace_reasons)
            if pace_ready:
                pace_analysis = _analyze_pace(pace_prepared, resolved)
                if pace_analysis is None:
                    reasons.append(REASON_PACE_NUMERICALLY_UNUSABLE)

    segments: tuple[WorkoutSegment, ...] = ()
    segments_total_distance: float | None = None
    segments_complete: bool | None = None
    segments_supported = False
    if pace_ready and pace_analysis is not None and pace_analysis.distance_m is not None:
        estimated_segments = math.ceil(pace_analysis.distance_m / resolved.split_distance_m)
        if estimated_segments > resolved.max_segments:
            if include_segments:
                reasons.append(REASON_SEGMENTS_EXCEED_RESOURCE_LIMIT)
        else:
            segments_supported = True
            if include_segments:
                segments = _build_segments(
                    _intervals(pace_prepared.samples, resolved.gap_threshold_s),
                    resolved.split_distance_m,
                )
                segments_total_distance = sum(segment.distance_m for segment in segments)
                if activity_distance is not None:
                    segments_complete = segments_total_distance >= activity_distance
                    if not segments_complete:
                        warnings.append(WARNING_SEGMENTS_INCOMPLETE)

    pairs, alignment_ratio = _aligned_pairs(hr_prepared, pace_prepared)
    decoupling: DecouplingResult | None = None
    if is_running and hr_ready and pace_ready:
        suitability = steady_state_suitability
        if suitability is None or not suitability.established:
            reasons.append(REASON_DECOUPLING_SUITABILITY_NOT_ESTABLISHED)
        elif not pairs:
            reasons.append(REASON_STREAMS_MISALIGNED)
        else:
            paired_intervals = _paired_intervals(pairs, resolved.gap_threshold_s)
            paired_duration = sum(
                interval.duration_s for interval in paired_intervals if not interval.is_gap
            )
            analyzed_duration = paired_duration * (
                1.0 - resolved.warmup_fraction - resolved.cooldown_fraction
            )
            if len(pairs) < resolved.decoupling_min_aligned_samples:
                reasons.append(REASON_INSUFFICIENT_ALIGNED_SAMPLES)
            elif analyzed_duration < resolved.decoupling_min_duration_s:
                reasons.append(REASON_INSUFFICIENT_DECOUPLING_DURATION)
            else:
                decoupling = _decoupling(pairs, resolved, suitability.source)
                if decoupling is None:
                    reasons.append(REASON_DECOUPLING_NOT_IDENTIFIABLE)

    intensity: IntensityDistribution | None = None
    intensity_coverage: float | None = None
    if is_running:
        intensity, intensity_coverage, intensity_reasons, _ = _activity_intensity(
            activity,
            hr_prepared,
            pace_prepared,
            zones=zones,
            local_date=local_date,
        )
        reasons.extend(intensity_reasons)
    else:
        reasons.append(REASON_INTENSITY_SUPPORTED_SPORT_ONLY)

    if alignment_ratio is not None and alignment_ratio < 1.0:
        warnings.append(WARNING_PARTIAL_ALIGNMENT)
    if hr_prepared.coverage.gap_count or pace_prepared.coverage.gap_count:
        warnings.append(WARNING_GAPS_EXCLUDED)
    if (
        hr_prepared.invalid_value_count
        or hr_prepared.invalid_timestamp_count
        or pace_prepared.invalid_value_count
        or pace_prepared.invalid_timestamp_count
    ):
        warnings.append(WARNING_INVALID_SAMPLES_REJECTED)
    if (
        hr_analysis is not None
        and summary.max_hr_bpm is not None
        and hr_analysis.max_bpm is not None
        and hr_analysis.max_bpm > summary.max_hr_bpm
    ):
        warnings.append(WARNING_HR_EXCEEDS_RECORDED_MAX)

    stream_duration = (
        pace_analysis.coverage.covered_duration_s
        if pace_analysis is not None
        else hr_analysis.coverage.covered_duration_s
        if hr_analysis is not None
        else None
    )
    stream_distance = pace_analysis.distance_m if pace_analysis is not None else None
    duration_ratio = _ratio(stream_duration, activity_duration)
    distance_ratio = _ratio(stream_distance, activity_distance)
    if duration_ratio is not None and duration_ratio > 1.05:
        warnings.append(WARNING_STREAM_DURATION_EXCEEDS_ACTIVITY)
    if distance_ratio is not None and not (0.98 <= distance_ratio <= 1.02):
        warnings.append(WARNING_STREAM_DISTANCE_DIFFERS)

    missing: list[str] = []
    if hr_prepared.raw_count == 0:
        missing.append("hr_stream")
    if pace_prepared.raw_count == 0:
        missing.append("pace_stream")
    if activity_duration is None:
        missing.append("activity_duration_s")
    if activity_distance is None:
        missing.append("activity_distance_m")
    if is_running and not zones:
        missing.append("athlete_training_zones")

    inapplicable: list[str] = []
    if stream_distance is None:
        inapplicable.append("stream_distance_m")
    if not pairs:
        inapplicable.append("aligned_stream_samples")
    if hr_analysis is None:
        inapplicable.append("hr_analysis")
    if pace_analysis is None:
        inapplicable.append("pace_analysis")
    if include_segments and not segments_supported:
        inapplicable.append("segments")
    if decoupling is None:
        inapplicable.append("decoupling")
    if intensity is None:
        inapplicable.append("intensity")
    if comparables is None:
        inapplicable.append("comparables")

    data_quality = StreamDataQuality(
        streams_provided=len(streams),
        ignored_stream_count=ignored_stream_count,
        has_hr_stream=hr_prepared.raw_count > 0,
        has_pace_stream=pace_prepared.raw_count > 0,
        aligned_sample_count=len(pairs),
        alignment_ratio=alignment_ratio,
        stream_covered_duration_s=stream_duration,
        activity_duration_s=activity_duration,
        activity_duration_coverage_ratio=duration_ratio,
        stream_distance_m=stream_distance,
        activity_distance_m=activity_distance,
        distance_coverage_ratio=distance_ratio,
        intensity_coverage_ratio=intensity_coverage,
        missing=tuple(missing),
        inapplicable=tuple(inapplicable),
        warnings=_dedupe(warnings),
    )

    eligibility = WorkoutEligibility(
        summary=True,
        hr=hr_analysis is not None,
        pace=pace_analysis is not None,
        segments=segments_supported,
        decoupling=decoupling is not None,
        intensity=intensity is not None,
        comparables=comparables is not None,
        reasons=_dedupe(reasons),
    )

    return WorkoutAnalysis(
        summary=summary,
        eligibility=eligibility,
        data_quality=data_quality,
        hr_coverage=hr_prepared.coverage if hr_prepared.raw_count else None,
        pace_coverage=pace_prepared.coverage if pace_prepared.raw_count else None,
        hr=hr_analysis,
        pace=pace_analysis,
        segments=segments,
        segments_requested=include_segments,
        segments_total_distance_m=segments_total_distance,
        segments_complete=segments_complete,
        decoupling=decoupling,
        intensity=intensity,
        comparables=comparables,
    )
