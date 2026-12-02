"""Unit tests for training volume analytics — category-aggregate windows.

Covers:
- 7-day and 28-day windows expose ``all_activity_count``,
  ``all_training_load``, ``all_training_load_sample_count``, and
  ``by_category`` with all six categories
- Per-category ``activity_count`` and nullable ``distance_m`` /
  ``duration_s`` / ``elevation_gain_m`` / ``training_load`` plus
  ``training_load_sample_count``
- No mixed root aggregate distance/duration/count fields
- Athlete-local date window boundaries (preserved)
- Empty window → zero counts, null metrics
- Null metrics stay None; training_load sums non-null values only
- Naive timestamps rejected (preserved)
"""

import dataclasses
from datetime import UTC, date, datetime, timedelta

import pytest

from pacebase.analytics.volume import calculate_volume  # type: ignore[import-untyped]

CATEGORIES = frozenset({"running", "cycling", "swimming", "strength", "walking_hiking", "other"})

_REFERENCE_DT = datetime(2026, 8, 11, 8, 0, 0, tzinfo=UTC)


def _a_days_ago(days: int, **kwargs: object) -> dict[str, object]:
    """Return an activity dict N days before 2026-08-11."""
    defaults: dict[str, object] = {
        "start_time": _REFERENCE_DT - timedelta(days=days),
        "activity_type": "run",
        "duration": 3600,
        "distance": 10000.0,
        "elevation_gain": 50.0,
        "training_load": 40.0,
    }
    defaults.update(kwargs)
    return defaults


# ---------------------------------------------------------------------------
# Window aggregate shape — category windows, no mixed root fields
# ---------------------------------------------------------------------------


def test_window_exposes_category_aggregate_fields() -> None:
    """Window root exposes category fields and drops mixed distance/duration/count."""
    result = calculate_volume([_a_days_ago(1)], end_day=date(2026, 8, 11), tz=UTC)
    names = {f.name for f in dataclasses.fields(result.days_7)}
    required = {
        "all_activity_count",
        "all_training_load",
        "all_training_load_sample_count",
        "by_category",
    }
    assert required <= names, f"missing fields: {required - names}"
    assert names.isdisjoint({"count", "distance_m", "duration_s"}), (
        f"mixed aggregate fields must not exist: {names}"
    )


def test_by_category_has_all_six_categories() -> None:
    """``by_category`` is populated for every category in both windows."""
    result = calculate_volume([_a_days_ago(1)], end_day=date(2026, 8, 11), tz=UTC)
    assert set(result.days_7.by_category.keys()) == CATEGORIES
    assert set(result.days_28.by_category.keys()) == CATEGORIES


def test_all_activity_count_counts_every_in_window_activity() -> None:
    """``all_activity_count`` counts every activity regardless of category."""
    activities = [
        _a_days_ago(1, activity_type="run"),
        _a_days_ago(2, activity_type="ride"),
        _a_days_ago(3, activity_type="swim"),
        _a_days_ago(10),  # outside 7-day window
    ]
    result = calculate_volume(activities, end_day=date(2026, 8, 11), tz=UTC)
    assert result.days_7.all_activity_count == 3


# ---------------------------------------------------------------------------
# Per-category counts and metrics
# ---------------------------------------------------------------------------


def test_category_activity_count_and_distance() -> None:
    """Each category counts its own activities and sums its own distance."""
    activities = [
        _a_days_ago(1, activity_type="run", distance=5000.0),
        _a_days_ago(2, activity_type="run", distance=10000.0),
        _a_days_ago(3, activity_type="ride", distance=40000.0),
    ]
    result = calculate_volume(activities, end_day=date(2026, 8, 11), tz=UTC)
    running = result.days_7.by_category["running"]
    cycling = result.days_7.by_category["cycling"]
    assert running.activity_count == 2
    assert running.distance_m == 15000.0
    assert cycling.activity_count == 1
    assert cycling.distance_m == 40000.0


def test_category_duration_and_elevation_sums() -> None:
    """Per-category duration and elevation sum over non-null values."""
    activities = [
        _a_days_ago(1, activity_type="run", duration=1800, elevation_gain=100.0),
        _a_days_ago(2, activity_type="run", duration=3600, elevation_gain=200.0),
    ]
    result = calculate_volume(activities, end_day=date(2026, 8, 11), tz=UTC)
    running = result.days_7.by_category["running"]
    assert running.duration_s == 5400
    assert running.elevation_gain_m == 300.0


def test_trailrun_aggregates_into_running_category() -> None:
    """Raw 'trailrun' aggregates into the running category, not 'other'."""
    activities = [
        _a_days_ago(1, activity_type="trailrun", distance=8000.0),
        _a_days_ago(2, activity_type="run", distance=5000.0),
    ]
    result = calculate_volume(activities, end_day=date(2026, 8, 11), tz=UTC)
    running = result.days_7.by_category["running"]
    assert running.activity_count == 2
    assert running.distance_m == 13000.0
    assert result.days_7.by_category["other"].activity_count == 0


