"""Focused tests for transparent fitness-trend cohorts and personal benchmarks.

Covers comparable versus mismatched cohorts, trail/run separation, explicit
steady-intensity coverage evidence, sparse evidence, uncertainty, realistic
mapper-shaped inputs and benchmark provenance. All fixtures are synthetic and
deterministic; no provider access or streams are involved.
"""

from dataclasses import asdict
from datetime import UTC, date, datetime, timedelta, timezone

import pytest

from pacebase.adapters.intervals.mapper import map_activity
from pacebase.analytics.fitness_trends import (
    BENCHMARK_DISTANCE_TOLERANCE_RATIO,
    DIRECTION_FASTER,
    DIRECTION_SLOWER,
    DIRECTION_UNCHANGED,
    PACE_SOURCE_DERIVED,
    PACE_SOURCE_REPORTED,
    REASON_COHORTS_INSUFFICIENT,
    REASON_HR_COVERAGE_BELOW_THRESHOLD,
    REASON_HR_COVERAGE_UNKNOWN,
    REASON_INSUFFICIENT_EARLIER_SAMPLES,
    REASON_INSUFFICIENT_LATER_SAMPLES,
    REASON_MEDIAN_HR_NOT_COMPARABLE,
    REASON_NO_QUALIFYING_COHORTS,
    REASON_STEADY_INTENSITY_NOT_VERIFIED,
    REASON_STEADY_INTENSITY_UNKNOWN,
    REASON_SUBSET_SAMPLING_ASYMMETRIC,
    REASON_SUBSET_SAMPLING_INCOMPLETE,
    STEADY_EVIDENCE_COVERAGE_BELOW_THRESHOLD,
    STEADY_EVIDENCE_HR_COVERAGE_UNKNOWN,
    STEADY_EVIDENCE_NOT_VERIFIED,
    STEADY_EVIDENCE_UNKNOWN,
    STEADY_EVIDENCE_VERIFIED,
    TERRAIN_FLAT,
    TERRAIN_UNKNOWN,
    VERIFIED_STEADY_COVERAGE_INELIGIBLE,
    CohortComparison,
    FitnessTrendFilters,
    calculate_fitness_trends,
    calculate_personal_bests,
)

START = date(2026, 1, 1)
END = date(2026, 2, 28)
SPLIT = date(2026, 1, 30)


def _run(
    day: date,
    *,
    pace: float | None = 300.0,
    hr: float | None = 150,
    distance: float | None = 10_000.0,
    duration: int | None = 3600,
    elevation: float | None = 20.0,
    activity_type: str = "run",
    coverage: float | None = None,
    steady: bool | None = None,
    **extra: object,
) -> dict[str, object]:
    """Return one mapper-shaped normalized activity dict.

    The Intervals mapper sets ``average_pace=None`` and populates
    ``average_speed``; ``coverage`` and ``steady`` are absent unless explicitly
    supplied, mirroring the current adapter contract.
    """
    activity: dict[str, object] = {
        "id": None,
        "source": "intervals",
        "external_id": f"{day.isoformat()}-{activity_type}",
        "activity_type": activity_type,
        "start_time": datetime(day.year, day.month, day.day, 8, 0, tzinfo=UTC),
        "distance": distance,
        "duration": duration,
        "elevation_gain": elevation,
        "average_hr": hr,
        "average_pace": None,
        "average_speed": (1000.0 / pace) if isinstance(pace, (int, float)) and pace else None,
    }
    if coverage is not None:
        activity["hr_coverage_ratio"] = coverage
    if steady is not None:
        activity["steady_intensity_verified"] = steady
    activity.update(extra)
    return activity


def _cohort(result: object, **criteria: str) -> object:
    """Return the single cohort matching all supplied attribute criteria."""
    assert hasattr(result, "cohorts")
    matches = [
        cohort
        for cohort in result.cohorts  # type: ignore[attr-defined]
        if all(getattr(cohort, key) == value for key, value in criteria.items())
    ]
    assert len(matches) == 1, f"expected one cohort for {criteria}, got {len(matches)}"
    return matches[0]


def _window(*days: int, pace: float, coverage: float | None, **kwargs: object) -> list[dict]:
    """Build activities for January days when positive, else February days."""
    activities: list[dict] = []
    for day in days:
        actual_day = date(2026, 1, day) if day < 32 else date(2026, 2, day - 30)
        activities.append(_run(actual_day, pace=pace, coverage=coverage, **kwargs))
    return activities


# ---------------------------------------------------------------------------
# Trend cohorts
# ---------------------------------------------------------------------------


def test_comparable_cohort_reports_faster_direction_with_dispersion() -> None:
    """Identical type, terrain and duration compare two coverage-verified windows."""
    activities = [
        _run(date(2026, 1, 5), pace=330.0, coverage=0.95, steady=True),
        _run(date(2026, 1, 10), pace=332.0, coverage=0.95, steady=True),
        _run(date(2026, 1, 15), pace=328.0, coverage=0.95, steady=True),
        _run(date(2026, 2, 5), pace=320.0, coverage=0.95, steady=True),
        _run(date(2026, 2, 10), pace=322.0, coverage=0.95, steady=True),
        _run(date(2026, 2, 15), pace=318.0, coverage=0.95, steady=True),
    ]
    result = calculate_fitness_trends(activities, start=START, end=END)

    assert result.sufficient_evidence is True
    assert result.insufficient_reasons == ()
    assert result.comparison_split_date == SPLIT
    assert result.excluded_activity_count == 0
    assert result.undated_activity_count == 0

    cohort = _cohort(result, category="running", activity_type="run", terrain=TERRAIN_FLAT)
    assert cohort.earlier.sample_size == 3
    assert cohort.later.sample_size == 3
    assert cohort.earlier.median_pace_s_per_km == pytest.approx(330.0)
    assert cohort.earlier.pace_mad_s_per_km == pytest.approx(2.0)
    assert cohort.later.median_pace_s_per_km == pytest.approx(320.0)
    assert cohort.pace_change_s_per_km == pytest.approx(-10.0)
    assert cohort.pace_change_ratio == pytest.approx(-10.0 / 330.0)
    assert cohort.direction == DIRECTION_FASTER
    assert cohort.steady_intensity_evidence == STEADY_EVIDENCE_VERIFIED
    assert cohort.sufficient_evidence is True
    assert cohort.insufficient_reasons == ()
    assert cohort.earlier.pace_source_counts == {PACE_SOURCE_DERIVED: 3}
    assert cohort.earlier.median_hr_coverage_ratio == pytest.approx(0.95)
    assert cohort.selection_criteria


