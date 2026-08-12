"""Training volume analytics — 7-day and 28-day totals."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, tzinfo
from typing import Any


@dataclass(frozen=True, kw_only=True)
class WindowTotals:
    """Aggregated totals for one trailing window."""

    count: int = 0
    distance_m: float = 0.0
    duration_s: int = 0


@dataclass(frozen=True, kw_only=True)
class VolumeResult:
    """Aggregated training volume over 7-day and 28-day windows."""

    schema_version: str = "1.0"
    days_7: WindowTotals
    days_28: WindowTotals
    method: str = "sum_distance_count_duration_athlete_local"


def _require_aware(start_time: Any) -> datetime:
    """Validate ``start_time`` carries a tzinfo; raise ValueError otherwise.

    Naive datetimes are rejected rather than silently relabelled with
    ``replace(tzinfo=...)`` because the relabelling would corrupt
    downstream instant comparisons.
    """
    if not isinstance(start_time, datetime):
        raise TypeError(f"activity start_time must be a datetime, got {type(start_time).__name__}")
    if start_time.tzinfo is None:
        raise ValueError("activity start_time is naive (no tzinfo); tz-aware datetime required")
    return start_time


def _to_athlete_local(start_time: datetime, tz: tzinfo | None) -> date:
    """Return the athlete-local calendar date for ``start_time``."""
    if tz is None:
        return start_time.date()
    return start_time.astimezone(tz).date()


def _within_window(local_date: date, end_day: date, days: int) -> bool:
    """Inclusive of ``end_day``, exclusive of ``end_day - days``."""
    cutoff = end_day - timedelta(days=days)
    return cutoff < local_date <= end_day


def _aggregate(
    activities: list[dict[str, Any]],
    end_day: date,
    tz: tzinfo | None,
    window_days: int,
) -> WindowTotals:
    count = 0
    distance = 0.0
    duration = 0
    for activity in activities:
        start_time = _require_aware(activity["start_time"])
        local_date = _to_athlete_local(start_time, tz)
        if not _within_window(local_date, end_day, window_days):
            continue
        count += 1
        d = activity.get("distance")
        if isinstance(d, (int, float)):
            distance += float(d)
        dur = activity.get("duration")
        if isinstance(dur, (int, float)):
            duration += int(dur)
    return WindowTotals(count=count, distance_m=distance, duration_s=duration)


def calculate_volume(
    activities: list[dict[str, Any]],
    *,
    end_day: date,
    tz: tzinfo | None = None,
) -> VolumeResult:
    """Sum count, distance, duration for the 7-day and 28-day windows."""
    days_7 = _aggregate(activities, end_day, tz, 7)
    days_28 = _aggregate(activities, end_day, tz, 28)
    return VolumeResult(days_7=days_7, days_28=days_28)
