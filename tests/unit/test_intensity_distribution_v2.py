"""Deterministic unit tests for time-weighted intensity distribution v2.

Covers effective-dated zone selection, sport/metric policy, variable sample
spacing, zone boundaries, window clipping, invalid input, and explicit
known/unclassified/invalid/unobserved accounting.
"""

from __future__ import annotations

import inspect
import math
from datetime import UTC, date, datetime, timedelta

import pytest

from pacebase.analytics.intensity_distribution_v2 import (
    COARSE_SAMPLING_INTERVAL_SECONDS,
    DEFAULT_MAX_SAMPLE_GAP_SECONDS,
    HEART_RATE_UNIT,
    PACE_UNIT,
    EffectiveZoneSet,
    IntensityDistribution,
    calculate_activity_intensity_distribution,
    calculate_time_in_zones,
    select_effective_zones,
    sport_supported_metrics,
)
from pacebase.domain.entities import TrainingZone

AS_OF = date(2026, 5, 1)
START = datetime(2026, 5, 1, 8, 0, tzinfo=UTC)


def at(seconds: float) -> datetime:
    return START + timedelta(seconds=seconds)


def _zone(
    lower: float,
    upper: float,
    *,
    zone_type: str = "heart_rate",
    effective: date = date(2026, 1, 1),
    unit: str | None = None,
    method: str = "test",
    source: str = "manual",
    description: str | None = None,
) -> TrainingZone:
    if unit is None:
        unit = HEART_RATE_UNIT if zone_type == "heart_rate" else PACE_UNIT
    return TrainingZone(
        zone_type=zone_type,
        method=method,
        unit=unit,
        lower_bound=lower,
        upper_bound=upper,
        source=source,
        effective_date=effective,
        description=description,
    )


def _zones(
    bounds: list[tuple[float, float]],
    *,
    zone_type: str = "heart_rate",
    effective: date = date(2026, 1, 1),
    method: str = "test",
    source: str = "manual",
) -> list[TrainingZone]:
    return [
        _zone(
            lower,
            upper,
            zone_type=zone_type,
            effective=effective,
            method=method,
            source=source,
        )
        for lower, upper in bounds
    ]


def _selected(zones: list[TrainingZone], *, zone_type: str = "heart_rate") -> EffectiveZoneSet:
    result = select_effective_zones(
        zones,
        as_of=AS_OF,
        zone_type=zone_type,
        unit=HEART_RATE_UNIT if zone_type == "heart_rate" else PACE_UNIT,
    )
    assert result.is_available
    return result


# ---------------------------------------------------------------------------
# Effective-dated zone selection
# ---------------------------------------------------------------------------


def test_select_effective_zones_uses_latest_effective_date() -> None:
    old = _zone(100, 140, effective=date(2026, 1, 1))
    new = _zone(110, 150, effective=date(2026, 4, 1))

    result = select_effective_zones(
        [new, old], as_of=AS_OF, zone_type="heart_rate", unit=HEART_RATE_UNIT
    )

    assert result.is_available
    assert result.effective_date == date(2026, 4, 1)
    assert result.zones == (new,)


def test_select_effective_zones_ignores_future_definitions() -> None:
    current = _zone(100, 140, effective=date(2026, 1, 1))
    future = _zone(110, 150, effective=date(2026, 6, 1))

    result = select_effective_zones(
        [current, future], as_of=AS_OF, zone_type="heart_rate", unit=HEART_RATE_UNIT
    )

    assert result.effective_date == date(2026, 1, 1)
    assert result.zones == (current,)


def test_select_effective_zones_filters_zone_type_and_unit() -> None:
    hr = _zone(100, 140, zone_type="heart_rate")
    pace = _zone(300, 360, zone_type="pace")

    result = select_effective_zones(
        [hr, pace], as_of=AS_OF, zone_type="heart_rate", unit=HEART_RATE_UNIT
    )

    assert result.zone_type == "heart_rate"
    assert result.unit == HEART_RATE_UNIT
    assert result.zones == (hr,)