def test_slower_and_unchanged_directions_are_distinguished() -> None:
    """Pace shift sign determines direction, and tiny verified shifts are unchanged."""
    slower = calculate_fitness_trends(
        _window(5, 10, 15, pace=300.0, coverage=0.95, steady=True)
        + _window(35, 40, 45, pace=310.0, coverage=0.95, steady=True),
        start=START,
        end=END,
    )
    slower_cohort = _cohort(slower, category="running")
    assert slower_cohort.direction == DIRECTION_SLOWER
    assert slower_cohort.pace_change_s_per_km == pytest.approx(10.0)

    unchanged = calculate_fitness_trends(
        _window(5, 10, 15, pace=300.0, coverage=0.95, steady=True)
        + _window(35, 40, 45, pace=300.5, coverage=0.95, steady=True),
        start=START,
        end=END,
    )
    unchanged_cohort = _cohort(unchanged, category="running")
    assert unchanged_cohort.direction == DIRECTION_UNCHANGED
    assert unchanged_cohort.earlier.pace_mad_s_per_km == 0.0
    assert unchanged_cohort.later.pace_mad_s_per_km == 0.0


def test_mismatched_terrain_and_duration_are_not_conflated() -> None:
    """Different terrain or duration produces separate insufficient cohorts."""
    activities = _window(
        5, 10, 15, pace=300.0, coverage=0.95, steady=True, elevation=20.0, duration=3600
    )
    activities += _window(
        35, 40, 45, pace=280.0, coverage=0.95, steady=True, elevation=500.0, duration=7200
    )
    result = calculate_fitness_trends(activities, start=START, end=END)

    assert len(result.cohorts) == 2
    assert result.sufficient_evidence is False
    assert result.insufficient_reasons == (REASON_COHORTS_INSUFFICIENT,)
    flat = _cohort(result, category="running", terrain=TERRAIN_FLAT, duration_bucket="medium")
    hilly = _cohort(result, category="running", terrain="hilly", duration_bucket="long")
    assert flat.later.sample_size == 0
    assert flat.insufficient_reasons == (REASON_INSUFFICIENT_LATER_SAMPLES,)
    assert flat.direction is None
    assert hilly.earlier.sample_size == 0
    assert hilly.insufficient_reasons == (REASON_INSUFFICIENT_EARLIER_SAMPLES,)
    assert hilly.direction is None


def test_trailrun_and_road_run_never_share_a_cohort() -> None:
    """Raw activity_type separates trailrun from run even within one category."""
    activities = _window(5, 10, 15, pace=300.0, coverage=0.95, steady=True)
    activities += _window(35, 40, 45, pace=300.0, coverage=0.95, steady=True)
    activities += _window(6, 11, pace=360.0, coverage=0.95, steady=True, activity_type="trailrun")
    activities.append(
        _run(date(2026, 2, 6), pace=360.0, coverage=0.95, steady=True, activity_type="trailrun")
    )
    activities += _window(
        7, 12, pace=300.0, coverage=0.95, steady=True, activity_type="treadmill", elevation=0.0
    )
    activities.append(
        _run(
            date(2026, 2, 7),
            pace=300.0,
            coverage=0.95,
            steady=True,
            activity_type="treadmill",
            elevation=0.0,
        )
    )

    result = calculate_fitness_trends(activities, start=START, end=END)
    assert {cohort.activity_type for cohort in result.cohorts} == {
        "run",
        "trailrun",
        "treadmill",
    }
    road = _cohort(result, activity_type="run")
    trail = _cohort(result, activity_type="trailrun")
    assert road.earlier.sample_size == 3
    assert road.later.sample_size == 3
    assert road.sufficient_evidence is True
    assert trail.earlier.sample_size == 2
    assert trail.insufficient_reasons == (
        REASON_INSUFFICIENT_EARLIER_SAMPLES,
        REASON_INSUFFICIENT_LATER_SAMPLES,
    )


def test_hr_coverage_alone_is_not_steady_intensity_evidence() -> None:
    """Known coverage without an explicit verification flag stays insufficient."""
    result = calculate_fitness_trends(
        _window(5, 10, 15, pace=330.0, coverage=0.95)
        + _window(35, 40, 45, pace=320.0, coverage=0.95),
        start=START,
        end=END,
    )
    cohort = _cohort(result, category="running")

    assert cohort.earlier.steady_unknown_sample_count == 3
    assert cohort.earlier.steady_verified_sample_count == 0
    assert cohort.steady_intensity_evidence == STEADY_EVIDENCE_UNKNOWN
    assert cohort.insufficient_reasons == (REASON_STEADY_INTENSITY_UNKNOWN,)
    assert cohort.sufficient_evidence is False
    assert result.sufficient_evidence is False


def test_explicitly_unverified_steady_evidence_is_distinguished() -> None:
    """``steady_intensity_verified=False`` is not the same as absent evidence."""
    result = calculate_fitness_trends(
        _window(5, 10, 15, pace=330.0, coverage=0.95, steady=False)
        + _window(35, 40, 45, pace=320.0, coverage=0.95, steady=False),
        start=START,
        end=END,
    )
    cohort = _cohort(result, category="running")

    assert cohort.earlier.steady_unknown_sample_count == 0
    assert cohort.earlier.steady_verified_sample_count == 0
    assert cohort.steady_intensity_evidence == STEADY_EVIDENCE_NOT_VERIFIED
    assert cohort.insufficient_reasons == (REASON_STEADY_INTENSITY_NOT_VERIFIED,)
    assert cohort.direction is None


def test_non_boolean_steady_flag_is_treated_as_unknown() -> None:
    """A non-boolean flag is never coerced into verification evidence."""
    result = calculate_fitness_trends(
        _window(5, 10, 15, pace=330.0, coverage=0.95, steady_intensity_verified=1)
        + _window(35, 40, 45, pace=320.0, coverage=0.95, steady_intensity_verified=1),
        start=START,
        end=END,
    )
    cohort = _cohort(result, category="running")
    assert cohort.earlier.steady_unknown_sample_count == 3
    assert cohort.insufficient_reasons == (REASON_STEADY_INTENSITY_UNKNOWN,)


def test_missing_hr_coverage_blocks_sufficiency() -> None:
    """Verified steadiness still requires known HR sampling coverage."""
    result = calculate_fitness_trends(
        _window(5, 10, 15, pace=330.0, coverage=None, steady=True)
        + _window(35, 40, 45, pace=320.0, coverage=None, steady=True),
        start=START,
        end=END,
    )
    cohort = _cohort(result, category="running")

    assert cohort.earlier.median_hr_coverage_ratio is None
    assert cohort.earlier.covered_sample_count == 0
    assert cohort.steady_intensity_evidence == STEADY_EVIDENCE_HR_COVERAGE_UNKNOWN
    assert cohort.insufficient_reasons == (REASON_HR_COVERAGE_UNKNOWN,)
    assert cohort.sufficient_evidence is False
    assert cohort.direction is None
    assert result.sufficient_evidence is False
    assert any("hr_coverage_ratio" in line for line in result.limitations)


