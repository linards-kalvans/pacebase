"""Pace/HR efficiency analytics — least-squares slope over qualifying runs."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

METHOD = "least_squares_pace_vs_hr_qualifying_runs"
MINIMUM_QUALIFYING_RUNS = 3


@dataclass(frozen=True, kw_only=True)
class EfficiencyResult:
    """Linear pace-vs-HR slope across qualifying runs.

    ``slope`` is the least-squares slope of pace (seconds per km) on
    HR (bpm) over runs with positive pace and positive HR. ``intercept``
    is the corresponding y-intercept (in pace units). No diagnosis,
    risk score, recommendation, or prescription fields.

    This pooled relationship is not a fitness trend: runs can differ in
    terrain, intensity, duration, and workout type. With constant HR the
    legacy calculation returns a zero slope, although the slope is not
    identifiable from those data.
    """

    schema_version: str = "1.0"
    method: str = METHOD
    insufficient_data: bool = True
    qualifying_runs: int = 0
    slope: float | None = None
    intercept: float | None = None


def _qualifying(activities: list[dict[str, Any]]) -> list[tuple[float, float]]:
    pairs: list[tuple[float, float]] = []
    for activity in activities:
        if activity.get("activity_type") != "run":
            continue
        pace = activity.get("average_pace")
        hr = activity.get("average_hr")
        if not isinstance(pace, (int, float)) or not isinstance(hr, (int, float)):
            continue
        if pace <= 0 or hr <= 0:
            continue
        pairs.append((float(hr), float(pace)))
    return pairs


def calculate_efficiency(activities: list[dict[str, Any]]) -> EfficiencyResult:
    """Compute pace/HR efficiency slope over qualifying runs."""
    pairs = _qualifying(activities)
    n = len(pairs)
    if n < MINIMUM_QUALIFYING_RUNS:
        return EfficiencyResult(
            insufficient_data=True,
            qualifying_runs=n,
            slope=None,
            intercept=None,
        )

    xs = [p[0] for p in pairs]
    ys = [p[1] for p in pairs]
    mean_x = sum(xs) / n
    mean_y = sum(ys) / n
    num = sum((xs[i] - mean_x) * (ys[i] - mean_y) for i in range(n))
    den = sum((xs[i] - mean_x) ** 2 for i in range(n))
    if den == 0:
        slope = 0.0
        intercept = mean_y
    else:
        slope = num / den
        intercept = mean_y - slope * mean_x

    return EfficiencyResult(
        insufficient_data=False,
        qualifying_runs=n,
        slope=slope,
        intercept=intercept,
    )
