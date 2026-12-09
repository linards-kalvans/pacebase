"""Focused tests for individual race-preparation evidence dimensions.

Covers dimension outputs, coverage, boundary dates, missingness, road/trail
separation, horizon suppression, same-session coherence and deterministic
ordering. All fixtures are synthetic and offline.
"""

from __future__ import annotations

import dataclasses
from datetime import UTC, date, datetime, timedelta, timezone

import pytest

from pacebase.analytics.race_preparation_evidence_v2 import (
    APPLICABILITY_APPLICABLE,
    APPLICABILITY_NOT_APPLICABLE,
    APPLICABILITY_UNKNOWN,
    ASSESSMENT_INSUFFICIENT,
    ASSESSMENT_NOT_APPLICABLE,
    ASSESSMENT_NOT_ASSESSED,
    ASSESSMENT_NOT_SUPPORTED,
    ASSESSMENT_PARTIAL,
    ASSESSMENT_SUPPORTED,
    METHOD,
    MISSING_ACTIVITY_START_TIME,
    MISSING_ASSESSMENT_SUPPRESSED,
    MISSING_NO_COMPARABLE_TERRAIN,
    MISSING_NO_LOOKBACK_RUNS,
    MISSING_RACE_CATEGORY_NOT_RUNNING,
    MISSING_RACE_CATEGORY_UNKNOWN,
    MISSING_RACE_DISTANCE,
    MISSING_RACE_ELEVATION,
    MISSING_RACE_TERRAIN,
    MISSING_RUN_DISTANCE,
    MISSING_RUN_ELEVATION,
    MISSING_SOURCE_COVERAGE_PARTIAL,
    MISSING_SOURCE_COVERAGE_UNKNOWN,
    PREPARATION_HISTORY_HORIZON_DAYS,
    RACE_PREPARATION_HORIZON_DAYS,
    SCHEMA_VERSION,
    SOURCE_COVERAGE_COMPLETE,
    SOURCE_COVERAGE_PARTIAL,
    SOURCE_COVERAGE_UNKNOWN,
    STATE_ASSESSED,
    STATE_DEFERRED_FAR_FUTURE,
    STATE_EVENT_PASSED,
    RacePreparationEvidence,
    calculate_race_preparation_evidence,
)
from pacebase.domain.entities import Activity, DatasetCoverage

ASSESSMENT = date(2026, 8, 15)
DEFAULT_RACE = date(2026, 9, 20)  # 36 days after assessment


def _day(offset: int) -> date:
    return ASSESSMENT + timedelta(days=offset)


def _activity(
    offset: int,
    *,
    distance: float | None = 10_000.0,
    duration: int | None = 3600,
    ascent: float | None = 100.0,
    activity_type: str = "run",
    external_id: str | None = None,
) -> Activity:
    day = _day(offset)
    return Activity(
        source="intervals",
        external_id=external_id or f"{day.isoformat()}-{activity_type}-{distance}-{ascent}",
        activity_type=activity_type,
        start_time=datetime(day.year, day.month, day.day, 8, 0, tzinfo=UTC),
        distance=distance,
        duration=duration,
        elevation_gain=ascent,
    )


def _evidence(
    activities: list[Activity],
    *,
    race_date: date = DEFAULT_RACE,
    race_distance_m: float | None = 50_000.0,
    race_ascent_m: float | None = 2000.0,
    race_terrain: str | None = "trail",
    race_category: str | None = "running",
    source_coverage: list[DatasetCoverage] | None = None,
) -> RacePreparationEvidence:
    # The helper models a fully synchronized assessment window by default so
    # pre-coverage expectations stay meaningful. Pass ``[]`` for an unknown
    # source interval and explicit intervals for partial coverage.
    effective_coverage = _full_source_coverage() if source_coverage is None else source_coverage
    return calculate_race_preparation_evidence(
        activities,
        race_date=race_date,
        assessment_date=ASSESSMENT,
        race_distance_m=race_distance_m,
        race_ascent_m=race_ascent_m,
        race_terrain=race_terrain,
        race_category=race_category,
        source_coverage=effective_coverage,
        race_goal_id=42,
        tz=UTC,
    )


def _full_source_coverage() -> list[DatasetCoverage]:
    """Clean activity coverage across the full 180-day preparation horizon."""
    return [
        DatasetCoverage(
            dataset="activities",
            start=_day(-(PREPARATION_HISTORY_HORIZON_DAYS - 1)),
            end=ASSESSMENT,
        )
    ]


def _trail_week() -> list[Activity]:
    """Five trail runs producing mixed partial/supported dimensions."""
    return [
        _activity(-22, distance=10_000.0, ascent=100.0, activity_type="trailrun"),
        _activity(-15, distance=10_000.0, ascent=100.0, activity_type="trailrun"),
        _activity(
            -10,
            distance=30_000.0,
            duration=14_400,
            ascent=1200.0,
            activity_type="trailrun",
        ),
        _activity(-8, distance=10_000.0, ascent=100.0, activity_type="trailrun"),
        _activity(-1, distance=10_000.0, ascent=100.0, activity_type="trailrun"),
    ]


# ---------------------------------------------------------------------------
# Contract and happy path
# ---------------------------------------------------------------------------