def test_low_hr_coverage_is_below_threshold() -> None:
    """Known coverage under the threshold is reported, not treated as absent."""
    result = calculate_fitness_trends(
        _window(5, 10, 15, pace=330.0, coverage=0.5, steady=True)
        + _window(35, 40, 45, pace=320.0, coverage=0.5, steady=True),
        start=START,
        end=END,
    )
    cohort = _cohort(result, category="running")

    assert cohort.earlier.median_hr_coverage_ratio == pytest.approx(0.5)
    assert cohort.steady_intensity_evidence == STEADY_EVIDENCE_COVERAGE_BELOW_THRESHOLD
    assert cohort.insufficient_reasons == (REASON_HR_COVERAGE_BELOW_THRESHOLD,)
    assert cohort.sufficient_evidence is False
    assert cohort.direction is None


def test_partial_coverage_within_window_is_unknown_for_that_window() -> None:
    """One activity without coverage makes the window coverage unknown."""
    activities = _window(5, 10, pace=330.0, coverage=0.95, steady=True)
    activities.append(_run(date(2026, 1, 15), pace=330.0, coverage=None, steady=True))
    activities += _window(35, 40, 45, pace=320.0, coverage=0.95, steady=True)
    result = calculate_fitness_trends(activities, start=START, end=END)
    cohort = _cohort(result, category="running")

    assert cohort.earlier.covered_sample_count == 2
    assert cohort.earlier.median_hr_coverage_ratio == pytest.approx(0.95)
    assert REASON_HR_COVERAGE_UNKNOWN in cohort.insufficient_reasons
    assert cohort.steady_intensity_evidence == STEADY_EVIDENCE_HR_COVERAGE_UNKNOWN


def test_non_finite_coverage_is_treated_as_unknown() -> None:
    """NaN/inf coverage is not accepted as evidence."""
    activities = _window(5, 10, 15, pace=330.0, coverage=float("nan"), steady=True) + _window(
        35, 40, 45, pace=320.0, coverage=float("inf"), steady=True
    )
    result = calculate_fitness_trends(activities, start=START, end=END)
    cohort = _cohort(result, category="running")
    assert cohort.earlier.median_hr_coverage_ratio is None
    assert REASON_HR_COVERAGE_UNKNOWN in cohort.insufficient_reasons


def test_sparse_single_window_cohort_returns_insufficient_evidence() -> None:
    """Two earlier activities and none later never produce a trend claim."""
    result = calculate_fitness_trends(
        _window(5, 10, pace=300.0, coverage=0.95, steady=True), start=START, end=END
    )
    assert result.sufficient_evidence is False
    assert result.insufficient_reasons == (REASON_COHORTS_INSUFFICIENT,)
    cohort = _cohort(result, category="running")
    assert cohort.earlier.sample_size == 2
    assert cohort.later.sample_size == 0
    assert cohort.insufficient_reasons == (
        REASON_INSUFFICIENT_EARLIER_SAMPLES,
        REASON_INSUFFICIENT_LATER_SAMPLES,
    )
    assert cohort.direction is None


def test_empty_range_reports_no_qualifying_cohorts() -> None:
    """No usable activities yields an explicit insufficient result."""
    result = calculate_fitness_trends([], start=START, end=END)
    assert result.cohorts == []
    assert result.sufficient_evidence is False
    assert result.insufficient_reasons == (REASON_NO_QUALIFYING_COHORTS,)
    assert "weather" in result.unavailable_adjustments
    assert result.limitations


def test_hr_mismatch_blocks_effort_comparability_claim() -> None:
    """Pace numbers remain visible but a >3 bpm median HR gap is insufficient."""
    activities = _window(5, 10, 15, pace=330.0, coverage=0.95, steady=True, hr=150)
    activities += _window(35, 40, 45, pace=315.0, coverage=0.95, steady=True, hr=160)
    result = calculate_fitness_trends(activities, start=START, end=END)
    cohort = _cohort(result, category="running")

    assert cohort.sufficient_evidence is False
    assert cohort.insufficient_reasons == (REASON_MEDIAN_HR_NOT_COMPARABLE,)
    assert cohort.direction is None
    assert cohort.pace_change_s_per_km == pytest.approx(-15.0)
    assert result.sufficient_evidence is False


def test_missing_elevation_stays_unknown_terrain() -> None:
    """Absent elevation is not fabricated as flat terrain."""
    result = calculate_fitness_trends(
        _window(5, 6, pace=300.0, coverage=None, elevation=None),
        start=START,
        end=END,
    )
    cohort = _cohort(result, category="running")
    assert cohort.terrain == TERRAIN_UNKNOWN
    assert cohort.terrain_basis == "elevation_gain_unavailable"


def test_negative_elevation_is_unknown_not_flat() -> None:
    """Negative reported ascent is unusable and cannot become a flat bucket."""
    result = calculate_fitness_trends(
        _window(5, 6, pace=300.0, coverage=0.95, steady=True, elevation=-5.0),
        start=START,
        end=END,
    )
    cohort = _cohort(result, category="running")
    assert cohort.terrain == TERRAIN_UNKNOWN
    assert cohort.terrain_basis == "elevation_gain_unavailable"


def test_terrain_provenance_is_explicit_for_known_elevation() -> None:
    """A derived terrain bucket names its reported-elevation basis."""
    result = calculate_fitness_trends(
        _window(5, 6, pace=300.0, coverage=0.95, steady=True, elevation=20.0),
        start=START,
        end=END,
    )
    cohort = _cohort(result, category="running", terrain=TERRAIN_FLAT)
    assert cohort.terrain_basis == "reported_elevation_gain_per_km"


def test_fractional_duration_activity_is_excluded() -> None:
    """Sub-second fractional durations are not silently truncated."""
    activities = _window(5, 10, 15, pace=300.0, coverage=0.95, steady=True)
    activities += _window(35, 40, 45, pace=300.0, coverage=0.95, steady=True)
    activities.append(
        _run(
            date(2026, 1, 20),
            pace=300.0,
            coverage=0.95,
            steady=True,
            duration=3600.5,
        )
    )
    result = calculate_fitness_trends(activities, start=START, end=END)
    assert result.excluded_activity_count == 1
    cohort = _cohort(result, category="running")
    assert cohort.earlier.sample_size == 3


def test_activities_at_split_date_belong_to_earlier_window() -> None:
    """The split date closes the earlier window; the next day opens the later."""
    activities = [
        _run(date(2026, 1, 28), pace=300.0, coverage=0.95, steady=True),
        _run(SPLIT, pace=300.0, coverage=0.95, steady=True),
        _run(date(2026, 1, 29), pace=300.0, coverage=0.95, steady=True),
        _run(date(2026, 2, 1), pace=300.0, coverage=0.95, steady=True),
        _run(date(2026, 2, 2), pace=300.0, coverage=0.95, steady=True),
        _run(date(2026, 2, 3), pace=300.0, coverage=0.95, steady=True),
    ]
    result = calculate_fitness_trends(activities, start=START, end=END)
    cohort = _cohort(result, category="running")
    assert cohort.earlier.sample_size == 3
    assert cohort.later.sample_size == 3
    assert cohort.sufficient_evidence is True


