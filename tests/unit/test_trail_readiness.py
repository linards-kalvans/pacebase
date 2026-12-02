"""Unit tests for trail race readiness analytics (Task 1).

Covers the public contract of ``pacebase.analytics.trail_readiness``:
- calculate_trail_race_readiness
- calculate_training_context
- calculate_session_load_context

Red phase: the module does not yet exist; imports must fail.
"""

from __future__ import annotations

import dataclasses
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest

# ---------------------------------------------------------------------------
# Red-phase import gate
# ---------------------------------------------------------------------------


def test_module_importable() -> None:
    """Module must exist and expose the three public functions."""
    from pacebase.analytics import trail_readiness

    assert callable(trail_readiness.calculate_trail_race_readiness)
    assert callable(trail_readiness.calculate_training_context)
    assert callable(trail_readiness.calculate_session_load_context)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_ASSESSMENT_DAY = date(2026, 8, 15)
_TZ = UTC


def _days_ago(days: int, hour: int = 8) -> datetime:
    """Return an aware UTC datetime ``days`` before assessment day at ``hour``."""
    base = datetime(
        _ASSESSMENT_DAY.year,
        _ASSESSMENT_DAY.month,
        _ASSESSMENT_DAY.day,
        hour,
        0,
        0,
        tzinfo=UTC,
    )
    return base - timedelta(days=days)


def _run(
    days_ago_offset: int,
    *,
    distance: float = 10_000.0,
    elevation_gain: float | None = 200.0,
    duration: int | None = 3600,
    activity_type: str = "run",
    start_time: datetime | None = None,
    training_load: float | None = None,
    omit_duration: bool = False,
) -> dict[str, Any]:
    """Build an activity dict N days before assessment day.

    If ``omit_duration`` is True, the ``duration`` key is absent entirely.
    """
    result: dict[str, Any] = {
        "activity_type": activity_type,
        "start_time": start_time if start_time is not None else _days_ago(days_ago_offset),
        "distance": distance,
        "elevation_gain": elevation_gain,
        "training_load": training_load,
    }
    if not omit_duration and duration is not None:
        result["duration"] = duration
    return result


# ---------------------------------------------------------------------------
# Schema + method constants — schema_version == "1.1" for all three types
# ---------------------------------------------------------------------------


def test_race_readiness_schema_version() -> None:
    from pacebase.analytics.trail_readiness import calculate_trail_race_readiness

    activities = [_run(i, distance=15_000.0, elevation_gain=500.0) for i in (1, 5, 10, 20)]
    result = calculate_trail_race_readiness(
        activities,
        race_distance_m=50_000.0,
        race_elevation_gain_m=2000.0,
        assessment_day=_ASSESSMENT_DAY,
        tz=_TZ,
    )
    assert result.schema_version == "1.2"


def test_race_readiness_method_string() -> None:
    from pacebase.analytics.trail_readiness import calculate_trail_race_readiness

    activities = [_run(i, distance=15_000.0, elevation_gain=500.0) for i in (1, 5, 10, 20)]
    result = calculate_trail_race_readiness(
        activities,
        race_distance_m=50_000.0,
        race_elevation_gain_m=2000.0,
        assessment_day=_ASSESSMENT_DAY,
        tz=_TZ,
    )
    assert result.method == "trail_readiness_v1_90d_non_calibrated"


def test_training_context_schema_version() -> None:
    from pacebase.analytics.trail_readiness import calculate_training_context

    result = calculate_training_context([_run(1)], assessment_day=_ASSESSMENT_DAY, tz=_TZ)
    assert result.schema_version == "1.2"


def test_training_context_method_string() -> None:
    from pacebase.analytics.trail_readiness import calculate_training_context

    result = calculate_training_context([_run(1)], assessment_day=_ASSESSMENT_DAY, tz=_TZ)
    assert result.method == "training_readiness_v1_7d_28d_athlete_local"


def test_session_load_schema_version() -> None:
    from pacebase.analytics.trail_readiness import calculate_session_load_context

    result = calculate_session_load_context(
        [_run(1)],
        activity_type="run",
        distance_m=30_000.0,
        duration_s=10_800,
        elevation_gain_m=1500.0,
        planned_week_run_distance_m=60_000.0,
        assessment_day=_ASSESSMENT_DAY,
        tz=_TZ,
    )
    assert result.schema_version == "1.2"


def test_session_load_method_string() -> None:
    from pacebase.analytics.trail_readiness import calculate_session_load_context

    result = calculate_session_load_context(
        [_run(1)],
        activity_type="run",
        distance_m=30_000.0,
        duration_s=10_800,
        elevation_gain_m=1500.0,
        planned_week_run_distance_m=60_000.0,
        assessment_day=_ASSESSMENT_DAY,
        tz=_TZ,
    )
    assert result.method == "session_load_v1_context_only"


# ---------------------------------------------------------------------------
# Input validation — race distance and elevation
# ---------------------------------------------------------------------------


def test_race_distance_zero_raises() -> None:
    from pacebase.analytics.trail_readiness import calculate_trail_race_readiness

    with pytest.raises(ValueError):
        calculate_trail_race_readiness(
            [_run(1)],
            race_distance_m=0.0,
            race_elevation_gain_m=1000.0,
            assessment_day=_ASSESSMENT_DAY,
            tz=_TZ,
        )


def test_race_distance_negative_raises() -> None:
    from pacebase.analytics.trail_readiness import calculate_trail_race_readiness

    with pytest.raises(ValueError):
        calculate_trail_race_readiness(
            [_run(1)],
            race_distance_m=-100.0,
            race_elevation_gain_m=1000.0,
            assessment_day=_ASSESSMENT_DAY,
            tz=_TZ,
        )


def test_race_elevation_negative_raises() -> None:
    from pacebase.analytics.trail_readiness import calculate_trail_race_readiness

    with pytest.raises(ValueError):
        calculate_trail_race_readiness(
            [_run(1)],
            race_distance_m=50_000.0,
            race_elevation_gain_m=-1.0,
            assessment_day=_ASSESSMENT_DAY,
            tz=_TZ,
        )


def test_race_elevation_zero_allowed() -> None:
    """Zero-elevation route is valid and must not raise."""
    from pacebase.analytics.trail_readiness import calculate_trail_race_readiness

    activities = [_run(i, distance=15_000.0) for i in (1, 5, 10, 20)]
    result = calculate_trail_race_readiness(
        activities,
        race_distance_m=50_000.0,
        race_elevation_gain_m=0.0,
        assessment_day=_ASSESSMENT_DAY,
        tz=_TZ,
    )
    assert result is not None


# ---------------------------------------------------------------------------
# Naive timestamp rejection (matches volume.py behavior)
# ---------------------------------------------------------------------------


def test_naive_start_time_raises_value_error() -> None:
    from pacebase.analytics.trail_readiness import calculate_trail_race_readiness

    naive_activity = _run(1)
    naive_activity["start_time"] = datetime(2026, 8, 10, 8, 0, 0)  # naive
    with pytest.raises(ValueError, match=r"(naive|tzinfo|timezone|time zone)"):
        calculate_trail_race_readiness(
            [naive_activity],
            race_distance_m=50_000.0,
            race_elevation_gain_m=2000.0,
            assessment_day=_ASSESSMENT_DAY,
            tz=_TZ,
        )