def test_select_effective_zones_rejects_ambiguous_families() -> None:
    manual = _zone(100, 140, source="manual")
    provider = _zone(105, 145, source="provider")

    result = select_effective_zones(
        [manual, provider], as_of=AS_OF, zone_type="heart_rate", unit=HEART_RATE_UNIT
    )

    assert result.zones == ()
    assert result.missing_data == ("ambiguous_zone_definition",)


def test_select_effective_zones_rejects_overlapping_bands() -> None:
    zones = _zones([(100, 150), (140, 180)])

    result = select_effective_zones(
        zones, as_of=AS_OF, zone_type="heart_rate", unit=HEART_RATE_UNIT
    )

    assert result.zones == ()
    assert "overlapping_zone_bands" in result.missing_data


def test_select_effective_zones_reports_no_matching_unit() -> None:
    zones = [_zone(100, 140, unit="watts")]

    result = select_effective_zones(
        zones, as_of=AS_OF, zone_type="heart_rate", unit=HEART_RATE_UNIT
    )

    assert result.zones == ()
    assert result.missing_data == ("no_effective_zones",)


def test_select_effective_zones_rejects_zero_width_band() -> None:
    result = select_effective_zones(
        [_zone(120, 120)],
        as_of=AS_OF,
        zone_type="heart_rate",
        unit=HEART_RATE_UNIT,
    )

    assert result.zones == ()
    assert result.missing_data == ("invalid_zone_bands",)


def test_select_effective_zones_applies_method_and_source_filters() -> None:
    first = _zone(100, 130, method="first", source="manual")
    second = _zone(110, 150, method="second", source="provider")

    by_method = select_effective_zones(
        [second, first],
        as_of=AS_OF,
        zone_type="heart_rate",
        unit=HEART_RATE_UNIT,
        method="first",
    )
    by_source = select_effective_zones(
        [second, first],
        as_of=AS_OF,
        zone_type="heart_rate",
        unit=HEART_RATE_UNIT,
        source="provider",
    )

    assert by_method.zones == (first,)
    assert by_source.zones == (second,)


def test_same_day_same_family_bands_are_one_zone_set() -> None:
    zones = _zones([(100, 120), (120, 140)])

    result = select_effective_zones(
        zones, as_of=AS_OF, zone_type="heart_rate", unit=HEART_RATE_UNIT
    )

    assert result.is_available
    assert len(result.zones) == 2
    assert result.missing_data == ()


# ---------------------------------------------------------------------------
# Time weighting and boundaries
# ---------------------------------------------------------------------------


def test_time_weighting_respects_variable_sample_spacing() -> None:
    zone_set = _selected(_zones([(100, 120), (120, 140)]))
    samples = [(at(0), 110.0), (at(5), 130.0), (at(20), 110.0)]

    result = calculate_time_in_zones(
        samples,
        zone_set=zone_set,
        sample_end=at(25),
        max_sample_gap_seconds=20,
    )

    assert result.known_seconds == pytest.approx(25.0)
    assert result.observed_seconds == pytest.approx(25.0)
    assert result.total_seconds == pytest.approx(25.0)
    assert result.coverage == pytest.approx(1.0)
    assert result.coverage_basis == "stream_span"
    assert result.zone_times[0].seconds == pytest.approx(10.0)
    assert result.zone_times[1].seconds == pytest.approx(15.0)
    assert result.zone_times[0].fraction_of_known == pytest.approx(0.4)
    assert result.zone_times[1].fraction_of_known == pytest.approx(0.6)


def test_default_gap_threshold_is_ten_seconds() -> None:
    assert DEFAULT_MAX_SAMPLE_GAP_SECONDS == 10.0


