"""Unit tests for the additive recovery-quality analytics contract."""

from datetime import date, timedelta

import pytest

from pacebase.analytics.recovery_quality import (  # type: ignore[import-untyped]
    calculate_recovery_quality,
)

REFERENCE_DATE = date(2026, 8, 11)


def _w(days_ago: int, **kwargs: object) -> dict[str, object]:
    defaults: dict[str, object] = {
        "date": REFERENCE_DATE - timedelta(days=days_ago),
        "resting_hr": None,
        "hrv": None,
        "hrv_type": None,
        "sleep_duration": None,
    }
    defaults.update(kwargs)
    return defaults


def test_unlabeled_hrv_has_no_baseline_or_deviation_claim() -> None:
    """Unknown provider HRV type must not be compared with typed values."""
    wellness = [_w(day, hrv=70, hrv_type=None) for day in range(20)]

    result = calculate_recovery_quality(wellness, today=REFERENCE_DATE)

    assert result.hrv.value == 70
    assert result.hrv.metric_type is None
    assert result.hrv.type_known is False
    assert result.hrv.baseline.mean is None
    assert result.hrv.baseline.sample_count == 0
    assert result.hrv.baseline.sufficient is False
    assert result.hrv.deviation is None
    assert result.hrv.reasons == ["hrv_type_unknown"]


def test_sdnn_baseline_uses_only_sdnn_rows() -> None:
    """Typed SDNN baseline excludes unlabeled rows instead of mixing types."""
    wellness = [
        _w(0, hrv=80, hrv_type="sdnn"),
        _w(1, hrv=999, hrv_type=None),
        *[_w(day, hrv=60, hrv_type="sdnn") for day in range(2, 16)],
    ]

    result = calculate_recovery_quality(wellness, today=REFERENCE_DATE)

    assert result.hrv.metric_type == "sdnn"
    assert result.hrv.type_known is True
    assert result.hrv.value == 80
    assert result.hrv.baseline.sample_count == 14
    assert result.hrv.baseline.mean == pytest.approx(60.0)
    assert result.hrv.baseline.start_date == REFERENCE_DATE - timedelta(days=15)
    assert result.hrv.baseline.end_date == REFERENCE_DATE - timedelta(days=2)
    assert result.hrv.baseline.sufficient is True
    assert result.hrv.deviation == pytest.approx(20.0)
    assert result.hrv.reasons == []


def test_known_type_with_too_few_baseline_samples_is_explicit() -> None:
    wellness = [
        _w(0, hrv=80, hrv_type="sdnn"),
        _w(1, hrv=60, hrv_type="sdnn"),
        _w(2, hrv=61, hrv_type="sdnn"),
    ]

    result = calculate_recovery_quality(wellness, today=REFERENCE_DATE)

    assert result.hrv.baseline.sample_count == 2
    assert result.hrv.baseline.sufficient is False
    assert result.hrv.deviation == pytest.approx(19.5)
    assert result.hrv.reasons == ["insufficient_baseline"]


def test_future_rows_are_ignored_and_input_order_is_irrelevant() -> None:
    wellness = [
        _w(-1, hrv=999, hrv_type="sdnn"),
        _w(0, hrv=80, hrv_type="sdnn"),
        _w(1, hrv=70, hrv_type="sdnn"),
    ]

    result = calculate_recovery_quality(wellness, today=REFERENCE_DATE)
    assert result.hrv.value == 80
    assert result.hrv.baseline.mean == pytest.approx(70.0)
    assert result == calculate_recovery_quality(wellness[::-1], today=REFERENCE_DATE)


def test_missing_hrv_is_null_not_zero_and_freshness_is_reported() -> None:
    result = calculate_recovery_quality([_w(0, resting_hr=50)], today=REFERENCE_DATE)

    assert result.hrv.value is None
    assert result.hrv.baseline.mean is None
    assert result.hrv.freshness == "missing"
    assert result.hrv.reasons == ["no_observations"]
    assert result.resting_hr.value == 50
    assert result.resting_hr.freshness == "fresh"


def test_resting_hr_and_sleep_are_independent_metrics() -> None:
    wellness = [
        _w(0, resting_hr=50, sleep_duration=7.5, hrv_type="sdnn"),
        _w(1, resting_hr=52, sleep_duration=8.0, hrv_type="sdnn"),
        _w(2, resting_hr=54, sleep_duration=7.0, hrv_type="sdnn"),
    ]

    result = calculate_recovery_quality(wellness, today=REFERENCE_DATE)

    assert result.resting_hr.value == 50
    assert result.resting_hr.baseline.mean == pytest.approx(53.0)
    assert result.resting_hr.deviation == pytest.approx(-3.0)
    # HRV provenance from the same daily row must not leak onto other metrics.
    assert result.resting_hr.metric_type is None
    assert result.sleep.value == 7.5
    assert result.sleep.baseline.mean == pytest.approx(7.5)
    assert result.sleep.metric_type is None
    assert result.sleep.unit == "hours"