def test_module_version_and_identity() -> None:
    result = _evidence(_trail_week())
    assert result.schema_version == SCHEMA_VERSION == "1.0"
    assert result.method == METHOD
    assert result.race_goal_id == 42
    assert result.race_date == DEFAULT_RACE
    assert result.assessment_date == ASSESSMENT
    assert result.assessment_state == STATE_ASSESSED
    assert result.days_until_race == 36
    assert result.horizon_days == RACE_PREPARATION_HORIZON_DAYS


def test_dimensions_report_individual_assessments_and_coverage() -> None:
    result = _evidence(_trail_week())

    assert result.distance_exposure is not None
    assert result.distance_exposure.assessment == ASSESSMENT_PARTIAL
    assert result.distance_exposure.longest_distance_m == 30_000.0
    assert result.distance_exposure.distance_ratio == pytest.approx(0.6)
    assert result.distance_exposure.longest_session is not None
    assert result.distance_exposure.longest_session.duration_s == 14_400
    assert result.distance_exposure.coverage.qualifying_sessions == 5
    assert result.distance_exposure.coverage.sessions_with_metric == 5
    assert result.distance_exposure.coverage.metric_coverage_ratio == pytest.approx(1.0)

    assert result.elevation_exposure is not None
    assert result.elevation_exposure.applicable is True
    assert result.elevation_exposure.assessment == ASSESSMENT_PARTIAL
    assert result.elevation_exposure.max_session_ascent_m == 1200.0
    assert result.elevation_exposure.supporting_session is not None
    assert result.elevation_exposure.supporting_session.distance_m == 30_000.0

    assert result.recent_volume is not None
    assert result.recent_volume.assessment == ASSESSMENT_SUPPORTED
    assert result.recent_volume.window_total_distance_m == pytest.approx(70_000.0)
    assert result.recent_volume.active_week_count == 4
    assert result.recent_volume.race_distance_ratio == pytest.approx(1.4)
    assert len(result.recent_volume.weekly_distance_m) == 4

    assert result.terrain_specificity is not None
    assert result.terrain_specificity.assessment == ASSESSMENT_SUPPORTED
    assert result.terrain_specificity.comparable_session_count == 5
    assert result.terrain_specificity.coherent_qualifying_session is not None
    assert result.terrain_specificity.coherent_qualifying_session.distance_m == 30_000.0

    assert result.preparation_history is not None
    assert result.preparation_history.assessment == ASSESSMENT_NOT_SUPPORTED
    assert result.preparation_history.history_span_days == 21
    assert result.preparation_history.total_running_sessions == 5
    assert result.preparation_history.race_distance_equivalent_sessions == 0

    # No not_supported appears before history in limiter precedence.
    assert result.primary_limiter == "preparation_history"


# ---------------------------------------------------------------------------
# Road versus trail
# ---------------------------------------------------------------------------


def test_road_and_trail_use_different_comparable_sessions() -> None:
    road_runs = [
        _activity(index, distance=30_000.0, ascent=100.0, activity_type="run")
        for index in range(-5, 0)
    ]

    road = _evidence(road_runs, race_ascent_m=0.0, race_terrain="road")
    trail = _evidence(road_runs, race_ascent_m=0.0, race_terrain="trail")

    assert road.terrain_specificity is not None
    assert road.terrain_specificity.assessment == ASSESSMENT_SUPPORTED
    assert road.terrain_specificity.comparable_session_count == 5

    assert trail.terrain_specificity is not None
    assert trail.terrain_specificity.assessment == ASSESSMENT_INSUFFICIENT
    assert trail.terrain_specificity.comparable_session_count == 0
    assert MISSING_NO_COMPARABLE_TERRAIN in trail.missing_data


def test_treadmill_and_unknown_types_do_not_provide_terrain_evidence() -> None:
    activities = [
        _activity(-2, distance=30_000.0, ascent=800.0, activity_type="trailrun"),
        _activity(-3, distance=40_000.0, ascent=1000.0, activity_type="treadmill"),
    ]
    result = _evidence(activities, race_distance_m=50_000.0, race_ascent_m=1000.0)

    assert result.terrain_specificity is not None
    assert result.terrain_specificity.comparable_session_count == 1
    assert all(
        snapshot.activity_type == "trailrun"
        for snapshot in result.terrain_specificity.comparable_sessions
    )
    assert all(
        snapshot.terrain_class == "trail"
        for snapshot in result.terrain_specificity.comparable_sessions
    )


def test_terrain_match_with_missing_distance_stays_visible() -> None:
    activities = [
        _activity(-2, distance=None, ascent=700.0, activity_type="trailrun"),
        _activity(-3, distance=30_000.0, ascent=800.0, activity_type="trailrun"),
    ]
    result = _evidence(
        activities,
        race_distance_m=40_000.0,
        race_ascent_m=1000.0,
        race_terrain="trail",
    )

    assert result.terrain_specificity is not None
    assert result.terrain_specificity.comparable_session_count == 2
    assert len(result.terrain_specificity.comparable_sessions) == 2
    assert any(
        snapshot.distance_m is None for snapshot in result.terrain_specificity.comparable_sessions
    )
    assert result.terrain_specificity.coverage.qualifying_sessions == 2
    assert result.terrain_specificity.coverage.sessions_with_metric == 1
    assert MISSING_RUN_DISTANCE in result.missing_data


def test_unsupported_race_terrain_value_is_rejected() -> None:
    with pytest.raises(ValueError):
        _evidence([], race_terrain="mountain")


# ---------------------------------------------------------------------------
# Session coherence
# ---------------------------------------------------------------------------