def test_zone_boundaries_are_half_open_with_inclusive_top() -> None:
    zone_set = _selected(_zones([(100, 120), (120, 140)]))
    samples = [(at(0), 100.0), (at(10), 120.0), (at(20), 140.0)]

    result = calculate_time_in_zones(samples, zone_set=zone_set, sample_end=at(30))

    assert result.known_seconds == pytest.approx(30.0)
    assert result.zone_times[0].seconds == pytest.approx(10.0)
    assert result.zone_times[1].seconds == pytest.approx(20.0)


def test_gaps_below_and_above_zones_are_unclassified() -> None:
    zone_set = _selected(_zones([(100, 120), (130, 140)]))
    samples = [(at(0), 90.0), (at(10), 125.0), (at(20), 150.0)]

    result = calculate_time_in_zones(samples, zone_set=zone_set, sample_end=at(30))

    assert result.known_seconds == 0.0
    assert result.unclassified_seconds == pytest.approx(30.0)
    assert result.insufficient_data is True
    assert result.coverage == pytest.approx(0.0)
    assert "unclassified_below_range" in result.missing_data
    assert "unclassified_between_zones" in result.missing_data
    assert "unclassified_above_range" in result.missing_data
    assert all(zone.seconds == 0.0 for zone in result.zone_times)


def test_sample_end_extends_only_the_final_sample() -> None:
    zone_set = _selected(_zones([(100, 120), (120, 140)]))
    samples = [(at(0), 110.0), (at(10), 130.0)]

    result = calculate_time_in_zones(samples, zone_set=zone_set, sample_end=at(20))

    assert result.known_seconds == pytest.approx(20.0)
    assert result.total_seconds == pytest.approx(20.0)
    assert result.zone_times[0].seconds == pytest.approx(10.0)
    assert result.zone_times[1].seconds == pytest.approx(10.0)


def test_gap_above_threshold_is_unobserved_not_known() -> None:
    zone_set = _selected(_zones([(100, 140)]))
    samples = [(at(0), 110.0), (at(60), 130.0)]

    result = calculate_time_in_zones(samples, zone_set=zone_set, sample_end=at(60))

    assert result.known_seconds == 0.0
    assert result.observed_seconds == 0.0
    assert result.unobserved_seconds == pytest.approx(60.0)
    assert result.coverage == pytest.approx(0.0)
    assert result.coverage_basis == "stream_span"
    assert "sample_gap_exceeds_threshold" in result.missing_data
    assert "no_observed_interval" in result.missing_data


def test_gap_at_threshold_is_known() -> None:
    zone_set = _selected(_zones([(100, 140)]))
    samples = [(at(0), 110.0), (at(10), 130.0)]

    result = calculate_time_in_zones(samples, zone_set=zone_set, sample_end=at(10))

    assert result.known_seconds == pytest.approx(10.0)
    assert result.coverage == pytest.approx(1.0)
    assert "sample_gap_exceeds_threshold" not in result.missing_data


def test_long_final_sample_extension_is_unobserved() -> None:
    zone_set = _selected(_zones([(100, 140)]))

    result = calculate_time_in_zones([(at(0), 110.0)], zone_set=zone_set, sample_end=at(60))

    assert result.known_seconds == 0.0
    assert result.unobserved_seconds == pytest.approx(60.0)
    assert "sample_gap_exceeds_threshold" in result.missing_data


def test_long_gap_is_not_hidden_by_a_short_window() -> None:
    zone_set = _selected(_zones([(100, 140)]))
    samples = [(at(-5), 110.0), (at(55), 130.0)]

    result = calculate_time_in_zones(
        samples,
        zone_set=zone_set,
        window_start=at(0),
        window_end=at(10),
        sample_end=at(55),
    )

    assert result.known_seconds == 0.0
    assert result.unobserved_seconds == pytest.approx(10.0)
    assert result.total_seconds == pytest.approx(10.0)
    assert result.coverage_basis == "window"
    assert "sample_gap_exceeds_threshold" in result.missing_data


