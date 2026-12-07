"""Deterministic, bounded GPX route geometry and elevation analytics.

This module is a pure analytics layer. It consumes an already validated,
segment-preserving ``RouteGeometry`` and never parses or retains raw XML.
Construct the geometry in the adapter/application layer after the existing
``SafeGpxParser`` security gate. The existing parser intentionally flattens
track points into one GeoJSON LineString, which loses ``trkseg`` boundaries;
do not reconstruct segments from that flattened representation. Supply one
``RouteSegment`` per original GPX track segment instead.

Methods and limits
------------------
- Distance: 2D great-circle (haversine) distance using a mean Earth radius.
  Elevation change and ellipsoid shape are ignored.
- Elevation gain/loss: raw differences between adjacent track points with
  elevation, within a single segment. No smoothing or noise threshold is
  applied; GPS elevation noise can inflate both gain and loss.
- Segment boundaries: distance, elevation and gradients are never bridged
  across a segment gap. Gaps are excluded from total distance.
- Elevation profile: equal-distance bins summarising sampled points. Bins do
  not interpolate or resample; bins without an elevation sample return
  ``None`` elevations.
- Gradients: consecutive points are aggregated until at least
  ``MIN_GRADIENT_INTERVAL_M`` of horizontal distance is covered, then one
  endpoint gradient is recorded. This handles normal dense GPX sampling
  instead of discarding every short interval. Missing elevation breaks the
  aggregation window; a discarded tail is reported explicitly.
- Per-segment summaries: bounded one-entry-per-track-segment distance, ascent,
  descent, elevation coverage and gradient coverage. Original segment order is
  retained, including empty or single-point segments, so gaps are visible.
- Sustained features: contiguous runs meeting ``CLIMB_GRADIENT_PERCENT`` /
  ``DESCENT_GRADIENT_PERCENT``, at least ``MIN_SUSTAINED_DISTANCE_M`` long and
  at least ``MIN_SUSTAINED_ELEVATION_M`` of change. At most
  ``MAX_SUSTAINED_FEATURES`` are returned per direction, longest first.
- Bounds: at most ``MAX_SEGMENTS`` segments and ``MAX_ROUTE_POINTS`` points are
  accepted; the profile is capped at ``MAX_PROFILE_BINS`` bins. Output is a
  fixed small schema without coordinates or XML.
- Applied settings (bin count, thresholds, smoothing and gradient edges) are
  echoed in provenance so results are reproducible.

Official event measurements are echoed unchanged in ``official`` and compared
in ``official_vs_derived``; they are never overwritten by derived values.
No diagnosis, risk score, prescription or finish-time prediction is produced.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from itertools import pairwise

SCHEMA_VERSION = "1.1"
METHOD = "race_route_analysis_v2"
PROVENANCE_SOURCE = "caller_supplied_segmented_geometry"

DISTANCE_METHOD = "haversine_mean_earth_radius_2d"
ELEVATION_METHOD = "raw_adjacent_point_difference_no_smoothing"
PROFILE_METHOD = "equal_distance_bins_point_sample_summary"
GRADIENT_METHOD = "aggregated_endpoint_gradient_min_5m_window"
ELEVATION_SMOOTHING = "none"

EARTH_RADIUS_M = 6_371_008.8
MAX_ROUTE_POINTS = 50_000
MAX_SEGMENTS = 256
DEFAULT_PROFILE_BINS = 20
MAX_PROFILE_BINS = 100
MAX_OFFICIAL_SOURCE_CHARS = 200
MIN_GRADIENT_INTERVAL_M = 5.0
CLIMB_GRADIENT_PERCENT = 3.0
DESCENT_GRADIENT_PERCENT = -3.0
MIN_SUSTAINED_DISTANCE_M = 500.0
MIN_SUSTAINED_ELEVATION_M = 30.0
MAX_SUSTAINED_FEATURES = 5

_GRADIENT_BIN_EDGES: tuple[float, ...] = (
    -math.inf,
    -20.0,
    -10.0,
    -5.0,
    -2.0,
    2.0,
    5.0,
    10.0,
    20.0,
    math.inf,
)

_LIMITATIONS: tuple[str, ...] = (
    (
        "Distance is 2D great-circle (haversine) surface distance using a mean Earth "
        "radius; it ignores elevation change and ellipsoid shape."
    ),
    (
        "Elevation gain/loss uses raw adjacent track-point differences with no "
        "smoothing or noise threshold, so GPS elevation noise can inflate both."
    ),
    (
        "Track segment boundaries are preserved: distance, elevation and gradients are "
        "never bridged across a segment gap."
    ),
    (
        "Elevation profile bins summarise sampled points at equal distance intervals; "
        "they do not interpolate or resample."
    ),
    (
        "Gradients aggregate consecutive points until at least 5 m is covered; a "
        "shorter remaining tail is discarded and reported, and a missing elevation "
        "sample breaks the aggregation window."
    ),
    (
        "Sustained features use 3% gradient, 500 m length and 30 m elevation-change "
        "thresholds, and only the longest five per direction are returned."
    ),
    (
        "Surface, technicality, weather and aid stations cannot be inferred from "
        "geometry or elevation."
    ),
    (
        "Official event values are returned unchanged and compared; derived values "
        "never overwrite them."
    ),
    (
        "Per-segment summaries preserve input segment order; empty and single-point "
        "segments are reported rather than silently merged."
    ),
    (
        "Extreme finite coordinates or elevations that overflow analysis arithmetic "
        "are rejected instead of emitted as non-finite metrics."
    ),
)


class InvalidRouteGeometryError(ValueError):
    """Raised when route geometry is structurally invalid or non-finite."""


class InvalidRouteParameterError(ValueError):
    """Raised when an analysis parameter or official measurement is invalid."""


@dataclass(frozen=True, kw_only=True)
class RoutePoint:
    """One sampled route point. Coordinates are WGS84 degrees."""

    latitude: float
    longitude: float
    elevation_m: float | None = None


@dataclass(frozen=True, kw_only=True)
class RouteSegment:
    """One GPX track segment. Boundaries carry across calls unchanged."""

    points: tuple[RoutePoint, ...]


@dataclass(frozen=True, kw_only=True)
class RouteGeometry:
    """Segment-preserving route geometry supplied after safe GPX parsing."""

    segments: tuple[RouteSegment, ...]


@dataclass(frozen=True, kw_only=True)
class OfficialCourseMetrics:
    """Official event measurements, kept separate from derived values."""

    distance_m: float | None = None
    ascent_m: float | None = None
    source: str | None = None


@dataclass(frozen=True, kw_only=True)
class ElevationProfileBin:
    """Summary of sampled points in one equal-distance bin."""

    start_distance_m: float
    end_distance_m: float
    sample_count: int
    elevation_sample_count: int
    min_elevation_m: float | None
    max_elevation_m: float | None
    mean_elevation_m: float | None


@dataclass(frozen=True, kw_only=True)
class GradientBin:
    """Distance share in a fixed gradient band.

    ``lower_percent`` or ``upper_percent`` is ``None`` for an open-ended band.
    ``share`` is ``None`` when no gradient interval could be measured.
    """

    label: str
    lower_percent: float | None
    upper_percent: float | None
    distance_m: float
    share: float | None


@dataclass(frozen=True, kw_only=True)
class SustainedFeature:
    """A sustained climb or descent within one track segment."""

    kind: str
    start_distance_m: float
    end_distance_m: float
    distance_m: float
    elevation_change_m: float
    average_gradient_percent: float
    steepest_gradient_percent: float
    min_elevation_m: float
    max_elevation_m: float


@dataclass(frozen=True, kw_only=True)
class AppliedRouteSettings:
    """Settings actually applied, echoed for reproducibility."""

    profile_bins: int
    min_gradient_interval_m: float
    climb_gradient_percent: float
    descent_gradient_percent: float
    min_sustained_distance_m: float
    min_sustained_elevation_m: float
    max_sustained_features: int
    elevation_smoothing: str
    gradient_bin_edges_percent: tuple[float | None, ...]


@dataclass(frozen=True, kw_only=True)
class SegmentSummary:
    """Bounded per-track-segment summary. Original order is retained."""

    index: int
    start_distance_m: float
    end_distance_m: float
    distance_m: float
    point_count: int
    elevation_point_count: int
    elevation_gain_m: float | None
    elevation_loss_m: float | None
    min_elevation_m: float | None
    max_elevation_m: float | None
    elevation_coverage: float
    gradient_covered_distance_m: float
    gradient_coverage: float | None
    ignored_short_gradient_distance_m: float


@dataclass(frozen=True, kw_only=True)
class DerivedRouteMetrics:
    """Values computed from the supplied geometry only."""

    distance_m: float
    elevation_gain_m: float | None
    elevation_loss_m: float | None
    min_elevation_m: float | None
    max_elevation_m: float | None
    elevation_coverage: float
    gradient_covered_distance_m: float
    gradient_coverage: float | None
    ignored_short_gradient_distance_m: float


@dataclass(frozen=True, kw_only=True)
class MetricComparison:
    """Official versus derived value for one metric.

    ``difference`` is ``derived - official``. ``percent_difference`` is that
    difference as a percentage of the official value, or ``None`` when the
    official value is zero, the derived value is unavailable, or the
    percentage is not representable as a finite float.
    """

    metric: str
    official_value: float
    derived_value: float | None
    difference: float | None
    percent_difference: float | None


@dataclass(frozen=True, kw_only=True)
class RouteProvenance:
    """Provenance and version metadata without coordinates or raw XML."""

    source: str
    schema_version: str
    method: str
    distance_method: str
    elevation_method: str
    profile_method: str
    gradient_method: str
    point_count: int
    segment_count: int
    elevation_point_count: int
    settings: AppliedRouteSettings


@dataclass(frozen=True, kw_only=True)
class RouteAnalysisResult:
    """Bounded route analysis result with official/derived separation."""

    schema_version: str
    method: str
    provenance: RouteProvenance
    official: OfficialCourseMetrics | None
    derived: DerivedRouteMetrics
    segments: tuple[SegmentSummary, ...]
    profile: tuple[ElevationProfileBin, ...]
    gradient_distribution: tuple[GradientBin, ...]
    climbs: tuple[SustainedFeature, ...]
    descents: tuple[SustainedFeature, ...]
    official_vs_derived: tuple[MetricComparison, ...]
    missing_data: tuple[str, ...]
    limitations: tuple[str, ...]


@dataclass
class _GradeRun:
    kind: str
    start_distance_m: float
    end_distance_m: float
    distance_m: float
    elevation_change_m: float
    steepest_gradient_percent: float
    min_elevation_m: float
    max_elevation_m: float


def analyze_route(
    geometry: RouteGeometry,
    *,
    official: OfficialCourseMetrics | None = None,
    profile_bins: int = DEFAULT_PROFILE_BINS,
) -> RouteAnalysisResult:
    """Analyse route geometry into bounded, deterministic summaries.

    Raises ``InvalidRouteGeometryError`` for malformed, non-finite or
    out-of-range geometry and ``InvalidRouteParameterError`` for invalid
    parameters or official measurements.
    """
    segments = _validated_segments(geometry)
    bin_count = _validated_bin_count(profile_bins)
    validated_official = _validated_official(official)

    point_count = sum(len(segment.points) for segment in segments)
    elevation_values = [
        point.elevation_m
        for segment in segments
        for point in segment.points
        if point.elevation_m is not None
    ]
    elevation_point_count = len(elevation_values)
    elevation_coverage = (elevation_point_count / point_count) if point_count else 0.0

    elevation_gain, elevation_loss, has_elevation_interval = _elevation_changes(segments)
    segment_lengths = tuple(_segment_length(segment.points) for segment in segments)
    total_distance = _checked_sum(segment_lengths, "route distance")

    (
        profile,
        gradient_bins,
        climbs,
        descents,
        gradient_covered,
        ignored_short_gradient,
        segment_gradient_covered,
        segment_ignored_short,
        truncated,
    ) = _geometry_summaries(
        segments,
        segment_lengths=segment_lengths,
        total_distance=total_distance,
        bin_count=bin_count,
    )

    if elevation_values:
        min_elevation = min(elevation_values)
        max_elevation = max(elevation_values)
    else:
        min_elevation = None
        max_elevation = None

    gradient_coverage = (
        (gradient_covered / total_distance)
        if total_distance > 0.0 and elevation_point_count > 0
        else None
    )

    segment_summaries = _build_segment_summaries(
        segments,
        segment_lengths=segment_lengths,
        segment_gradient_covered=segment_gradient_covered,
        segment_ignored_short=segment_ignored_short,
    )
    empty_segment_count = sum(1 for summary in segment_summaries if summary.point_count == 0)
    single_point_segment_count = sum(1 for summary in segment_summaries if summary.point_count == 1)

    missing_data = _missing_data(
        empty_segment_count=empty_segment_count,
        single_point_segment_count=single_point_segment_count,
        point_count=point_count,
        elevation_point_count=elevation_point_count,
        has_elevation_interval=has_elevation_interval,
        total_distance=total_distance,
        gradient_covered=gradient_covered,
        ignored_short_gradient=ignored_short_gradient,
        truncated=truncated,
    )

    derived = DerivedRouteMetrics(
        distance_m=total_distance,
        elevation_gain_m=elevation_gain,
        elevation_loss_m=elevation_loss,
        min_elevation_m=min_elevation,
        max_elevation_m=max_elevation,
        elevation_coverage=elevation_coverage,
        gradient_covered_distance_m=gradient_covered,
        gradient_coverage=gradient_coverage,
        ignored_short_gradient_distance_m=ignored_short_gradient,
    )

    settings = _applied_settings(bin_count)
    return RouteAnalysisResult(
        schema_version=SCHEMA_VERSION,
        method=METHOD,
        provenance=RouteProvenance(
            source=PROVENANCE_SOURCE,
            schema_version=SCHEMA_VERSION,
            method=METHOD,
            distance_method=DISTANCE_METHOD,
            elevation_method=ELEVATION_METHOD,
            profile_method=PROFILE_METHOD,
            gradient_method=GRADIENT_METHOD,
            point_count=point_count,
            segment_count=len(segments),
            elevation_point_count=elevation_point_count,
            settings=settings,
        ),
        official=validated_official,
        derived=derived,
        segments=segment_summaries,
        profile=profile,
        gradient_distribution=gradient_bins,
        climbs=climbs,
        descents=descents,
        official_vs_derived=_comparisons(validated_official, derived),
        missing_data=missing_data,
        limitations=_LIMITATIONS,
    )


def _validated_segments(geometry: RouteGeometry) -> tuple[RouteSegment, ...]:
    if not isinstance(geometry, RouteGeometry):
        raise InvalidRouteGeometryError("geometry must be a RouteGeometry")
    raw_segments = geometry.segments
    if len(raw_segments) > MAX_SEGMENTS:
        raise InvalidRouteGeometryError(
            f"route exceeds {MAX_SEGMENTS} segments ({len(raw_segments)} received)"
        )

    total_points = 0
    for segment in raw_segments:
        if not isinstance(segment, RouteSegment):
            raise InvalidRouteGeometryError("each segment must be a RouteSegment")
        if total_points + len(segment.points) > MAX_ROUTE_POINTS:
            raise InvalidRouteGeometryError(f"route exceeds {MAX_ROUTE_POINTS} points")
        for point in segment.points:
            _validate_point(point)
        total_points += len(segment.points)

    if total_points < 2:
        raise InvalidRouteGeometryError("route requires at least two points")
    return tuple(raw_segments)


def _validate_point(point: RoutePoint) -> None:
    if not isinstance(point, RoutePoint):
        raise InvalidRouteGeometryError("each point must be a RoutePoint")
    latitude = _finite_number(point.latitude, "latitude")
    longitude = _finite_number(point.longitude, "longitude")
    if not -90.0 <= latitude <= 90.0:
        raise InvalidRouteGeometryError(f"latitude out of range: {latitude}")
    if not -180.0 <= longitude <= 180.0:
        raise InvalidRouteGeometryError(f"longitude out of range: {longitude}")
    if point.elevation_m is not None:
        _finite_number(point.elevation_m, "elevation_m")


def _finite_number(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise InvalidRouteGeometryError(f"{name} must be a finite number")
    try:
        number = float(value)
    except (OverflowError, TypeError, ValueError) as exc:
        raise InvalidRouteGeometryError(f"{name} must be a finite number") from exc
    if not math.isfinite(number):
        raise InvalidRouteGeometryError(f"{name} must be finite")
    return number


def _validated_bin_count(profile_bins: int) -> int:
    if isinstance(profile_bins, bool) or not isinstance(profile_bins, int):
        raise InvalidRouteParameterError("profile_bins must be an integer")
    if not 1 <= profile_bins <= MAX_PROFILE_BINS:
        raise InvalidRouteParameterError(f"profile_bins must be between 1 and {MAX_PROFILE_BINS}")
    return profile_bins


def _validated_official(
    official: OfficialCourseMetrics | None,
) -> OfficialCourseMetrics | None:
    if official is None:
        return None
    if not isinstance(official, OfficialCourseMetrics):
        raise InvalidRouteParameterError("official must be OfficialCourseMetrics")
    distance = _optional_measurement(official.distance_m, "official distance_m")
    ascent = _optional_measurement(official.ascent_m, "official ascent_m")
    return OfficialCourseMetrics(
        distance_m=distance,
        ascent_m=ascent,
        source=_validated_official_source(official.source),
    )


def _validated_official_source(source: str | None) -> str | None:
    if source is None:
        return None
    if not isinstance(source, str):
        raise InvalidRouteParameterError("official source must be a string or None")
    if not source.strip():
        raise InvalidRouteParameterError("official source must not be blank")
    if len(source) > MAX_OFFICIAL_SOURCE_CHARS:
        raise InvalidRouteParameterError(
            f"official source exceeds {MAX_OFFICIAL_SOURCE_CHARS} characters"
        )
    return source


def _optional_measurement(value: float | None, name: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise InvalidRouteParameterError(f"{name} must be a finite number")
    try:
        number = float(value)
    except (OverflowError, TypeError, ValueError) as exc:
        raise InvalidRouteParameterError(f"{name} must be a finite number") from exc
    if not math.isfinite(number):
        raise InvalidRouteParameterError(f"{name} must be finite")
    if number < 0.0:
        raise InvalidRouteParameterError(f"{name} must not be negative")
    return number


def _checked_finite(value: float, context: str) -> float:
    if not math.isfinite(value):
        raise InvalidRouteGeometryError(f"{context} overflows finite analysis")
    return value


def _checked_add(left: float, right: float, context: str) -> float:
    return _checked_finite(left + right, context)


def _checked_subtract(left: float, right: float, context: str) -> float:
    return _checked_finite(left - right, context)


def _checked_multiply(left: float, right: float, context: str) -> float:
    return _checked_finite(left * right, context)


def _checked_divide(left: float, right: float, context: str) -> float:
    return _checked_finite(left / right, context)


def _checked_sum(values: tuple[float, ...], context: str) -> float:
    total = 0.0
    for value in values:
        total = _checked_add(total, value, context)
    return total


def _elevation_changes(
    segments: tuple[RouteSegment, ...],
) -> tuple[float | None, float | None, bool]:
    gain = 0.0
    loss = 0.0
    has_interval = False
    for segment in segments:
        points = segment.points
        for previous, current in pairwise(points):
            if previous.elevation_m is None or current.elevation_m is None:
                continue
            delta = _checked_subtract(
                current.elevation_m,
                previous.elevation_m,
                "elevation difference",
            )
            if delta > 0.0:
                gain = _checked_add(gain, delta, "elevation gain")
            else:
                loss = _checked_add(loss, -delta, "elevation loss")
            has_interval = True
    if not has_interval:
        return None, None, False
    return gain, loss, True


def _segment_length(points: tuple[RoutePoint, ...]) -> float:
    total = 0.0
    for previous, current in pairwise(points):
        total = _checked_add(
            total,
            _haversine_m(
                previous.latitude,
                previous.longitude,
                current.latitude,
                current.longitude,
            ),
            "segment distance",
        )
    return total


def _segment_elevation_stats(
    points: tuple[RoutePoint, ...],
) -> tuple[float | None, float | None, float | None, float | None, int, bool]:
    gain = 0.0
    loss = 0.0
    has_interval = False
    minimum: float | None = None
    maximum: float | None = None
    elevation_count = 0
    for point in points:
        elevation = point.elevation_m
        if elevation is None:
            continue
        elevation_count += 1
        minimum = elevation if minimum is None else min(minimum, elevation)
        maximum = elevation if maximum is None else max(maximum, elevation)
    for previous, current in pairwise(points):
        if previous.elevation_m is None or current.elevation_m is None:
            continue
        delta = _checked_subtract(
            current.elevation_m,
            previous.elevation_m,
            "segment elevation difference",
        )
        if delta > 0.0:
            gain = _checked_add(gain, delta, "segment elevation gain")
        else:
            loss = _checked_add(loss, -delta, "segment elevation loss")
        has_interval = True
    if not has_interval:
        return None, None, minimum, maximum, elevation_count, False
    return gain, loss, minimum, maximum, elevation_count, True


def _build_segment_summaries(
    segments: tuple[RouteSegment, ...],
    *,
    segment_lengths: tuple[float, ...],
    segment_gradient_covered: tuple[float, ...],
    segment_ignored_short: tuple[float, ...],
) -> tuple[SegmentSummary, ...]:
    summaries: list[SegmentSummary] = []
    offset = 0.0
    for index, (segment, length, gradient_covered, ignored_short) in enumerate(
        zip(segments, segment_lengths, segment_gradient_covered, segment_ignored_short)
    ):
        points = segment.points
        point_count = len(points)
        gain, loss, minimum, maximum, elevation_count, _has_interval = _segment_elevation_stats(
            points
        )
        coverage = (elevation_count / point_count) if point_count else 0.0
        gradient_coverage = (
            (gradient_covered / length) if length > 0.0 and elevation_count else None
        )
        summaries.append(
            SegmentSummary(
                index=index,
                start_distance_m=offset,
                end_distance_m=_checked_add(offset, length, "segment end distance"),
                distance_m=length,
                point_count=point_count,
                elevation_point_count=elevation_count,
                elevation_gain_m=gain,
                elevation_loss_m=loss,
                min_elevation_m=minimum,
                max_elevation_m=maximum,
                elevation_coverage=coverage,
                gradient_covered_distance_m=gradient_covered,
                gradient_coverage=gradient_coverage,
                ignored_short_gradient_distance_m=ignored_short,
            )
        )
        offset = _checked_add(offset, length, "segment start distance")
    return tuple(summaries)


def _applied_settings(bin_count: int) -> AppliedRouteSettings:
    return AppliedRouteSettings(
        profile_bins=bin_count,
        min_gradient_interval_m=MIN_GRADIENT_INTERVAL_M,
        climb_gradient_percent=CLIMB_GRADIENT_PERCENT,
        descent_gradient_percent=DESCENT_GRADIENT_PERCENT,
        min_sustained_distance_m=MIN_SUSTAINED_DISTANCE_M,
        min_sustained_elevation_m=MIN_SUSTAINED_ELEVATION_M,
        max_sustained_features=MAX_SUSTAINED_FEATURES,
        elevation_smoothing=ELEVATION_SMOOTHING,
        gradient_bin_edges_percent=tuple(
            edge if math.isfinite(edge) else None for edge in _GRADIENT_BIN_EDGES
        ),
    )


def _haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    delta_phi = math.radians(lat2 - lat1)
    delta_lambda = math.radians(lon2 - lon1)
    a = (
        math.sin(delta_phi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(delta_lambda / 2.0) ** 2
    )
    a = min(1.0, max(0.0, a))
    return 2.0 * EARTH_RADIUS_M * math.asin(math.sqrt(a))


def _geometry_summaries(
    segments: tuple[RouteSegment, ...],
    *,
    segment_lengths: tuple[float, ...],
    total_distance: float,
    bin_count: int,
) -> tuple[
    tuple[ElevationProfileBin, ...],
    tuple[GradientBin, ...],
    tuple[SustainedFeature, ...],
    tuple[SustainedFeature, ...],
    float,
    float,
    tuple[float, ...],
    tuple[float, ...],
    bool,
]:
    sample_counts = [0] * bin_count
    elevation_counts = [0] * bin_count
    elevation_sums = [0.0] * bin_count
    elevation_mins = [math.inf] * bin_count
    elevation_maxs = [-math.inf] * bin_count
    gradient_distances = [0.0] * (len(_GRADIENT_BIN_EDGES) - 1)

    climbs: list[SustainedFeature] = []
    descents: list[SustainedFeature] = []
    segment_gradient_covered: list[float] = []
    segment_ignored_short: list[float] = []
    gradient_covered = 0.0
    ignored_short = 0.0
    offset = 0.0

    for segment, segment_length in zip(segments, segment_lengths):
        points = segment.points
        current_distance = offset
        segment_covered = 0.0
        segment_ignored = 0.0

        if not points:
            segment_gradient_covered.append(0.0)
            segment_ignored_short.append(0.0)
            offset = _checked_add(offset, segment_length, "route distance")
            continue

        _accumulate_profile_point(
            points[0],
            current_distance,
            total_distance=total_distance,
            bin_count=bin_count,
            sample_counts=sample_counts,
            elevation_counts=elevation_counts,
            elevation_sums=elevation_sums,
            elevation_mins=elevation_mins,
            elevation_maxs=elevation_maxs,
        )

        run: _GradeRun | None = None
        window_start_elevation: float | None = points[0].elevation_m
        window_start_distance = current_distance
        window_distance = 0.0
        window_min_elevation = window_start_elevation
        window_max_elevation = window_start_elevation

        for previous, current in pairwise(points):
            horizontal = _haversine_m(
                previous.latitude,
                previous.longitude,
                current.latitude,
                current.longitude,
            )
            previous_distance = current_distance
            current_distance = _checked_add(
                current_distance,
                horizontal,
                "route distance",
            )
            _accumulate_profile_point(
                current,
                current_distance,
                total_distance=total_distance,
                bin_count=bin_count,
                sample_counts=sample_counts,
                elevation_counts=elevation_counts,
                elevation_sums=elevation_sums,
                elevation_mins=elevation_mins,
                elevation_maxs=elevation_maxs,
            )

            previous_elevation = previous.elevation_m
            current_elevation = current.elevation_m
            if previous_elevation is None or current_elevation is None:
                _flush_run(run, climbs, descents)
                run = None
                window_start_elevation = current_elevation
                window_start_distance = current_distance
                window_distance = 0.0
                window_min_elevation = current_elevation
                window_max_elevation = current_elevation
                continue

            if window_start_elevation is None:
                window_start_elevation = previous_elevation
                window_start_distance = previous_distance
                window_distance = 0.0
                window_min_elevation = previous_elevation
                window_max_elevation = previous_elevation

            window_distance = _checked_add(
                window_distance,
                horizontal,
                "gradient window distance",
            )
            window_min_elevation = (
                current_elevation
                if window_min_elevation is None
                else min(window_min_elevation, current_elevation)
            )
            window_max_elevation = (
                current_elevation
                if window_max_elevation is None
                else max(window_max_elevation, current_elevation)
            )
            if window_distance < MIN_GRADIENT_INTERVAL_M:
                continue

            delta_elevation = _checked_subtract(
                current_elevation,
                window_start_elevation,
                "gradient elevation change",
            )
            gradient = _checked_multiply(
                _checked_divide(
                    delta_elevation,
                    window_distance,
                    "gradient",
                ),
                100.0,
                "gradient percent",
            )
            gradient_covered = _checked_add(
                gradient_covered,
                window_distance,
                "gradient covered distance",
            )
            segment_covered = _checked_add(
                segment_covered,
                window_distance,
                "segment gradient covered distance",
            )
            gradient_index = _gradient_bin_index(gradient)
            gradient_distances[gradient_index] = _checked_add(
                gradient_distances[gradient_index],
                window_distance,
                "gradient bin distance",
            )

            if gradient >= CLIMB_GRADIENT_PERCENT:
                kind = "climb"
            elif gradient <= DESCENT_GRADIENT_PERCENT:
                kind = "descent"
            else:
                _flush_run(run, climbs, descents)
                run = None
                window_start_elevation = current_elevation
                window_start_distance = current_distance
                window_distance = 0.0
                window_min_elevation = current_elevation
                window_max_elevation = current_elevation
                continue

            minimum = (
                window_min_elevation if window_min_elevation is not None else current_elevation
            )
            maximum = (
                window_max_elevation if window_max_elevation is not None else current_elevation
            )
            if run is None or run.kind != kind:
                _flush_run(run, climbs, descents)
                run = _GradeRun(
                    kind=kind,
                    start_distance_m=window_start_distance,
                    end_distance_m=current_distance,
                    distance_m=window_distance,
                    elevation_change_m=delta_elevation,
                    steepest_gradient_percent=gradient,
                    min_elevation_m=minimum,
                    max_elevation_m=maximum,
                )
            else:
                run.end_distance_m = current_distance
                run.distance_m = _checked_add(
                    run.distance_m,
                    window_distance,
                    "sustained feature distance",
                )
                run.elevation_change_m = _checked_add(
                    run.elevation_change_m,
                    delta_elevation,
                    "sustained feature elevation change",
                )
                if kind == "climb":
                    run.steepest_gradient_percent = max(run.steepest_gradient_percent, gradient)
                else:
                    run.steepest_gradient_percent = min(run.steepest_gradient_percent, gradient)
                run.min_elevation_m = min(run.min_elevation_m, minimum)
                run.max_elevation_m = max(run.max_elevation_m, maximum)

            window_start_elevation = current_elevation
            window_start_distance = current_distance
            window_distance = 0.0
            window_min_elevation = current_elevation
            window_max_elevation = current_elevation

        if window_start_elevation is not None and window_distance > 0.0:
            segment_ignored = _checked_add(
                segment_ignored,
                window_distance,
                "ignored short gradient distance",
            )
            ignored_short = _checked_add(
                ignored_short,
                window_distance,
                "ignored short gradient distance",
            )
        _flush_run(run, climbs, descents)
        segment_gradient_covered.append(segment_covered)
        segment_ignored_short.append(segment_ignored)
        offset = _checked_add(offset, segment_length, "route distance")

    truncated = len(climbs) > MAX_SUSTAINED_FEATURES or len(descents) > MAX_SUSTAINED_FEATURES
    climbs.sort(key=lambda feature: (-feature.distance_m, feature.start_distance_m))
    descents.sort(key=lambda feature: (-feature.distance_m, feature.start_distance_m))

    profile = _build_profile(
        total_distance=total_distance,
        bin_count=bin_count,
        sample_counts=sample_counts,
        elevation_counts=elevation_counts,
        elevation_sums=elevation_sums,
        elevation_mins=elevation_mins,
        elevation_maxs=elevation_maxs,
    )
    gradient_bins = _build_gradient_bins(gradient_distances, gradient_covered)
    return (
        profile,
        gradient_bins,
        tuple(climbs[:MAX_SUSTAINED_FEATURES]),
        tuple(descents[:MAX_SUSTAINED_FEATURES]),
        gradient_covered,
        ignored_short,
        tuple(segment_gradient_covered),
        tuple(segment_ignored_short),
        truncated,
    )


def _accumulate_profile_point(
    point: RoutePoint,
    distance: float,
    *,
    total_distance: float,
    bin_count: int,
    sample_counts: list[int],
    elevation_counts: list[int],
    elevation_sums: list[float],
    elevation_mins: list[float],
    elevation_maxs: list[float],
) -> None:
    if total_distance <= 0.0:
        return
    index = int((distance / total_distance) * bin_count)
    if index >= bin_count:
        index = bin_count - 1
    index = max(index, 0)
    sample_counts[index] += 1
    elevation = point.elevation_m
    if elevation is not None:
        elevation_counts[index] += 1
        elevation_sums[index] = _checked_add(
            elevation_sums[index],
            elevation,
            "elevation profile sum",
        )
        elevation_mins[index] = min(elevation_mins[index], elevation)
        elevation_maxs[index] = max(elevation_maxs[index], elevation)


def _build_profile(
    *,
    total_distance: float,
    bin_count: int,
    sample_counts: list[int],
    elevation_counts: list[int],
    elevation_sums: list[float],
    elevation_mins: list[float],
    elevation_maxs: list[float],
) -> tuple[ElevationProfileBin, ...]:
    if total_distance <= 0.0:
        return ()
    width = _checked_divide(total_distance, float(bin_count), "profile bin width")
    bins: list[ElevationProfileBin] = []
    for index in range(bin_count):
        elevation_count = elevation_counts[index]
        if elevation_count:
            minimum: float | None = float(elevation_mins[index])
            maximum: float | None = float(elevation_maxs[index])
            mean: float | None = _checked_divide(
                elevation_sums[index],
                float(elevation_count),
                "elevation profile mean",
            )
        else:
            minimum = None
            maximum = None
            mean = None
        bins.append(
            ElevationProfileBin(
                start_distance_m=index * width,
                end_distance_m=(index + 1) * width,
                sample_count=sample_counts[index],
                elevation_sample_count=elevation_count,
                min_elevation_m=minimum,
                max_elevation_m=maximum,
                mean_elevation_m=mean,
            )
        )
    return tuple(bins)


def _gradient_bin_index(gradient: float) -> int:
    for index in range(len(_GRADIENT_BIN_EDGES) - 1):
        lower = _GRADIENT_BIN_EDGES[index]
        upper = _GRADIENT_BIN_EDGES[index + 1]
        if lower <= gradient < upper:
            return index
    return len(_GRADIENT_BIN_EDGES) - 2


def _build_gradient_bins(
    gradient_distances: list[float],
    gradient_covered: float,
) -> tuple[GradientBin, ...]:
    bins: list[GradientBin] = []
    for index, distance in enumerate(gradient_distances):
        lower = _GRADIENT_BIN_EDGES[index]
        upper = _GRADIENT_BIN_EDGES[index + 1]
        lower_value = lower if math.isfinite(lower) else None
        upper_value = upper if math.isfinite(upper) else None
        if lower_value is None:
            label = f"< {upper:g}%"
        elif upper_value is None:
            label = f">= {lower:g}%"
        else:
            label = f"{lower:g}% to {upper:g}%"
        share = (distance / gradient_covered) if gradient_covered > 0.0 else None
        bins.append(
            GradientBin(
                label=label,
                lower_percent=lower_value,
                upper_percent=upper_value,
                distance_m=distance,
                share=share,
            )
        )
    return tuple(bins)


def _flush_run(
    run: _GradeRun | None,
    climbs: list[SustainedFeature],
    descents: list[SustainedFeature],
) -> None:
    if run is None:
        return
    if (
        run.distance_m < MIN_SUSTAINED_DISTANCE_M
        or abs(run.elevation_change_m) < MIN_SUSTAINED_ELEVATION_M
    ):
        return
    feature = SustainedFeature(
        kind=run.kind,
        start_distance_m=run.start_distance_m,
        end_distance_m=run.end_distance_m,
        distance_m=run.distance_m,
        elevation_change_m=run.elevation_change_m,
        average_gradient_percent=_checked_multiply(
            _checked_divide(
                run.elevation_change_m,
                run.distance_m,
                "sustained feature gradient",
            ),
            100.0,
            "sustained feature gradient percent",
        ),
        steepest_gradient_percent=run.steepest_gradient_percent,
        min_elevation_m=run.min_elevation_m,
        max_elevation_m=run.max_elevation_m,
    )
    if run.kind == "climb":
        climbs.append(feature)
    else:
        descents.append(feature)


def _missing_data(
    *,
    empty_segment_count: int,
    single_point_segment_count: int,
    point_count: int,
    elevation_point_count: int,
    has_elevation_interval: bool,
    total_distance: float,
    gradient_covered: float,
    ignored_short_gradient: float,
    truncated: bool,
) -> tuple[str, ...]:
    missing: list[str] = []
    if empty_segment_count:
        missing.append("empty_segments")
    if single_point_segment_count:
        missing.append("single_point_segments")
    if elevation_point_count == 0:
        missing.append("elevation_missing")
    elif elevation_point_count < point_count:
        missing.append("elevation_partial")
    if elevation_point_count and not has_elevation_interval:
        missing.append("elevation_intervals_missing")
    if total_distance <= 0.0:
        missing.append("route_distance_zero")
    if elevation_point_count:
        if gradient_covered <= 0.0:
            missing.append("gradient_intervals_missing")
        else:
            unaccounted = total_distance - gradient_covered - ignored_short_gradient
            tolerance = max(1e-6, total_distance * 1e-12)
            if unaccounted > tolerance:
                missing.append("gradient_coverage_partial")
    if ignored_short_gradient > 0.0:
        missing.append("short_gradient_intervals_ignored")
    if truncated:
        missing.append("sustained_features_truncated")
    return tuple(missing)


def _comparisons(
    official: OfficialCourseMetrics | None,
    derived: DerivedRouteMetrics,
) -> tuple[MetricComparison, ...]:
    if official is None:
        return ()
    comparisons: list[MetricComparison] = []
    if official.distance_m is not None:
        comparisons.append(
            _comparison(
                "distance_m",
                official.distance_m,
                derived.distance_m,
            )
        )
    if official.ascent_m is not None:
        comparisons.append(
            _comparison(
                "ascent_m",
                official.ascent_m,
                derived.elevation_gain_m,
            )
        )
    return tuple(comparisons)


def _comparison(
    metric: str,
    official_value: float,
    derived_value: float | None,
) -> MetricComparison:
    if derived_value is None:
        return MetricComparison(
            metric=metric,
            official_value=official_value,
            derived_value=None,
            difference=None,
            percent_difference=None,
        )
    difference = derived_value - official_value
    percent: float | None = None
    if official_value != 0.0:
        candidate = (difference / official_value) * 100.0
        if math.isfinite(candidate):
            percent = candidate
    return MetricComparison(
        metric=metric,
        official_value=official_value,
        derived_value=derived_value,
        difference=difference,
        percent_difference=percent,
    )