def test_missing_start_time_skipped_and_recorded() -> None:
    from pacebase.analytics.trail_readiness import calculate_trail_race_readiness

    activity: dict[str, Any] = {
        "activity_type": "run",
        "distance": 15_000.0,
        "elevation_gain": 500.0,
        "duration": 3600,
    }
    result = calculate_trail_race_readiness(
        [activity],
        race_distance_m=50_000.0,
        race_elevation_gain_m=2000.0,
        assessment_day=_ASSESSMENT_DAY,
        tz=_TZ,
    )
    assert "missing_activity_start_time" in result.missing_data


def test_non_datetime_start_time_skipped_and_recorded() -> None:
    from pacebase.analytics.trail_readiness import calculate_trail_race_readiness

    activity: dict[str, Any] = {
        "activity_type": "run",
        "start_time": "2026-08-10T08:00:00Z",
        "distance": 15_000.0,
        "elevation_gain": 500.0,
        "duration": 3600,
    }
    result = calculate_trail_race_readiness(
        [activity],
        race_distance_m=50_000.0,
        race_elevation_gain_m=2000.0,
        assessment_day=_ASSESSMENT_DAY,
        tz=_TZ,
    )
    assert "missing_activity_start_time" in result.missing_data


def test_training_context_skips_activity_with_missing_or_non_datetime_start_time() -> None:
    """calculate_training_context silently skips activities whose start_time
    is absent or not a datetime, and records the exact marker
    ``missing_activity_start_time`` in ``missing_data``."""
    from pacebase.analytics.trail_readiness import calculate_training_context

    missing_start: dict[str, Any] = {
        "activity_type": "run",
        "distance": 10_000.0,
        "elevation_gain": 200.0,
        "duration": 3600,
    }
    non_datetime_start: dict[str, Any] = {
        "activity_type": "run",
        "start_time": "2026-08-10T08:00:00Z",
        "distance": 10_000.0,
        "elevation_gain": 200.0,
        "duration": 3600,
    }
    result = calculate_training_context(
        [missing_start, non_datetime_start],
        assessment_day=_ASSESSMENT_DAY,
        tz=_TZ,
    )
    assert result.days_7.run_count == 0
    assert result.days_28.run_count == 0
    assert "missing_activity_start_time" in result.missing_data


# ---------------------------------------------------------------------------
# 90-day athlete-local window boundaries
# Latest 90 days = [assessment_day - 89, assessment_day]
# ---------------------------------------------------------------------------


def test_90_day_window_includes_assessment_day_exact_count() -> None:
    """Activity on assessment day is counted; total qualifying count is exact."""
    from pacebase.analytics.trail_readiness import calculate_trail_race_readiness

    on_day = _run(0, distance=20_000.0, elevation_gain=800.0)
    in_window_a = _run(5, distance=20_000.0, elevation_gain=800.0)
    in_window_b = _run(10, distance=20_000.0, elevation_gain=800.0)
    result = calculate_trail_race_readiness(
        [on_day, in_window_a, in_window_b],
        race_distance_m=50_000.0,
        race_elevation_gain_m=2000.0,
        assessment_day=_ASSESSMENT_DAY,
        tz=_TZ,
    )
    assert result.qualifying_run_count == 3


def test_90_day_window_includes_day_89_exact_count() -> None:
    """Day minus 89 included; total = boundary + two known in-window = 3."""
    from pacebase.analytics.trail_readiness import calculate_trail_race_readiness

    boundary = _run(89, distance=20_000.0, elevation_gain=800.0)
    in_window_a = _run(5, distance=20_000.0, elevation_gain=800.0)
    in_window_b = _run(10, distance=20_000.0, elevation_gain=800.0)
    result = calculate_trail_race_readiness(
        [boundary, in_window_a, in_window_b],
        race_distance_m=50_000.0,
        race_elevation_gain_m=2000.0,
        assessment_day=_ASSESSMENT_DAY,
        tz=_TZ,
    )
    assert result.qualifying_run_count == 3


def test_90_day_window_excludes_day_90() -> None:
    """Day minus 90 is outside the 90-day window."""
    from pacebase.analytics.trail_readiness import calculate_trail_race_readiness

    outside = _run(90, distance=30_000.0, elevation_gain=1500.0)
    result = calculate_trail_race_readiness(
        [outside],
        race_distance_m=50_000.0,
        race_elevation_gain_m=2000.0,
        assessment_day=_ASSESSMENT_DAY,
        tz=_TZ,
    )
    assert result.qualifying_run_count == 0
    assert result.suitability == "insufficient_evidence"


# ---------------------------------------------------------------------------
# Qualifying run filtering
# ---------------------------------------------------------------------------


def test_non_run_activities_excluded() -> None:
    from pacebase.analytics.trail_readiness import calculate_trail_race_readiness

    activities = [
        _run(1, activity_type="ride", distance=50_000.0),
        _run(2, activity_type="swim", distance=2000.0),
        _run(3, distance=15_000.0, elevation_gain=500.0),
    ]
    result = calculate_trail_race_readiness(
        activities,
        race_distance_m=50_000.0,
        race_elevation_gain_m=2000.0,
        assessment_day=_ASSESSMENT_DAY,
        tz=_TZ,
    )
    assert result.qualifying_run_count == 1


def test_zero_distance_excluded() -> None:
    from pacebase.analytics.trail_readiness import calculate_trail_race_readiness

    activities = [
        _run(1, distance=0.0, elevation_gain=500.0),
        _run(2, distance=15_000.0, elevation_gain=500.0),
    ]
    result = calculate_trail_race_readiness(
        activities,
        race_distance_m=50_000.0,
        race_elevation_gain_m=2000.0,
        assessment_day=_ASSESSMENT_DAY,
        tz=_TZ,
    )
    assert result.qualifying_run_count == 1


def test_negative_distance_excluded() -> None:
    from pacebase.analytics.trail_readiness import calculate_trail_race_readiness

    activities = [
        _run(1, distance=-100.0, elevation_gain=500.0),
        _run(2, distance=15_000.0, elevation_gain=500.0),
    ]
    result = calculate_trail_race_readiness(
        activities,
        race_distance_m=50_000.0,
        race_elevation_gain_m=2000.0,
        assessment_day=_ASSESSMENT_DAY,
        tz=_TZ,
    )
    assert result.qualifying_run_count == 1


def test_none_distance_excluded() -> None:
    from pacebase.analytics.trail_readiness import calculate_trail_race_readiness

    activities = [
        _run(1, distance=None, elevation_gain=500.0),
        _run(2, distance=15_000.0, elevation_gain=500.0),
    ]
    result = calculate_trail_race_readiness(
        activities,
        race_distance_m=50_000.0,
        race_elevation_gain_m=2000.0,
        assessment_day=_ASSESSMENT_DAY,
        tz=_TZ,
    )
    assert result.qualifying_run_count == 1


# ---------------------------------------------------------------------------
# Direct value outputs — max, ratios, probability
# ---------------------------------------------------------------------------