def test_gap_threshold_can_be_overridden_explicitly() -> None:
    zone_set = _selected(_zones([(100, 140)]))
    samples = [(at(0), 110.0), (at(60), 130.0)]

    result = calculate_time_in_zones(
        samples,
        zone_set=zone_set,
        sample_end=at(60),
        max_sample_gap_seconds=120,
    )

    assert result.known_seconds == pytest.approx(60.0)
    assert result.coverage == pytest.approx(1.0)
    assert "sample_gap_exceeds_threshold" not in result.missing_data


def test_window_straddles_sample_boundaries() -> None:
    zone_set = _selected(_zones([(100, 120), (120, 140)]))
    samples = [(at(-5), 110.0), (at(5), 130.0), (at(15), 110.0)]

    result = calculate_time_in_zones(
        samples,
        zone_set=zone_set,
        window_start=at(0),
        window_end=at(10),
        sample_end=at(15),
    )

    assert result.known_seconds == pytest.approx(10.0)
    assert result.total_seconds == pytest.approx(10.0)
    assert result.coverage == pytest.approx(1.0)
    assert result.zone_times[0].seconds == pytest.approx(5.0)
    assert result.zone_times[1].seconds == pytest.approx(5.0)
    assert result.coverage_basis == "window"


def test_mixed_short_intervals_and_long_gap_have_exact_accounting() -> None:
    zone_set = _selected(_zones([(100, 120), (120, 140)]))
    samples = [
        (at(0), 110.0),
        (at(2), 130.0),
        (at(5), 110.0),
        (at(65), 130.0),
        (at(70), None),
        (at(75), 150.0),
    ]

    result = calculate_time_in_zones(
        samples,
        zone_set=zone_set,
        window_start=at(0),
        window_end=at(80),
        sample_end=at(80),
    )

    assert result.sample_count == 6
    assert result.median_sample_interval_seconds == pytest.approx(5.0)
    assert result.known_seconds == pytest.approx(10.0)
    assert result.unclassified_seconds == pytest.approx(5.0)
    assert result.invalid_seconds == pytest.approx(5.0)
    assert result.observed_seconds == pytest.approx(20.0)
    assert result.unobserved_seconds == pytest.approx(60.0)
    assert result.total_seconds == pytest.approx(80.0)
    assert result.coverage == pytest.approx(0.125)
    assert result.coverage_basis == "window"
    assert result.zone_times[0].seconds == pytest.approx(2.0)
    assert result.zone_times[1].seconds == pytest.approx(8.0)
    assert result.zone_times[0].fraction_of_known == pytest.approx(0.2)
    assert result.zone_times[1].fraction_of_known == pytest.approx(0.8)
    assert "sample_gap_exceeds_threshold" in result.missing_data
    assert "missing_values" in result.missing_data
    assert "unclassified_above_range" in result.missing_data
    assert "partial_coverage" in result.missing_data
    assert "coarse_sampling" not in result.missing_data


def test_coarse_sampling_is_reported_without_adjusting_threshold() -> None:
    zone_set = _selected(_zones([(100, 120), (120, 140)]))
    samples = [(at(0), 110.0), (at(6), 130.0), (at(12), 110.0)]

    result = calculate_time_in_zones(samples, zone_set=zone_set, sample_end=at(12))

    assert COARSE_SAMPLING_INTERVAL_SECONDS == 5.0
    assert result.sample_count == 3
    assert result.median_sample_interval_seconds == pytest.approx(6.0)
    assert "coarse_sampling" in result.missing_data
    assert "sample_gap_exceeds_threshold" not in result.missing_data
    assert result.known_seconds == pytest.approx(12.0)
    assert result.coverage == pytest.approx(1.0)


def test_final_sample_contributes_zero_without_sample_end() -> None:
    zone_set = _selected(_zones([(100, 120), (120, 140)]))
    samples = [(at(0), 110.0), (at(10), 130.0)]

    result = calculate_time_in_zones(samples, zone_set=zone_set)

    assert result.known_seconds == pytest.approx(10.0)
    assert result.total_seconds == pytest.approx(10.0)
    assert result.zone_times[0].seconds == pytest.approx(10.0)
    assert result.zone_times[1].seconds == pytest.approx(0.0)
    assert result.coverage_basis == "stream_span"
    assert "partial_coverage" not in result.missing_data