def test_excluded_and_undated_counts_are_separate() -> None:
    """Missing metrics/filters are excluded; missing start_time is undated."""
    activities = [
        _run(date(2026, 1, 5), pace=300.0, coverage=0.95, steady=True),
        _run(date(2026, 1, 10), hr=None),
        _run(date(2026, 1, 15), pace=None),
        _run(date(2026, 2, 5), duration=1200),
        _run(date(2026, 3, 5), pace=None),  # outside requested range
        {**_run(date(2026, 1, 20), pace=300.0), "start_time": None},
    ]
    result = calculate_fitness_trends(
        activities,
        start=START,
        end=END,
        filters=FitnessTrendFilters(min_duration_s=1800),
    )
    assert result.excluded_activity_count == 3
    assert result.undated_activity_count == 1


def test_timezone_shifts_activity_across_requested_boundary() -> None:
    """Activity-local dates use the supplied timezone, not the UTC date."""
    boundary = _run(date(2026, 1, 1), pace=300.0, coverage=0.95, steady=True)
    boundary["start_time"] = datetime(2026, 1, 1, 0, 30, tzinfo=UTC)
    inside = _run(date(2026, 1, 2), pace=300.0, coverage=0.95, steady=True)
    result = calculate_fitness_trends(
        [boundary, inside],
        start=START,
        end=END,
        tz=timezone(timedelta(hours=-5)),
    )
    assert result.excluded_activity_count == 0
    cohort = _cohort(result, category="running")
    assert cohort.earlier.sample_size == 1


def test_activity_type_filter_is_exact_for_run_vs_trailrun() -> None:
    """Filtering activity_type='run' does not match trailrun."""
    activities = _window(5, 10, 15, pace=300.0, coverage=0.95, steady=True)
    activities += _window(6, 11, 16, pace=360.0, coverage=None, activity_type="trailrun")
    result = calculate_fitness_trends(
        activities,
        start=START,
        end=END,
        filters=FitnessTrendFilters(activity_type="run"),
    )
    assert {cohort.activity_type for cohort in result.cohorts} == {"run"}
    assert result.excluded_activity_count == 3


def test_non_string_filter_values_are_rejected() -> None:
    """Filter fields are type-checked instead of raising attribute errors."""
    with pytest.raises(TypeError, match="category filter must be a string"):
        calculate_fitness_trends(
            [],
            start=START,
            end=END,
            filters=FitnessTrendFilters(category=123),  # type: ignore[arg-type]
        )
    with pytest.raises(TypeError, match="activity_type filter must be a string"):
        calculate_fitness_trends(
            [],
            start=START,
            end=END,
            filters=FitnessTrendFilters(activity_type=123),  # type: ignore[arg-type]
        )
    with pytest.raises(ValueError, match="activity_type filter must not be blank"):
        calculate_fitness_trends(
            [], start=START, end=END, filters=FitnessTrendFilters(activity_type="  ")
        )
    with pytest.raises(TypeError, match="min_duration_s must be an integer"):
        calculate_fitness_trends(
            [],
            start=START,
            end=END,
            filters=FitnessTrendFilters(min_duration_s=1800.5),  # type: ignore[arg-type]
        )


def test_unknown_filter_category_is_rejected() -> None:
    """Only approved domain categories are accepted in filters."""
    with pytest.raises(ValueError, match="unknown category filter"):
        calculate_fitness_trends(
            [], start=START, end=END, filters=FitnessTrendFilters(category="rowing")
        )


def test_invalid_range_and_sample_threshold_are_rejected() -> None:
    """Invalid date order and impossible sample thresholds fail loudly."""
    with pytest.raises(ValueError, match="start must not be after end"):
        calculate_fitness_trends([], start=END, end=START)
    with pytest.raises(ValueError, match="min_sample_per_window"):
        calculate_fitness_trends([], start=START, end=END, min_sample_per_window=0)


def test_naive_start_time_is_rejected() -> None:
    """Trend inputs require timezone-aware activity timestamps."""
    activity = _run(date(2026, 1, 5), pace=300.0)
    activity["start_time"] = datetime(2026, 1, 5, 8, 0)
    with pytest.raises(ValueError, match="naive"):
        calculate_fitness_trends([activity], start=START, end=END)


def test_categories_are_never_mixed_in_one_cohort() -> None:
    """Runs and rides yield separate cohorts even when pace values are present."""
    activities = _window(5, 10, 15, pace=300.0, coverage=0.95, steady=True)
    activities += _window(35, 40, 45, pace=300.0, coverage=0.95, steady=True)
    activities.append(_run(date(2026, 1, 6), pace=200.0, activity_type="ride"))
    activities.append(_run(date(2026, 2, 6), pace=200.0, activity_type="ride"))

    result = calculate_fitness_trends(activities, start=START, end=END)
    assert {cohort.category for cohort in result.cohorts} == {"running", "cycling"}


def test_reported_pace_is_preferred_and_provenance_is_explicit() -> None:
    """A finite reported average_pace wins over a contradictory average_speed."""
    activities = _window(5, 10, 15, pace=330.0, coverage=0.95, steady=True, average_pace=330.0)
    activities += _window(35, 40, 45, pace=320.0, coverage=0.95, steady=True, average_pace=320.0)
    result = calculate_fitness_trends(activities, start=START, end=END)
    cohort = _cohort(result, category="running")
    assert cohort.earlier.pace_source_counts == {PACE_SOURCE_REPORTED: 3}


def test_non_finite_metrics_are_rejected_and_do_not_poison_medians() -> None:
    """NaN/inf pace, HR or elevation cannot enter a cohort or a median."""
    activities = _window(5, 10, pace=300.0, coverage=0.95, steady=True)
    activities.append(_run(date(2026, 1, 15), pace=None, average_speed=float("nan")))
    activities.append(_run(date(2026, 1, 16), pace=None, average_speed=float("inf")))
    activities += _window(35, 40, 45, pace=310.0, coverage=0.95, steady=True)
    activities.append(_run(date(2026, 2, 7), pace=310.0, hr=float("nan")))

    result = calculate_fitness_trends(activities, start=START, end=END)
    cohort = _cohort(result, category="running")
    assert result.excluded_activity_count == 3
    assert cohort.earlier.sample_size == 2
    assert cohort.later.sample_size == 3
    assert cohort.later.median_pace_s_per_km == pytest.approx(310.0)


def test_non_finite_elevation_becomes_unknown_not_flat() -> None:
    """A NaN elevation is treated as absent instead of a flat climb."""
    result = calculate_fitness_trends(
        _window(5, 6, pace=300.0, coverage=0.95, steady=True, elevation=float("nan")),
        start=START,
        end=END,
    )
    cohort = _cohort(result, category="running")
    assert cohort.terrain == TERRAIN_UNKNOWN


