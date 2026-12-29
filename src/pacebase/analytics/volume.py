"""Training volume analytics — 7-day and 28-day category-aggregate windows."""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, tzinfo
from typing import Any

from pacebase.domain.activity_categories import (
    CATEGORY_ORDER,
    ActivityCategory,
    category_for_activity_type,
)
from pacebase.domain.entities import Activity, DailyWellness


@dataclass(frozen=True, kw_only=True)
class CategoryWindowTotals:
    """Per-category aggregate metrics for one trailing window.

    Numeric metrics sum over non-null provider values only. When no
    in-window activity of this category supplies a value, the aggregate
    is exactly ``None`` — never defaulted to zero. ``training_load``
    always reports a sample count alongside the optional sum so callers
    can distinguish "no runs" from "zero load".
    """

    activity_count: int = 0
    distance_m: float | None = None
    duration_s: int | None = None
    elevation_gain_m: float | None = None
    training_load: float | None = None
    training_load_sample_count: int = 0


@dataclass(frozen=True, kw_only=True)
class WindowAggregate:
    """Aggregated totals for one trailing window, by category.

    ``all_activity_count`` counts every in-window activity regardless
    of category. ``all_training_load`` and ``all_training_load_sample_count``
    sum across every category (so a ride contributes alongside a run).
    ``by_category`` always carries exactly the six approved categories,
    even those with no in-window activities (empty entries report zero
    count and ``None`` metrics).
    """

    all_activity_count: int = 0
    all_training_load: float | None = None
    all_training_load_sample_count: int = 0
    by_category: dict[ActivityCategory, CategoryWindowTotals] = field(default_factory=dict)


@dataclass(frozen=True, kw_only=True)
class VolumeResult:
    """Aggregated training volume over 7-day and 28-day windows."""

    schema_version: str = "1.0"
    days_7: WindowAggregate
    days_28: WindowAggregate
    method: str = "category_aggregate_distance_duration_elevation_load"


def _empty_category_totals() -> dict[ActivityCategory, CategoryWindowTotals]:
    """Return a fresh mapping with one zero-entry per approved category."""
    return {cat: CategoryWindowTotals() for cat in CATEGORY_ORDER}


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


def _coerce_numeric(value: Any) -> float | None:
    """Return ``float(value)`` for numeric inputs, ``None`` otherwise.

    Booleans are treated as non-numeric to avoid conflating ``True``
    with the value 1.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _coerce_int(value: Any) -> int | None:
    """Return ``int(value)`` for numeric inputs, ``None`` otherwise."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value)


def _apply_numeric(
    value: Any, current_sum: float | None, current_seen: bool
) -> tuple[float | None, bool]:
    """Fold ``value`` into ``current_sum`` when numeric; return new state."""
    coerced = _coerce_numeric(value)
    if coerced is None:
        return current_sum, current_seen
    return (current_sum if current_sum is not None else 0.0) + coerced, True


def _aggregate(
    activities: list[dict[str, Any]],
    end_day: date,
    tz: tzinfo | None,
    window_days: int,
) -> WindowAggregate:
    by_category: dict[ActivityCategory, CategoryWindowTotals] = _empty_category_totals()

    # Track per-category numeric aggregation state without mutating the
    # zero-entries above.
    state: dict[ActivityCategory, dict[str, Any]] = {
        cat: {
            "distance_m": (None, False),
            "duration_s": (None, False),
            "elevation_gain_m": (None, False),
            "training_load": (None, False),
            "training_load_count": 0,
            "count": 0,
        }
        for cat in CATEGORY_ORDER
    }

    all_count = 0
    all_load_sum: float | None = None
    all_load_count = 0

    for activity in activities:
        start_time = _require_aware(activity["start_time"])
        local_date = _to_athlete_local(start_time, tz)
        if not _within_window(local_date, end_day, window_days):
            continue
        all_count += 1
        category = category_for_activity_type(activity.get("activity_type"))
        slot = state[category]
        slot["count"] += 1

        d_sum, d_seen = _apply_numeric(activity.get("distance"), *slot["distance_m"])
        slot["distance_m"] = (d_sum, d_seen)

        int_dur = _coerce_int(activity.get("duration"))
        if int_dur is not None:
            current_dur, _ = slot["duration_s"]
            new_dur = (current_dur if current_dur is not None else 0) + int_dur
            slot["duration_s"] = (new_dur, True)

        e_sum, e_seen = _apply_numeric(activity.get("elevation_gain"), *slot["elevation_gain_m"])
        slot["elevation_gain_m"] = (e_sum, e_seen)

        tl_val = _coerce_numeric(activity.get("training_load"))
        if tl_val is not None:
            slot["training_load"] = (
                (slot["training_load"][0] if slot["training_load"][0] is not None else 0.0)
                + tl_val,
                True,
            )
            slot["training_load_count"] += 1
            all_load_sum = (all_load_sum if all_load_sum is not None else 0.0) + tl_val
            all_load_count += 1

    # Materialise per-category results.
    for cat, slot in state.items():
        d_sum, d_seen = slot["distance_m"]
        dur_state = slot["duration_s"]
        dur_sum, dur_seen = dur_state
        e_sum, e_seen = slot["elevation_gain_m"]
        tl_sum, tl_seen = slot["training_load"]
        by_category[cat] = CategoryWindowTotals(
            activity_count=slot["count"],
            distance_m=d_sum if d_seen else None,
            duration_s=dur_sum if dur_seen else None,
            elevation_gain_m=e_sum if e_seen else None,
            training_load=tl_sum if tl_seen else None,
            training_load_sample_count=slot["training_load_count"],
        )

    return WindowAggregate(
        all_activity_count=all_count,
        all_training_load=all_load_sum,
        all_training_load_sample_count=all_load_count,
        by_category=by_category,
    )


