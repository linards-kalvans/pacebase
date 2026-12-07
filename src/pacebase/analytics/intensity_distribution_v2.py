"""Time-weighted intensity distribution from raw HR/pace streams.

This module is a deterministic, pure analytics component for section 2.2 of
the coaching-v2 performance specification. It is intentionally independent of
SQLite, MCP, and application services so a later integration layer can pass in
already-loaded domain data.

Design assumptions
------------------
* A stream sample's value is held until the next sample timestamp, but only for
  gaps at or below ``DEFAULT_MAX_SAMPLE_GAP_SECONDS`` (10 seconds) unless the
  caller overrides ``max_sample_gap_seconds``. Longer gaps are treated as
  recording pauses: the whole interval is ``unobserved`` with reason
  ``sample_gap_exceeds_threshold``. The value is never assumed to apply through
  a pause. The 10-second default accommodates normal 1-5 second run streams
  while excluding longer recording gaps; callers may lower it for denser data.
* Coarse sampling is reported with ``sample_count``,
  ``median_sample_interval_seconds``, and the ``coarse_sampling`` reason when
  the median consecutive sample interval exceeds 5 seconds. This is
  informational only: the gap threshold is never raised adaptively.
* Malformed or null timestamps reject the entire stream. The module never skips
  a bad row and bridges its neighbours, because that would invent an interval.
  With a requested window, the whole window is reported as ``unobserved`` with
  reason ``invalid_timestamps``.
* Each effective date is assumed to be a complete snapshot for its zone family.
  ``TrainingZone`` has no snapshot/group identity, so partial updates cannot be
  detected reliably. The selector never fills missing bands from an earlier
  date; gaps in the selected snapshot remain gaps and values there are
  ``unclassified``. No separate "partial snapshot" claim is made because the
  domain cannot support it.
* The final sample is held only when the caller supplies an explicit
  ``sample_end`` (typically the activity end), and the same gap threshold
  applies. No value is extrapolated beyond observed data.
* Samples must be strictly increasing in time. Out-of-order, duplicate, naive,
  or malformed timestamps are reported as missing-data reasons instead of being
  silently sorted or repaired.
* ``window_start``/``window_end`` define the requested observation window and
  therefore the primary coverage denominator. They must be supplied together.
  Time inside that window without stream coverage is reported as ``unobserved``
  rather than attributed to any zone. When no complete window is supplied,
  ``coverage_basis`` is ``"stream_span"`` and the denominator is the span from
  the first sample to the last sample or explicit ``sample_end``. That is not
  an activity-duration denominator, so callers must not compare it with
  window-based coverage as if the bases were identical.
* Zones are effective-dated. ``select_effective_zones`` chooses the latest
  compatible zone family (same zone type, method, unit, and source) effective
  on the requested date. Incompatible or ambiguous definitions are never
  merged. Caller-supplied ``EffectiveZoneSet`` objects are validated again at
  calculation time for mixed definitions, invalid bounds, and overlap.
* Zone bands are half-open: ``lower_bound <= value < upper_bound``. The upper
  bound of the highest band is inclusive. Gaps between bands, values below the
  first band, and values above the last band are ``unclassified``.
* ``zone_times`` and ``ZoneTime.zone_index`` use ascending numeric lower bound,
  not an intensity rank. For heart rate, ascending numeric order also ascends
  effort. For pace in ``s/km``, lower numbers are faster, so ascending numeric
  order runs from faster to slower; callers must not assume pace ``zone_index``
  0 is the easiest zone.
* Stream mapping is explicit: ``hr_stream`` corresponds to
  ``ActivityStream.type == "hr"`` / ``RunStreams.hr`` and is measured in
  ``bpm``; ``pace_stream`` corresponds to ``ActivityStream.type == "pace"`` /
  ``RunStreams.pace`` and is measured in ``s/km``. The module does not read
  database rows itself.
* Automatic metric selection is deterministic but session-relative. Each sport
  has an ordered candidate list: running ``("heart_rate", "pace")``; cycling,
  swimming, and walking/hiking ``("heart_rate",)``; strength and other none.
  The first candidate with both a non-empty stream and usable zones wins; then
  the first with a non-empty stream; then the first candidate. Callers
  aggregating a date range should pass ``metric`` explicitly so all activities
  use the same basis.
* Same-day zone revisions are not representable distinctly by the current
  domain ``TrainingZone`` entity, which has no revision identifier or intra-day
  ordering. Definitions sharing ``method``, ``unit``, and ``source`` on the
  same date are treated as one band set. Overlapping same-day definitions are
  rejected as ambiguous/invalid; the module never invents a revision order. To
  express a same-day revision, callers must disambiguate with method/source or
  use distinct effective dates.
* Time in zones is not a session classification. This module deliberately has
  no ``average_hr``/``average_pace`` input and cannot derive a distribution from
  aggregate metrics.
* Units are explicit. Heart-rate streams are beats per minute (``bpm``) and
  pace streams are seconds per kilometre (``s/km``). No unit conversion is
  performed.
* Sport policy is narrow and explicit: running supports heart-rate and pace
  zones; cycling, swimming, and walking/hiking support heart-rate zones only;
  strength and other categories have no supported stream distribution. Power
  streams are not retained by this platform and are not accepted.

Public interface
----------------
``sport_supported_metrics(sport)``
    Return the metrics this module will use for a sport category or raw
    provider activity type.

``select_effective_zones(zones, as_of, zone_type, unit=..., method=..., source=...)``
    Select one effective-dated, internally compatible zone family.

``calculate_time_in_zones(samples, zone_set=..., window_start=..., window_end=..., sample_end=..., max_sample_gap_seconds=...)``
    Low-level time weighting against a selected zone set.

``calculate_activity_intensity_distribution(sport, as_of, zones, hr_stream=..., pace_stream=..., max_sample_gap_seconds=..., ...)``
    Sport-aware wrapper that resolves the metric and effective zones and
    returns a single distribution result.

Missing-data reason codes
-------------------------
``ambiguous_zone_definition``
    More than one distinct zone family is effective on the requested date.
``coarse_sampling``
    Median consecutive sample interval exceeds 5 seconds. Informational only;
    no adaptive threshold change.
``inconsistent_zone_set``
    A caller-supplied zone set mixes zone type, unit, method, or source.
``invalid_samples``
    A stream entry is not a two-item ``(timestamp, value)`` pair.
``invalid_timestamps``
    A stream timestamp is malformed or null. The whole stream is rejected; no
    neighbouring samples are bridged across the rejected row.
``invalid_time_alignment``
    ``sample_end`` precedes the final sample timestamp.
``invalid_zone_bands``
    A selected band is non-finite, zero-width, or otherwise invalid.
``missing_values`` / ``non_numeric_values`` / ``non_finite_values`` /
``non_positive_values``
    Stream value problems. Affected intervals count as ``invalid_seconds``.
``no_effective_zones``
    No compatible zone family is effective on the requested date.
``no_observed_interval``
    Samples exist but no positive-duration interval can be evaluated.
``no_stream``
    The selected metric has no samples.
``non_monotonic_timestamps``
    Sample timestamps are not strictly increasing.
``overlapping_zone_bands``
    Selected bands overlap strictly.
``partial_coverage``
    Part of the requested window has no stream coverage.
``sample_gap_exceeds_threshold``
    An interval between samples, or from the final sample to ``sample_end``,
    exceeds ``max_sample_gap_seconds`` and is counted as ``unobserved``.
``unclassified_above_range`` / ``unclassified_below_range`` /
``unclassified_between_zones``
    A valid value falls outside or between defined bands.
``unsupported_metric_for_sport``
    The requested metric is not allowed for the sport.
``unsupported_sport``
    The sport has no supported stream distribution.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime
from itertools import pairwise
from statistics import median

from pacebase.domain.activity_categories import CATEGORY_ORDER, category_for_activity_type
from pacebase.domain.entities import TrainingZone

SCHEMA_VERSION = "1.0"
METHOD = "time_weighted_stream_zone_distribution_v1"

DEFAULT_MAX_SAMPLE_GAP_SECONDS = 10.0
COARSE_SAMPLING_INTERVAL_SECONDS = 5.0

HEART_RATE_METRIC = "heart_rate"
PACE_METRIC = "pace"
HEART_RATE_UNIT = "bpm"
PACE_UNIT = "s/km"

_METRIC_ZONE_TYPES = {
    HEART_RATE_METRIC: HEART_RATE_METRIC,
    PACE_METRIC: PACE_METRIC,
}
_METRIC_UNITS = {
    HEART_RATE_METRIC: HEART_RATE_UNIT,
    PACE_METRIC: PACE_UNIT,
}
_SPORT_METRICS: dict[str, tuple[str, ...]] = {
    "running": (HEART_RATE_METRIC, PACE_METRIC),
    "cycling": (HEART_RATE_METRIC,),
    "swimming": (HEART_RATE_METRIC,),
    "walking_hiking": (HEART_RATE_METRIC,),
    "strength": (),
    "other": (),
}
_BLOCKING_ZONE_REASONS = frozenset(
    {
        "ambiguous_zone_definition",
        "inconsistent_zone_set",
        "invalid_zone_bands",
        "overlapping_zone_bands",
    }
)


@dataclass(frozen=True, kw_only=True)
class EffectiveZoneSet:
    """One compatible, effective-dated family of zone bands.

    ``missing_data`` is non-empty when no usable zone family exists. In that
    case ``zones`` is empty; callers must not substitute defaults.
    """

    zone_type: str | None = None
    method: str | None = None
    unit: str | None = None
    source: str | None = None
    effective_date: date | None = None
    zones: tuple[TrainingZone, ...] = ()
    missing_data: tuple[str, ...] = ()

    @property
    def is_available(self) -> bool:
        """Return ``True`` only when usable bands were selected."""
        return bool(self.zones) and not self.missing_data


@dataclass(frozen=True, kw_only=True)
class ZoneTime:
    """Time attributed to one zone band, in ascending lower-bound order."""

    zone_index: int
    lower_bound: float
    upper_bound: float
    unit: str
    description: str | None = None
    seconds: float = 0.0
    fraction_of_known: float | None = None


@dataclass(frozen=True, kw_only=True)
class IntensityDistribution:
    """Time-weighted distribution plus explicit data-quality accounting.

    ``known_seconds`` + ``unclassified_seconds`` + ``invalid_seconds`` +
    ``unobserved_seconds`` equals ``total_seconds`` (up to floating-point
    rounding). ``observed_seconds`` is the part of the total covered by stream
    intervals and equals the sum of the first three counters.

    ``coverage`` is ``known_seconds / total_seconds`` when the total is
    positive, otherwise ``None``. It is zero when a window is requested but no
    usable intensity data exists. ``coverage_basis`` states the denominator:
    ``"window"`` when ``window_start``/``window_end`` were supplied,
    ``"stream_span"`` when the denominator is only first-sample-to-last-sample
    or explicit ``sample_end``, and ``None`` when no denominator exists.

    ``sample_count`` is the number of structurally accepted samples.
    ``median_sample_interval_seconds`` is the median of consecutive accepted
    sample timestamps (including long pauses), or ``None`` with fewer than two
    samples. Neither field changes the gap policy.
    """

    schema_version: str = SCHEMA_VERSION
    method: str = METHOD
    sport: str | None = None
    metric: str | None = None
    zone_type: str | None = None
    zone_method: str | None = None
    zone_source: str | None = None
    zone_effective_date: date | None = None
    unit: str | None = None
    insufficient_data: bool = True
    known_seconds: float = 0.0
    unclassified_seconds: float = 0.0
    invalid_seconds: float = 0.0
    unobserved_seconds: float = 0.0
    observed_seconds: float = 0.0
    total_seconds: float = 0.0
    coverage: float | None = None
    coverage_basis: str | None = None
    sample_count: int = 0
    median_sample_interval_seconds: float | None = None
    zone_times: tuple[ZoneTime, ...] = ()
    missing_data: tuple[str, ...] = ()


def _normalise_sport(sport: str) -> str:
    """Return a domain category for a category or raw provider activity type."""
    if not isinstance(sport, str):
        raise TypeError(f"sport must be a string, got {type(sport).__name__}")
    normalised = sport.strip().lower()
    if normalised in CATEGORY_ORDER:
        return normalised
    return category_for_activity_type(normalised)


def sport_supported_metrics(sport: str) -> tuple[str, ...]:
    """Return the stream metrics supported for ``sport``.

    ``sport`` may be a domain category (``"running"``) or a raw provider
    activity type (``"run"``, ``"trailrun"``, ``"ride"``, ...).
    """
    return _SPORT_METRICS[_normalise_sport(sport)]


def _unique_reasons(reasons: set[str]) -> tuple[str, ...]:
    return tuple(sorted(reasons))


def _require_date(value: object, name: str) -> date:
    if type(value) is not date:
        raise TypeError(f"{name} must be a date, got {type(value).__name__}")
    return value


def _require_aware(value: object, name: str) -> datetime:
    if not isinstance(value, datetime):
        raise TypeError(f"{name} must be a datetime, got {type(value).__name__}")
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware")
    return value


def _window_duration(
    window_start: datetime | None,
    window_end: datetime | None,
) -> float | None:
    """Validate a window pair and return its duration in seconds."""
    if (window_start is None) != (window_end is None):
        raise ValueError("window_start and window_end must be supplied together")
    if window_start is None or window_end is None:
        return None
    start = _require_aware(window_start, "window_start")
    end = _require_aware(window_end, "window_end")
    if start >= end:
        raise ValueError("window_start must be before window_end")
    return (end - start).total_seconds()


def _sorted_bands(zones: Sequence[TrainingZone]) -> tuple[TrainingZone, ...]:
    """Sort bands deterministically without changing their definitions."""
    return tuple(
        sorted(
            zones,
            key=lambda zone: (
                zone.lower_bound,
                zone.upper_bound,
                zone.description or "",
            ),
        )
    )


def _band_reasons(bands: Sequence[TrainingZone]) -> set[str]:
    """Validate band geometry independent of where the bands came from."""
    reasons: set[str] = set()
    for band in bands:
        if (
            not math.isfinite(band.lower_bound)
            or not math.isfinite(band.upper_bound)
            or band.lower_bound >= band.upper_bound
        ):
            reasons.add("invalid_zone_bands")
    for previous, following in pairwise(bands):
        if following.lower_bound < previous.upper_bound:
            reasons.add("overlapping_zone_bands")
    return reasons


def _caller_zone_set_reasons(
    zone_set: EffectiveZoneSet,
    bands: Sequence[TrainingZone],
) -> set[str]:
    """Validate a caller-supplied zone set before using it.

    ``EffectiveZoneSet`` is a public value object, so it can be constructed
    without going through ``select_effective_zones``. Re-check family
    consistency and band geometry rather than trusting the fields.
    """
    reasons = _band_reasons(bands)
    if not bands:
        if not zone_set.missing_data:
            reasons.add("no_effective_zones")
        return reasons

    families = {(band.zone_type, band.method, band.unit, band.source) for band in bands}
    if len(families) != 1:
        reasons.add("inconsistent_zone_set")
    for attribute in ("zone_type", "method", "unit", "source"):
        expected = getattr(zone_set, attribute)
        if expected is not None and any(getattr(band, attribute) != expected for band in bands):
            reasons.add("inconsistent_zone_set")
    return reasons


def select_effective_zones(
    zones: Sequence[TrainingZone],
    *,
    as_of: date,
    zone_type: str,
    unit: str | None = None,
    method: str | None = None,
    source: str | None = None,
) -> EffectiveZoneSet:
    """Select the latest compatible zone family effective on ``as_of``.

    Compatibility requires the same ``zone_type`` and, when supplied, matching
    ``unit``, ``method``, and ``source``. Among eligible definitions the latest
    ``effective_date`` wins. More than one distinct family on that date is
    ambiguous and returns no bands rather than merging definitions.

    Bands are validated for finite, positive-width, non-overlapping intervals.
    Invalid or overlapping definitions return no bands with a reason code.

    The latest effective date is assumed to be a complete snapshot for the
    selected family. ``TrainingZone`` has no snapshot identity, so partial
    updates cannot be detected. Missing bands are never copied from an earlier
    date; gaps in the selected snapshot remain gaps and produce
    ``unclassified`` time where values fall in them.
    """
    _require_date(as_of, "as_of")
    for zone in zones:
        if not isinstance(zone, TrainingZone):
            raise TypeError("zones must contain TrainingZone values")

    candidates = [
        zone
        for zone in zones
        if zone.zone_type == zone_type
        and zone.effective_date <= as_of
        and (unit is None or zone.unit == unit)
        and (method is None or zone.method == method)
        and (source is None or zone.source == source)
    ]
    if not candidates:
        return EffectiveZoneSet(
            zone_type=zone_type,
            unit=unit,
            method=method,
            source=source,
            missing_data=("no_effective_zones",),
        )

    latest_date = max(zone.effective_date for zone in candidates)
    current = [zone for zone in candidates if zone.effective_date == latest_date]
    families = {(zone.method, zone.unit, zone.source) for zone in current}
    if len(families) != 1:
        return EffectiveZoneSet(
            zone_type=zone_type,
            unit=unit,
            method=method,
            source=source,
            effective_date=latest_date,
            missing_data=("ambiguous_zone_definition",),
        )

    selected_method, selected_unit, selected_source = next(iter(families))
    bands = _sorted_bands(current)
    reasons = _band_reasons(bands)
    if reasons:
        return EffectiveZoneSet(
            zone_type=zone_type,
            method=selected_method,
            unit=selected_unit,
            source=selected_source,
            effective_date=latest_date,
            missing_data=_unique_reasons(reasons),
        )

    return EffectiveZoneSet(
        zone_type=zone_type,
        method=selected_method,
        unit=selected_unit,
        source=selected_source,
        effective_date=latest_date,
        zones=bands,
    )


def _coerce_value(raw: object) -> tuple[float | None, str | None]:
    """Return ``(positive_finite_value, reason)`` for one stream sample."""
    if raw is None:
        return None, "missing_values"
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None, "non_numeric_values"
    value = float(raw)
    if not math.isfinite(value):
        return None, "non_finite_values"
    if value <= 0:
        return None, "non_positive_values"
    return value, None


def _classify_value(value: float, bands: Sequence[TrainingZone]) -> tuple[int | None, str | None]:
    """Return a 0-based band index or an unclassified reason code."""
    if not bands:
        return None, "no_effective_zones"
    for index, band in enumerate(bands):
        if band.lower_bound <= value < band.upper_bound:
            return index, None
    if value == bands[-1].upper_bound:
        return len(bands) - 1, None
    if value < bands[0].lower_bound:
        return None, "unclassified_below_range"
    if value > bands[-1].upper_bound:
        return None, "unclassified_above_range"
    return None, "unclassified_between_zones"


def _zone_metadata(
    zone_set: EffectiveZoneSet,
    bands: Sequence[TrainingZone],
) -> tuple[str | None, str | None, str | None, date | None, str | None]:
    """Return zone type, method, source, effective date, and unit."""
    first = bands[0] if bands else None
    return (
        zone_set.zone_type or (first.zone_type if first else None),
        zone_set.method or (first.method if first else None),
        zone_set.source or (first.source if first else None),
        zone_set.effective_date,
        zone_set.unit or (first.unit if first else None),
    )


def _zone_times(
    bands: Sequence[TrainingZone],
    seconds_by_band: Sequence[float],
    known_seconds: float,
) -> tuple[ZoneTime, ...]:
    output: list[ZoneTime] = []
    for index, band in enumerate(bands):
        seconds = seconds_by_band[index]
        output.append(
            ZoneTime(
                zone_index=index,
                lower_bound=band.lower_bound,
                upper_bound=band.upper_bound,
                unit=band.unit,
                description=band.description,
                seconds=seconds,
                fraction_of_known=(seconds / known_seconds if known_seconds > 0 else None),
            )
        )
    return tuple(output)


def _result_without_intervals(
    *,
    zone_set: EffectiveZoneSet,
    bands: Sequence[TrainingZone],
    reasons: set[str],
    window_start: datetime | None,
    window_end: datetime | None,
) -> IntensityDistribution:
    """Build a result when no valid sample interval can be evaluated."""
    total = _window_duration(window_start, window_end) or 0.0
    if total > 0:
        reasons.add("partial_coverage")
    zone_type, zone_method, zone_source, effective_date, unit = _zone_metadata(zone_set, bands)
    return IntensityDistribution(
        zone_type=zone_type,
        zone_method=zone_method,
        zone_source=zone_source,
        zone_effective_date=effective_date,
        unit=unit,
        total_seconds=total,
        unobserved_seconds=total,
        coverage=0.0 if total > 0 else None,
        coverage_basis="window" if total > 0 else None,
        zone_times=_zone_times(bands, [0.0] * len(bands), 0.0),
        missing_data=_unique_reasons(reasons),
    )


def _require_positive_seconds(value: object, name: str) -> float:
    """Validate a positive, finite seconds parameter."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a number, got {type(value).__name__}")
    seconds = float(value)
    if not math.isfinite(seconds) or seconds <= 0:
        raise ValueError(f"{name} must be finite and positive")
    return seconds