def test_single_sample_without_end_has_no_observed_interval() -> None:
    zone_set = _selected(_zones([(100, 140)]))

    result = calculate_time_in_zones([(at(0), 110.0)], zone_set=zone_set)

    assert result.total_seconds == 0.0
    assert result.known_seconds == 0.0
    assert result.coverage is None
    assert result.coverage_basis is None
    assert "no_observed_interval" in result.missing_data


def test_window_clips_intervals_and_reports_unobserved_time() -> None:
    zone_set = _selected(_zones([(100, 120), (120, 140)]))
    samples = [(at(10), 110.0), (at(20), 130.0)]

    result = calculate_time_in_zones(
        samples,
        zone_set=zone_set,
        window_start=at(0),
        window_end=at(30),
        sample_end=at(20),
    )

    assert result.known_seconds == pytest.approx(10.0)
    assert result.unobserved_seconds == pytest.approx(20.0)
    assert result.total_seconds == pytest.approx(30.0)
    assert result.coverage == pytest.approx(1.0 / 3.0)
    assert result.coverage_basis == "window"
    assert "partial_coverage" in result.missing_data


def test_total_accounting_is_complete() -> None:
    zone_set = _selected(_zones([(100, 140)]))
    samples = [(at(0), None), (at(10), 0.0), (at(20), math.nan), (at(30), 120.0)]

    result = calculate_time_in_zones(samples, zone_set=zone_set, sample_end=at(40))

    assert result.known_seconds + result.unclassified_seconds + result.invalid_seconds + (
        result.unobserved_seconds
    ) == pytest.approx(result.total_seconds)
    assert result.known_seconds == pytest.approx(10.0)
    assert result.invalid_seconds == pytest.approx(30.0)
    assert result.coverage == pytest.approx(0.25)
    assert "missing_values" in result.missing_data
    assert "non_positive_values" in result.missing_data
    assert "non_finite_values" in result.missing_data


# ---------------------------------------------------------------------------
# Invalid input and missing data
# ---------------------------------------------------------------------------


def test_empty_stream_reports_no_stream_and_zero_coverage() -> None:
    zone_set = _selected(_zones([(100, 140)]))

    result = calculate_time_in_zones([], zone_set=zone_set, window_start=at(0), window_end=at(10))

    assert result.total_seconds == pytest.approx(10.0)
    assert result.unobserved_seconds == pytest.approx(10.0)
    assert result.coverage == pytest.approx(0.0)
    assert result.insufficient_data is True
    assert "no_stream" in result.missing_data
    assert "partial_coverage" in result.missing_data


def test_missing_zone_definitions_leave_valid_time_unclassified() -> None:
    zone_set = EffectiveZoneSet(zone_type="heart_rate", unit=HEART_RATE_UNIT)
    samples = [(at(0), 120.0)]

    result = calculate_time_in_zones(samples, zone_set=zone_set, sample_end=at(10))

    assert result.known_seconds == 0.0
    assert result.unclassified_seconds == pytest.approx(10.0)
    assert result.coverage == pytest.approx(0.0)
    assert result.missing_data == ("no_effective_zones",)


def test_caller_supplied_overlapping_zone_set_is_rejected() -> None:
    zone_set = EffectiveZoneSet(
        zone_type="heart_rate",
        unit=HEART_RATE_UNIT,
        zones=tuple(_zones([(100, 150), (140, 180)])),
    )

    result = calculate_time_in_zones([(at(0), 120.0)], zone_set=zone_set, sample_end=at(10))

    assert result.known_seconds == 0.0
    assert result.zone_times == ()
    assert "overlapping_zone_bands" in result.missing_data