def calculate_volume(
    activities: list[dict[str, Any]],
    *,
    end_day: date,
    tz: tzinfo | None = None,
) -> VolumeResult:
    """Build category-aggregate windows for the trailing 7-day and 28-day ranges."""
    days_7 = _aggregate(activities, end_day, tz, 7)
    days_28 = _aggregate(activities, end_day, tz, 28)
    return VolumeResult(days_7=days_7, days_28=days_28)


def calculate_garmin_summary(
    activities: Sequence[Activity],
    wellness: Sequence[DailyWellness],
    *,
    end_day: date,
    tz: tzinfo | None = None,
) -> dict[str, dict[str, dict[str, float | int | None]]]:
    """Summarize reported activity effects and daily minutes with coverage."""

    def finite(value: Any) -> float | None:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        number = float(value)
        return number if math.isfinite(number) else None

    result = {}
    for days in (7, 28):
        window: dict[str, dict[str, float | int | None]] = {}
        for key in (
            "aerobic_training_effect",
            "anaerobic_training_effect",
            "activity_calories",
            "activity_steps",
            "moving_duration_s",
            "elapsed_duration_s",
            "elevation_loss_m",
            "avg_stride_length_cm",
            "activity_vo2max",
            "max_speed_mps",
            "lap_count",
            "hr_zone_1_seconds",
            "hr_zone_2_seconds",
            "hr_zone_3_seconds",
            "hr_zone_4_seconds",
            "hr_zone_5_seconds",
        ):
            values = []
            for activity in activities:
                start = activity.start_time
                if start is None or not _within_window(
                    _to_athlete_local(_require_aware(start), tz), end_day, days
                ):
                    continue
                value = finite(activity.metrics.get(key))
                if value is not None:
                    values.append(value)
            window[key] = {
                "mean": sum(values) / len(values) if values else None,
                "sample_count": len(values),
            }
            if key in {
                "activity_calories",
                "activity_steps",
                "moving_duration_s",
                "elapsed_duration_s",
                "elevation_loss_m",
                "lap_count",
            } or key.startswith("hr_zone_"):
                window[key]["total"] = sum(values) if values else None
        for key in (
            "daily_moderate_intensity_minutes",
            "daily_vigorous_intensity_minutes",
            "daily_active_calories",
            "daily_resting_calories",
            "daily_floors_ascended",
            "daily_floors_descended",
            "hydration_consumed_ml",
            "hydration_goal_ml",
            "stress_rest_ms",
            "stress_low_ms",
            "stress_medium_ms",
            "stress_high_ms",
            "nap_seconds",
        ):
            values = []
            for day in wellness:
                observed = day.date
                if observed is None or not _within_window(observed, end_day, days):
                    continue
                value = finite(day.metrics.get(key))
                if value is not None:
                    values.append(value)
            window[key] = {
                "total": sum(values) if values else None,
                "observed_days": len(values),
                "daily_average": sum(values) / len(values) if values else None,
            }
        result[f"days_{days}"] = window
    return result