def calculate_time_in_zones(
    samples: Sequence[tuple[datetime, float | None]],
    *,
    zone_set: EffectiveZoneSet,
    window_start: datetime | None = None,
    window_end: datetime | None = None,
    sample_end: datetime | None = None,
    max_sample_gap_seconds: float = DEFAULT_MAX_SAMPLE_GAP_SECONDS,
) -> IntensityDistribution:
    """Weight stream samples by elapsed time and assign each interval a zone.

    Each sample applies from its timestamp until the next sample. The final
    sample applies only until ``sample_end``; when ``sample_end`` is omitted it
    contributes no duration. ``window_start``/``window_end`` clip intervals and
    define the coverage denominator. ``sample_end`` must be aware of and must
    not precede the final sample.

    Any raw interval longer than ``max_sample_gap_seconds`` is treated as a
    recording pause: the clipped portion is counted as ``unobserved`` with
    reason ``sample_gap_exceeds_threshold``, never as known intensity. The
    threshold is applied to the original sample-to-sample gap before window
    clipping, so a long pause cannot be hidden by a short analysis window.
    """
    max_gap = _require_positive_seconds(max_sample_gap_seconds, "max_sample_gap_seconds")
    if not isinstance(zone_set, EffectiveZoneSet):
        raise TypeError("zone_set must be an EffectiveZoneSet")
    for band in zone_set.zones:
        if not isinstance(band, TrainingZone):
            raise TypeError("zone_set.zones must contain TrainingZone values")

    bands = _sorted_bands(zone_set.zones)
    reasons: set[str] = set(zone_set.missing_data)
    reasons.update(_caller_zone_set_reasons(zone_set, bands))
    if reasons & _BLOCKING_ZONE_REASONS:
        return _result_without_intervals(
            zone_set=zone_set,
            bands=(),
            reasons=reasons,
            window_start=window_start,
            window_end=window_end,
        )

    if sample_end is not None:
        _require_aware(sample_end, "sample_end")

    if not samples:
        reasons.add("no_stream")
        return _result_without_intervals(
            zone_set=zone_set,
            bands=bands,
            reasons=reasons,
            window_start=window_start,
            window_end=window_end,
        )

    normalised: list[tuple[datetime, float | None, str | None]] = []
    for sample in samples:
        if not isinstance(sample, (tuple, list)) or len(sample) != 2:
            reasons.add("invalid_samples")
            return _result_without_intervals(
                zone_set=zone_set,
                bands=bands,
                reasons=reasons,
                window_start=window_start,
                window_end=window_end,
            )
        timestamp, raw_value = sample
        if (
            not isinstance(timestamp, datetime)
            or timestamp.tzinfo is None
            or timestamp.utcoffset() is None
        ):
            reasons.add("invalid_timestamps")
            return _result_without_intervals(
                zone_set=zone_set,
                bands=bands,
                reasons=reasons,
                window_start=window_start,
                window_end=window_end,
            )
        value, value_reason = _coerce_value(raw_value)
        normalised.append((timestamp, value, value_reason))

    for previous, following in pairwise(normalised):
        if following[0] <= previous[0]:
            reasons.add("non_monotonic_timestamps")
            return _result_without_intervals(
                zone_set=zone_set,
                bands=bands,
                reasons=reasons,
                window_start=window_start,
                window_end=window_end,
            )

    sample_count = len(normalised)
    sample_intervals = [
        (following[0] - previous[0]).total_seconds() for previous, following in pairwise(normalised)
    ]
    median_sample_interval = median(sample_intervals) if sample_intervals else None
    if (
        median_sample_interval is not None
        and median_sample_interval > COARSE_SAMPLING_INTERVAL_SECONDS
    ):
        reasons.add("coarse_sampling")

    first_timestamp = normalised[0][0]
    last_timestamp = normalised[-1][0]
    if sample_end is not None and sample_end < last_timestamp:
        reasons.add("invalid_time_alignment")
        return _result_without_intervals(
            zone_set=zone_set,
            bands=bands,
            reasons=reasons,
            window_start=window_start,
            window_end=window_end,
        )

    window_total = _window_duration(window_start, window_end)
    if window_total is not None:
        total_seconds = window_total
    else:
        end = sample_end if sample_end is not None else last_timestamp
        total_seconds = max(0.0, (end - first_timestamp).total_seconds())

    known_seconds = 0.0
    unclassified_seconds = 0.0
    invalid_seconds = 0.0
    observed_seconds = 0.0
    seconds_by_band = [0.0] * len(bands)

    for index, (timestamp, value, value_reason) in enumerate(normalised):
        next_timestamp = normalised[index + 1][0] if index + 1 < len(normalised) else sample_end
        if next_timestamp is None:
            continue
        start = timestamp
        end = next_timestamp
        if window_start is not None and window_end is not None:
            if end <= window_start or start >= window_end:
                continue
            start = max(start, window_start)
            end = min(end, window_end)
        if end <= start:
            continue
        duration = (end - start).total_seconds()
        if duration <= 0:
            continue
        raw_gap_seconds = (next_timestamp - timestamp).total_seconds()
        if raw_gap_seconds > max_gap:
            reasons.add("sample_gap_exceeds_threshold")
            continue
        observed_seconds += duration

        if value is None:
            invalid_seconds += duration
            if value_reason is not None:
                reasons.add(value_reason)
            continue

        band_index, unclassified_reason = _classify_value(value, bands)
        if band_index is None:
            unclassified_seconds += duration
            if unclassified_reason is not None:
                reasons.add(unclassified_reason)
        else:
            known_seconds += duration
            seconds_by_band[band_index] += duration

    unobserved_seconds = max(0.0, total_seconds - observed_seconds)
    if unobserved_seconds > 0:
        reasons.add("partial_coverage")
    if observed_seconds <= 0:
        reasons.add("no_observed_interval")

    zone_type, zone_method, zone_source, effective_date, unit = _zone_metadata(zone_set, bands)
    return IntensityDistribution(
        zone_type=zone_type,
        zone_method=zone_method,
        zone_source=zone_source,
        zone_effective_date=effective_date,
        unit=unit,
        insufficient_data=known_seconds <= 0,
        known_seconds=known_seconds,
        unclassified_seconds=unclassified_seconds,
        invalid_seconds=invalid_seconds,
        unobserved_seconds=unobserved_seconds,
        observed_seconds=observed_seconds,
        total_seconds=total_seconds,
        coverage=known_seconds / total_seconds if total_seconds > 0 else None,
        coverage_basis=(
            "window" if window_total is not None else ("stream_span" if total_seconds > 0 else None)
        ),
        sample_count=sample_count,
        median_sample_interval_seconds=median_sample_interval,
        zone_times=_zone_times(bands, seconds_by_band, known_seconds),
        missing_data=_unique_reasons(reasons),
    )