def test_disconnected_distance_and_ascent_maxima_are_not_combined() -> None:
    activities = [
        _activity(-10, distance=25_000.0, ascent=0.0, activity_type="trailrun"),
        _activity(-12, distance=8_000.0, ascent=900.0, activity_type="trailrun"),
    ]
    result = _evidence(
        activities,
        race_distance_m=40_000.0,
        race_ascent_m=1000.0,
        race_terrain="trail",
    )

    assert result.terrain_specificity is not None
    assert result.terrain_specificity.assessment == ASSESSMENT_PARTIAL
    assert result.terrain_specificity.coherent_qualifying_session is None

    assert result.distance_exposure is not None
    assert result.distance_exposure.longest_session is not None
    assert result.distance_exposure.longest_session.distance_m == 25_000.0
    # The distance session's own ascent is reported, not the other session's.
    assert result.distance_exposure.longest_session.ascent_m == 0.0
    assert result.distance_exposure.longest_session.activity_date == _day(-10)

    assert result.elevation_exposure is not None
    assert result.elevation_exposure.supporting_session is not None
    assert result.elevation_exposure.supporting_session.ascent_m == 900.0
    assert result.elevation_exposure.supporting_session.distance_m == 8_000.0
    assert result.elevation_exposure.supporting_session.activity_date == _day(-12)


def test_one_session_meeting_all_terrain_thresholds_is_supported() -> None:
    activities = [
        _activity(-10, distance=25_000.0, ascent=900.0, activity_type="trailrun"),
    ]
    result = _evidence(
        activities,
        race_distance_m=40_000.0,
        race_ascent_m=1000.0,
        race_terrain="trail",
    )

    assert result.terrain_specificity is not None
    assert result.terrain_specificity.assessment == ASSESSMENT_SUPPORTED
    assert result.terrain_specificity.coherent_qualifying_session is not None
    assert result.terrain_specificity.coherent_qualifying_session.distance_m == 25_000.0
    assert result.terrain_specificity.coherent_qualifying_session.ascent_m == 900.0


# ---------------------------------------------------------------------------
# Boundary dates
# ---------------------------------------------------------------------------


def test_lookback_includes_oldest_boundary_and_excludes_older() -> None:
    activities = [
        _activity(-89, distance=12_345.0, activity_type="trailrun", ascent=10.0),
        _activity(-90, distance=99_999.0, activity_type="trailrun", ascent=10.0),
    ]
    result = _evidence(activities, race_ascent_m=0.0)

    assert result.distance_exposure is not None
    assert result.distance_exposure.longest_session is not None
    assert result.distance_exposure.longest_session.distance_m == 12_345.0
    assert result.distance_exposure.longest_session.activity_date == _day(-89)
    assert result.distance_exposure.coverage.window_start == _day(-89)
    assert result.distance_exposure.coverage.qualifying_sessions == 1


def test_recent_volume_boundary_dates() -> None:
    activities = [
        _activity(-27, distance=10_000.0, activity_type="trailrun"),
        _activity(-28, distance=99_999.0, activity_type="trailrun"),
    ]
    result = _evidence(activities, race_distance_m=40_000.0, race_ascent_m=0.0)

    assert result.recent_volume is not None
    assert result.recent_volume.window_total_distance_m == 10_000.0
    assert result.recent_volume.weekly_distance_m[0] == 10_000.0
    assert result.recent_volume.weekly_distance_m[1:] == (None, None, None)
    assert result.recent_volume.active_week_count == 1


def test_future_activity_is_ignored() -> None:
    activities = [
        _activity(-1, distance=10_000.0, activity_type="trailrun"),
        _activity(1, distance=99_999.0, activity_type="trailrun"),
    ]
    result = _evidence(activities, race_ascent_m=0.0)

    assert result.distance_exposure is not None
    assert result.distance_exposure.longest_distance_m == 10_000.0


def test_window_boundaries_use_athlete_local_dates() -> None:
    # 2026-08-16 03:00 UTC is 2026-08-15 22:00 at UTC-05:00.
    activity = Activity(
        source="intervals",
        external_id="local-boundary",
        activity_type="trailrun",
        start_time=datetime(2026, 8, 16, 3, 0, tzinfo=UTC),
        distance=12_345.0,
        duration=3600,
        elevation_gain=100.0,
    )
    west = timezone(timedelta(hours=-5))
    local = calculate_race_preparation_evidence(
        [activity],
        race_date=DEFAULT_RACE,
        assessment_date=ASSESSMENT,
        race_distance_m=50_000.0,
        race_ascent_m=2000.0,
        race_terrain="trail",
        race_category="running",
        tz=west,
    )
    utc = calculate_race_preparation_evidence(
        [activity],
        race_date=DEFAULT_RACE,
        assessment_date=ASSESSMENT,
        race_distance_m=50_000.0,
        race_ascent_m=2000.0,
        race_terrain="trail",
        race_category="running",
        tz=UTC,
    )

    assert local.distance_exposure is not None
    assert local.distance_exposure.longest_session is not None
    assert local.distance_exposure.longest_session.activity_date == ASSESSMENT
    assert utc.distance_exposure is not None
    assert utc.distance_exposure.longest_session is None
    assert MISSING_NO_LOOKBACK_RUNS in utc.missing_data


# ---------------------------------------------------------------------------
# Horizon policy
# ---------------------------------------------------------------------------