def test_max_single_run_distance_m_exact() -> None:
    from pacebase.analytics.trail_readiness import calculate_trail_race_readiness

    activities = [
        _run(1, distance=10_000.0, elevation_gain=500.0),
        _run(5, distance=25_000.0, elevation_gain=500.0),
        _run(10, distance=15_000.0, elevation_gain=500.0),
    ]
    result = calculate_trail_race_readiness(
        activities,
        race_distance_m=50_000.0,
        race_elevation_gain_m=2000.0,
        assessment_day=_ASSESSMENT_DAY,
        tz=_TZ,
    )
    assert result.max_single_run_distance_m == 25_000.0


def test_max_single_run_elevation_gain_m_exact() -> None:
    from pacebase.analytics.trail_readiness import calculate_trail_race_readiness

    activities = [
        _run(1, distance=15_000.0, elevation_gain=300.0),
        _run(5, distance=15_000.0, elevation_gain=1200.0),
        _run(10, distance=15_000.0, elevation_gain=800.0),
    ]
    result = calculate_trail_race_readiness(
        activities,
        race_distance_m=50_000.0,
        race_elevation_gain_m=2000.0,
        assessment_day=_ASSESSMENT_DAY,
        tz=_TZ,
    )
    assert result.max_single_run_elevation_gain_m == 1200.0


def test_distance_ratio_exact() -> None:
    """distance_ratio = max_single_run_distance_m / race_distance_m."""
    from pacebase.analytics.trail_readiness import calculate_trail_race_readiness

    activities = [
        _run(1, distance=10_000.0, elevation_gain=500.0),
        _run(5, distance=25_000.0, elevation_gain=500.0),
        _run(10, distance=15_000.0, elevation_gain=500.0),
    ]
    result = calculate_trail_race_readiness(
        activities,
        race_distance_m=50_000.0,
        race_elevation_gain_m=2000.0,
        assessment_day=_ASSESSMENT_DAY,
        tz=_TZ,
    )
    assert result.distance_ratio == 25_000.0 / 50_000.0


def test_elevation_ratio_exact() -> None:
    """elevation_ratio = max_single_run_elevation_gain_m / race_elevation_gain_m."""
    from pacebase.analytics.trail_readiness import calculate_trail_race_readiness

    activities = [
        _run(1, distance=15_000.0, elevation_gain=300.0),
        _run(5, distance=15_000.0, elevation_gain=1000.0),
        _run(10, distance=15_000.0, elevation_gain=800.0),
    ]
    result = calculate_trail_race_readiness(
        activities,
        race_distance_m=50_000.0,
        race_elevation_gain_m=2000.0,
        assessment_day=_ASSESSMENT_DAY,
        tz=_TZ,
    )
    assert result.elevation_ratio == 1000.0 / 2000.0


def test_recent_distance_ratio_exact() -> None:
    """recent_distance_ratio = 28d run distance / race_distance_m."""
    from pacebase.analytics.trail_readiness import calculate_trail_race_readiness

    # 28d window: [assessment_day - 27, assessment_day]
    # Runs at days 1, 5, 10 all in 28d; day 40 outside
    activities = [
        _run(1, distance=10_000.0, elevation_gain=500.0),
        _run(5, distance=8_000.0, elevation_gain=500.0),
        _run(10, distance=7_000.0, elevation_gain=500.0),
        _run(40, distance=50_000.0, elevation_gain=2000.0),  # outside 28d
    ]
    result = calculate_trail_race_readiness(
        activities,
        race_distance_m=50_000.0,
        race_elevation_gain_m=2000.0,
        assessment_day=_ASSESSMENT_DAY,
        tz=_TZ,
    )
    # 28d distance = 10000 + 8000 + 7000 = 25000
    assert result.recent_distance_ratio == 25_000.0 / 50_000.0


def test_probability_fields_low_confidence_exact() -> None:
    """Low confidence: probability bands = round(score) ± 30, clipped 0–100."""
    from pacebase.analytics.trail_readiness import calculate_trail_race_readiness

    # 3 runs with elevation → low confidence
    activities = [
        _run(1, distance=20_000.0, elevation_gain=800.0),
        _run(5, distance=20_000.0, elevation_gain=800.0),
        _run(10, distance=20_000.0, elevation_gain=800.0),
    ]
    result = calculate_trail_race_readiness(
        activities,
        race_distance_m=50_000.0,
        race_elevation_gain_m=2000.0,
        assessment_day=_ASSESSMENT_DAY,
        tz=_TZ,
    )
    assert result.confidence == "low"
    score = result.evidence_score
    assert score is not None
    expected_lower = max(0, round(score) - 30)
    expected_upper = min(100, round(score) + 30)
    assert result.probability_lower_percent == expected_lower
    assert result.probability_upper_percent == expected_upper


def test_probability_clips_lower_at_zero() -> None:
    """Lower bound clips to 0 when score is very low."""
    from pacebase.analytics.trail_readiness import calculate_trail_race_readiness

    activities = [
        _run(1, distance=100.0, elevation_gain=1.0),
        _run(5, distance=100.0, elevation_gain=1.0),
        _run(10, distance=100.0, elevation_gain=1.0),
    ]
    result = calculate_trail_race_readiness(
        activities,
        race_distance_m=50_000.0,
        race_elevation_gain_m=2000.0,
        assessment_day=_ASSESSMENT_DAY,
        tz=_TZ,
    )
    score = result.evidence_score
    assert score is not None
    assert result.probability_lower_percent == 0
    assert result.probability_upper_percent == min(100, round(score) + 30)


def test_probability_clips_upper_at_hundred() -> None:
    """Upper bound clips to 100 when score is very high."""
    from pacebase.analytics.trail_readiness import calculate_trail_race_readiness

    # 12+ runs with max coverage → score = 100, high confidence (±10)
    activities = [_run(i, distance=50_000.0, elevation_gain=2000.0) for i in range(1, 14)]
    result = calculate_trail_race_readiness(
        activities,
        race_distance_m=50_000.0,
        race_elevation_gain_m=2000.0,
        assessment_day=_ASSESSMENT_DAY,
        tz=_TZ,
    )
    assert result.evidence_score == 100.0
    assert result.confidence == "high"
    assert result.probability_upper_percent == 100  # 100+10=110 → clipped
    assert result.probability_lower_percent == 90  # 100-10=90


def test_probability_null_when_insufficient() -> None:
    from pacebase.analytics.trail_readiness import calculate_trail_race_readiness

    activities = [_run(1, distance=15_000.0), _run(5, distance=20_000.0)]
    result = calculate_trail_race_readiness(
        activities,
        race_distance_m=50_000.0,
        race_elevation_gain_m=2000.0,
        assessment_day=_ASSESSMENT_DAY,
        tz=_TZ,
    )
    assert result.probability_lower_percent is None
    assert result.probability_upper_percent is None


# ---------------------------------------------------------------------------
# Insufficient evidence
# ---------------------------------------------------------------------------