def _unsupported_result(
    *,
    sport: str,
    metric: str | None,
    zone_type: str | None,
    unit: str | None,
    window_start: datetime | None,
    window_end: datetime | None,
    reasons: set[str],
) -> IntensityDistribution:
    total = _window_duration(window_start, window_end) or 0.0
    return IntensityDistribution(
        sport=sport,
        metric=metric,
        zone_type=zone_type,
        unit=unit,
        total_seconds=total,
        unobserved_seconds=total,
        coverage=0.0 if total > 0 else None,
        coverage_basis="window" if total > 0 else None,
        missing_data=_unique_reasons(reasons),
    )


def _resolve_metric_and_zones(
    *,
    sport: str,
    metric: str | None,
    as_of: date,
    zones: Sequence[TrainingZone],
    hr_stream: Sequence[tuple[datetime, float | None]],
    pace_stream: Sequence[tuple[datetime, float | None]],
    zone_method: str | None,
    zone_source: str | None,
) -> tuple[str | None, EffectiveZoneSet | None]:
    """Resolve the metric and its effective zone family.

    With an explicit metric, that metric is used and its missingness is
    reported. Without one, the first supported metric that has both a non-empty
    stream and usable zones wins; otherwise the first metric with a stream, then
    the first supported metric. Callers that need a consistent metric across
    sessions should pass ``metric`` explicitly.
    """
    allowed = _SPORT_METRICS[sport]
    if not allowed:
        return None, None
    if metric is not None:
        if metric not in _METRIC_ZONE_TYPES:
            raise ValueError(f"metric must be one of {sorted(_METRIC_ZONE_TYPES)}, got {metric!r}")
        if metric not in allowed:
            return metric, None
        zone_set = select_effective_zones(
            zones,
            as_of=as_of,
            zone_type=_METRIC_ZONE_TYPES[metric],
            unit=_METRIC_UNITS[metric],
            method=zone_method,
            source=zone_source,
        )
        return metric, zone_set

    streams = {
        HEART_RATE_METRIC: hr_stream,
        PACE_METRIC: pace_stream,
    }
    with_stream = [candidate for candidate in allowed if streams[candidate]]
    for candidate in with_stream:
        zone_set = select_effective_zones(
            zones,
            as_of=as_of,
            zone_type=_METRIC_ZONE_TYPES[candidate],
            unit=_METRIC_UNITS[candidate],
            method=zone_method,
            source=zone_source,
        )
        if zone_set.is_available:
            return candidate, zone_set
    candidate = with_stream[0] if with_stream else allowed[0]
    zone_set = select_effective_zones(
        zones,
        as_of=as_of,
        zone_type=_METRIC_ZONE_TYPES[candidate],
        unit=_METRIC_UNITS[candidate],
        method=zone_method,
        source=zone_source,
    )
    return candidate, zone_set