# ---------------------------------------------------------------------------
# Explicit verified-steady subset
# ---------------------------------------------------------------------------


def test_verified_steady_subset_survives_mixed_quality_sessions() -> None:
    """A mixed cohort keeps full statistics but gains a qualified steady subset."""
    activities = [
        *_window(*range(1, 11), pace=330.0, coverage=0.95, steady=True),
        _run(date(2026, 1, 12), pace=290.0, coverage=0.95, steady=False),
        *_window(*range(35, 45), pace=320.0, coverage=0.95, steady=True),
        _run(date(2026, 2, 16), pace=280.0, coverage=0.95, steady=False),
    ]
    result = calculate_fitness_trends(activities, start=START, end=END)

    # The full-population comparison stays conservative: one interval session
    # in each half suppresses direction for the mixed cohort.
    cohort = _cohort(result, category="running", activity_type="run", terrain=TERRAIN_FLAT)
    assert cohort.earlier.sample_size == 11
    assert cohort.later.sample_size == 11
    assert cohort.earlier.steady_verified_sample_count == 10
    assert cohort.earlier.steady_non_verified_sample_count == 1
    assert cohort.earlier.steady_unknown_sample_count == 0
    assert cohort.direction is None
    assert cohort.sufficient_evidence is False
    assert REASON_STEADY_INTENSITY_NOT_VERIFIED in cohort.insufficient_reasons

    # The separate projection is explicitly limited to verified steady runs.
    subset = cohort.verified_steady_subset
    assert subset is not None
    assert subset.sufficient_evidence is True
    assert subset.insufficient_reasons == ()
    assert subset.direction == DIRECTION_FASTER
    assert subset.earlier.sample_size == 10
    assert subset.later.sample_size == 10
    assert subset.earlier.median_pace_s_per_km == pytest.approx(330.0)
    assert subset.later.median_pace_s_per_km == pytest.approx(320.0)
    assert subset.pace_change_s_per_km == pytest.approx(-10.0)
    assert subset.population_earlier.steady_non_verified_sample_count == 1
    assert subset.population_later.steady_non_verified_sample_count == 1
    assert any("not representative" in item for item in subset.limitations)
    # The report-level verdict stays the full-population conservative one.
    assert result.sufficient_evidence is False
    assert REASON_COHORTS_INSUFFICIENT in result.insufficient_reasons


def test_verified_steady_subset_discloses_asymmetric_missingness() -> None:
    """Unknown steady evidence stays counted per window without blocking the subset."""
    activities = _window(5, 6, 7, 8, 9, pace=330.0, coverage=0.95, steady=True)
    activities.append(_run(date(2026, 1, 15), pace=330.0, coverage=0.95))
    activities.append(_run(date(2026, 1, 16), pace=330.0, coverage=0.95))
    activities.append(_run(date(2026, 1, 17), pace=330.0, coverage=0.95, steady=False))
    activities += _window(35, 36, 37, 38, pace=320.0, coverage=0.95, steady=True)
    activities.append(_run(date(2026, 2, 20), pace=320.0, coverage=0.95))
    activities.append(_run(date(2026, 2, 21), pace=320.0, coverage=0.95))
    activities.append(_run(date(2026, 2, 22), pace=320.0, coverage=0.95))

    cohort = _cohort(calculate_fitness_trends(activities, start=START, end=END), category="running")

    assert cohort.sufficient_evidence is False
    assert cohort.verified_steady_subset is not None
    subset = cohort.verified_steady_subset
    assert subset.sufficient_evidence is True
    assert subset.direction == DIRECTION_FASTER
    assert subset.earlier.sample_size == 5
    assert subset.later.sample_size == 4
    assert subset.population_earlier.steady_verified_sample_count == 5
    assert subset.population_earlier.steady_unknown_sample_count == 2
    assert subset.population_earlier.steady_non_verified_sample_count == 1
    assert subset.population_later.steady_verified_sample_count == 4
    assert subset.population_later.steady_unknown_sample_count == 3
    assert subset.population_later.steady_non_verified_sample_count == 0


def test_verified_steady_subset_withholds_direction_for_severely_asymmetric_sampling() -> None:
    """Severe per-window sampling imbalance suppresses the subset direction.

    The later window still reaches the minimum verified sample, but most of its
    cohort was budget-sampled to unknown evidence, so comparing the slices would
    imply a confident direction from unrepresentative data.
    """
    activities = _window(2, 3, 4, 5, 6, 7, 8, 9, 10, 11, pace=330.0, coverage=0.95, steady=True)
    activities += _window(35, 36, 37, pace=320.0, coverage=0.95, steady=True)
    activities += [_run(date(2026, 2, day)) for day in (20, 21, 22)]

    cohort = _cohort(calculate_fitness_trends(activities, start=START, end=END), category="running")
    subset = cohort.verified_steady_subset
    assert subset is not None
    assert subset.earlier.sample_size == 10
    assert subset.later.sample_size == 3
    assert subset.population_later.steady_unknown_sample_count == 3
    assert subset.sufficient_evidence is False
    assert subset.direction is None
    assert REASON_SUBSET_SAMPLING_ASYMMETRIC in subset.insufficient_reasons
    assert REASON_SUBSET_SAMPLING_INCOMPLETE not in subset.insufficient_reasons


def test_verified_steady_subset_withholds_direction_when_sampling_incomplete() -> None:
    """Too little known steady evidence in either window suppresses direction."""
    activities = _window(5, 6, 7, pace=330.0, coverage=0.95, steady=True)
    activities += [_run(date(2026, 1, day)) for day in (8, 9, 10, 11)]
    activities += _window(35, 36, 37, pace=320.0, coverage=0.95, steady=True)
    activities += [_run(date(2026, 2, day)) for day in (20, 21, 22, 23)]

    cohort = _cohort(calculate_fitness_trends(activities, start=START, end=END), category="running")
    subset = cohort.verified_steady_subset
    assert subset is not None
    assert subset.earlier.sample_size == 3
    assert subset.later.sample_size == 3
    assert subset.population_earlier.steady_unknown_sample_count == 4
    assert subset.population_later.steady_unknown_sample_count == 4
    assert subset.sufficient_evidence is False
    assert subset.direction is None
    assert REASON_SUBSET_SAMPLING_INCOMPLETE in subset.insufficient_reasons