def test_race_at_exact_horizon_is_assessed() -> None:
    race = ASSESSMENT + timedelta(days=RACE_PREPARATION_HORIZON_DAYS)
    result = _evidence(_trail_week(), race_date=race)
    assert result.days_until_race == RACE_PREPARATION_HORIZON_DAYS
    assert result.assessment_state == STATE_ASSESSED
    assert result.primary_limiter is not None


def test_race_one_day_beyond_horizon_is_deferred() -> None:
    race = ASSESSMENT + timedelta(days=RACE_PREPARATION_HORIZON_DAYS + 1)
    result = _evidence(_trail_week(), race_date=race)
    assert result.assessment_state == STATE_DEFERRED_FAR_FUTURE
    assert result.primary_limiter is None


def test_race_on_assessment_date_is_assessed() -> None:
    result = _evidence(_trail_week(), race_date=ASSESSMENT)
    assert result.assessment_state == STATE_ASSESSED
    assert result.days_until_race == 0


def test_deferred_far_future_keeps_measurements_but_suppresses_assessment() -> None:
    race = ASSESSMENT + timedelta(days=300)
    result = _evidence(_trail_week(), race_date=race)

    assert result.assessment_state == STATE_DEFERRED_FAR_FUTURE
    assert result.primary_limiter is None
    assert result.distance_exposure is not None
    assert result.distance_exposure.assessment == ASSESSMENT_NOT_ASSESSED
    assert result.distance_exposure.longest_distance_m == 30_000.0
    assert result.recent_volume is not None
    assert result.recent_volume.assessment == ASSESSMENT_NOT_ASSESSED
    assert result.recent_volume.window_total_distance_m == pytest.approx(70_000.0)
    assert any("beyond the preparation horizon" in item for item in result.limitations)


def test_past_race_is_not_assessed() -> None:
    result = _evidence(_trail_week(), race_date=ASSESSMENT - timedelta(days=1))

    assert result.assessment_state == STATE_EVENT_PASSED
    assert result.days_until_race == -1
    assert result.primary_limiter is None
    assert result.distance_exposure is not None
    assert result.distance_exposure.assessment == ASSESSMENT_NOT_ASSESSED
    assert any("past event" in item for item in result.limitations)


# ---------------------------------------------------------------------------
# Missingness and explicit unknown values
# ---------------------------------------------------------------------------


def test_unknown_race_distance_is_reported_not_guessed() -> None:
    result = _evidence(_trail_week(), race_distance_m=None)

    assert result.distance_exposure is not None
    assert result.distance_exposure.assessment == ASSESSMENT_INSUFFICIENT
    assert result.distance_exposure.distance_ratio is None
    assert result.recent_volume is not None
    assert result.recent_volume.race_distance_ratio is None
    assert result.preparation_history is not None
    # Unknown race distance must not fabricate a zero count.
    assert result.preparation_history.race_distance_equivalent_sessions is None
    assert MISSING_RACE_DISTANCE in result.missing_data


def test_unknown_race_distance_caps_ascent_only_terrain_at_partial() -> None:
    result = _evidence(_trail_week(), race_distance_m=None)

    assert result.terrain_specificity is not None
    assert result.terrain_specificity.assessment == ASSESSMENT_PARTIAL
    assert result.terrain_specificity.coherent_qualifying_session is None
    assert result.terrain_specificity.comparable_session_count == 5


def test_unknown_race_ascent_retains_observed_ascent() -> None:
    result = _evidence(_trail_week(), race_ascent_m=None)

    assert result.elevation_exposure is not None
    assert result.elevation_exposure.applicable is False
    assert result.elevation_exposure.assessment == ASSESSMENT_INSUFFICIENT
    # Observed data stays visible even when the race reference is unknown.
    assert result.elevation_exposure.max_session_ascent_m == 1200.0
    assert result.elevation_exposure.supporting_session is not None
    assert result.elevation_exposure.supporting_session.distance_m == 30_000.0
    assert MISSING_RACE_ELEVATION in result.missing_data


def test_unknown_race_terrain_suppresses_terrain_specificity() -> None:
    result = _evidence(_trail_week(), race_terrain=None)

    assert result.race_terrain is None
    assert result.terrain_specificity is not None
    assert result.terrain_specificity.assessment == ASSESSMENT_INSUFFICIENT
    assert result.terrain_specificity.comparable_sessions == ()
    assert MISSING_RACE_TERRAIN in result.missing_data


def test_explicitly_flat_race_has_not_applicable_elevation() -> None:
    result = _evidence(
        [
            _activity(-1, distance=10_000.0, ascent=50.0, activity_type="run"),
            _activity(-2, distance=10_000.0, ascent=None, activity_type="run"),
        ],
        race_distance_m=10_000.0,
        race_ascent_m=0.0,
        race_terrain="road",
    )

    assert result.elevation_exposure is not None
    assert result.elevation_exposure.applicable is False
    assert result.elevation_exposure.assessment == ASSESSMENT_NOT_APPLICABLE
    assert result.elevation_exposure.max_session_ascent_m == 50.0
    assert MISSING_RACE_ELEVATION not in result.missing_data
    # Missing run elevation is irrelevant for an explicitly flat race.
    assert MISSING_RUN_ELEVATION not in result.missing_data