def test_caller_supplied_mixed_zone_set_is_rejected() -> None:
    zone_set = EffectiveZoneSet(
        zone_type="heart_rate",
        unit=HEART_RATE_UNIT,
        zones=(
            _zone(100, 120),
            _zone(120, 140, zone_type="pace", unit=PACE_UNIT),
        ),
    )

    result = calculate_time_in_zones([(at(0), 110.0)], zone_set=zone_set, sample_end=at(10))

    assert result.known_seconds == 0.0
    assert result.zone_times == ()
    assert "inconsistent_zone_set" in result.missing_data


def test_caller_supplied_non_zone_values_are_rejected() -> None:
    zone_set = EffectiveZoneSet(
        zone_type="heart_rate",
        unit=HEART_RATE_UNIT,
        zones=("not-a-zone",),  # type: ignore[arg-type]
    )

    with pytest.raises(TypeError, match="TrainingZone"):
        calculate_time_in_zones([(at(0), 110.0)], zone_set=zone_set, sample_end=at(10))


def test_non_monotonic_timestamps_are_rejected() -> None:
    zone_set = _selected(_zones([(100, 140)]))
    samples = [(at(10), 110.0), (at(10), 120.0)]

    result = calculate_time_in_zones(
        samples, zone_set=zone_set, window_start=at(0), window_end=at(20)
    )

    assert result.known_seconds == 0.0
    assert result.total_seconds == pytest.approx(20.0)
    assert "non_monotonic_timestamps" in result.missing_data


def test_naive_timestamps_are_rejected() -> None:
    zone_set = _selected(_zones([(100, 140)]))
    samples = [(at(0).replace(tzinfo=None), 110.0)]

    result = calculate_time_in_zones(samples, zone_set=zone_set, sample_end=at(10))

    assert result.known_seconds == 0.0
    assert "invalid_timestamps" in result.missing_data


def test_null_timestamp_rejects_stream_without_bridging_neighbours() -> None:
    zone_set = _selected(_zones([(100, 140)]))
    samples = [
        (at(0), 110.0),
        (None, 130.0),  # type: ignore[list-item]
        (at(20), 110.0),
    ]

    result = calculate_time_in_zones(
        samples,
        zone_set=zone_set,
        window_start=at(0),
        window_end=at(20),
        sample_end=at(20),
    )

    assert result.sample_count == 0
    assert result.median_sample_interval_seconds is None
    assert result.known_seconds == 0.0
    assert result.unclassified_seconds == 0.0
    assert result.invalid_seconds == 0.0
    assert result.unobserved_seconds == pytest.approx(20.0)
    assert result.coverage == pytest.approx(0.0)
    assert "invalid_timestamps" in result.missing_data


def test_malformed_sample_is_rejected() -> None:
    zone_set = _selected(_zones([(100, 140)]))

    result = calculate_time_in_zones(
        [(at(0),)],  # type: ignore[list-item]
        zone_set=zone_set,
        sample_end=at(10),
    )

    assert result.known_seconds == 0.0
    assert result.missing_data == ("invalid_samples",)


def test_sample_end_before_final_sample_is_rejected() -> None:
    zone_set = _selected(_zones([(100, 140)]))
    samples = [(at(0), 110.0), (at(20), 130.0)]

    result = calculate_time_in_zones(samples, zone_set=zone_set, sample_end=at(10))

    assert result.known_seconds == 0.0
    assert "invalid_time_alignment" in result.missing_data


def test_window_arguments_must_be_supplied_together() -> None:
    zone_set = _selected(_zones([(100, 140)]))

    with pytest.raises(ValueError, match="supplied together"):
        calculate_time_in_zones([], zone_set=zone_set, window_start=at(0))

    with pytest.raises(ValueError, match="timezone-aware"):
        calculate_time_in_zones(
            [],
            zone_set=zone_set,
            window_start=at(0).replace(tzinfo=None),
            window_end=at(10),
        )


@pytest.mark.parametrize("gap", [0, -1, math.inf, math.nan])
def test_max_sample_gap_must_be_positive_and_finite(gap: float) -> None:
    zone_set = _selected(_zones([(100, 140)]))

    with pytest.raises(ValueError, match="finite and positive"):
        calculate_time_in_zones([], zone_set=zone_set, max_sample_gap_seconds=gap)