def test_verified_steady_subset_requires_minimum_samples_per_window() -> None:
    """Too few verified steady samples in either window yield insufficient evidence."""
    activities = [
        _run(date(2026, 1, 5), pace=330.0, coverage=0.95, steady=True),
        _run(date(2026, 1, 6), pace=330.0, coverage=0.95, steady=True),
        _run(date(2026, 1, 7), pace=330.0, coverage=0.95, steady=False),
        _run(date(2026, 2, 5), pace=320.0, coverage=0.95, steady=True),
        _run(date(2026, 2, 6), pace=320.0, coverage=0.95, steady=True),
        _run(date(2026, 2, 7), pace=320.0, coverage=0.95, steady=False),
    ]
    cohort = _cohort(calculate_fitness_trends(activities, start=START, end=END), category="running")

    assert cohort.verified_steady_subset is not None
    subset = cohort.verified_steady_subset
    assert subset.sufficient_evidence is False
    assert subset.direction is None
    assert REASON_INSUFFICIENT_EARLIER_SAMPLES in subset.insufficient_reasons
    assert REASON_INSUFFICIENT_LATER_SAMPLES in subset.insufficient_reasons


def test_verified_steady_subset_excludes_verified_low_coverage_sessions() -> None:
    """Verified steady sessions below the coverage bar never enter the subset."""
    activities = [
        *_window(5, 6, 7, pace=330.0, coverage=0.95, steady=True),
        *_window(8, 9, 10, 11, pace=330.0, coverage=0.50, steady=True),
        *_window(35, 36, 37, pace=320.0, coverage=0.95, steady=True),
        *_window(38, 39, 40, 41, pace=320.0, coverage=0.50, steady=True),
    ]
    cohort = _cohort(calculate_fitness_trends(activities, start=START, end=END), category="running")

    assert cohort.earlier.steady_verified_sample_count == 7
    assert cohort.earlier.steady_verified_eligible_sample_count == 3
    assert cohort.later.steady_verified_sample_count == 7
    assert cohort.later.steady_verified_eligible_sample_count == 3
    assert cohort.steady_intensity_evidence == STEADY_EVIDENCE_COVERAGE_BELOW_THRESHOLD
    assert cohort.verified_steady_subset is not None
    subset = cohort.verified_steady_subset
    assert subset.earlier.sample_size == 3
    assert subset.later.sample_size == 3
    assert subset.direction == DIRECTION_FASTER
    assert subset.sufficient_evidence is True
    assert subset.coverage_ineligible_sample_count == 8
    assert VERIFIED_STEADY_COVERAGE_INELIGIBLE in subset.warnings


def test_verified_steady_subset_excludes_verified_absent_coverage_sessions() -> None:
    """Verified steady sessions with unknown coverage cannot satisfy the subset."""
    activities = [
        *_window(5, 6, 7, pace=330.0, coverage=None, steady=True),
        *_window(35, 36, 37, pace=320.0, coverage=None, steady=True),
    ]
    cohort = _cohort(calculate_fitness_trends(activities, start=START, end=END), category="running")

    assert cohort.earlier.steady_verified_sample_count == 3
    assert cohort.earlier.steady_verified_eligible_sample_count == 0
    assert cohort.later.steady_verified_sample_count == 3
    assert cohort.later.steady_verified_eligible_sample_count == 0
    assert cohort.steady_intensity_evidence == STEADY_EVIDENCE_HR_COVERAGE_UNKNOWN
    assert cohort.verified_steady_subset is not None
    subset = cohort.verified_steady_subset
    assert subset.earlier.sample_size == 0
    assert subset.later.sample_size == 0
    assert subset.sufficient_evidence is False
    assert subset.direction is None
    assert REASON_INSUFFICIENT_EARLIER_SAMPLES in subset.insufficient_reasons
    assert REASON_INSUFFICIENT_LATER_SAMPLES in subset.insufficient_reasons
    assert subset.coverage_ineligible_sample_count == 6
    assert VERIFIED_STEADY_COVERAGE_INELIGIBLE in subset.warnings


def test_verified_steady_subset_allows_direction_when_surplus_verified_are_coverage_ineligible() -> (
    None
):
    """Coverage-ineligible verified sessions are exclusions, not unknown sampling.

    Ten verified sessions per window fall below the HR-coverage threshold while
    three qualify. That surplus is disclosed via ``coverage_ineligible_sample_count``
    and its warning; it is not stream-budget sampling, so it does not make the
    subset incomplete or asymmetric. The direction stays supported.
    """
    activities = _window(5, 6, 7, pace=330.0, coverage=0.95, steady=True)
    activities += _window(*range(8, 18), pace=330.0, coverage=0.50, steady=True)
    activities += _window(35, 36, 37, pace=320.0, coverage=0.95, steady=True)
    activities += _window(*range(38, 48), pace=320.0, coverage=0.50, steady=True)

    cohort = _cohort(calculate_fitness_trends(activities, start=START, end=END), category="running")
    subset = cohort.verified_steady_subset
    assert subset is not None
    assert subset.earlier.sample_size == 3
    assert subset.later.sample_size == 3
    assert subset.coverage_ineligible_sample_count == 20
    assert subset.sufficient_evidence is True
    assert subset.insufficient_reasons == ()
    assert subset.direction == DIRECTION_FASTER
    assert VERIFIED_STEADY_COVERAGE_INELIGIBLE in subset.warnings


def test_verified_steady_subset_keeps_road_and_trail_separate() -> None:
    """Terrain separation applies to the subset exactly as to the full cohort."""
    activities = [
        *_window(5, 6, 7, 8, pace=330.0, coverage=0.95, steady=True, elevation=20.0),
        *_window(35, 36, 37, 38, pace=320.0, coverage=0.95, steady=True, elevation=20.0),
        *_window(5, 6, 7, 8, pace=400.0, coverage=0.95, steady=True, elevation=500.0),
    ]
    activities += _window(35, 36, 37, 38, pace=390.0, coverage=0.95, steady=True, elevation=500.0)
    result = calculate_fitness_trends(activities, start=START, end=END)

    flat = _cohort(result, category="running", terrain=TERRAIN_FLAT)
    hilly = _cohort(result, category="running", terrain="hilly")
    assert flat.verified_steady_subset is not None
    assert hilly.verified_steady_subset is not None
    assert flat.verified_steady_subset.direction == DIRECTION_FASTER
    assert hilly.verified_steady_subset.direction == DIRECTION_FASTER
    assert flat.verified_steady_subset.earlier.median_pace_s_per_km == pytest.approx(330.0)
    assert hilly.verified_steady_subset.earlier.median_pace_s_per_km == pytest.approx(400.0)


# ---------------------------------------------------------------------------
# Realistic normalized adapter data
# ---------------------------------------------------------------------------


def _mapped(activity_id: str, day: str, pace: float) -> dict[str, object]:
    """Build a dict exactly from the Intervals mapper and Activity fields."""
    payload = {
        "id": activity_id,
        "start_date_local": f"{day}T08:00:00",
        "type": "Run",
        "elapsed_time": 3600,
        "distance": 10_000,
        "total_elevation_gain": 20,
        "average_heartrate": 150,
        "average_speed": 1000.0 / pace,
    }
    return asdict(map_activity(payload, source="intervals"))