def calculate_activity_intensity_distribution(
    *,
    sport: str,
    as_of: date,
    zones: Sequence[TrainingZone],
    hr_stream: Sequence[tuple[datetime, float | None]] = (),
    pace_stream: Sequence[tuple[datetime, float | None]] = (),
    metric: str | None = None,
    window_start: datetime | None = None,
    window_end: datetime | None = None,
    sample_end: datetime | None = None,
    max_sample_gap_seconds: float = DEFAULT_MAX_SAMPLE_GAP_SECONDS,
    zone_method: str | None = None,
    zone_source: str | None = None,
) -> IntensityDistribution:
    """Compute one activity's time-weighted intensity distribution.

    ``sport`` accepts a domain category or raw provider activity type.
    ``as_of`` is the athlete-local date used to select effective zones; callers
    remain responsible for timezone conversion. ``hr_stream`` contains samples
    from ``ActivityStream.type == "hr"`` / ``RunStreams.hr`` in ``bpm``;
    ``pace_stream`` contains samples from ``ActivityStream.type == "pace"`` /
    ``RunStreams.pace`` in ``s/km``. ``metric`` may be supplied to keep a
    multi-activity analysis consistent; automatic selection follows the
    documented per-sport order. Gaps longer than ``max_sample_gap_seconds`` are
    excluded as recording pauses.
    """
    _require_date(as_of, "as_of")
    _require_positive_seconds(max_sample_gap_seconds, "max_sample_gap_seconds")
    if metric is not None and metric not in _METRIC_ZONE_TYPES:
        raise ValueError(f"metric must be one of {sorted(_METRIC_ZONE_TYPES)}, got {metric!r}")
    category = _normalise_sport(sport)
    allowed = _SPORT_METRICS[category]
    if not allowed:
        return _unsupported_result(
            sport=category,
            metric=metric,
            zone_type=None,
            unit=None,
            window_start=window_start,
            window_end=window_end,
            reasons={"unsupported_sport"},
        )

    resolved_metric, zone_set = _resolve_metric_and_zones(
        sport=category,
        metric=metric,
        as_of=as_of,
        zones=zones,
        hr_stream=hr_stream,
        pace_stream=pace_stream,
        zone_method=zone_method,
        zone_source=zone_source,
    )
    if zone_set is None:
        assert resolved_metric is not None
        return _unsupported_result(
            sport=category,
            metric=resolved_metric,
            zone_type=_METRIC_ZONE_TYPES[resolved_metric],
            unit=_METRIC_UNITS[resolved_metric],
            window_start=window_start,
            window_end=window_end,
            reasons={"unsupported_metric_for_sport"},
        )

    assert resolved_metric is not None
    samples = hr_stream if resolved_metric == HEART_RATE_METRIC else pace_stream
    distribution = calculate_time_in_zones(
        samples,
        zone_set=zone_set,
        window_start=window_start,
        window_end=window_end,
        sample_end=sample_end,
        max_sample_gap_seconds=max_sample_gap_seconds,
    )
    return replace(
        distribution,
        sport=category,
        metric=resolved_metric,
        zone_type=_METRIC_ZONE_TYPES[resolved_metric],
        unit=_METRIC_UNITS[resolved_metric],
    )