def test_undated_running_activity_is_reported_and_ignored() -> None:
    undated = Activity(
        activity_type="trailrun",
        start_time=None,
        distance=99_999.0,
        duration=3600,
        elevation_gain=100.0,
    )
    result = _evidence([undated, _activity(-1, distance=10_000.0, activity_type="trailrun")])

    assert result.distance_exposure is not None
    assert result.distance_exposure.longest_distance_m == 10_000.0
    assert MISSING_ACTIVITY_START_TIME in result.missing_data


def test_naive_start_time_is_rejected() -> None:
    naive = Activity(
        activity_type="run",
        start_time=datetime(2026, 8, 15, 8, 0),
        distance=10_000.0,
        duration=3600,
        elevation_gain=50.0,
    )
    with pytest.raises(ValueError):
        _evidence([naive])


def test_missing_run_elevation_is_reported() -> None:
    result = _evidence(
        [_activity(-1, distance=30_000.0, ascent=None, activity_type="trailrun")],
        race_distance_m=50_000.0,
        race_ascent_m=1000.0,
    )

    assert result.elevation_exposure is not None
    assert result.elevation_exposure.assessment == ASSESSMENT_INSUFFICIENT
    assert MISSING_RUN_ELEVATION in result.missing_data


def test_missing_run_distance_lowers_coverage() -> None:
    activities = [
        _activity(-1, distance=None, activity_type="trailrun"),
        _activity(-2, distance=10_000.0, activity_type="trailrun"),
    ]
    result = _evidence(activities, race_ascent_m=0.0)

    assert result.distance_exposure is not None
    assert result.distance_exposure.coverage.qualifying_sessions == 2
    assert result.distance_exposure.coverage.sessions_with_metric == 1
    assert result.distance_exposure.coverage.metric_coverage_ratio == pytest.approx(0.5)


def test_missing_evidence_is_not_ranked_as_primary_limiter() -> None:
    result = _evidence([], race_ascent_m=0.0, race_terrain="road", source_coverage=[])

    assert MISSING_NO_LOOKBACK_RUNS in result.missing_data
    assert result.primary_limiter is None
    assert result.distance_exposure is not None
    assert result.distance_exposure.assessment == ASSESSMENT_INSUFFICIENT
    assert result.recent_volume is not None
    assert result.recent_volume.assessment == ASSESSMENT_INSUFFICIENT
    assert result.terrain_specificity is not None
    assert result.terrain_specificity.assessment == ASSESSMENT_INSUFFICIENT
    assert result.preparation_history is not None
    assert result.preparation_history.assessment == ASSESSMENT_INSUFFICIENT


# ---------------------------------------------------------------------------
# Sustained volume and preparation history
# ---------------------------------------------------------------------------


def test_single_large_week_is_partial_not_sustained() -> None:
    result = _evidence(
        [_activity(-20, distance=60_000.0, activity_type="run")],
        race_distance_m=40_000.0,
        race_ascent_m=0.0,
        race_terrain="road",
    )

    assert result.recent_volume is not None
    assert result.recent_volume.race_distance_ratio == pytest.approx(1.5)
    assert result.recent_volume.active_week_count == 1
    assert result.recent_volume.assessment == ASSESSMENT_PARTIAL


def test_short_history_is_not_supported() -> None:
    result = _evidence(
        [_activity(-1, distance=10_000.0, activity_type="run")],
        race_ascent_m=0.0,
        race_terrain="road",
    )
    assert result.preparation_history is not None
    assert result.preparation_history.history_span_days == 0
    assert result.preparation_history.total_running_sessions == 1
    assert result.preparation_history.assessment == ASSESSMENT_NOT_SUPPORTED


def test_long_enough_history_is_supported() -> None:
    offsets = [-56, -50, -45, -40, -35, -30, -25, -20, -15, -10, -5, 0]
    activities = [_activity(offset, distance=5000.0, activity_type="run") for offset in offsets]
    result = _evidence(activities, race_ascent_m=0.0, race_terrain="road")

    assert result.preparation_history is not None
    assert result.preparation_history.history_span_days == 56
    assert result.preparation_history.total_running_sessions == 12
    assert result.preparation_history.assessment == ASSESSMENT_SUPPORTED


def test_preparation_history_is_bounded_and_old_sessions_are_ignored() -> None:
    old_sessions = [
        _activity(-400 + 10 * index, distance=10_000.0, activity_type="run") for index in range(11)
    ]
    recent = _activity(-1, distance=10_000.0, activity_type="run")
    result = _evidence(
        old_sessions + [recent],
        race_ascent_m=0.0,
        race_terrain="road",
    )

    assert result.preparation_history is not None
    # Unbounded, the old sessions plus the recent one would span 399 days and
    # reach 12 sessions, falsely claiming supported history.
    assert result.preparation_history.total_running_sessions == 1
    assert result.preparation_history.earliest_session_date == _day(-1)
    assert result.preparation_history.history_span_days == 0
    assert result.preparation_history.assessment == ASSESSMENT_NOT_SUPPORTED
    assert result.preparation_history.coverage.window_days == PREPARATION_HISTORY_HORIZON_DAYS
    assert result.preparation_history.coverage.window_start == _day(
        -(PREPARATION_HISTORY_HORIZON_DAYS - 1)
    )


# ---------------------------------------------------------------------------
# Determinism, bounds and prohibited semantics
# ---------------------------------------------------------------------------