def test_compatible_effective_dated_hrv_band_is_compared() -> None:
    """A nightly, same-type, same-unit band yields an explicit status."""
    from pacebase.domain.entities import HrvReference  # type: ignore[import-untyped]

    wellness = [
        _w(0, hrv=80, hrv_type="sdnn"),
        *[_w(day, hrv=60, hrv_type="sdnn") for day in range(1, 15)],
    ]
    references = [
        HrvReference(
            source="manual",
            unit="ms",
            measurement_type="sdnn",
            reference_kind="nightly",
            lower_bound=50,
            upper_bound=70,
            effective_date=REFERENCE_DATE - timedelta(days=1),
        )
    ]

    result = calculate_recovery_quality(wellness, today=REFERENCE_DATE, hrv_references=references)

    assert result.hrv.reference is not None
    assert result.hrv.reference.status == "above"
    assert result.hrv.reference.lower_bound == 50
    assert result.hrv.reference.upper_bound == 70
    assert result.hrv.reference.measurement_type == "sdnn"
    assert result.hrv.reference.reference_kind == "nightly"
    assert result.hrv.reference.unit == "ms"
    assert result.hrv.reference.effective_date == REFERENCE_DATE - timedelta(days=1)
    # Non-HRV metrics never carry an HRV reference.
    assert result.resting_hr.reference is None
    assert result.sleep.reference is None


def test_latest_effective_band_wins_and_future_band_is_ignored() -> None:
    from pacebase.domain.entities import HrvReference  # type: ignore[import-untyped]

    wellness = [
        _w(0, hrv=65, hrv_type="rmssd"),
        *[_w(day, hrv=60, hrv_type="rmssd") for day in range(1, 15)],
    ]
    references = [
        HrvReference(
            source="manual",
            unit="ms",
            measurement_type="rmssd",
            reference_kind="nightly",
            lower_bound=10,
            upper_bound=20,
            effective_date=REFERENCE_DATE - timedelta(days=30),
        ),
        HrvReference(
            source="manual",
            unit="ms",
            measurement_type="rmssd",
            reference_kind="nightly",
            lower_bound=60,
            upper_bound=70,
            effective_date=REFERENCE_DATE - timedelta(days=2),
        ),
        HrvReference(
            source="manual",
            unit="ms",
            measurement_type="rmssd",
            reference_kind="nightly",
            lower_bound=1,
            upper_bound=2,
            effective_date=REFERENCE_DATE + timedelta(days=1),
        ),
    ]

    result = calculate_recovery_quality(wellness, today=REFERENCE_DATE, hrv_references=references)

    assert result.hrv.reference is not None
    assert result.hrv.reference.status == "within"
    assert result.hrv.reference.lower_bound == 60


def test_incompatible_kind_type_or_unit_never_yields_a_band() -> None:
    from pacebase.domain.entities import HrvReference  # type: ignore[import-untyped]

    wellness = [
        _w(0, hrv=65, hrv_type="rmssd"),
        *[_w(day, hrv=60, hrv_type="rmssd") for day in range(1, 15)],
    ]
    references = [
        HrvReference(
            source="manual",
            unit="ms",
            measurement_type="rmssd",
            reference_kind="rolling_7d",
            lower_bound=60,
            upper_bound=70,
            effective_date=REFERENCE_DATE - timedelta(days=1),
        ),
        HrvReference(
            source="manual",
            unit="ms",
            measurement_type="sdnn",
            reference_kind="nightly",
            lower_bound=60,
            upper_bound=70,
            effective_date=REFERENCE_DATE - timedelta(days=1),
        ),
        HrvReference(
            source="manual",
            unit="bpm",
            measurement_type="rmssd",
            reference_kind="nightly",
            lower_bound=60,
            upper_bound=70,
            effective_date=REFERENCE_DATE - timedelta(days=1),
        ),
    ]

    result = calculate_recovery_quality(wellness, today=REFERENCE_DATE, hrv_references=references)

    assert result.hrv.reference is None


def test_unknown_hrv_type_never_borrows_a_reference_band() -> None:
    from pacebase.domain.entities import HrvReference  # type: ignore[import-untyped]

    wellness = [_w(day, hrv=70, hrv_type=None) for day in range(20)]
    references = [
        HrvReference(
            source="manual",
            unit="ms",
            measurement_type="rmssd",
            reference_kind="nightly",
            lower_bound=50,
            upper_bound=90,
            effective_date=REFERENCE_DATE - timedelta(days=1),
        )
    ]

    result = calculate_recovery_quality(wellness, today=REFERENCE_DATE, hrv_references=references)

    assert result.hrv.type_known is False
    assert result.hrv.reference is None