def test_fewer_than_three_runs_insufficient_evidence() -> None:
    from pacebase.analytics.trail_readiness import calculate_trail_race_readiness

    activities = [_run(1, distance=15_000.0), _run(5, distance=20_000.0)]
    result = calculate_trail_race_readiness(
        activities,
        race_distance_m=50_000.0,
        race_elevation_gain_m=2000.0,
        assessment_day=_ASSESSMENT_DAY,
        tz=_TZ,
    )
    assert result.suitability == "insufficient_evidence"
    assert result.confidence == "low"
    assert result.evidence_score is None
    assert result.probability_lower_percent is None
    assert result.probability_upper_percent is None
    assert result.limiter == "data_gap"
    assert "insufficient_qualifying_runs" in result.missing_data


def test_zero_qualifying_runs_insufficient() -> None:
    from pacebase.analytics.trail_readiness import calculate_trail_race_readiness

    result = calculate_trail_race_readiness(
        [],
        race_distance_m=50_000.0,
        race_elevation_gain_m=2000.0,
        assessment_day=_ASSESSMENT_DAY,
        tz=_TZ,
    )
    assert result.suitability == "insufficient_evidence"
    assert result.evidence_score is None
    assert result.limiter == "data_gap"


def test_fewer_than_three_with_elevation_but_missing_elevation_runs() -> None:
    from pacebase.analytics.trail_readiness import calculate_trail_race_readiness

    activities = [
        _run(1, distance=15_000.0, elevation_gain=500.0),
        _run(5, distance=20_000.0, elevation_gain=None),
        _run(10, distance=25_000.0, elevation_gain=None),
    ]
    result = calculate_trail_race_readiness(
        activities,
        race_distance_m=50_000.0,
        race_elevation_gain_m=2000.0,
        assessment_day=_ASSESSMENT_DAY,
        tz=_TZ,
    )
    assert result.suitability == "insufficient_evidence"
    assert "missing_run_elevation" in result.missing_data


def test_missing_elevation_max_is_none() -> None:
    from pacebase.analytics.trail_readiness import calculate_trail_race_readiness

    activities = [
        _run(1, distance=15_000.0, elevation_gain=None),
        _run(5, distance=20_000.0, elevation_gain=None),
        _run(10, distance=25_000.0, elevation_gain=None),
    ]
    result = calculate_trail_race_readiness(
        activities,
        race_distance_m=50_000.0,
        race_elevation_gain_m=2000.0,
        assessment_day=_ASSESSMENT_DAY,
        tz=_TZ,
    )
    assert result.max_single_run_elevation_gain_m is None


# ---------------------------------------------------------------------------
# Zero-elevation route
# ---------------------------------------------------------------------------


def test_zero_elevation_route_exact_score_includes_35_points() -> None:
    """Zero-elevation route gets full 35-point elevation component.
    Score must be one-decimal and include 35 elevation points exactly."""
    from pacebase.analytics.trail_readiness import calculate_trail_race_readiness

    # 4 runs: max distance = 50000, 28d distance = 50000+50000+50000+50000 = 200000
    # distance component: 45 * min(50000/50000, 1) = 45.0
    # elevation component: 35 * 1 (zero race elev → full) = 35.0
    # 28d component: 20 * min(200000/50000, 1) = 20.0
    # Total: 45.0 + 35.0 + 20.0 = 100.0
    activities = [
        _run(1, distance=50_000.0, elevation_gain=None),
        _run(5, distance=50_000.0, elevation_gain=None),
        _run(10, distance=50_000.0, elevation_gain=None),
        _run(20, distance=50_000.0, elevation_gain=None),
    ]
    result = calculate_trail_race_readiness(
        activities,
        race_distance_m=50_000.0,
        race_elevation_gain_m=0.0,
        assessment_day=_ASSESSMENT_DAY,
        tz=_TZ,
    )
    assert result.evidence_score == 100.0
    assert round(result.evidence_score, 1) == result.evidence_score
    assert result.suitability == "suitable"


def test_zero_elevation_route_no_missing_run_elevation_marker() -> None:
    """Zero-elevation race must not produce missing_run_elevation marker."""
    from pacebase.analytics.trail_readiness import calculate_trail_race_readiness

    activities = [
        _run(1, distance=50_000.0, elevation_gain=None),
        _run(5, distance=50_000.0, elevation_gain=None),
        _run(10, distance=50_000.0, elevation_gain=None),
        _run(20, distance=50_000.0, elevation_gain=None),
    ]
    result = calculate_trail_race_readiness(
        activities,
        race_distance_m=50_000.0,
        race_elevation_gain_m=0.0,
        assessment_day=_ASSESSMENT_DAY,
        tz=_TZ,
    )
    assert "missing_run_elevation" not in result.missing_data


# ---------------------------------------------------------------------------
# Score calculation
# ---------------------------------------------------------------------------


def test_score_formula() -> None:
    """Score = 45*min(max_dist/race_dist,1) + 35*min(max_elev/race_elev,1)
    + 20*min(28d_run_dist/race_dist,1)."""
    from pacebase.analytics.trail_readiness import calculate_trail_race_readiness

    # max distance = 25000, race = 50000 → 0.5 → 45*0.5 = 22.5
    # max elevation = 1000, race = 2000 → 0.5 → 35*0.5 = 17.5
    # 28d window includes days 1,5,10,20 → sum = 55000
    # 28d component: 20*min(55000/50000, 1) = 20.0
    # Total: 22.5 + 17.5 + 20.0 = 60.0
    activities = [
        _run(1, distance=10_000.0, elevation_gain=500.0),
        _run(5, distance=10_000.0, elevation_gain=500.0),
        _run(10, distance=10_000.0, elevation_gain=500.0),
        _run(20, distance=25_000.0, elevation_gain=1000.0),
    ]
    result = calculate_trail_race_readiness(
        activities,
        race_distance_m=50_000.0,
        race_elevation_gain_m=2000.0,
        assessment_day=_ASSESSMENT_DAY,
        tz=_TZ,
    )
    assert result.evidence_score is not None
    assert abs(result.evidence_score - 60.0) < 0.05


def test_score_one_decimal() -> None:
    from pacebase.analytics.trail_readiness import calculate_trail_race_readiness

    activities = [
        _run(1, distance=12_345.0, elevation_gain=678.0),
        _run(5, distance=15_000.0, elevation_gain=800.0),
        _run(10, distance=18_000.0, elevation_gain=900.0),
    ]
    result = calculate_trail_race_readiness(
        activities,
        race_distance_m=50_000.0,
        race_elevation_gain_m=2000.0,
        assessment_day=_ASSESSMENT_DAY,
        tz=_TZ,
    )
    assert result.evidence_score is not None
    assert round(result.evidence_score, 1) == result.evidence_score


def test_score_caps_at_component_maximums() -> None:
    from pacebase.analytics.trail_readiness import calculate_trail_race_readiness

    activities = [
        _run(1, distance=100_000.0, elevation_gain=5000.0),
        _run(5, distance=100_000.0, elevation_gain=5000.0),
        _run(10, distance=100_000.0, elevation_gain=5000.0),
    ]
    result = calculate_trail_race_readiness(
        activities,
        race_distance_m=50_000.0,
        race_elevation_gain_m=2000.0,
        assessment_day=_ASSESSMENT_DAY,
        tz=_TZ,
    )
    assert result.evidence_score is not None
    assert result.evidence_score <= 100.0


