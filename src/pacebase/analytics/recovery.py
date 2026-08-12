"""Recovery analytics — 28-day baselines and deviations for HRV, RHR, sleep."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

METHOD = "mean_non_null_28d"
MINIMUM_SAMPLE_COUNT = 14
WINDOW_DAYS = 28


@dataclass(frozen=True, kw_only=True)
class RecoveryResult:
    """Recovery measurements, baselines, deviations, method, missingness.

    No diagnosis, risk score, recommendation, or prescription fields.
    """

    schema_version: str = "1.0"
    method: str = METHOD
    insufficient_data: bool = True
    sample_count: int = 0
    hrv_latest: float | None = None
    hrv_baseline_mean: float | None = None
    hrv_deviation: float | None = None
    hrv_sample_count: int = 0
    resting_hr_latest: float | None = None
    resting_hr_baseline_mean: float | None = None
    resting_hr_deviation: float | None = None
    resting_hr_sample_count: int = 0
    sleep_latest: float | None = None
    sleep_baseline_mean: float | None = None
    sleep_deviation: float | None = None
    sleep_sample_count: int = 0


def _stats(
    values: list[float | int | None],
) -> tuple[float | None, int]:
    """Return ``(mean, sample_count)`` for non-null values."""
    samples = [v for v in values if v is not None]
    if not samples:
        return None, 0
    return sum(samples) / len(samples), len(samples)


def _latest(
    wellness: list[dict[str, Any]],
    field_name: str,
    cutoff: date,
) -> float | None:
    """Return the most recent non-null value on or after ``cutoff``."""
    for record in wellness:
        record_date = record.get("date")
        if not isinstance(record_date, date):
            continue
        if record_date < cutoff:
            continue
        value = record.get(field_name)
        if value is not None:
            return float(value)
    return None


def _window_values(
    wellness: list[dict[str, Any]],
    field_name: str,
    today: date,
    *,
    exclude_latest: bool = False,
) -> list[float | int | None]:
    """Return non-null values for the window.

    ``exclude_latest`` skips the most recent record so the baseline
    does not include the current measurement against which the
    deviation is computed.
    """
    cutoff = today - timedelta(days=WINDOW_DAYS - 1)
    in_window = [
        w for w in wellness if isinstance(w.get("date"), date) and cutoff <= w["date"] <= today
    ]
    in_window.sort(key=lambda w: w["date"], reverse=True)
    if exclude_latest and in_window:
        in_window = in_window[1:]
    return [w.get(field_name) for w in in_window]


def calculate_recovery(
    wellness: list[dict[str, Any]],
    *,
    today: date,
    tz: object = None,
) -> RecoveryResult:
    """Compute 28-day baselines and latest deviations for HRV, RHR, sleep.

    ``sample_count`` counts every non-null value in the window so
    callers can detect insufficient-data conditions. ``baseline``
    excludes the latest measurement so the deviation compares the
    current value against historical context rather than including
    itself in the mean.
    """
    cutoff = today - timedelta(days=WINDOW_DAYS - 1)

    hrv_all = _window_values(wellness, "hrv", today)
    rhr_all = _window_values(wellness, "resting_hr", today)
    sleep_all = _window_values(wellness, "sleep_duration", today)

    hrv_baseline_values = _window_values(wellness, "hrv", today, exclude_latest=True)
    rhr_baseline_values = _window_values(wellness, "resting_hr", today, exclude_latest=True)
    sleep_baseline_values = _window_values(wellness, "sleep_duration", today, exclude_latest=True)

    hrv_baseline, _ = _stats(hrv_baseline_values)
    rhr_baseline, _ = _stats(rhr_baseline_values)
    sleep_baseline, _ = _stats(sleep_baseline_values)

    _, hrv_count = _stats(hrv_all)
    _, rhr_count = _stats(rhr_all)
    _, sleep_count = _stats(sleep_all)

    hrv_latest = _latest(wellness, "hrv", cutoff)
    rhr_latest = _latest(wellness, "resting_hr", cutoff)
    sleep_latest = _latest(wellness, "sleep_duration", cutoff)

    def _deviation(latest: float | None, baseline: float | None) -> float | None:
        if latest is None or baseline is None:
            return None
        return latest - baseline

    sample_count = max(hrv_count, rhr_count, sleep_count)
    insufficient = sample_count < MINIMUM_SAMPLE_COUNT

    return RecoveryResult(
        insufficient_data=insufficient,
        sample_count=sample_count,
        hrv_latest=hrv_latest,
        hrv_baseline_mean=hrv_baseline,
        hrv_deviation=_deviation(hrv_latest, hrv_baseline),
        hrv_sample_count=hrv_count,
        resting_hr_latest=rhr_latest,
        resting_hr_baseline_mean=rhr_baseline,
        resting_hr_deviation=_deviation(rhr_latest, rhr_baseline),
        resting_hr_sample_count=rhr_count,
        sleep_latest=sleep_latest,
        sleep_baseline_mean=sleep_baseline,
        sleep_deviation=_deviation(sleep_latest, sleep_baseline),
        sleep_sample_count=sleep_count,
    )