def test_output_is_deterministic_across_input_order() -> None:
    activities = _trail_week()
    ties = [
        _activity(-3, distance=20_000.0, ascent=300.0, activity_type="trailrun"),
        _activity(
            -3,
            distance=20_000.0,
            ascent=300.0,
            activity_type="trailrun",
            external_id="zzz-tie",
        ),
    ]
    forward = _evidence(activities + ties)
    backward = _evidence(list(reversed(activities + ties)))
    assert forward == backward


def test_awkward_float_volume_totals_are_order_independent() -> None:
    distances = [12_345.67, 0.1, 98_765.43, 0.2]
    activities = [
        _activity(-index, distance=distance, activity_type="run")
        for index, distance in enumerate(distances, start=1)
    ]
    forward = _evidence(activities, race_ascent_m=0.0, race_terrain="road")
    backward = _evidence(list(reversed(activities)), race_ascent_m=0.0, race_terrain="road")

    assert forward == backward
    assert forward.recent_volume is not None
    assert forward.recent_volume.window_total_distance_m == pytest.approx(111_111.4)
    assert forward.recent_volume.weekly_distance_m == backward.recent_volume.weekly_distance_m


def test_comparable_sessions_are_bounded_and_newest_first() -> None:
    activities = [
        _activity(-index, distance=10_000.0 + index, activity_type="trailrun")
        for index in range(1, 9)
    ]
    result = _evidence(activities, race_ascent_m=0.0)

    assert result.terrain_specificity is not None
    snapshots = result.terrain_specificity.comparable_sessions
    assert len(snapshots) == 5
    dates = [snapshot.activity_date for snapshot in snapshots]
    assert dates == sorted(dates, reverse=True)


def test_no_probability_risk_or_prediction_fields() -> None:
    result = _evidence(_trail_week())
    prohibited = {"probability", "risk", "risk_score", "score", "prediction", "diagnosis"}
    dimension_types = [
        RacePreparationEvidence,
        type(result.distance_exposure),
        type(result.elevation_exposure),
        type(result.recent_volume),
        type(result.terrain_specificity),
        type(result.preparation_history),
    ]
    for dataclass_type in dimension_types:
        field_names = {field.name for field in dataclasses.fields(dataclass_type)}
        assert not field_names.intersection(prohibited)


# ---------------------------------------------------------------------------
# Running applicability
# ---------------------------------------------------------------------------


def test_explicit_running_category_is_applicable() -> None:
    result = _evidence(_trail_week(), race_category="running")

    assert result.race_category == "running"
    assert result.category_applicability == APPLICABILITY_APPLICABLE
    assert result.primary_limiter == "preparation_history"
    assert result.terrain_specificity is not None
    assert result.terrain_specificity.assessment == ASSESSMENT_SUPPORTED


def test_non_running_category_withholds_every_running_label() -> None:
    result = _evidence(_trail_week(), race_category="cycling")

    assert result.race_category == "cycling"
    assert result.category_applicability == APPLICABILITY_NOT_APPLICABLE
    assert result.primary_limiter is None
    assert MISSING_RACE_CATEGORY_NOT_RUNNING in result.missing_data
    for dimension in (
        result.distance_exposure,
        result.elevation_exposure,
        result.recent_volume,
        result.terrain_specificity,
        result.preparation_history,
    ):
        assert dimension is not None
        assert dimension.assessment == ASSESSMENT_NOT_APPLICABLE
    # Observed values remain retrievable without running claims.
    assert result.distance_exposure is not None
    assert result.distance_exposure.longest_distance_m == 30_000.0
    assert any("not applicable to a non-running" in item for item in result.limitations)


def test_unknown_category_is_not_promoted_to_running() -> None:
    result = _evidence(_trail_week(), race_category=None)

    assert result.race_category is None
    assert result.category_applicability == APPLICABILITY_UNKNOWN
    assert result.primary_limiter is None
    assert MISSING_RACE_CATEGORY_UNKNOWN in result.missing_data
    assert result.distance_exposure is not None
    assert result.distance_exposure.assessment == ASSESSMENT_NOT_APPLICABLE
    assert any("category is unknown" in item for item in result.limitations)


# ---------------------------------------------------------------------------
# Source interval coverage versus metric coverage
# ---------------------------------------------------------------------------


def test_source_coverage_windows_are_reported_separately_from_metric_coverage() -> None:
    result = _evidence(_trail_week(), source_coverage=_full_source_coverage())

    assert [window.window_days for window in result.source_coverage] == [28, 90, 180]
    for window in result.source_coverage:
        assert window.status == SOURCE_COVERAGE_COMPLETE
        assert window.covered_days == window.total_days
        assert window.unknown_days == 0
        assert window.basis == "current_reconstruction"
    assert result.source_coverage_basis == "current_reconstruction"
    # Metric coverage remains the retrieved-session ratio, not source days.
    assert result.distance_exposure is not None
    assert result.distance_exposure.coverage.metric_coverage_ratio == pytest.approx(1.0)
    assert any("current reconstruction" in item.lower() for item in result.limitations)