# ---------------------------------------------------------------------------
# Suitability
# ---------------------------------------------------------------------------


def test_suitability_suitable_at_75_or_above() -> None:
    from pacebase.analytics.trail_readiness import calculate_trail_race_readiness

    activities = [
        _run(1, distance=50_000.0, elevation_gain=2000.0),
        _run(5, distance=50_000.0, elevation_gain=2000.0),
        _run(10, distance=50_000.0, elevation_gain=2000.0),
    ]
    result = calculate_trail_race_readiness(
        activities,
        race_distance_m=50_000.0,
        race_elevation_gain_m=2000.0,
        assessment_day=_ASSESSMENT_DAY,
        tz=_TZ,
    )
    assert result.suitability == "suitable"


def test_suitability_stretch_below_75() -> None:
    from pacebase.analytics.trail_readiness import calculate_trail_race_readiness

    activities = [
        _run(1, distance=5000.0, elevation_gain=100.0),
        _run(5, distance=5000.0, elevation_gain=100.0),
        _run(10, distance=5000.0, elevation_gain=100.0),
    ]
    result = calculate_trail_race_readiness(
        activities,
        race_distance_m=50_000.0,
        race_elevation_gain_m=2000.0,
        assessment_day=_ASSESSMENT_DAY,
        tz=_TZ,
    )
    assert result.suitability == "stretch"


# ---------------------------------------------------------------------------
# Limiter
# ---------------------------------------------------------------------------


def test_limiter_distance_endurance() -> None:
    from pacebase.analytics.trail_readiness import calculate_trail_race_readiness

    activities = [
        _run(1, distance=5000.0, elevation_gain=2000.0),
        _run(5, distance=5000.0, elevation_gain=2000.0),
        _run(10, distance=5000.0, elevation_gain=2000.0),
    ]
    result = calculate_trail_race_readiness(
        activities,
        race_distance_m=50_000.0,
        race_elevation_gain_m=2000.0,
        assessment_day=_ASSESSMENT_DAY,
        tz=_TZ,
    )
    assert result.limiter == "distance_endurance"


def test_limiter_vertical_specificity() -> None:
    from pacebase.analytics.trail_readiness import calculate_trail_race_readiness

    activities = [
        _run(1, distance=50_000.0, elevation_gain=100.0),
        _run(5, distance=50_000.0, elevation_gain=100.0),
        _run(10, distance=50_000.0, elevation_gain=100.0),
    ]
    result = calculate_trail_race_readiness(
        activities,
        race_distance_m=50_000.0,
        race_elevation_gain_m=2000.0,
        assessment_day=_ASSESSMENT_DAY,
        tz=_TZ,
    )
    assert result.limiter == "vertical_specificity"


def test_limiter_recent_training_exposure() -> None:
    from pacebase.analytics.trail_readiness import calculate_trail_race_readiness

    activities = [
        _run(1, distance=50_000.0, elevation_gain=2000.0),
        _run(60, distance=50_000.0, elevation_gain=2000.0),
        _run(70, distance=50_000.0, elevation_gain=2000.0),
    ]
    result = calculate_trail_race_readiness(
        activities,
        race_distance_m=50_000.0,
        race_elevation_gain_m=2000.0,
        assessment_day=_ASSESSMENT_DAY,
        tz=_TZ,
    )
    assert result.limiter == "recent_training_exposure"


# ---------------------------------------------------------------------------
# Confidence
# ---------------------------------------------------------------------------


def test_confidence_low_3_to_5_runs() -> None:
    from pacebase.analytics.trail_readiness import calculate_trail_race_readiness

    activities = [
        _run(1, distance=15_000.0, elevation_gain=500.0),
        _run(5, distance=15_000.0, elevation_gain=500.0),
        _run(10, distance=15_000.0, elevation_gain=500.0),
    ]
    result = calculate_trail_race_readiness(
        activities,
        race_distance_m=50_000.0,
        race_elevation_gain_m=2000.0,
        assessment_day=_ASSESSMENT_DAY,
        tz=_TZ,
    )
    assert result.confidence == "low"


def test_confidence_medium_6_to_11_runs() -> None:
    from pacebase.analytics.trail_readiness import calculate_trail_race_readiness

    activities = [_run(i, distance=15_000.0, elevation_gain=500.0) for i in range(1, 8)]
    result = calculate_trail_race_readiness(
        activities,
        race_distance_m=50_000.0,
        race_elevation_gain_m=2000.0,
        assessment_day=_ASSESSMENT_DAY,
        tz=_TZ,
    )
    assert result.confidence == "medium"


def test_confidence_high_12_or_more_runs() -> None:
    from pacebase.analytics.trail_readiness import calculate_trail_race_readiness

    activities = [_run(i, distance=15_000.0, elevation_gain=500.0) for i in range(1, 14)]
    result = calculate_trail_race_readiness(
        activities,
        race_distance_m=50_000.0,
        race_elevation_gain_m=2000.0,
        assessment_day=_ASSESSMENT_DAY,
        tz=_TZ,
    )
    assert result.confidence == "high"


# ---------------------------------------------------------------------------
# Result fields — approved names only
# ---------------------------------------------------------------------------


def test_result_has_required_fields() -> None:
    from pacebase.analytics.trail_readiness import calculate_trail_race_readiness

    activities = [_run(i, distance=15_000.0, elevation_gain=500.0) for i in (1, 5, 10)]
    result = calculate_trail_race_readiness(
        activities,
        race_distance_m=50_000.0,
        race_elevation_gain_m=2000.0,
        assessment_day=_ASSESSMENT_DAY,
        tz=_TZ,
    )
    required = {
        "schema_version",
        "method",
        "suitability",
        "confidence",
        "evidence_score",
        "probability_lower_percent",
        "probability_upper_percent",
        "max_single_run_distance_m",
        "max_single_run_elevation_gain_m",
        "distance_ratio",
        "elevation_ratio",
        "recent_distance_ratio",
        "limiter",
        "qualifying_run_count",
        "elevation_qualified_run_count",
        "training_context",
        "missing_data",
    }
    field_names = {f.name for f in dataclasses.fields(result)}
    assert required.issubset(field_names), f"missing fields: {required - field_names}"


# ---------------------------------------------------------------------------
# Training context — 7/28 day windows (LoadWindow fields)
# 7-day window: [assessment_day - 6, assessment_day]
# 28-day window: [assessment_day - 27, assessment_day]
# ---------------------------------------------------------------------------


def test_training_context_7_day_window() -> None:
    from pacebase.analytics.trail_readiness import calculate_training_context

    activities = [
        _run(1, distance=5000.0),
        _run(3, distance=7000.0),
        _run(10, distance=10_000.0),  # outside 7-day (day 10 > day 6)
    ]
    result = calculate_training_context(activities, assessment_day=_ASSESSMENT_DAY, tz=_TZ)
    assert result.days_7.run_distance_m == 12_000.0
    assert result.days_7.run_count == 2


