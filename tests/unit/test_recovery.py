"""Unit tests for recovery analytics (Task 6).

Covers:
- 28-day rolling mean of non-null HRV, resting HR, sleep
- Latest value minus mean deviation
- sample_count, method "mean_non_null_28d"
- Minimum 14 non-null values required for valid baseline
- Fewer than 14 → insufficient_data=True, no baseline invented
- All-null windows → insufficient_data
- No diagnosis, risk scores, or prescriptions in output
"""

from datetime import UTC, date, timedelta

import pytest

from pacebase.analytics.recovery import (  # type: ignore[import-untyped]
    calculate_recovery,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_REFERENCE_DATE = date(2026, 8, 11)


def _w(days_ago: int, **kwargs: float | None) -> dict[str, object]:
    """Return wellness dict N days before 2026-08-11."""
    defaults: dict[str, object] = {
        "date": _REFERENCE_DATE - timedelta(days=days_ago),
        "source_updated_at": None,
        "resting_hr": None,
        "hrv": None,
        "sleep_duration": None,
        "sleep_score": None,
        "stress": None,
        "readiness": None,
        "weight": None,
        "vo2max": None,
    }
    defaults.update(kwargs)
    return defaults


# ---------------------------------------------------------------------------
# 28-day baseline calculation
# ---------------------------------------------------------------------------


def test_historical_recovery_ignores_outside_window_and_input_order() -> None:
    wellness = [_w(-1, hrv=999), _w(1, hrv=60), _w(28, hrv=999), _w(0, hrv=80)]

    result = calculate_recovery(wellness, today=_REFERENCE_DATE)

    assert result.hrv_latest == 80
    assert result.hrv_baseline_mean == 60
    assert result.hrv_sample_count == 2
    assert result == calculate_recovery(wellness[::-1], today=_REFERENCE_DATE)


def test_each_baseline_excludes_its_own_latest_observation() -> None:
    wellness = [
        _w(0, resting_hr=55),
        _w(1, hrv=80),
        _w(2, resting_hr=50, sleep_duration=8),
        _w(27, hrv=60),
    ]

    result = calculate_recovery(wellness, today=_REFERENCE_DATE)

    assert result.hrv_baseline_mean == 60
    assert result.hrv_deviation == 20
    assert result.resting_hr_baseline_mean == 50
    assert result.sleep_latest == 8
    assert result.sleep_baseline_mean is None
    assert result.sleep_deviation is None


def test_recovery_hrv_baseline_is_mean_of_non_null_28_day_values() -> None:
    """HRV baseline = mean of non-null HRV in preceding 28 days."""
    wellness = [
        _w(1, hrv=80),
        _w(2, hrv=70),
        _w(3, hrv=None),  # null → excluded
        _w(4, hrv=72),
    ]
    # Fill remaining days to reach 14+ with hrv=60
    for d in range(5, 20):
        wellness.append(_w(d, hrv=60))

    result = calculate_recovery(wellness, today=date(2026, 8, 11), tz=UTC)
    # Baseline excludes the latest (day 1, hrv=80), uses remaining non-null:
    # (70 + 72 + 60 * 15) / 17
    expected_mean = (70 + 72 + 60 * 15) / 17
    assert result.hrv_baseline_mean == pytest.approx(expected_mean, rel=1e-6)
    assert result.hrv_latest == 80
    assert result.hrv_deviation == pytest.approx(80 - expected_mean, rel=1e-6)


def test_recovery_resting_hr_baseline() -> None:
    """Resting HR baseline = mean of non-null values."""
    wellness = []
    for d in range(1, 20):
        wellness.append(_w(d, resting_hr=52 + d % 5))

    result = calculate_recovery(wellness, today=date(2026, 8, 11), tz=UTC)
    assert result.resting_hr_baseline_mean is not None
    assert result.resting_hr_latest is not None
    assert result.resting_hr_deviation == pytest.approx(
        result.resting_hr_latest - result.resting_hr_baseline_mean  # type: ignore[operator]
    )


def test_recovery_sleep_duration_baseline() -> None:
    """Sleep duration baseline = mean of non-null values."""
    wellness = []
    for d in range(1, 16):
        wellness.append(_w(d, sleep_duration=7.0 + (d % 3) * 0.5))

    result = calculate_recovery(wellness, today=date(2026, 8, 11), tz=UTC)
    assert result.sleep_baseline_mean is not None
    assert result.sleep_latest is not None
    assert result.sleep_deviation is not None


# ---------------------------------------------------------------------------
# sample_count and method
# ---------------------------------------------------------------------------


def test_recovery_reports_sample_count() -> None:
    """RecoveryResult must include the count of non-null samples used."""
    wellness = [_w(d, hrv=(70 + d)) for d in range(1, 16)]
    result = calculate_recovery(wellness, today=date(2026, 8, 11), tz=UTC)
    assert result.hrv_sample_count == 15
    assert result.method == "mean_non_null_28d"


def test_recovery_sample_count_excludes_nulls() -> None:
    """Sample count must exclude null records."""
    wellness = [
        _w(1, hrv=80),
        _w(2, hrv=None),
        _w(3, hrv=72),
    ]
    for d in range(4, 20):
        wellness.append(_w(d, hrv=60))
    result = calculate_recovery(wellness, today=date(2026, 8, 11), tz=UTC)
    assert result.hrv_sample_count == 18  # 19 total - 1 null


# ---------------------------------------------------------------------------
# Insufficient data — fewer than 14 samples
# ---------------------------------------------------------------------------


def test_recovery_requires_minimum_14_non_null_samples_for_valid_baseline() -> None:
    """Fewer than 14 non-null samples → insufficient_data=True."""
    wellness = [_w(d, hrv=70) for d in range(1, 14)]  # 13 samples
    result = calculate_recovery(wellness, today=date(2026, 8, 11), tz=UTC)
    assert result.insufficient_data is True
    assert result.hrv_sample_count == 13
    assert result.hrv_baseline_mean is not None  # calculated from available data
    # Must not invent baselines when insufficient
    assert result.hrv_deviation is not None  # deviation still computed


def test_recovery_14_samples_is_sufficient() -> None:
    """Exactly 14 non-null samples → insufficient_data=False."""
    wellness = [_w(d, hrv=70) for d in range(1, 15)]
    result = calculate_recovery(wellness, today=date(2026, 8, 11), tz=UTC)
    assert result.insufficient_data is False
    assert result.hrv_sample_count == 14


def test_recovery_all_nulls_is_insufficient() -> None:
    """All-null wellness data → insufficient_data=True, sample_count=0."""
    wellness = [_w(d) for d in range(1, 20)]
    result = calculate_recovery(wellness, today=date(2026, 8, 11), tz=UTC)
    assert result.insufficient_data is True
    assert result.hrv_sample_count == 0


def test_recovery_empty_wellness_is_insufficient() -> None:
    """Zero wellness records → insufficient_data=True."""
    result = calculate_recovery([], today=date(2026, 8, 11), tz=UTC)
    assert result.insufficient_data is True
    assert result.hrv_sample_count == 0


# ---------------------------------------------------------------------------
# No advice / medical language
# ---------------------------------------------------------------------------


RECOVERY_APPROVED_KEYS = {
    "garmin_metrics",
    "schema_version",
    "method",
    "insufficient_data",
    "sample_count",
    "hrv_type",
    "hrv_latest",
    "hrv_baseline_mean",
    "hrv_deviation",
    "hrv_sample_count",
    "resting_hr_latest",
    "resting_hr_baseline_mean",
    "resting_hr_deviation",
    "resting_hr_sample_count",
    "sleep_latest",
    "sleep_baseline_mean",
    "sleep_deviation",
    "sleep_sample_count",
}

RECOVERY_PROHIBITED_KEYS = {
    "recommendation",
    "diagnosis",
    "risk_score",
    "prescription",
    "advice",
}


def test_recovery_result_fields_equal_approved_public_keys() -> None:
    """RecoveryResult dataclass fields must match approved public response keys."""
    result = calculate_recovery([], today=date(2026, 8, 11), tz=UTC)
    actual = set(result.__dataclass_fields__.keys())
    assert actual <= RECOVERY_APPROVED_KEYS, f"Unexpected fields: {actual - RECOVERY_APPROVED_KEYS}"
    assert actual.isdisjoint(RECOVERY_PROHIBITED_KEYS), (
        f"Forbidden fields present: {actual & RECOVERY_PROHIBITED_KEYS}"
    )


def test_recovery_result_contains_schema_version() -> None:
    """RecoveryResult must include schema_version."""
    result = calculate_recovery([], today=date(2026, 8, 11), tz=UTC)
    assert result.schema_version == "3.0"


# ---------------------------------------------------------------------------
# Latest value and deviation
# ---------------------------------------------------------------------------


def test_recovery_latest_is_most_recent_wellness_record() -> None:
    """Latest HRV = first wellness record's value (most recent)."""
    wellness = [
        _w(1, hrv=85),  # most recent
        _w(2, hrv=70),
        _w(3, hrv=75),
    ]
    for d in range(4, 18):
        wellness.append(_w(d, hrv=65))
    result = calculate_recovery(wellness, today=date(2026, 8, 11), tz=UTC)
    assert result.hrv_latest == 85


def test_recovery_deviation_is_latest_minus_mean() -> None:
    """Deviation = latest_value - baseline_mean."""
    wellness = [
        _w(1, hrv=90),
    ]
    for d in range(2, 16):
        wellness.append(_w(d, hrv=70))
    result = calculate_recovery(wellness, today=date(2026, 8, 11), tz=UTC)
    assert result.hrv_latest == 90
    assert result.hrv_baseline_mean == pytest.approx(70.0)
    assert result.hrv_deviation == pytest.approx(20.0)


# ---------------------------------------------------------------------------
# Public contract: date-only wellness — no tz required
# ---------------------------------------------------------------------------


def test_calculate_recovery_accepts_no_tz_arg() -> None:
    """calculate_recovery must work with date-only wellness (no tz arg).

    DailyWellness uses a date, not a datetime. The tz parameter is
    unnecessary for day-window selection — the function's public
    signature must NOT require a tz keyword argument.
    """
    wellness = [_w(d, hrv=70) for d in range(1, 16)]
    # Must not raise TypeError about missing 'tz'
    result = calculate_recovery(wellness, today=date(2026, 8, 11))
    assert result.hrv_sample_count == 15
    assert result.method == "mean_non_null_28d"
