"""Recovery analytics — 28-day baselines and deviations for HRV, RHR, sleep."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from pacebase.domain.archived_metrics import ARCHIVED_WELLNESS
from pacebase.domain.measurements import WELLNESS_METRICS

METHOD = "mean_non_null_28d"
MINIMUM_SAMPLE_COUNT = 14
WINDOW_DAYS = 28


@dataclass(frozen=True, kw_only=True)
class RecoveryResult:
    """Recovery measurements, baselines, deviations, method, missingness.

    No diagnosis, risk score, recommendation, or prescription fields.
    """

    schema_version: str = "3.0"
    method: str = METHOD
    insufficient_data: bool = True
    sample_count: int = 0
    hrv_type: str | None = None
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
    garmin_metrics: dict[str, dict[str, float | int | None]] = field(default_factory=dict)


def _metric_stats(
    wellness: list[dict[str, Any]],
    field_name: str,
) -> tuple[float | None, float | None, int]:
    """Return latest, earlier-day mean, and count from the sorted daily window."""
    samples = [
        (record["date"], float(value))
        for record in wellness
        if (value := record.get(field_name)) is not None
    ]
    if not samples:
        return None, None, 0
    observed_date, latest = samples[0]
    baseline = [value for day, value in samples[1:] if day < observed_date]
    return latest, (sum(baseline) / len(baseline) if baseline else None), len(samples)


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

    in_window = sorted(
        (w for w in wellness if type(w.get("date")) is date and cutoff <= w["date"] <= today),
        key=lambda w: w["date"],
        reverse=True,
    )
    hrv_type = next((w.get("hrv_type") for w in in_window if w.get("hrv") is not None), None)
    matched = [w for w in in_window if w.get("hrv_type") == hrv_type]
    hrv_latest, hrv_baseline, hrv_count = _metric_stats(matched, "hrv")
    rhr_latest, rhr_baseline, rhr_count = _metric_stats(in_window, "resting_hr")
    sleep_latest, sleep_baseline, sleep_count = _metric_stats(in_window, "sleep_duration")

    def _deviation(latest: float | None, baseline: float | None) -> float | None:
        if latest is None or baseline is None:
            return None
        return latest - baseline

    sample_count = max(hrv_count, rhr_count, sleep_count)
    insufficient = sample_count < MINIMUM_SAMPLE_COUNT

    names = (
        name
        for name in WELLNESS_METRICS
        if name != "sleep_quality_qualifier" and ARCHIVED_WELLNESS.get(name) is not str
    )
    extra = {}
    for name in names:
        rows = [{"date": row["date"], name: row.get("metrics", {}).get(name)} for row in in_window]
        latest, baseline, count = _metric_stats(rows, name)
        extra[name] = {
            "latest": latest,
            "baseline_mean": baseline,
            "deviation": _deviation(latest, baseline),
            "sample_count": count,
            "missing_days": WINDOW_DAYS - len({r["date"] for r in rows if r[name] is not None}),
        }

    return RecoveryResult(
        garmin_metrics=extra,
        insufficient_data=insufficient,
        sample_count=sample_count,
        hrv_type=hrv_type,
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
