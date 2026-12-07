"""Focused offline tests for deterministic workout analysis.

Covers missing streams, invalid time alignment, sampling gaps, variable
sampling, invalid/out-of-range HR, eligibility, unit conversions, segments,
resource guards, foreign stream IDs, and explicitly gated decoupling.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest

from pacebase.analytics.workout_analysis import (
    REASON_COMPARABLES_ELEVATION_UNKNOWN,
    REASON_COMPARABLES_INSUFFICIENT,
    REASON_DECOUPLING_SUITABILITY_NOT_ESTABLISHED,
    REASON_DUPLICATE_STREAM_TIMESTAMPS,
    REASON_FOREIGN_STREAM_IDS_IGNORED,
    REASON_HR_OUTSIDE_CONFIGURED_BOUNDS,
    REASON_INSUFFICIENT_DECOUPLING_DURATION,
    REASON_INSUFFICIENT_HR_SAMPLES,
    REASON_INSUFFICIENT_PACE_DURATION,
    REASON_INTENSITY_COVERAGE_BELOW_THRESHOLD,
    REASON_INTENSITY_ZONE_DEFINITION_UNAVAILABLE,
    REASON_INVALID_HR_SAMPLES,
    REASON_MISSING_PACE_STREAM,
    REASON_NO_STREAMS,
    REASON_SEGMENTS_EXCEED_RESOURCE_LIMIT,
    REASON_STEADY_MISSING_PREREQUISITES,
    REASON_STEADY_PACE_VARIABILITY,
    REASON_STREAMS_MISALIGNED,
    REASON_UNSUPPORTED_SPORT,
    WARNING_GAPS_EXCLUDED,
    WARNING_HR_EXCEEDS_RECORDED_MAX,
    WARNING_INVALID_SAMPLES_REJECTED,
    WARNING_PARTIAL_ALIGNMENT,
    WARNING_SEGMENTS_INCOMPLETE,
    SteadyStateSuitability,
    WorkoutAnalysisOptions,
    analyze_workout,
    calculate_comparable_activities,
    compare_planned_vs_actual,
    evaluate_steady_state_evidence,
    linked_workout_info,
    pace_s_per_km_to_speed_mps,
    speed_mps_to_pace_s_per_km,
    summarize_activity,
)
from pacebase.domain.entities import Activity, ActivityStream, PlannedWorkout, TrainingZone

START = datetime(2026, 8, 11, 8, 0, 0, tzinfo=UTC)


def _activity(**overrides: object) -> Activity:
    defaults: dict[str, object] = {
        "id": 1,
        "source": "intervals",
        "external_id": "run-1",
        "activity_type": "run",
        "start_time": START,
        "duration": 3600,
        "distance": 10000.0,
        "elevation_gain": 50.0,
        "average_hr": 150,
        "max_hr": 180,
        "average_pace": 360.0,
        "average_speed": 1000.0 / 360.0,
        "training_load": 55.0,
        "perceived_effort": 6,
    }
    defaults.update(overrides)
    return Activity(**defaults)  # type: ignore[arg-type]


def _streams(
    stream_type: str,
    values: list[float],
    *,
    step_s: float = 30.0,
    start: datetime = START,
    activity_id: int = 1,
) -> list[ActivityStream]:
    return [
        ActivityStream(
            activity_id=activity_id,
            type=stream_type,
            timestamp=start + timedelta(seconds=index * step_s),
            value=value,
        )
        for index, value in enumerate(values)
    ]


def _streams_at(
    stream_type: str,
    samples: list[tuple[float, float]],
    *,
    start: datetime = START,
    activity_id: int = 1,
) -> list[ActivityStream]:
    return [
        ActivityStream(
            activity_id=activity_id,
            type=stream_type,
            timestamp=start + timedelta(seconds=offset_s),
            value=value,
        )
        for offset_s, value in samples
    ]


def _suitability() -> SteadyStateSuitability:
    return SteadyStateSuitability(
        source="planned:steady_long_run+route_gradient_review",
        steady_effort=True,
        homogeneous_terrain=True,
        no_intervals=True,
    )


def test_missing_streams_returns_summary_only_with_missing_and_inapplicable() -> None:
    result = analyze_workout(_activity(), [])

    assert result.eligibility.summary is True
    assert result.eligibility.hr is False
    assert result.eligibility.pace is False
    assert result.hr is None
    assert result.pace is None
    assert result.decoupling is None
    assert result.summary.distance_m == 10000.0
    assert result.summary.elapsed_duration_s == 3600
    assert REASON_NO_STREAMS in result.eligibility.reasons
    assert "hr_stream" in result.data_quality.missing
    assert "pace_stream" in result.data_quality.missing
    assert "hr_analysis" in result.data_quality.inapplicable
    assert "decoupling" in result.data_quality.inapplicable
    assert "decoupling" not in result.data_quality.missing


def test_missing_pace_stream_keeps_hr_analysis_independently_available() -> None:
    values = [150.0] * 12
    result = analyze_workout(_activity(), _streams("hr", values))

    assert result.hr is not None
    assert result.pace is None
    assert result.eligibility.hr is True
    assert result.eligibility.pace is False
    assert result.hr.time_weighted_average_bpm == pytest.approx(150.0)
    assert REASON_MISSING_PACE_STREAM in result.eligibility.reasons
    assert result.data_quality.has_pace_stream is False
    assert result.data_quality.alignment_ratio is None


def test_invalid_timestamp_alignment_keeps_independent_analyses_without_decoupling() -> None:
    options = WorkoutAnalysisOptions(
        minimum_stream_samples=3,
        minimum_stream_duration_s=30.0,
        gap_threshold_s=120.0,
        decoupling_min_aligned_samples=3,
        decoupling_min_duration_s=0.0,
    )
    hr = _streams("hr", [150.0, 150.0, 150.0], step_s=30.0)
    pace = _streams_at("pace", [(1.0, 300.0), (31.0, 300.0), (61.0, 300.0)])

    result = analyze_workout(
        _activity(),
        [*hr, *pace],
        steady_state_suitability=_suitability(),
        options=options,
    )

    assert result.hr is not None
    assert result.pace is not None
    assert result.data_quality.aligned_sample_count == 0
    assert result.data_quality.alignment_ratio == 0.0
    assert result.decoupling is None
    assert result.eligibility.decoupling is False
    assert REASON_STREAMS_MISALIGNED in result.eligibility.reasons
    assert WARNING_PARTIAL_ALIGNMENT in result.data_quality.warnings


def test_sampling_gaps_are_excluded_but_not_called_pauses() -> None:
    options = WorkoutAnalysisOptions(
        minimum_stream_samples=3,
        minimum_stream_duration_s=30.0,
        gap_threshold_s=60.0,
    )
    pace = _streams_at(
        "pace",
        [
            (0.0, 300.0),
            (30.0, 300.0),
            (100.0, 300.0),  # 70 s gap; may be sparse sampling, not proven pause
            (130.0, 300.0),
        ],
    )

    result = analyze_workout(_activity(), pace, options=options)

    assert result.pace is not None
    assert result.pace_coverage is not None
    assert result.pace_coverage.gap_count == 1
    assert result.pace_coverage.gap_duration_s == pytest.approx(70.0)
    assert result.pace_coverage.recorded_span_s == pytest.approx(130.0)
    assert result.pace_coverage.covered_duration_s == pytest.approx(60.0)
    assert result.pace.distance_m == pytest.approx(200.0)
    assert result.pace.average_speed_mps == pytest.approx(200.0 / 60.0)
    assert WARNING_GAPS_EXCLUDED in result.data_quality.warnings


def test_variable_sampling_uses_actual_interval_durations() -> None:
    options = WorkoutAnalysisOptions(
        minimum_stream_samples=2,
        minimum_stream_duration_s=0.0,
        gap_threshold_s=60.0,
    )
    pace = _streams_at("pace", [(0.0, 300.0), (10.0, 300.0), (70.0, 300.0)])

    result = analyze_workout(_activity(), pace, options=options)

    assert result.pace is not None
    assert result.pace_coverage is not None
    assert result.pace_coverage.covered_duration_s == pytest.approx(70.0)
    assert result.pace_coverage.min_interval_s == pytest.approx(10.0)
    assert result.pace_coverage.max_interval_s == pytest.approx(60.0)
    assert result.pace_coverage.median_interval_s == pytest.approx(35.0)
    assert result.pace.distance_m == pytest.approx(70.0 * 1000.0 / 300.0)
    assert result.pace.time_weighted_average_pace_s_per_km == pytest.approx(300.0)
    assert result.pace.average_speed_mps == pytest.approx(1000.0 / 300.0)


def test_invalid_hr_values_are_rejected_and_reported() -> None:
    options = WorkoutAnalysisOptions(
        minimum_stream_samples=3,
        minimum_stream_duration_s=30.0,
        gap_threshold_s=120.0,
    )
    values = [
        150.0,
        0.0,
        -10.0,
        float("nan"),
        float("inf"),
        150.0,
        150.0,
        150.0,
        150.0,
        150.0,
        150.0,
        150.0,
    ]
    result = analyze_workout(_activity(), _streams("hr", values), options=options)

    assert result.hr is not None
    assert result.hr_coverage is not None
    assert result.hr_coverage.valid_sample_count == 8
    assert result.hr_coverage.rejected_sample_count == 4
    assert result.hr.time_weighted_average_bpm == pytest.approx(150.0)
    assert result.hr.min_bpm == pytest.approx(150.0)
    assert result.hr.max_bpm == pytest.approx(150.0)
    assert REASON_INVALID_HR_SAMPLES in result.eligibility.reasons
    assert WARNING_INVALID_SAMPLES_REJECTED in result.data_quality.warnings


def test_hr_outside_caller_bounds_is_rejected_with_explicit_reason() -> None:
    options = WorkoutAnalysisOptions(
        minimum_stream_samples=10,
        minimum_stream_duration_s=300.0,
        gap_threshold_s=120.0,
        hr_bounds_bpm=(100.0, 200.0),
    )
    values = [150.0] * 11 + [240.0]

    result = analyze_workout(_activity(), _streams("hr", values), options=options)

    assert result.hr is not None
    assert result.hr_coverage is not None
    assert result.hr_coverage.valid_sample_count == 11
    assert result.hr_coverage.rejected_sample_count == 1
    assert REASON_HR_OUTSIDE_CONFIGURED_BOUNDS in result.eligibility.reasons
    assert REASON_INVALID_HR_SAMPLES not in result.eligibility.reasons


def test_raw_hr_above_recorded_max_is_kept_but_warned() -> None:
    options = WorkoutAnalysisOptions(
        minimum_stream_samples=3,
        minimum_stream_duration_s=30.0,
        gap_threshold_s=120.0,
    )
    result = analyze_workout(_activity(max_hr=180), _streams("hr", [240.0] * 12), options=options)

    assert result.hr is not None
    assert result.hr.max_bpm == pytest.approx(240.0)
    assert WARNING_HR_EXCEEDS_RECORDED_MAX in result.data_quality.warnings


def test_non_running_activity_is_summary_only() -> None:
    activity = _activity(activity_type="ride", average_pace=None, distance=40000.0)
    streams = [*_streams("hr", [140.0] * 12), *_streams("pace", [240.0] * 12)]

    result = analyze_workout(activity, streams)

    assert result.eligibility.summary is True
    assert result.eligibility.hr is False
    assert result.eligibility.pace is False
    assert result.eligibility.decoupling is False
    assert result.hr is None
    assert result.pace is None
    assert REASON_UNSUPPORTED_SPORT in result.eligibility.reasons


def test_duplicate_timestamps_prevent_stream_analysis() -> None:
    options = WorkoutAnalysisOptions(
        minimum_stream_samples=3,
        minimum_stream_duration_s=0.0,
        gap_threshold_s=120.0,
    )
    pace = _streams_at(
        "pace",
        [(0.0, 300.0), (30.0, 300.0), (30.0, 300.0), (60.0, 300.0)],
    )

    result = analyze_workout(_activity(), pace, options=options)

    assert result.pace is None
    assert result.eligibility.pace is False
    assert REASON_DUPLICATE_STREAM_TIMESTAMPS in result.eligibility.reasons


def test_foreign_activity_stream_ids_are_ignored_with_reason() -> None:
    foreign = _streams("hr", [150.0] * 12, activity_id=999)

    result = analyze_workout(_activity(), foreign)

    assert result.hr is None
    assert result.eligibility.hr is False
    assert result.data_quality.streams_provided == 12
    assert result.data_quality.ignored_stream_count == 12
    assert REASON_FOREIGN_STREAM_IDS_IGNORED in result.eligibility.reasons


def test_short_streams_report_insufficient_sample_reasons() -> None:
    result = analyze_workout(_activity(), _streams("hr", [150.0, 151.0, 152.0]))

    assert result.hr is None
    assert result.eligibility.hr is False
    assert REASON_INSUFFICIENT_HR_SAMPLES in result.eligibility.reasons


def test_zero_duration_coverage_is_not_ready_even_with_zero_minimum() -> None:
    options = WorkoutAnalysisOptions(
        minimum_stream_samples=2,
        minimum_stream_duration_s=0.0,
        gap_threshold_s=60.0,
    )
    pace = _streams_at("pace", [(0.0, 300.0), (100.0, 300.0)])

    result = analyze_workout(_activity(duration=0), pace, options=options)

    assert result.pace is None
    assert result.eligibility.pace is False
    assert REASON_INSUFFICIENT_PACE_DURATION in result.eligibility.reasons
    assert result.summary.elapsed_duration_s is None
    assert "activity_duration_s" in result.data_quality.missing


def test_unit_conversion_helpers_round_trip() -> None:
    assert pace_s_per_km_to_speed_mps(300.0) == pytest.approx(1000.0 / 300.0)
    assert speed_mps_to_pace_s_per_km(1000.0 / 300.0) == pytest.approx(300.0)

    with pytest.raises(ValueError):
        pace_s_per_km_to_speed_mps(0.0)
    with pytest.raises(ValueError):
        speed_mps_to_pace_s_per_km(float("nan"))


def test_summary_derives_pace_from_speed_with_provenance() -> None:
    activity = _activity(average_pace=None, average_speed=3.0)

    summary = summarize_activity(activity)

    assert summary.average_pace_s_per_km == pytest.approx(1000.0 / 3.0)
    assert summary.average_speed_mps == pytest.approx(3.0)
    assert summary.pace_source == "derived_from_average_speed"
    assert summary.speed_source == "provider"
    assert "average_pace_s_per_km" not in summary.missing_fields


def test_segments_include_full_and_partial_kilometres_and_flag_incomplete_coverage() -> None:
    options = WorkoutAnalysisOptions(
        minimum_stream_samples=10,
        minimum_stream_duration_s=300.0,
        gap_threshold_s=60.0,
    )
    pace = _streams("pace", [300.0] * 13)  # 12 intervals × 30 s = 360 s → 1200 m

    result = analyze_workout(_activity(), pace, include_segments=True, options=options)

    assert result.segments_requested is True
    assert len(result.segments) == 2
    assert result.segments[0].distance_m == pytest.approx(1000.0)
    assert result.segments[0].duration_s == pytest.approx(300.0)
    assert result.segments[0].partial is False
    assert result.segments[1].distance_m == pytest.approx(200.0)
    assert result.segments[1].duration_s == pytest.approx(60.0)
    assert result.segments[1].partial is True
    assert result.segments_total_distance_m == pytest.approx(1200.0)
    assert result.segments_complete is False
    assert WARNING_SEGMENTS_INCOMPLETE in result.data_quality.warnings


def test_near_zero_pace_cannot_exhaust_segment_building() -> None:
    options = WorkoutAnalysisOptions(
        minimum_stream_samples=2,
        minimum_stream_duration_s=0.0,
        gap_threshold_s=120.0,
        max_segments=5,
    )
    pace = _streams_at("pace", [(0.0, 1e-6), (30.0, 1e-6)])

    result = analyze_workout(_activity(), pace, include_segments=True, options=options)

    assert result.pace is not None
    assert result.segments == ()
    assert result.eligibility.segments is False
    assert result.segments_requested is True
    assert REASON_SEGMENTS_EXCEED_RESOURCE_LIMIT in result.eligibility.reasons
    assert "segments" in result.data_quality.inapplicable


def test_decoupling_is_not_emitted_without_explicit_suitability() -> None:
    options = WorkoutAnalysisOptions(
        minimum_stream_samples=10,
        minimum_stream_duration_s=300.0,
        gap_threshold_s=120.0,
        decoupling_min_aligned_samples=10,
        decoupling_min_duration_s=300.0,
    )
    hr = _streams("hr", [150.0] * 21)
    pace = _streams("pace", [300.0] * 21)

    result = analyze_workout(_activity(), [*hr, *pace], options=options)

    assert result.decoupling is None
    assert result.eligibility.decoupling is False
    assert REASON_DECOUPLING_SUITABILITY_NOT_ESTABLISHED in result.eligibility.reasons
    assert "decoupling" in result.data_quality.inapplicable


def test_decoupling_requires_every_suitability_flag() -> None:
    options = WorkoutAnalysisOptions(
        minimum_stream_samples=10,
        minimum_stream_duration_s=300.0,
        gap_threshold_s=120.0,
        decoupling_min_aligned_samples=10,
        decoupling_min_duration_s=300.0,
    )
    hr = _streams("hr", [150.0] * 21)
    pace = _streams("pace", [300.0] * 21)
    suitability = SteadyStateSuitability(
        source="planned:steady_long_run",
        steady_effort=True,
        homogeneous_terrain=False,
        no_intervals=True,
    )

    result = analyze_workout(
        _activity(),
        [*hr, *pace],
        steady_state_suitability=suitability,
        options=options,
    )

    assert result.decoupling is None
    assert REASON_DECOUPLING_SUITABILITY_NOT_ESTABLISHED in result.eligibility.reasons


def test_decoupling_is_positive_when_second_half_is_slower_at_same_hr() -> None:
    options = WorkoutAnalysisOptions(
        minimum_stream_samples=10,
        minimum_stream_duration_s=300.0,
        gap_threshold_s=120.0,
        decoupling_min_aligned_samples=10,
        decoupling_min_duration_s=300.0,
    )
    hr = _streams("hr", [150.0] * 21)
    pace = _streams("pace", [300.0] * 10 + [330.0] * 11)

    result = analyze_workout(
        _activity(),
        [*hr, *pace],
        steady_state_suitability=_suitability(),
        options=options,
    )

    assert result.decoupling is not None
    assert result.eligibility.decoupling is True
    assert result.decoupling.suitability_source == "planned:steady_long_run+route_gradient_review"
    assert result.decoupling.first_half_efficiency_mps_per_bpm is not None
    assert result.decoupling.second_half_efficiency_mps_per_bpm is not None
    assert (
        result.decoupling.first_half_efficiency_mps_per_bpm
        > result.decoupling.second_half_efficiency_mps_per_bpm
    )
    expected = (
        (
            result.decoupling.first_half_efficiency_mps_per_bpm
            - result.decoupling.second_half_efficiency_mps_per_bpm
        )
        / result.decoupling.first_half_efficiency_mps_per_bpm
        * 100.0
    )
    assert result.decoupling.decoupling_percent == pytest.approx(expected)
    assert result.decoupling.decoupling_percent > 0


def test_decoupling_minimum_applies_after_warmup_and_cooldown() -> None:
    options = WorkoutAnalysisOptions(
        minimum_stream_samples=10,
        minimum_stream_duration_s=300.0,
        gap_threshold_s=120.0,
        decoupling_min_aligned_samples=10,
        decoupling_min_duration_s=400.0,
        warmup_fraction=0.25,
        cooldown_fraction=0.25,
    )
    hr = _streams("hr", [150.0] * 21)
    pace = _streams("pace", [300.0] * 21)

    result = analyze_workout(
        _activity(),
        [*hr, *pace],
        steady_state_suitability=_suitability(),
        options=options,
    )

    # 600 s covered, but only 300 s remain after 25% warm-up and 25% cool-down.
    assert result.decoupling is None
    assert result.eligibility.decoupling is False
    assert REASON_INSUFFICIENT_DECOUPLING_DURATION in result.eligibility.reasons


# ---------------------------------------------------------------------------
# Per-activity intensity, comparables and linked workout context
# ---------------------------------------------------------------------------


def _hr_zones() -> list[TrainingZone]:
    return [
        TrainingZone(
            zone_type="heart_rate",
            method="manual_hr",
            unit="bpm",
            lower_bound=100.0,
            upper_bound=140.0,
            source="manual",
            effective_date=date(2026, 1, 1),
            description="easy",
        ),
        TrainingZone(
            zone_type="heart_rate",
            method="manual_hr",
            unit="bpm",
            lower_bound=140.0,
            upper_bound=200.0,
            source="manual",
            effective_date=date(2026, 1, 1),
            description="hard",
        ),
    ]


def test_intensity_is_time_weighted_only_with_zones_and_sufficient_coverage() -> None:
    hr = _streams_at("hr", [(index * 10.0, 150.0) for index in range(181)])
    pace = _streams_at("pace", [(index * 10.0, 300.0) for index in range(181)])

    without_zones = analyze_workout(
        _activity(duration=1800, distance=6000.0),
        [*hr, *pace],
        local_date=START.date(),
    )
    assert without_zones.intensity is None
    assert without_zones.eligibility.intensity is False
    assert REASON_INTENSITY_ZONE_DEFINITION_UNAVAILABLE in without_zones.eligibility.reasons
    assert "athlete_training_zones" in without_zones.data_quality.missing

    result = analyze_workout(
        _activity(duration=1800, distance=6000.0),
        [*hr, *pace],
        zones=_hr_zones(),
        local_date=START.date(),
    )
    assert result.eligibility.intensity is True
    assert result.intensity is not None
    assert result.intensity.metric == "heart_rate"
    assert result.intensity.zone_method == "manual_hr"
    assert result.intensity.known_seconds == pytest.approx(1800.0)
    assert result.intensity.coverage == pytest.approx(1.0)
    assert result.data_quality.intensity_coverage_ratio == pytest.approx(1.0)
    assert [zone.seconds for zone in result.intensity.zone_times] == [
        pytest.approx(0.0),
        pytest.approx(1800.0),
    ]


def test_intensity_is_withheld_when_stream_coverage_is_low() -> None:
    hr = _streams("hr", [150.0] * 16, step_s=10.0)  # 150 s of covered HR only
    pace = _streams("pace", [300.0] * 16, step_s=10.0)

    result = analyze_workout(
        _activity(duration=3600, distance=10000.0),
        [*hr, *pace],
        zones=_hr_zones(),
        local_date=START.date(),
    )

    assert result.intensity is None
    assert result.eligibility.intensity is False
    assert REASON_INTENSITY_COVERAGE_BELOW_THRESHOLD in result.eligibility.reasons
    assert result.data_quality.intensity_coverage_ratio == pytest.approx(150.0 / 3600.0)


def test_comparables_are_descriptive_medians_not_a_best_performance() -> None:
    target = _activity(id=10, external_id="target", duration=1800, distance=6000.0)
    candidates = [
        _activity(
            id=1,
            external_id="prior-1",
            start_time=START - timedelta(days=10),
            duration=1800,
            distance=6000.0,
            average_pace=320.0,
            average_speed=None,
        ),
        _activity(
            id=2,
            external_id="prior-2",
            start_time=START - timedelta(days=20),
            duration=1900,
            distance=6100.0,
            average_pace=330.0,
            average_speed=None,
        ),
        _activity(
            id=3,
            external_id="prior-3",
            start_time=START - timedelta(days=30),
            duration=1750,
            distance=5900.0,
            average_pace=340.0,
            average_speed=None,
        ),
        # Mismatched distance: excluded from the cohort.
        _activity(
            id=4,
            external_id="far-too-long",
            start_time=START - timedelta(days=40),
            duration=1800,
            distance=20000.0,
            average_pace=250.0,
            average_speed=None,
        ),
        # Target itself is never a comparable.
        target,
    ]

    comparables = calculate_comparable_activities(target, candidates)

    assert comparables.sample_size == 3
    assert comparables.sufficient_evidence is True
    assert comparables.candidate_count == 4
    assert comparables.median_pace_s_per_km == pytest.approx(330.0)
    assert comparables.pace_mad_s_per_km == pytest.approx(10.0)
    assert {item.external_id for item in comparables.items} == {
        "prior-1",
        "prior-2",
        "prior-3",
    }


def test_comparables_report_insufficient_evidence_for_mismatched_elevation() -> None:
    target = _activity(id=10, external_id="target", duration=1800, distance=6000.0)
    flat = _activity(
        id=1,
        external_id="flat-1",
        start_time=START - timedelta(days=10),
        duration=1800,
        distance=6000.0,
        elevation_gain=200.0,
        average_pace=320.0,
        average_speed=None,
    )
    unknown = _activity(
        id=2,
        external_id="unknown-elevation",
        start_time=START - timedelta(days=11),
        duration=1800,
        distance=6000.0,
        elevation_gain=None,
        average_pace=320.0,
        average_speed=None,
    )

    comparables = calculate_comparable_activities(target, [flat, unknown])

    assert comparables.sample_size == 0
    assert comparables.sufficient_evidence is False
    assert REASON_COMPARABLES_INSUFFICIENT in comparables.insufficient_reasons
    assert REASON_COMPARABLES_ELEVATION_UNKNOWN in comparables.insufficient_reasons


def test_linked_workout_projection_and_planned_versus_actual_are_objective() -> None:
    workout = PlannedWorkout(
        id=7,
        plan_id=3,
        week_start=START.date(),
        scheduled_date=START.date(),
        sport="running",
        workout_type="long",
        purpose="Aerobic endurance",
        status="completed",
        distance_min_m=5900.0,
        distance_max_m=6100.0,
        duration_min_s=1700,
        duration_max_s=1900,
        ascent_min_m=80.0,
        ascent_max_m=120.0,
    )
    summary = summarize_activity(_activity(duration=1800, distance=6000.0))
    info = linked_workout_info(workout)
    comparison = compare_planned_vs_actual(workout, summary)

    assert info.workout_id == 7
    assert info.purpose == "Aerobic endurance"
    assert info.workout_type == "long"
    assert comparison.distance_within_planned_range is True
    assert comparison.duration_within_planned_range is True
    assert comparison.actual_distance_m == pytest.approx(6000.0)
    assert comparison.missing == ()


@pytest.mark.parametrize(
    ("second_half_pace", "expected_verified"),
    [(300.0, True), (200.0, False)],
)
def test_steady_evidence_gate_requires_low_pace_and_hr_variability(
    second_half_pace: float, expected_verified: bool
) -> None:
    paces = [300.0] * 90 + [second_half_pace] * 91
    hr = _streams_at("hr", [(index * 10.0, 150.0) for index in range(181)])
    pace = _streams_at("pace", [(index * 10.0, value) for index, value in enumerate(paces)])

    evidence = evaluate_steady_state_evidence(
        _activity(duration=1800, distance=6000.0),
        [*hr, *pace],
    )

    assert evidence.evaluated is True
    assert evidence.steady_intensity_verified is expected_verified
    assert evidence.hr_coverage_ratio == pytest.approx(1.0)
    if not expected_verified:
        assert REASON_STEADY_PACE_VARIABILITY in evidence.reasons


def test_steady_evidence_is_unknown_without_streams() -> None:
    evidence = evaluate_steady_state_evidence(_activity(), [])

    assert evidence.evaluated is False
    assert evidence.steady_intensity_verified is None
    assert evidence.hr_coverage_ratio is None
    assert REASON_STEADY_MISSING_PREREQUISITES in evidence.reasons