def test_partial_source_coverage_suppresses_negative_and_partial_labels() -> None:
    coverage = [DatasetCoverage(dataset="activities", start=_day(-6), end=ASSESSMENT)]
    result = _evidence(_trail_week(), source_coverage=coverage)

    statuses = {window.window_days: window.status for window in result.source_coverage}
    assert statuses == dict.fromkeys((28, 90, 180), SOURCE_COVERAGE_PARTIAL)
    # Negative/partial conclusions could be reversed by an unobserved run.
    assert result.distance_exposure is not None
    assert result.distance_exposure.assessment == ASSESSMENT_INSUFFICIENT
    assert result.elevation_exposure is not None
    assert result.elevation_exposure.assessment == ASSESSMENT_INSUFFICIENT
    assert result.preparation_history is not None
    assert result.preparation_history.assessment == ASSESSMENT_INSUFFICIENT
    # Supported positive evidence is retained.
    assert result.recent_volume is not None
    assert result.recent_volume.assessment == ASSESSMENT_SUPPORTED
    assert result.terrain_specificity is not None
    assert result.terrain_specificity.assessment == ASSESSMENT_SUPPORTED
    assert result.primary_limiter is None
    assert MISSING_SOURCE_COVERAGE_PARTIAL in result.missing_data
    assert MISSING_ASSESSMENT_SUPPRESSED in result.missing_data


def test_unknown_source_coverage_suppresses_negatives_and_keeps_positives() -> None:
    result = _evidence(_trail_week(), source_coverage=[])

    assert all(window.status == SOURCE_COVERAGE_UNKNOWN for window in result.source_coverage)
    assert result.distance_exposure is not None
    assert result.distance_exposure.assessment == ASSESSMENT_INSUFFICIENT
    assert result.recent_volume is not None
    assert result.recent_volume.assessment == ASSESSMENT_SUPPORTED
    assert result.terrain_specificity is not None
    assert result.terrain_specificity.assessment == ASSESSMENT_SUPPORTED
    assert result.primary_limiter is None
    assert MISSING_SOURCE_COVERAGE_UNKNOWN in result.missing_data


def test_complete_source_coverage_keeps_a_supported_negative_limiter() -> None:
    activities = [
        _activity(-3, distance=1_000.0, ascent=10.0, activity_type="run"),
    ]
    result = _evidence(
        activities,
        race_distance_m=50_000.0,
        race_ascent_m=0.0,
        race_terrain="road",
        source_coverage=_full_source_coverage(),
    )

    assert result.recent_volume is not None
    assert result.recent_volume.assessment == ASSESSMENT_NOT_SUPPORTED
    assert result.primary_limiter == "distance_exposure"


def test_known_rest_week_differs_from_an_unknown_week() -> None:
    known_rest = _evidence(
        [],
        race_distance_m=50_000.0,
        race_ascent_m=0.0,
        race_terrain="road",
        source_coverage=_full_source_coverage(),
    )
    unknown = _evidence(
        [],
        race_distance_m=50_000.0,
        race_ascent_m=0.0,
        race_terrain="road",
        source_coverage=[],
    )

    assert known_rest.recent_volume is not None
    assert known_rest.recent_volume.window_total_distance_m == 0.0
    assert known_rest.recent_volume.active_week_count == 0
    assert known_rest.recent_volume.assessment == ASSESSMENT_NOT_SUPPORTED
    assert known_rest.primary_limiter == "recent_volume"

    assert unknown.recent_volume is not None
    assert unknown.recent_volume.window_total_distance_m is None
    assert unknown.recent_volume.assessment == ASSESSMENT_INSUFFICIENT
    assert unknown.primary_limiter is None
    assert MISSING_SOURCE_COVERAGE_UNKNOWN in unknown.missing_data


def test_missing_metric_suppresses_negative_despite_complete_source_coverage() -> None:
    activities = [
        _activity(-2, distance=1_000.0, ascent=100.0, activity_type="run"),
        _activity(-1, distance=None, ascent=100.0, activity_type="run"),
    ]
    result = _evidence(
        activities,
        race_distance_m=50_000.0,
        race_ascent_m=2_000.0,
        race_terrain="road",
        source_coverage=_full_source_coverage(),
    )

    assert result.distance_exposure is not None
    # A missing distance could hide a qualifying run, so the negative label is
    # withheld even though the source interval itself is fully covered.
    assert result.distance_exposure.assessment == ASSESSMENT_INSUFFICIENT
    assert result.distance_exposure.coverage.metric_coverage_ratio == pytest.approx(0.5)
    assert result.distance_exposure.longest_distance_m == 1_000.0
    assert MISSING_ASSESSMENT_SUPPRESSED in result.missing_data
    for window in result.source_coverage:
        assert window.status == SOURCE_COVERAGE_COMPLETE


def test_supported_positive_exposure_survives_incomplete_source_coverage() -> None:
    coverage = [DatasetCoverage(dataset="activities", start=_day(-6), end=ASSESSMENT)]
    result = _evidence(_trail_week(), source_coverage=coverage)

    assert result.distance_exposure is not None
    assert result.distance_exposure.longest_distance_m == 30_000.0
    # The partial label is withheld, but the measured positive value stays.
    assert result.distance_exposure.assessment == ASSESSMENT_INSUFFICIENT
    assert result.recent_volume is not None
    assert result.recent_volume.assessment == ASSESSMENT_SUPPORTED
    assert result.recent_volume.window_total_distance_m == pytest.approx(70_000.0)


# ---------------------------------------------------------------------------
# Terrain metric completeness and coverage denominator
# ---------------------------------------------------------------------------