# ---------------------------------------------------------------------------
# Sport-aware wrapper
# ---------------------------------------------------------------------------


def test_running_pace_distribution() -> None:
    zones = _zones([(300, 360), (360, 420)], zone_type="pace")
    samples = [(at(0), 330.0), (at(10), 390.0)]

    result = calculate_activity_intensity_distribution(
        sport="run",
        as_of=AS_OF,
        zones=zones,
        pace_stream=samples,
        metric="pace",
        sample_end=at(20),
    )

    assert result.sport == "running"
    assert result.metric == "pace"
    assert result.zone_type == "pace"
    assert result.unit == PACE_UNIT
    assert result.known_seconds == pytest.approx(20.0)
    assert result.zone_times[0].seconds == pytest.approx(10.0)
    assert result.zone_times[1].seconds == pytest.approx(10.0)


def test_auto_metric_prefers_available_stream_and_zones() -> None:
    pace_zones = _zones([(300, 360)], zone_type="pace")
    hr_stream = [(at(0), 150.0), (at(10), 150.0)]
    pace_stream = [(at(0), 330.0), (at(10), 330.0)]

    result = calculate_activity_intensity_distribution(
        sport="running",
        as_of=AS_OF,
        zones=pace_zones,
        hr_stream=hr_stream,
        pace_stream=pace_stream,
        sample_end=at(20),
    )

    assert result.metric == "pace"
    assert result.known_seconds == pytest.approx(20.0)


def test_auto_metric_defaults_to_heart_rate_without_streams() -> None:
    zones = _zones([(100, 140)])

    result = calculate_activity_intensity_distribution(
        sport="running",
        as_of=AS_OF,
        zones=zones,
        window_start=at(0),
        window_end=at(10),
    )

    assert result.metric == "heart_rate"
    assert "no_stream" in result.missing_data
    assert result.coverage == pytest.approx(0.0)


def test_high_level_gap_threshold_applies() -> None:
    result = calculate_activity_intensity_distribution(
        sport="running",
        as_of=AS_OF,
        zones=_zones([(100, 140)]),
        hr_stream=[(at(0), 120.0), (at(60), 130.0)],
        metric="heart_rate",
        sample_end=at(60),
    )

    assert result.known_seconds == 0.0
    assert "sample_gap_exceeds_threshold" in result.missing_data
    assert result.coverage == pytest.approx(0.0)


def test_cycling_rejects_pace_metric() -> None:
    zones = _zones([(300, 360)], zone_type="pace")

    result = calculate_activity_intensity_distribution(
        sport="ride",
        as_of=AS_OF,
        zones=zones,
        pace_stream=[(at(0), 330.0)],
        metric="pace",
        window_start=at(0),
        window_end=at(10),
    )

    assert result.sport == "cycling"
    assert result.metric == "pace"
    assert result.missing_data == ("unsupported_metric_for_sport",)
    assert result.coverage == pytest.approx(0.0)


@pytest.mark.parametrize("sport", ["ride", "swim", "hike", "walk"])
def test_heart_rate_only_sports_reject_pace_metric(sport: str) -> None:
    result = calculate_activity_intensity_distribution(
        sport=sport,
        as_of=AS_OF,
        zones=_zones([(300, 360)], zone_type="pace"),
        pace_stream=[(at(0), 330.0)],
        metric="pace",
        window_start=at(0),
        window_end=at(10),
    )

    assert result.missing_data == ("unsupported_metric_for_sport",)
    assert result.coverage == pytest.approx(0.0)


def test_strength_has_no_stream_distribution() -> None:
    result = calculate_activity_intensity_distribution(
        sport="weighttraining",
        as_of=AS_OF,
        zones=_zones([(100, 140)]),
        hr_stream=[(at(0), 120.0)],
        window_start=at(0),
        window_end=at(10),
    )

    assert result.sport == "strength"
    assert result.metric is None
    assert result.missing_data == ("unsupported_sport",)
    assert result.coverage == pytest.approx(0.0)