def test_realistic_mapper_data_derives_pace_but_reports_steady_evidence_unknown() -> None:
    """Mapper output has pace None, speed populated and no steady evidence."""
    activities = [
        _mapped("a", "2026-01-05", 330.0),
        _mapped("b", "2026-01-10", 330.0),
        _mapped("c", "2026-01-15", 330.0),
        _mapped("d", "2026-02-05", 320.0),
        _mapped("e", "2026-02-10", 320.0),
        _mapped("f", "2026-02-15", 320.0),
    ]
    result = calculate_fitness_trends(activities, start=START, end=END)
    cohort = _cohort(result, category="running")

    assert cohort.earlier.pace_source_counts == {"average_speed": 3}
    assert cohort.earlier.median_pace_s_per_km == pytest.approx(330.0)
    assert cohort.pace_change_s_per_km == pytest.approx(-10.0)
    assert cohort.steady_intensity_evidence == STEADY_EVIDENCE_UNKNOWN
    assert REASON_STEADY_INTENSITY_UNKNOWN in cohort.insufficient_reasons
    assert cohort.sufficient_evidence is False


def test_realistic_mapper_data_produces_benchmark_with_source_provenance() -> None:
    """A mapper-derived benchmark retains source, external id and pace source."""
    result = calculate_personal_bests([_mapped("best-run", "2026-01-05", 290.0)])
    assert len(result.benchmarks) == 1
    best = result.benchmarks[0]
    assert best.source == "intervals"
    assert best.external_id == "best-run"
    assert best.activity_type == "run"
    assert best.pace_s_per_km == pytest.approx(290.0)
    assert best.pace_source == PACE_SOURCE_DERIVED
    assert best.official_result is None
    assert best.segment_derived is False


# ---------------------------------------------------------------------------
# Personal benchmarks
# ---------------------------------------------------------------------------


def test_personal_best_selects_fastest_in_distance_band_with_provenance() -> None:
    """The fastest in-band whole activity is returned with explicit provenance."""
    activities = [
        _run(
            date(2026, 1, 5),
            pace=300.0,
            distance=10_000.0,
            external_id="slow-10k",
            id=1,
        ),
        _run(
            date(2026, 1, 20),
            pace=290.0,
            distance=10_100.0,
            external_id="fast-10k",
            average_hr=165,
            id=2,
        ),
        _run(date(2026, 2, 5), pace=200.0, distance=20_000.0, external_id="not-a-band"),
    ]
    result = calculate_personal_bests(activities)

    assert result.stream_data_used is False
    assert result.distance_tolerance_ratio == BENCHMARK_DISTANCE_TOLERANCE_RATIO
    assert [benchmark.distance_label for benchmark in result.benchmarks] == ["10k"]
    best = result.benchmarks[0]
    assert best.activity_id == 2
    assert best.external_id == "fast-10k"
    assert best.source == "intervals"
    assert best.activity_type == "run"
    assert best.distance_m == pytest.approx(10_100.0)
    assert best.pace_s_per_km == pytest.approx(290.0)
    assert best.pace_source == PACE_SOURCE_DERIVED
    assert best.average_hr == 165
    assert best.candidate_count == 2
    assert best.evidence_type == "inferred"
    assert best.distance_basis == "provider_reported_activity_total"
    assert best.segment_derived is False
    assert best.official_result is None


def test_under_distance_effort_is_not_labelled_as_nominal_benchmark() -> None:
    """A faster 9.8 km effort cannot become a '10k' benchmark."""
    activities = [
        _run(date(2026, 1, 5), pace=250.0, distance=9_800.0, external_id="under"),
        _run(date(2026, 1, 6), pace=300.0, distance=10_000.0, external_id="exact"),
        _run(date(2026, 1, 7), pace=240.0, distance=4_999.0, external_id="under-5k"),
    ]
    result = calculate_personal_bests(activities)

    assert [benchmark.distance_label for benchmark in result.benchmarks] == ["10k"]
    best = result.benchmarks[0]
    assert best.external_id == "exact"
    assert best.candidate_count == 1


def test_distance_band_accepts_nominal_and_slight_over_distance() -> None:
    """Nominal distance and up to the tolerance above it are accepted."""
    activities = [
        _run(date(2026, 1, 5), pace=300.0, distance=5_000.0, external_id="exact"),
        _run(date(2026, 1, 6), pace=290.0, distance=5_120.0, external_id="over"),
        _run(date(2026, 1, 7), pace=280.0, distance=5_200.0, external_id="too-long"),
    ]
    result = calculate_personal_bests(activities)
    assert result.benchmarks[0].distance_label == "5k"
    assert result.benchmarks[0].external_id == "over"
    assert result.benchmarks[0].candidate_count == 2


def test_personal_bests_report_unsupported_stream_and_official_results() -> None:
    """Unsupported benchmark families are named rather than approximated."""
    result = calculate_personal_bests([], category="running")
    assert result.benchmarks == []
    assert "segment_bests_require_activity_streams" in result.unsupported
    assert (
        "official_benchmark_requires_explicit_race_result_link_and_reported_elapsed_time"
        in result.unsupported
    )
    assert any("no race-time prediction" in line for line in result.limitations)


def test_personal_bests_respect_date_range_and_ignore_undated_when_filtering() -> None:
    """Out-of-range and undated activities are ignored when a range is given."""
    undated = _run(date(2026, 1, 5), pace=280.0, distance=5_000.0)
    undated["start_time"] = None
    activities = [
        _run(date(2026, 1, 5), pace=280.0, distance=5_000.0, activity_type="ride"),
        _run(date(2025, 12, 5), pace=280.0, distance=5_000.0),
        undated,
        _run(date(2026, 1, 5), pace=300.0, distance=5_000.0, external_id="in-range"),
    ]
    result = calculate_personal_bests(activities, start=START, end=END)
    assert [benchmark.external_id for benchmark in result.benchmarks] == ["in-range"]
    assert result.benchmarks[0].candidate_count == 1


def test_personal_bests_separate_activity_types_and_support_filter() -> None:
    """Run and trailrun benchmarks never compete; an explicit filter narrows."""
    activities = [
        _run(date(2026, 1, 5), pace=300.0, distance=10_000.0, external_id="road-run"),
        _run(
            date(2026, 1, 6),
            pace=360.0,
            distance=10_000.0,
            activity_type="trailrun",
            external_id="trail-run",
        ),
    ]
    result = calculate_personal_bests(activities)
    assert [
        (benchmark.activity_type, benchmark.distance_label) for benchmark in result.benchmarks
    ] == [
        ("run", "10k"),
        ("trailrun", "10k"),
    ]
    assert result.benchmarks[0].pace_s_per_km == pytest.approx(300.0)
    assert result.benchmarks[1].pace_s_per_km == pytest.approx(360.0)

    filtered = calculate_personal_bests(activities, activity_type="trailrun")
    assert [benchmark.external_id for benchmark in filtered.benchmarks] == ["trail-run"]
    assert filtered.benchmarks[0].activity_type == "trailrun"