def test_trail_distance_without_ascent_suppresses_reversible_partial() -> None:
    activities = [_activity(-2, distance=30_000.0, ascent=None, activity_type="trailrun")]
    result = _evidence(
        activities,
        race_distance_m=50_000.0,
        race_ascent_m=1_000.0,
        race_terrain="trail",
    )

    assert result.terrain_specificity is not None
    # Distance is present, so the raw assessment is partial (0.6 of the race).
    # The missing ascent could reverse it to supported, so the label is withheld.
    assert result.terrain_specificity.assessment == ASSESSMENT_INSUFFICIENT
    assert result.terrain_specificity.coverage.qualifying_sessions == 1
    assert result.terrain_specificity.coverage.sessions_with_metric == 0
    assert MISSING_RUN_ELEVATION in result.missing_data
    assert MISSING_ASSESSMENT_SUPPRESSED in result.missing_data


def test_ascent_only_reference_with_missing_ascent_suppresses_partial() -> None:
    activities = [
        _activity(-2, distance=10_000.0, ascent=900.0, activity_type="trailrun"),
        _activity(-1, distance=10_000.0, ascent=None, activity_type="trailrun"),
    ]
    result = _evidence(
        activities,
        race_distance_m=None,
        race_ascent_m=1_000.0,
        race_terrain="trail",
    )

    assert result.terrain_specificity is not None
    assert result.terrain_specificity.comparable_session_count == 2
    assert result.terrain_specificity.coverage.qualifying_sessions == 2
    assert result.terrain_specificity.coverage.sessions_with_metric == 1
    # A 900 m ascent would be partial, but the other session's missing ascent
    # could supply a supported value, so no terrain label is emitted.
    assert result.terrain_specificity.assessment == ASSESSMENT_INSUFFICIENT
    assert MISSING_ASSESSMENT_SUPPRESSED in result.missing_data


def test_terrain_denominator_excludes_known_other_terrain_sessions() -> None:
    activities = [
        _activity(index, distance=30_000.0, ascent=800.0, activity_type="trailrun")
        for index in range(-5, -2)
    ] + [
        _activity(index, distance=20_000.0, ascent=100.0, activity_type="run")
        for index in range(-10, -6)
    ]
    result = _evidence(
        activities,
        race_distance_m=50_000.0,
        race_ascent_m=1_000.0,
        race_terrain="trail",
    )

    assert result.terrain_specificity is not None
    # Only the three known trail sessions are the terrain denominator; known
    # road sessions are not treated as missing trail metrics.
    assert result.terrain_specificity.coverage.qualifying_sessions == 3
    assert result.terrain_specificity.coverage.sessions_with_metric == 3
    assert result.terrain_specificity.coverage.metric_coverage_ratio == pytest.approx(1.0)
    assert result.terrain_specificity.assessment == ASSESSMENT_SUPPORTED


# ---------------------------------------------------------------------------
# Gating when source coverage is not supplied, unknown-distance weeks, undated
# ---------------------------------------------------------------------------


def test_direct_analytics_without_source_coverage_does_not_emit_negative_label() -> None:
    activity = _activity(-3, distance=1_000.0, ascent=10.0, activity_type="run")
    result = calculate_race_preparation_evidence(
        [activity],
        race_date=DEFAULT_RACE,
        assessment_date=ASSESSMENT,
        race_distance_m=50_000.0,
        race_ascent_m=0.0,
        race_terrain="road",
        race_category="running",
        tz=UTC,
    )

    assert all(window.status == SOURCE_COVERAGE_UNKNOWN for window in result.source_coverage)
    assert result.distance_exposure is not None
    assert result.distance_exposure.assessment == ASSESSMENT_INSUFFICIENT
    assert result.recent_volume is not None
    assert result.recent_volume.assessment == ASSESSMENT_INSUFFICIENT
    assert result.primary_limiter is None
    assert MISSING_SOURCE_COVERAGE_UNKNOWN in result.missing_data


def test_unknown_distance_weeks_cannot_falsely_support_volume() -> None:
    activities = [
        _activity(-20, distance=60_000.0, activity_type="run"),
        _activity(-10, distance=None, activity_type="run"),
        _activity(-3, distance=None, activity_type="run"),
        _activity(-1, distance=None, activity_type="run"),
    ]
    result = _evidence(
        activities,
        race_distance_m=40_000.0,
        race_ascent_m=0.0,
        race_terrain="road",
    )

    assert result.recent_volume is not None
    assert result.recent_volume.window_total_distance_m == pytest.approx(60_000.0)
    assert result.recent_volume.active_week_count == 3
    assert result.recent_volume.measured_week_count == 1
    # The old active-week count could call this supported from one measured
    # week; only distance-measured weeks may satisfy sustained volume.
    assert result.recent_volume.assessment == ASSESSMENT_INSUFFICIENT
    assert result.primary_limiter != "recent_volume"


def test_undated_running_input_suppresses_reversible_negatives() -> None:
    undated = Activity(
        activity_type="run",
        start_time=None,
        distance=100_000.0,
        duration=10_800,
        elevation_gain=1_000.0,
    )
    result = _evidence(
        [_activity(-2, distance=1_000.0, ascent=10.0, activity_type="run"), undated],
        race_distance_m=50_000.0,
        race_ascent_m=0.0,
        race_terrain="road",
    )

    assert MISSING_ACTIVITY_START_TIME in result.missing_data
    assert result.distance_exposure is not None
    assert result.distance_exposure.assessment == ASSESSMENT_INSUFFICIENT
    assert result.recent_volume is not None
    assert result.recent_volume.assessment == ASSESSMENT_INSUFFICIENT
    assert result.primary_limiter is None
    assert MISSING_ASSESSMENT_SUPPRESSED in result.missing_data