@pytest.mark.parametrize("sport", ["unknown", "mobility"])
def test_other_category_has_no_stream_distribution(sport: str) -> None:
    result = calculate_activity_intensity_distribution(
        sport=sport,
        as_of=AS_OF,
        zones=_zones([(100, 140)]),
        hr_stream=[(at(0), 120.0)],
        window_start=at(0),
        window_end=at(10),
    )

    assert result.sport == "other"
    assert result.missing_data == ("unsupported_sport",)


def test_effective_date_changes_zone_distribution() -> None:
    old = _zones([(100, 140)], effective=date(2026, 1, 1))
    new = _zones(
        [(100, 120), (120, 140)],
        effective=date(2026, 4, 1),
    )
    stream = [(at(0), 130.0)]

    old_result = calculate_activity_intensity_distribution(
        sport="running",
        as_of=date(2026, 3, 1),
        zones=old + new,
        hr_stream=stream,
        metric="heart_rate",
        sample_end=at(10),
    )
    new_result = calculate_activity_intensity_distribution(
        sport="running",
        as_of=AS_OF,
        zones=old + new,
        hr_stream=stream,
        metric="heart_rate",
        sample_end=at(10),
    )

    assert old_result.zone_effective_date == date(2026, 1, 1)
    assert new_result.zone_effective_date == date(2026, 4, 1)
    assert len(old_result.zone_times) == 1
    assert old_result.zone_times[0].seconds == pytest.approx(10.0)
    assert len(new_result.zone_times) == 2
    assert new_result.zone_times[0].seconds == 0.0
    assert new_result.zone_times[1].seconds == pytest.approx(10.0)


def test_latest_effective_snapshot_does_not_inherit_older_missing_bands() -> None:
    old = _zones([(100, 120), (120, 140)], effective=date(2026, 1, 1))
    new = _zones([(100, 120)], effective=date(2026, 4, 1))

    result = calculate_activity_intensity_distribution(
        sport="running",
        as_of=AS_OF,
        zones=old + new,
        hr_stream=[(at(0), 130.0)],
        metric="heart_rate",
        sample_end=at(10),
    )

    assert result.zone_effective_date == date(2026, 4, 1)
    assert len(result.zone_times) == 1
    assert result.zone_times[0].upper_bound == 120.0
    assert result.known_seconds == 0.0
    assert result.unclassified_seconds == pytest.approx(10.0)
    assert "unclassified_above_range" in result.missing_data


def test_no_zone_definitions_returns_reason_not_estimate() -> None:
    result = calculate_activity_intensity_distribution(
        sport="running",
        as_of=AS_OF,
        zones=[],
        hr_stream=[(at(0), 120.0)],
        metric="heart_rate",
        sample_end=at(10),
    )

    assert result.known_seconds == 0.0
    assert result.unclassified_seconds == pytest.approx(10.0)
    assert result.coverage == pytest.approx(0.0)
    assert "no_effective_zones" in result.missing_data


def test_sport_supported_metrics_normalises_raw_types() -> None:
    assert sport_supported_metrics("trailrun") == ("heart_rate", "pace")
    assert sport_supported_metrics("ride") == ("heart_rate",)
    assert sport_supported_metrics("weighttraining") == ()
    assert sport_supported_metrics("running") == ("heart_rate", "pace")


def test_average_metrics_are_not_accepted_or_returned() -> None:
    parameters = inspect.signature(calculate_activity_intensity_distribution).parameters
    assert "average_hr" not in parameters
    assert "average_pace" not in parameters

    fields = set(IntensityDistribution.__dataclass_fields__)
    assert "average_hr" not in fields
    assert "average_pace" not in fields
    assert fields.isdisjoint(
        {"recommendation", "diagnosis", "risk_score", "prescription", "advice"}
    )