def test_category_distance_null_when_no_value() -> None:
    """Category distance is exactly None when no in-window activity supplies it."""
    activities = [_a_days_ago(1, activity_type="run", distance=None)]
    result = calculate_volume(activities, end_day=date(2026, 8, 11), tz=UTC)
    assert result.days_7.by_category["running"].distance_m is None


def test_empty_category_has_null_metrics_and_zero_count() -> None:
    """An untouched category reports zero count and null metrics."""
    result = calculate_volume(
        [_a_days_ago(1, activity_type="run")], end_day=date(2026, 8, 11), tz=UTC
    )
    other = result.days_7.by_category["other"]
    assert other.activity_count == 0
    assert other.distance_m is None
    assert other.duration_s is None
    assert other.elevation_gain_m is None
    assert other.training_load is None
    assert other.training_load_sample_count == 0


# ---------------------------------------------------------------------------
# Training load — sums non-null values, counts samples
# ---------------------------------------------------------------------------


def test_category_training_load_sums_non_null_and_counts_samples() -> None:
    """Category training_load sums non-null values and counts only them."""
    activities = [
        _a_days_ago(1, activity_type="run", training_load=30.0),
        _a_days_ago(2, activity_type="run", training_load=None),
        _a_days_ago(3, activity_type="run", training_load=20.0),
    ]
    result = calculate_volume(activities, end_day=date(2026, 8, 11), tz=UTC)
    running = result.days_7.by_category["running"]
    assert running.training_load == 50.0
    assert running.training_load_sample_count == 2


def test_all_training_load_sums_across_categories() -> None:
    """Window ``all_training_load`` sums every category, counting non-null only."""
    activities = [
        _a_days_ago(1, activity_type="run", training_load=30.0),
        _a_days_ago(2, activity_type="ride", training_load=40.0),
        _a_days_ago(3, activity_type="swim", training_load=None),
    ]
    result = calculate_volume(activities, end_day=date(2026, 8, 11), tz=UTC)
    assert result.days_7.all_training_load == 70.0
    assert result.days_7.all_training_load_sample_count == 2


def test_empty_window_returns_null_load_and_zero_counts() -> None:
    """Empty windows report zero counts and null training load."""
    result = calculate_volume([], end_day=date(2026, 8, 11), tz=UTC)
    assert result.days_7.all_activity_count == 0
    assert result.days_7.all_training_load is None
    assert result.days_7.all_training_load_sample_count == 0
    assert result.days_28.all_activity_count == 0


# ---------------------------------------------------------------------------
# 28-day window
# ---------------------------------------------------------------------------


def test_28_day_window_category_aggregate() -> None:
    """28-day window aggregates activities up to 27 days back by category."""
    activities = [
        _a_days_ago(1, activity_type="run", distance=10000.0),
        _a_days_ago(20, activity_type="run", distance=6000.0),
        _a_days_ago(30, activity_type="run", distance=26000.0),  # outside 28-day
    ]
    result = calculate_volume(activities, end_day=date(2026, 8, 11), tz=UTC)
    running = result.days_28.by_category["running"]
    assert running.activity_count == 2
    assert running.distance_m == 16000.0


# ---------------------------------------------------------------------------
# Boundary and naive timestamp (preserved)
# ---------------------------------------------------------------------------


def test_7_day_window_excludes_day_7_boundary() -> None:
    """Activity exactly at end_day minus 7 days is outside the 7-day window."""
    result = calculate_volume([_a_days_ago(7)], end_day=date(2026, 8, 11), tz=UTC)
    assert result.days_7.all_activity_count == 0


def test_volume_rejects_naive_activity_timestamps() -> None:
    """Naive (tz-unaware) datetime start_time must raise ValueError.

    Approved behavior: reject naive timestamps with a clear error rather
    than silently assuming UTC. Timezone-aware timestamps preserve instant
    semantics.
    """
    naive_activity = {
        "start_time": datetime(2026, 8, 11, 8, 0, 0),
        "activity_type": "run",
        "distance": 10000.0,
        "duration": 3600,
    }
    with pytest.raises(ValueError, match=r"(naive|tzinfo|timezone|time zone)"):
        calculate_volume([naive_activity], end_day=date(2026, 8, 11), tz=UTC)


def test_volume_result_has_method_field() -> None:
    """VolumeResult must expose the calculation method."""
    result = calculate_volume([_a_days_ago(1)], end_day=date(2026, 8, 11), tz=UTC)
    assert result.method is not None
