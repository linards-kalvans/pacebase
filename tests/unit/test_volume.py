"""Unit tests for training volume analytics (Task 6).

Covers:
- 7-day and 28-day count, distance, duration
- Athlete-local date window boundaries
- Empty window → zero values
- Activities exactly at window boundaries
"""

from datetime import UTC, date, datetime, timedelta

import pytest

from pacebase.analytics.volume import calculate_volume  # type: ignore[import-untyped]

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_REFERENCE_DT = datetime(2026, 8, 11, 8, 0, 0, tzinfo=UTC)


def _a_days_ago(days: int, **kwargs: object) -> dict[str, object]:
    """Return activity dict N days before 2026-08-11."""
    defaults: dict[str, object] = {
        "start_time": _REFERENCE_DT - timedelta(days=days),
        "duration": 3600,
        "distance": 10000.0,
    }
    defaults.update(kwargs)
    return defaults


# ---------------------------------------------------------------------------
# 7-day window
# ---------------------------------------------------------------------------


def test_volume_7_day_window_counts_activities() -> None:
    """Activities in the preceding 7 calendar days are counted."""
    activities = [
        _a_days_ago(1),
        _a_days_ago(3),
        _a_days_ago(5),  # within 7-day window
        _a_days_ago(10),  # outside 7-day window
    ]
    result = calculate_volume(activities, end_day=date(2026, 8, 11), tz=UTC)
    assert result.days_7.count == 3


def test_volume_7_day_window_sums_distance_and_duration() -> None:
    """7-day window sums distance and duration."""
    activities = [
        _a_days_ago(1, distance=5000.0, duration=1800),
        _a_days_ago(2, distance=10000.0, duration=3600),
    ]
    result = calculate_volume(activities, end_day=date(2026, 8, 11), tz=UTC)
    assert result.days_7.count == 2
    assert result.days_7.distance_m == 15000.0
    assert result.days_7.duration_s == 5400


def test_volume_7_day_window_excludes_boundary() -> None:
    """Activity exactly at end_day minus 7 days is outside 7-day window."""
    activities = [
        _a_days_ago(7),  # exactly 7 days ago — outside
    ]
    result = calculate_volume(activities, end_day=date(2026, 8, 11), tz=UTC)
    assert result.days_7.count == 0


# ---------------------------------------------------------------------------
# 28-day window
# ---------------------------------------------------------------------------


def test_volume_28_day_window_counts_activities() -> None:
    """Activities in preceding 28 calendar days are counted."""
    activities = [
        _a_days_ago(1),
        _a_days_ago(14),
        _a_days_ago(27),
        _a_days_ago(30),  # outside 28-day
    ]
    result = calculate_volume(activities, end_day=date(2026, 8, 11), tz=UTC)
    assert result.days_28.count == 3


def test_volume_28_day_sums() -> None:
    """28-day window sums count, distance, duration."""
    activities = [
        _a_days_ago(1, distance=10000.0, duration=3600),
        _a_days_ago(5, distance=6000.0, duration=2400),
        _a_days_ago(20, distance=26000.0, duration=6600),
    ]
    result = calculate_volume(activities, end_day=date(2026, 8, 11), tz=UTC)
    assert result.days_28.count == 3
    assert result.days_28.distance_m == 42000.0
    assert result.days_28.duration_s == 12600


# ---------------------------------------------------------------------------
# Empty data
# ---------------------------------------------------------------------------


def test_volume_empty_activities_returns_zeros() -> None:
    """No activities means all metrics are zero."""
    result = calculate_volume([], end_day=date(2026, 8, 11), tz=UTC)
    assert result.days_7.count == 0
    assert result.days_7.distance_m == 0
    assert result.days_7.duration_s == 0
    assert result.days_28.count == 0
    assert result.days_28.distance_m == 0
    assert result.days_28.duration_s == 0


# ---------------------------------------------------------------------------
# Null distance/duration handling
# ---------------------------------------------------------------------------


def test_volume_skips_none_distance_and_duration() -> None:
    """Activities with None distance/duration contribute to count only."""
    activities = [
        _a_days_ago(1, distance=None, duration=None),
        _a_days_ago(2, distance=5000.0, duration=1800),
    ]
    result = calculate_volume(activities, end_day=date(2026, 8, 11), tz=UTC)
    assert result.days_7.count == 2
    assert result.days_7.distance_m == 5000.0
    assert result.days_7.duration_s == 1800


# ---------------------------------------------------------------------------
# VolumeResult structure
# ---------------------------------------------------------------------------


def test_volume_result_has_method_field() -> None:
    """VolumeResult must expose the calculation method."""
    activities = [_a_days_ago(1)]
    result = calculate_volume(activities, end_day=date(2026, 8, 11), tz=UTC)
    assert result.method is not None


# ---------------------------------------------------------------------------
# Naive timestamp rejection
# ---------------------------------------------------------------------------


def test_volume_rejects_naive_activity_timestamps() -> None:
    """Naive (tz-unaware) datetime start_time must raise ValueError.

    Approved behavior: reject naive timestamps with a clear error
    rather than silently assuming UTC via replace(tzinfo=...).
    Timezone-aware timestamps preserve instant semantics.
    """
    naive_activity = {
        "start_time": datetime(2026, 8, 11, 8, 0, 0),
        "distance": 10000.0,
        "duration": 3600,
    }
    with pytest.raises(ValueError, match=r"(naive|tzinfo|timezone|time zone)"):
        calculate_volume([naive_activity], end_day=date(2026, 8, 11), tz=UTC)