def test_training_context_28_day_window() -> None:
    from pacebase.analytics.trail_readiness import calculate_training_context

    activities = [
        _run(1, distance=5000.0),
        _run(10, distance=7000.0),
        _run(27, distance=10_000.0),
        _run(28, distance=20_000.0),  # outside 28-day (day 28 > day 27)
    ]
    result = calculate_training_context(activities, assessment_day=_ASSESSMENT_DAY, tz=_TZ)
    assert result.days_28.run_distance_m == 22_000.0
    assert result.days_28.run_count == 3


def test_training_context_load_window_fields() -> None:
    """LoadWindow exposes days, run_count, run_distance_m, run_duration_s, run_elevation_gain_m."""
    from pacebase.analytics.trail_readiness import calculate_training_context

    activities = [_run(1, distance=5000.0, elevation_gain=100.0, duration=1800)]
    result = calculate_training_context(activities, assessment_day=_ASSESSMENT_DAY, tz=_TZ)
    lw = result.days_7
    assert lw.days == 7
    assert lw.run_count == 1
    assert lw.run_distance_m == 5000.0
    assert lw.run_duration_s == 1800
    assert lw.run_elevation_gain_m == 100.0


def test_training_context_7_day_includes_assessment_day_exact() -> None:
    from pacebase.analytics.trail_readiness import calculate_training_context

    on_day = _run(0, distance=5000.0)
    in_window = _run(3, distance=7000.0)
    result = calculate_training_context([on_day, in_window], assessment_day=_ASSESSMENT_DAY, tz=_TZ)
    assert result.days_7.run_count == 2


def test_training_context_7_day_includes_day_6_exact() -> None:
    from pacebase.analytics.trail_readiness import calculate_training_context

    boundary = _run(6, distance=5000.0)
    in_window = _run(3, distance=7000.0)
    result = calculate_training_context(
        [boundary, in_window], assessment_day=_ASSESSMENT_DAY, tz=_TZ
    )
    assert result.days_7.run_count == 2


def test_training_context_7_day_excludes_day_7() -> None:
    from pacebase.analytics.trail_readiness import calculate_training_context

    activities = [_run(7, distance=5000.0)]
    result = calculate_training_context(activities, assessment_day=_ASSESSMENT_DAY, tz=_TZ)
    assert result.days_7.run_count == 0


def test_training_context_28_day_includes_day_27_exact() -> None:
    from pacebase.analytics.trail_readiness import calculate_training_context

    boundary = _run(27, distance=5000.0)
    in_window = _run(10, distance=7000.0)
    result = calculate_training_context(
        [boundary, in_window], assessment_day=_ASSESSMENT_DAY, tz=_TZ
    )
    assert result.days_28.run_count == 2


def test_training_context_28_day_excludes_day_28() -> None:
    from pacebase.analytics.trail_readiness import calculate_training_context

    activities = [_run(28, distance=5000.0)]
    result = calculate_training_context(activities, assessment_day=_ASSESSMENT_DAY, tz=_TZ)
    assert result.days_28.run_count == 0


# ---------------------------------------------------------------------------
# Training context — nullable aggregation contract
# ---------------------------------------------------------------------------


def test_training_context_run_distance_none_when_no_run_provides() -> None:
    """Run distance aggregate is exactly None when no in-window run has distance."""
    from pacebase.analytics.trail_readiness import calculate_training_context

    activities = [_run(1, distance=None, elevation_gain=100.0)]
    result = calculate_training_context(activities, assessment_day=_ASSESSMENT_DAY, tz=_TZ)
    assert result.days_7.run_distance_m is None


def test_training_context_run_duration_none_when_omitted() -> None:
    """Run duration aggregate is exactly None when no in-window run has duration."""
    from pacebase.analytics.trail_readiness import calculate_training_context

    activities = [_run(1, distance=5000.0, omit_duration=True)]
    result = calculate_training_context(activities, assessment_day=_ASSESSMENT_DAY, tz=_TZ)
    assert result.days_7.run_duration_s is None


def test_training_context_run_elevation_none_when_no_run_provides() -> None:
    """Run elevation aggregate is exactly None when no in-window run has elevation."""
    from pacebase.analytics.trail_readiness import calculate_training_context

    activities = [_run(1, distance=5000.0, elevation_gain=None)]
    result = calculate_training_context(activities, assessment_day=_ASSESSMENT_DAY, tz=_TZ)
    assert result.days_7.run_elevation_gain_m is None


def test_training_context_missing_marker_distance() -> None:
    """Omitted in-window distance is recorded with specific marker."""
    from pacebase.analytics.trail_readiness import calculate_training_context

    activities = [_run(1, distance=None, elevation_gain=100.0)]
    result = calculate_training_context(activities, assessment_day=_ASSESSMENT_DAY, tz=_TZ)
    assert "distance" in result.missing_data


def test_training_context_missing_marker_duration() -> None:
    """Omitted in-window duration is recorded with specific marker."""
    from pacebase.analytics.trail_readiness import calculate_training_context

    activities = [_run(1, distance=5000.0, omit_duration=True)]
    result = calculate_training_context(activities, assessment_day=_ASSESSMENT_DAY, tz=_TZ)
    assert "duration" in result.missing_data


def test_training_context_missing_marker_elevation() -> None:
    """Omitted in-window elevation is recorded with specific marker."""
    from pacebase.analytics.trail_readiness import calculate_training_context

    activities = [_run(1, distance=5000.0, elevation_gain=None)]
    result = calculate_training_context(activities, assessment_day=_ASSESSMENT_DAY, tz=_TZ)
    assert "elevation_gain" in result.missing_data


def test_training_context_numeric_only_sum() -> None:
    """Only numeric values are summed; None values are skipped."""
    from pacebase.analytics.trail_readiness import calculate_training_context

    activities = [
        _run(1, distance=5000.0),
        _run(2, distance=None),  # skipped
        _run(3, distance=7000.0),
    ]
    result = calculate_training_context(activities, assessment_day=_ASSESSMENT_DAY, tz=_TZ)
    assert result.days_7.run_distance_m == 12_000.0


# ---------------------------------------------------------------------------
# Training context — non-run training load exact values
# ---------------------------------------------------------------------------


def test_training_context_non_run_load_exact_sum_and_count() -> None:
    """Non-run 28d training_load is exact numeric sum with exact sample count."""
    from pacebase.analytics.trail_readiness import calculate_training_context

    activities = [
        _run(1, activity_type="ride", distance=50_000.0, training_load=48.0),
        _run(5, activity_type="ride", distance=40_000.0, training_load=None),
    ]
    result = calculate_training_context(activities, assessment_day=_ASSESSMENT_DAY, tz=_TZ)
    assert result.non_run_training_load_28d == 48.0
    assert result.non_run_training_load_sample_count == 1


def test_training_context_non_run_load_null_when_no_values() -> None:
    """Non-run 28d training_load is exactly None when no numeric values exist."""
    from pacebase.analytics.trail_readiness import calculate_training_context

    activities = [
        _run(1, activity_type="ride", distance=50_000.0, training_load=None),
        _run(5, activity_type="ride", distance=40_000.0, training_load=None),
    ]
    result = calculate_training_context(activities, assessment_day=_ASSESSMENT_DAY, tz=_TZ)
    assert result.non_run_training_load_28d is None
    assert result.non_run_training_load_sample_count == 0