def test_personal_bests_reject_non_string_activity_type() -> None:
    """The benchmark activity_type filter is type-checked."""
    with pytest.raises(TypeError, match="activity_type must be a string"):
        calculate_personal_bests([], activity_type=123)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="activity_type must not be blank"):
        calculate_personal_bests([], activity_type="  ")


def test_personal_bests_reject_fractional_duration() -> None:
    """Fractional duration is not truncated into a benchmark."""
    result = calculate_personal_bests(
        [_run(date(2026, 1, 5), pace=300.0, distance=10_000.0, duration=3600.5)]
    )
    assert result.benchmarks == []


def test_personal_bests_reject_non_running_categories() -> None:
    """Pace benchmarks are supported only for running."""
    with pytest.raises(ValueError, match="only for running"):
        calculate_personal_bests([], category="cycling")


@pytest.mark.parametrize("bad_ratio", [float("nan"), float("inf"), -0.1, 1.0, 1.1])
def test_personal_bests_reject_invalid_tolerance_ratio(bad_ratio: float) -> None:
    """Tolerance must be finite and within a sane ratio range."""
    with pytest.raises(ValueError, match="distance_tolerance_ratio"):
        calculate_personal_bests([], distance_tolerance_ratio=bad_ratio)


def test_personal_bests_reject_invalid_range() -> None:
    """Invalid benchmark date order fails loudly."""
    with pytest.raises(ValueError, match="start must not be after end"):
        calculate_personal_bests([], start=END, end=START)


def test_non_finite_benchmark_metrics_are_skipped() -> None:
    """NaN/inf distance, duration or pace never produce a benchmark."""
    activities = [
        _run(date(2026, 1, 5), pace=300.0, distance=float("nan")),
        _run(date(2026, 1, 6), pace=300.0, distance=float("inf")),
        _run(date(2026, 1, 7), pace=None, distance=10_000.0, average_speed=float("nan")),
        _run(date(2026, 1, 8), pace=None, distance=10_000.0, average_speed=float("inf")),
        _run(date(2026, 1, 9), pace=None, distance=10_000.0, average_speed=0.0),
        _run(date(2026, 1, 10), pace=300.0, distance=10_000.0, duration=float("inf")),
    ]
    result = calculate_personal_bests(activities)
    assert result.benchmarks == []


def test_results_carry_no_advice_or_prediction_fields() -> None:
    """Public result fields stay measurement-oriented, with no prescriptions."""
    trend = calculate_fitness_trends([], start=START, end=END)
    bests = calculate_personal_bests([])
    prohibited = {"recommendation", "diagnosis", "risk_score", "prescription", "advice"}

    trend_fields = set(trend.__dataclass_fields__)
    bests_fields = set(bests.__dataclass_fields__)
    cohort_fields = set(CohortComparison.__dataclass_fields__)
    for fields in (trend_fields, bests_fields, cohort_fields):
        assert fields.isdisjoint(prohibited)


def _confirmed(**overrides: object) -> dict[str, object]:
    record: dict[str, object] = {
        "goal_id": 1,
        "event": "Synthetic 10k",
        "race_date": date(2026, 1, 10),
        "goal_category": "running",
        "distance_m": 10_000.0,
        "distance_basis": "official_event_distance",
        "result_id": 10,
        "elapsed_time_s": 3000,
        "completion_status": "finished",
        "official_result_label": "Chip time 50:00",
        "source": "official_results",
    }
    record.update(overrides)
    return record


def test_confirmed_benchmarks_use_official_distance_and_fastest_finished_result() -> None:
    """Confirmed results stay separate from inferred activity totals."""
    result = calculate_personal_bests(
        [],
        start=START,
        end=END,
        confirmed_results=[
            _confirmed(result_id=1, elapsed_time_s=3000),
            _confirmed(result_id=2, elapsed_time_s=3100),
        ],
    )

    assert result.benchmarks == []
    assert len(result.official_benchmarks) == 1
    benchmark = result.official_benchmarks[0]
    assert benchmark.distance_label == "10k"
    assert benchmark.result_id == 1
    assert benchmark.elapsed_time_s == 3000
    assert benchmark.distance_basis == "official_event_distance"
    assert benchmark.evidence_type == "official_user_confirmed"
    assert benchmark.official_result_label == "Chip time 50:00"


def test_confirmed_benchmarks_exclude_unfinished_missing_elapsed_out_of_range_and_cross_sport() -> (
    None
):
    """Only explicit finished running results inside the range qualify."""
    result = calculate_personal_bests(
        [],
        start=START,
        end=END,
        confirmed_results=[
            _confirmed(result_id=1, completion_status="dnf"),
            _confirmed(result_id=2, elapsed_time_s=None),
            _confirmed(result_id=3, race_date=date(2025, 1, 10)),
            _confirmed(result_id=4, goal_category="cycling"),
            _confirmed(result_id=5, goal_category=None),
        ],
    )

    assert result.official_benchmarks == []


def test_confirmed_benchmarks_rank_by_comparable_pace_not_raw_elapsed() -> None:
    """A slightly longer in-band distance can be faster per kilometre."""
    result = calculate_personal_bests(
        [],
        start=START,
        end=END,
        confirmed_results=[
            _confirmed(result_id=1, distance_m=10_000.0, elapsed_time_s=3000),
            # 10.2 km in 3030 s is 297.1 s/km, faster than 10.0 km in 3000 s.
            _confirmed(result_id=2, distance_m=10_200.0, elapsed_time_s=3030),
        ],
    )

    assert len(result.official_benchmarks) == 1
    benchmark = result.official_benchmarks[0]
    assert benchmark.result_id == 2
    assert benchmark.distance_m == 10_200.0
    assert benchmark.elapsed_time_s == 3030
    assert benchmark.pace_s_per_km == pytest.approx(3030 / 10.2)


def test_confirmed_effective_distance_is_not_labeled_official() -> None:
    """A user-confirmed result with a GPX/legacy distance says so."""
    result = calculate_personal_bests(
        [],
        start=START,
        end=END,
        confirmed_results=[_confirmed(distance_basis="goal_effective_distance", result_id=7)],
    )

    assert len(result.official_benchmarks) == 1
    benchmark = result.official_benchmarks[0]
    assert benchmark.distance_basis == "goal_effective_distance"
    assert benchmark.evidence_type == "official_user_confirmed"
    assert benchmark.result_id == 7


def test_confirmed_benchmark_records_must_be_mappings() -> None:
    """Malformed confirmed-result input fails loudly instead of being guessed."""
    with pytest.raises(TypeError, match="confirmed results must be mappings"):
        calculate_personal_bests(
            [],
            confirmed_results=["not-a-mapping"],  # type: ignore[list-item]
        )