def test_training_context_latest_activity() -> None:
    from pacebase.analytics.trail_readiness import calculate_training_context

    activities = [
        _run(10, activity_type="ride"),
        _run(1, activity_type="run"),
    ]
    result = calculate_training_context(activities, assessment_day=_ASSESSMENT_DAY, tz=_TZ)
    assert result.latest_activity_date == _ASSESSMENT_DAY - timedelta(days=1)
    assert result.latest_activity_type == "run"


def test_training_context_has_required_fields() -> None:
    from pacebase.analytics.trail_readiness import calculate_training_context

    activities = [_run(1)]
    result = calculate_training_context(activities, assessment_day=_ASSESSMENT_DAY, tz=_TZ)
    required = {
        "schema_version",
        "method",
        "days_7",
        "days_28",
        "non_run_training_load_28d",
        "non_run_training_load_sample_count",
        "latest_activity_date",
        "latest_activity_type",
        "missing_data",
    }
    field_names = {f.name for f in dataclasses.fields(result)}
    assert required.issubset(field_names), f"missing fields: {required - field_names}"


# ---------------------------------------------------------------------------
# Session load context
# ---------------------------------------------------------------------------


def test_session_load_requires_at_least_one_dimension() -> None:
    from pacebase.analytics.trail_readiness import calculate_session_load_context

    with pytest.raises(ValueError):
        calculate_session_load_context(
            [],
            activity_type="run",
            distance_m=None,
            duration_s=None,
            elevation_gain_m=None,
            planned_week_run_distance_m=None,
            assessment_day=_ASSESSMENT_DAY,
            tz=_TZ,
        )


def test_session_load_validates_distance_non_negative() -> None:
    from pacebase.analytics.trail_readiness import calculate_session_load_context

    with pytest.raises(ValueError):
        calculate_session_load_context(
            [],
            activity_type="run",
            distance_m=-100.0,
            duration_s=3600,
            elevation_gain_m=None,
            planned_week_run_distance_m=None,
            assessment_day=_ASSESSMENT_DAY,
            tz=_TZ,
        )


def test_session_load_validates_elevation_non_negative() -> None:
    from pacebase.analytics.trail_readiness import calculate_session_load_context

    with pytest.raises(ValueError):
        calculate_session_load_context(
            [],
            activity_type="run",
            distance_m=10_000.0,
            duration_s=3600,
            elevation_gain_m=-50.0,
            planned_week_run_distance_m=None,
            assessment_day=_ASSESSMENT_DAY,
            tz=_TZ,
        )


def test_session_load_validates_week_distance_non_negative() -> None:
    from pacebase.analytics.trail_readiness import calculate_session_load_context

    with pytest.raises(ValueError):
        calculate_session_load_context(
            [],
            activity_type="run",
            distance_m=10_000.0,
            duration_s=3600,
            elevation_gain_m=None,
            planned_week_run_distance_m=-1000.0,
            assessment_day=_ASSESSMENT_DAY,
            tz=_TZ,
        )


def test_session_load_validates_duration_positive() -> None:
    from pacebase.analytics.trail_readiness import calculate_session_load_context

    with pytest.raises(ValueError):
        calculate_session_load_context(
            [],
            activity_type="run",
            distance_m=10_000.0,
            duration_s=0,
            elevation_gain_m=None,
            planned_week_run_distance_m=None,
            assessment_day=_ASSESSMENT_DAY,
            tz=_TZ,
        )


def test_session_load_projected_value_with_weekly_plan() -> None:
    """Projected value = proposed distance + planned_week_run_distance_m."""
    from pacebase.analytics.trail_readiness import calculate_session_load_context

    activities = [_run(1, distance=10_000.0)]
    result = calculate_session_load_context(
        activities,
        activity_type="run",
        distance_m=30_000.0,
        duration_s=10_800,
        elevation_gain_m=1500.0,
        planned_week_run_distance_m=60_000.0,
        assessment_day=_ASSESSMENT_DAY,
        tz=_TZ,
    )
    assert result.projected_week_run_distance_m == 90_000.0


def test_session_load_projected_value_null_without_weekly_plan() -> None:
    from pacebase.analytics.trail_readiness import calculate_session_load_context

    activities = [_run(1, distance=10_000.0)]
    result = calculate_session_load_context(
        activities,
        activity_type="run",
        distance_m=30_000.0,
        duration_s=10_800,
        elevation_gain_m=1500.0,
        planned_week_run_distance_m=None,
        assessment_day=_ASSESSMENT_DAY,
        tz=_TZ,
    )
    assert result.projected_week_run_distance_m is None


def test_session_load_proposed_fields() -> None:
    from pacebase.analytics.trail_readiness import calculate_session_load_context

    activities = [_run(1, distance=10_000.0)]
    result = calculate_session_load_context(
        activities,
        activity_type="run",
        distance_m=30_000.0,
        duration_s=10_800,
        elevation_gain_m=1500.0,
        planned_week_run_distance_m=None,
        assessment_day=_ASSESSMENT_DAY,
        tz=_TZ,
    )
    assert result.proposed_distance_m == 30_000.0
    assert result.proposed_duration_s == 10_800
    assert result.proposed_elevation_gain_m == 1500.0


def test_session_load_comparable_activities_newest_first_max_three() -> None:
    from pacebase.analytics.trail_readiness import calculate_session_load_context

    activities = [
        _run(1, distance=10_000.0),
        _run(5, distance=12_000.0),
        _run(10, distance=15_000.0),
        _run(20, distance=18_000.0),  # 4th — excluded
    ]
    result = calculate_session_load_context(
        activities,
        activity_type="run",
        distance_m=30_000.0,
        duration_s=10_800,
        elevation_gain_m=1500.0,
        planned_week_run_distance_m=None,
        assessment_day=_ASSESSMENT_DAY,
        tz=_TZ,
    )
    assert len(result.comparable_activities) == 3
    assert result.comparable_activities[0].date > result.comparable_activities[1].date
    assert result.comparable_activities[1].date > result.comparable_activities[2].date


def test_session_load_comparable_excludes_different_activity_type() -> None:
    """Different activity_type in-window is excluded from comparables."""
    from pacebase.analytics.trail_readiness import calculate_session_load_context

    activities = [
        _run(1, distance=10_000.0, activity_type="run"),
        _run(3, distance=50_000.0, activity_type="ride"),  # different type — excluded
        _run(5, distance=12_000.0, activity_type="run"),
    ]
    result = calculate_session_load_context(
        activities,
        activity_type="run",
        distance_m=30_000.0,
        duration_s=10_800,
        elevation_gain_m=1500.0,
        planned_week_run_distance_m=None,
        assessment_day=_ASSESSMENT_DAY,
        tz=_TZ,
    )
    assert len(result.comparable_activities) == 2
    for comp in result.comparable_activities:
        assert comp.distance_m in (10_000.0, 12_000.0)


def test_session_load_comparable_activities_expose_fields() -> None:
    from pacebase.analytics.trail_readiness import calculate_session_load_context

    activities = [_run(1, distance=10_000.0, elevation_gain=500.0, duration=3600)]
    result = calculate_session_load_context(
        activities,
        activity_type="run",
        distance_m=30_000.0,
        duration_s=10_800,
        elevation_gain_m=1500.0,
        planned_week_run_distance_m=None,
        assessment_day=_ASSESSMENT_DAY,
        tz=_TZ,
    )
    assert len(result.comparable_activities) == 1
    comp = result.comparable_activities[0]
    comp_fields = {f.name for f in dataclasses.fields(comp)}
    assert {"date", "distance_m", "duration_s", "elevation_gain_m"}.issubset(comp_fields)
    assert comp.distance_m == 10_000.0
    assert comp.duration_s == 3600
    assert comp.elevation_gain_m == 500.0


def test_session_load_has_required_fields() -> None:
    from pacebase.analytics.trail_readiness import calculate_session_load_context

    activities = [_run(1)]
    result = calculate_session_load_context(
        activities,
        activity_type="run",
        distance_m=30_000.0,
        duration_s=10_800,
        elevation_gain_m=1500.0,
        planned_week_run_distance_m=None,
        assessment_day=_ASSESSMENT_DAY,
        tz=_TZ,
    )
    required = {
        "schema_version",
        "method",
        "proposed_distance_m",
        "proposed_duration_s",
        "proposed_elevation_gain_m",
        "projected_week_run_distance_m",
        "training_context",
        "comparable_activities",
        "missing_data",
    }
    field_names = {f.name for f in dataclasses.fields(result)}
    assert required.issubset(field_names), f"missing fields: {required - field_names}"


# ---------------------------------------------------------------------------
# No prohibited fields — checked via dataclass field keys
# ---------------------------------------------------------------------------


_PROHIBITED = frozenset(
    {
        "recommendation",
        "advice",
        "diagnosis",
        "risk_score",
        "prescription",
        "plan",
    }
)


def test_session_load_no_prohibited_fields() -> None:
    from pacebase.analytics.trail_readiness import calculate_session_load_context

    activities = [_run(1, distance=10_000.0)]
    result = calculate_session_load_context(
        activities,
        activity_type="run",
        distance_m=30_000.0,
        duration_s=10_800,
        elevation_gain_m=1500.0,
        planned_week_run_distance_m=None,
        assessment_day=_ASSESSMENT_DAY,
        tz=_TZ,
    )
    field_names = {f.name for f in dataclasses.fields(result)}
    assert not field_names.intersection(_PROHIBITED)


def test_race_readiness_no_prohibited_fields() -> None:
    from pacebase.analytics.trail_readiness import calculate_trail_race_readiness

    activities = [_run(i, distance=15_000.0, elevation_gain=500.0) for i in (1, 5, 10)]
    result = calculate_trail_race_readiness(
        activities,
        race_distance_m=50_000.0,
        race_elevation_gain_m=2000.0,
        assessment_day=_ASSESSMENT_DAY,
        tz=_TZ,
    )
    field_names = {f.name for f in dataclasses.fields(result)}
    assert not field_names.intersection(_PROHIBITED)


def test_training_context_no_prohibited_fields() -> None:
    from pacebase.analytics.trail_readiness import calculate_training_context

    activities = [_run(1)]
    result = calculate_training_context(activities, assessment_day=_ASSESSMENT_DAY, tz=_TZ)
    field_names = {f.name for f in dataclasses.fields(result)}
    assert not field_names.intersection(_PROHIBITED)


# ---------------------------------------------------------------------------
# Trailrun counts as running
# ---------------------------------------------------------------------------


def test_training_context_counts_trailrun_as_run() -> None:
    """Trailrun activities contribute to the running windows like 'run'."""
    from pacebase.analytics.trail_readiness import calculate_training_context

    activities = [
        _run(1, activity_type="trailrun", distance=8000.0),
        _run(3, activity_type="run", distance=5000.0),
    ]
    result = calculate_training_context(activities, assessment_day=_ASSESSMENT_DAY, tz=_TZ)
    assert result.days_7.run_count == 2
    assert result.days_7.run_distance_m == 13000.0


def test_trail_race_readiness_qualifying_includes_trailrun() -> None:
    """Trailrun activities qualify as runs for race evidence."""
    from pacebase.analytics.trail_readiness import calculate_trail_race_readiness

    activities = [
        _run(1, activity_type="trailrun", distance=20_000.0, elevation_gain=800.0),
        _run(5, distance=20_000.0, elevation_gain=800.0),
        _run(10, distance=20_000.0, elevation_gain=800.0),
    ]
    result = calculate_trail_race_readiness(
        activities,
        race_distance_m=50_000.0,
        race_elevation_gain_m=2000.0,
        assessment_day=_ASSESSMENT_DAY,
        tz=_TZ,
    )
    assert result.qualifying_run_count == 3


def test_trail_race_readiness_max_distance_uses_trailrun() -> None:
    """Race qualifying maximum distance must include trailrun runs."""
    from pacebase.analytics.trail_readiness import calculate_trail_race_readiness

    activities = [
        _run(1, activity_type="trailrun", distance=30_000.0, elevation_gain=1000.0),
        _run(5, distance=20_000.0, elevation_gain=800.0),
        _run(10, distance=15_000.0, elevation_gain=500.0),
    ]
    result = calculate_trail_race_readiness(
        activities,
        race_distance_m=50_000.0,
        race_elevation_gain_m=2000.0,
        assessment_day=_ASSESSMENT_DAY,
        tz=_TZ,
    )
    assert result.max_single_run_distance_m == 30_000.0


def test_session_load_trailrun_gets_weekly_run_projection() -> None:
    """Proposed trailrun session gets the weekly running projection."""
    from pacebase.analytics.trail_readiness import calculate_session_load_context

    activities = [_run(1, activity_type="trailrun", distance=10_000.0)]
    result = calculate_session_load_context(
        activities,
        activity_type="trailrun",
        distance_m=30_000.0,
        duration_s=10_800,
        elevation_gain_m=1500.0,
        planned_week_run_distance_m=60_000.0,
        assessment_day=_ASSESSMENT_DAY,
        tz=_TZ,
    )
    assert result.projected_week_run_distance_m == 90_000.0


def test_session_load_trailrun_comparables_exclude_road_runs() -> None:
    """Comparable selection stays exact raw type: trailrun comparables exclude road runs."""
    from pacebase.analytics.trail_readiness import calculate_session_load_context

    activities = [
        _run(1, activity_type="trailrun", distance=10_000.0),
        _run(3, activity_type="run", distance=12_000.0),  # road run — excluded
        _run(5, activity_type="trailrun", distance=15_000.0),
    ]
    result = calculate_session_load_context(
        activities,
        activity_type="trailrun",
        distance_m=30_000.0,
        duration_s=10_800,
        elevation_gain_m=1500.0,
        planned_week_run_distance_m=None,
        assessment_day=_ASSESSMENT_DAY,
        tz=_TZ,
    )
    assert len(result.comparable_activities) == 2
    for comp in result.comparable_activities:
        assert comp.distance_m in (10_000.0, 15_000.0)
