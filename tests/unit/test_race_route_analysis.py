"""Unit tests for deterministic, bounded race-route analysis.

Covers synthetic flat/climbing/descending routes, short routes, missing and
partial elevation, multiple track segments, invalid/non-finite geometry,
input/output bounds, official-versus-derived separation, absence of raw XML
or coordinates in results, and the existing safe GPX parser's malformed/
malicious/oversized rejection (security is not reimplemented here).
"""

from __future__ import annotations

import dataclasses
import json
import math
from pathlib import Path

import gpxpy
import pytest

from pacebase.adapters.gpx.parser import InvalidGpxError, SafeGpxParser
from pacebase.analytics.race_route_analysis import (
    MAX_OFFICIAL_SOURCE_CHARS,
    MAX_PROFILE_BINS,
    MAX_ROUTE_POINTS,
    MAX_SEGMENTS,
    MAX_SUSTAINED_FEATURES,
    MIN_GRADIENT_INTERVAL_M,
    PROVENANCE_SOURCE,
    SCHEMA_VERSION,
    InvalidRouteGeometryError,
    InvalidRouteParameterError,
    OfficialCourseMetrics,
    RouteGeometry,
    RoutePoint,
    RouteSegment,
    analyze_route,
)

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "gpx"


def _point(latitude: float, longitude: float, elevation_m: float | None) -> RoutePoint:
    return RoutePoint(
        latitude=latitude,
        longitude=longitude,
        elevation_m=elevation_m,
    )


def _segment(points: tuple[RoutePoint, ...]) -> RouteSegment:
    return RouteSegment(points=points)


def _geometry(segments: tuple[RouteSegment, ...]) -> RouteGeometry:
    return RouteGeometry(segments=segments)


def _climbing_segment(
    *,
    latitude: float,
    point_count: int = 11,
    elevation_step_m: float = 10.0,
) -> RouteSegment:
    points = tuple(
        _point(
            latitude,
            11.0 + index * 0.001,
            100.0 + index * elevation_step_m,
        )
        for index in range(point_count)
    )
    return _segment(points)


def _segments_from_validated_gpx(xml: str) -> tuple[RouteSegment, ...]:
    """Validate with SafeGpxParser, then retain gpxpy track-segment boundaries.

    The production analytics module never parses XML. This helper models the
    intended adapter/application boundary: the existing safe parser is the
    security gate, while segment-preserving geometry is reconstructed from
    gpxpy before it is handed to ``analyze_route``.
    """
    SafeGpxParser().parse(xml)
    gpx = gpxpy.parse(xml)
    segments: list[RouteSegment] = []
    for track in gpx.tracks:
        for segment in track.segments:
            if not segment.points:
                continue
            segments.append(
                _segment(
                    tuple(
                        _point(
                            float(point.latitude),
                            float(point.longitude),
                            point.elevation,
                        )
                        for point in segment.points
                    )
                )
            )
    return tuple(segments)


# ---------------------------------------------------------------------------
# Synthetic profiles
# ---------------------------------------------------------------------------


def test_flat_route_has_distance_profile_and_zero_gain() -> None:
    points = tuple(_point(47.0, 11.0 + index * 0.001, 500.0) for index in range(4))
    result = analyze_route(_geometry((_segment(points),)))

    assert 220.0 < result.derived.distance_m < 235.0
    assert result.derived.elevation_gain_m == pytest.approx(0.0)
    assert result.derived.elevation_loss_m == pytest.approx(0.0)
    assert result.derived.min_elevation_m == pytest.approx(500.0)
    assert result.derived.max_elevation_m == pytest.approx(500.0)
    assert result.derived.elevation_coverage == pytest.approx(1.0)
    assert len(result.profile) == 20
    assert result.climbs == ()
    assert result.descents == ()
    assert result.derived.gradient_coverage == pytest.approx(1.0)

    flat_bin = next(bin_ for bin_ in result.gradient_distribution if bin_.label == "-2% to 2%")
    assert flat_bin.share == pytest.approx(1.0)


def test_climbing_route_reports_gain_and_sustained_climb() -> None:
    result = analyze_route(_geometry((_climbing_segment(latitude=47.0),)))

    assert 700.0 < result.derived.distance_m < 800.0
    assert result.derived.elevation_gain_m == pytest.approx(100.0)
    assert result.derived.elevation_loss_m == pytest.approx(0.0)
    assert result.derived.min_elevation_m == pytest.approx(100.0)
    assert result.derived.max_elevation_m == pytest.approx(200.0)
    assert len(result.climbs) == 1
    assert result.climbs[0].kind == "climb"
    assert result.climbs[0].distance_m > 500.0
    assert result.climbs[0].elevation_change_m == pytest.approx(100.0)
    assert result.climbs[0].average_gradient_percent > 3.0
    assert result.descents == ()
    assert sum(bin_.distance_m for bin_ in result.gradient_distribution) == pytest.approx(
        result.derived.gradient_covered_distance_m
    )


def test_descending_route_reports_sustained_descent() -> None:
    points = tuple(_point(47.0, 11.0 + index * 0.001, 300.0 - index * 10.0) for index in range(11))
    result = analyze_route(_geometry((_segment(points),)))

    assert result.derived.elevation_gain_m == pytest.approx(0.0)
    assert result.derived.elevation_loss_m == pytest.approx(100.0)
    assert len(result.descents) == 1
    assert result.descents[0].kind == "descent"
    assert result.descents[0].elevation_change_m == pytest.approx(-100.0)
    assert result.climbs == ()


def test_short_route_returns_distance_but_no_sustained_feature() -> None:
    points = (_point(0.0, 0.0, 10.0), _point(0.0, 0.001, 20.0))
    result = analyze_route(_geometry((_segment(points),)))

    assert result.derived.distance_m > 100.0
    assert result.derived.distance_m < 120.0
    assert result.derived.elevation_gain_m == pytest.approx(10.0)
    assert len(result.profile) == 20
    assert result.climbs == ()
    assert result.derived.gradient_coverage == pytest.approx(1.0)


def test_short_gradient_tail_is_reported() -> None:
    points = (_point(0.0, 0.0, 0.0), _point(0.0, 0.00002, 10.0))
    result = analyze_route(_geometry((_segment(points),)))

    assert result.derived.distance_m > 0.0
    assert result.derived.distance_m < MIN_GRADIENT_INTERVAL_M
    assert result.derived.gradient_covered_distance_m == pytest.approx(0.0)
    assert result.derived.gradient_coverage == pytest.approx(0.0)
    assert result.derived.ignored_short_gradient_distance_m == pytest.approx(
        result.derived.distance_m
    )
    assert result.segments[0].ignored_short_gradient_distance_m == pytest.approx(
        result.derived.distance_m
    )
    assert "short_gradient_intervals_ignored" in result.missing_data
    assert "gradient_intervals_missing" in result.missing_data
    assert all(bin_.share is None for bin_ in result.gradient_distribution)


def test_zero_distance_duplicate_points_do_not_divide_by_zero() -> None:
    duplicate = _point(0.0, 0.0, 100.0)
    points = (duplicate, _point(0.0, 0.0, 110.0), _point(0.0, 0.0, 110.0))
    result = analyze_route(_geometry((_segment(points),)))

    assert result.derived.distance_m == pytest.approx(0.0)
    assert result.profile == ()
    assert result.derived.gradient_coverage is None
    assert result.derived.gradient_covered_distance_m == pytest.approx(0.0)
    assert result.derived.ignored_short_gradient_distance_m == pytest.approx(0.0)
    assert result.derived.elevation_gain_m == pytest.approx(10.0)
    assert result.derived.elevation_loss_m == pytest.approx(0.0)
    assert result.climbs == ()
    assert result.descents == ()
    assert "route_distance_zero" in result.missing_data
    assert result.segments[0].distance_m == pytest.approx(0.0)
    assert result.segments[0].gradient_coverage is None


def test_dense_sub_five_metre_sampling_still_produces_gradients() -> None:
    points = tuple(
        _point(47.0, 11.0 + index * 0.000005, 100.0 + index * 0.1) for index in range(1500)
    )
    result = analyze_route(_geometry((_segment(points),)))

    assert result.derived.distance_m > 500.0
    assert result.derived.gradient_covered_distance_m > 500.0
    assert result.derived.gradient_coverage is not None
    assert result.derived.gradient_coverage > 0.95
    assert result.derived.ignored_short_gradient_distance_m < MIN_GRADIENT_INTERVAL_M
    assert result.segments[0].gradient_coverage is not None
    assert result.segments[0].gradient_coverage > 0.95
    assert len(result.climbs) == 1
    assert result.climbs[0].distance_m > 500.0
    assert "gradient_intervals_missing" not in result.missing_data
    assert "gradient_coverage_partial" not in result.missing_data


# ---------------------------------------------------------------------------
# Missing / partial elevation
# ---------------------------------------------------------------------------


def test_partial_elevation_does_not_interpolate_or_zero_fill() -> None:
    elevations = (100.0, None, 120.0, None, 140.0)
    points = tuple(
        _point(0.0, index * 0.001, elevation) for index, elevation in enumerate(elevations)
    )
    result = analyze_route(_geometry((_segment(points),)))

    assert result.derived.elevation_coverage == pytest.approx(3 / 5)
    assert result.derived.elevation_gain_m is None
    assert result.derived.elevation_loss_m is None
    assert result.derived.min_elevation_m == pytest.approx(100.0)
    assert result.derived.max_elevation_m == pytest.approx(140.0)
    assert result.derived.gradient_covered_distance_m == pytest.approx(0.0)
    assert result.derived.gradient_coverage == pytest.approx(0.0)
    assert "elevation_partial" in result.missing_data
    assert "elevation_intervals_missing" in result.missing_data
    assert "gradient_intervals_missing" in result.missing_data
    assert any(bin_.mean_elevation_m is None for bin_ in result.profile)
    assert any(bin_.mean_elevation_m is not None for bin_ in result.profile)
    assert all(bin_.share is None for bin_ in result.gradient_distribution)


def test_missing_elevation_returns_unknowns_not_zero() -> None:
    points = tuple(_point(0.0, index * 0.001, None) for index in range(5))
    result = analyze_route(_geometry((_segment(points),)))

    assert result.derived.elevation_gain_m is None
    assert result.derived.elevation_loss_m is None
    assert result.derived.min_elevation_m is None
    assert result.derived.max_elevation_m is None
    assert result.derived.elevation_coverage == pytest.approx(0.0)
    assert result.derived.gradient_coverage is None
    assert "elevation_missing" in result.missing_data
    assert result.climbs == ()
    assert result.descents == ()
    assert all(bin_.mean_elevation_m is None for bin_ in result.profile)


# ---------------------------------------------------------------------------
# Multiple track segments
# ---------------------------------------------------------------------------


def test_multiple_segments_are_not_bridged() -> None:
    first = _climbing_segment(latitude=47.0)
    second = _climbing_segment(latitude=10.0)
    result = analyze_route(_geometry((first, second)))

    assert result.provenance.segment_count == 2
    # Two separate ~0.76 km and ~1.10 km segments, not a bridged ~3,800 km gap.
    assert 1_700.0 < result.derived.distance_m < 2_000.0
    # 100 m + 100 m; a bridge from 200 m to 500 m would add 300 m.
    assert result.derived.elevation_gain_m == pytest.approx(200.0)
    assert len(result.climbs) == 2
    assert all(feature.distance_m < 1_200.0 for feature in result.climbs)


def test_per_segment_summaries_report_distance_gain_and_coverage() -> None:
    first = _climbing_segment(latitude=47.0)
    second = _climbing_segment(latitude=10.0)
    result = analyze_route(_geometry((first, second)))

    assert len(result.segments) == 2
    assert [summary.index for summary in result.segments] == [0, 1]
    assert result.segments[0].point_count == 11
    assert result.segments[0].elevation_point_count == 11
    assert result.segments[0].elevation_coverage == pytest.approx(1.0)
    assert result.segments[0].elevation_gain_m == pytest.approx(100.0)
    assert result.segments[0].elevation_loss_m == pytest.approx(0.0)
    assert result.segments[0].gradient_coverage == pytest.approx(1.0)
    assert result.segments[0].ignored_short_gradient_distance_m == pytest.approx(0.0)
    assert result.segments[1].start_distance_m == pytest.approx(result.segments[0].end_distance_m)
    assert result.segments[1].elevation_gain_m == pytest.approx(100.0)
    assert result.derived.distance_m == pytest.approx(
        result.segments[0].distance_m + result.segments[1].distance_m
    )


def test_empty_and_single_point_segments_are_reported() -> None:
    empty = _segment(())
    single = _segment((_point(0.0, 0.0, 50.0),))
    normal = _segment((_point(0.0, 0.0, 0.0), _point(0.0, 0.001, 0.0)))
    result = analyze_route(_geometry((empty, single, normal)))

    assert result.provenance.segment_count == 3
    assert [summary.index for summary in result.segments] == [0, 1, 2]
    assert result.segments[0].point_count == 0
    assert result.segments[0].distance_m == pytest.approx(0.0)
    assert result.segments[0].elevation_gain_m is None
    assert result.segments[0].elevation_coverage == pytest.approx(0.0)
    assert result.segments[0].gradient_coverage is None
    assert result.segments[1].point_count == 1
    assert result.segments[1].distance_m == pytest.approx(0.0)
    assert result.segments[1].elevation_coverage == pytest.approx(1.0)
    assert result.segments[1].gradient_coverage is None
    assert result.segments[2].distance_m > 100.0
    assert result.derived.distance_m == pytest.approx(result.segments[2].distance_m)
    assert "empty_segments" in result.missing_data
    assert "single_point_segments" in result.missing_data


def test_provenance_identifier_and_applied_settings_are_explicit() -> None:
    result = analyze_route(
        _geometry((_climbing_segment(latitude=47.0),)),
        profile_bins=7,
    )
    provenance = result.provenance

    assert provenance.source == PROVENANCE_SOURCE
    assert result.schema_version == SCHEMA_VERSION
    assert provenance.settings.profile_bins == 7
    assert provenance.settings.min_gradient_interval_m == pytest.approx(MIN_GRADIENT_INTERVAL_M)
    assert provenance.settings.climb_gradient_percent == pytest.approx(3.0)
    assert provenance.settings.descent_gradient_percent == pytest.approx(-3.0)
    assert provenance.settings.min_sustained_distance_m == pytest.approx(500.0)
    assert provenance.settings.min_sustained_elevation_m == pytest.approx(30.0)
    assert provenance.settings.max_sustained_features == MAX_SUSTAINED_FEATURES
    assert provenance.settings.elevation_smoothing == "none"
    assert provenance.settings.gradient_bin_edges_percent[0] is None
    assert provenance.settings.gradient_bin_edges_percent[-1] is None


def test_segments_reconstructed_after_safe_parser_keep_boundaries() -> None:
    xml = """<?xml version="1.0" encoding="UTF-8"?>
<gpx version="1.1" creator="pacebase-test"
     xmlns="http://www.topografix.com/GPX/1/1">
  <trk>
    <name>Two segments</name>
    <trkseg>
      <trkpt lat="47.000" lon="11.000"><ele>100.0</ele></trkpt>
      <trkpt lat="47.001" lon="11.000"><ele>110.0</ele></trkpt>
    </trkseg>
    <trkseg>
      <trkpt lat="10.000" lon="11.000"><ele>500.0</ele></trkpt>
      <trkpt lat="10.001" lon="11.000"><ele>510.0</ele></trkpt>
    </trkseg>
  </trk>
</gpx>
"""
    segments = _segments_from_validated_gpx(xml)
    assert len(segments) == 2

    result = analyze_route(_geometry(segments))
    assert result.provenance.segment_count == 2
    assert result.derived.distance_m < 500.0
    # Only the two within-segment differences; the gap is not an elevation gain.
    assert result.derived.elevation_gain_m == pytest.approx(20.0)
    assert result.derived.elevation_loss_m == pytest.approx(0.0)


# ---------------------------------------------------------------------------
# Invalid geometry and parameters
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "point",
    [
        RoutePoint(latitude=math.nan, longitude=0.0),
        RoutePoint(latitude=0.0, longitude=math.inf),
        RoutePoint(latitude=0.0, longitude=0.0, elevation_m=math.nan),
        RoutePoint(latitude=91.0, longitude=0.0),
        RoutePoint(latitude=0.0, longitude=181.0),
    ],
)
def test_invalid_or_nonfinite_geometry_rejected(point: RoutePoint) -> None:
    geometry = _geometry((_segment((_point(0.0, 0.0, 0.0), point)),))
    with pytest.raises(InvalidRouteGeometryError):
        analyze_route(geometry)


@pytest.mark.parametrize(
    "point",
    [
        RoutePoint(latitude=10**400, longitude=0.0),
        RoutePoint(latitude=0.0, longitude=10**400),
        RoutePoint(latitude=0.0, longitude=0.0, elevation_m=10**400),
    ],
)
def test_overflowing_numeric_values_rejected(point: RoutePoint) -> None:
    geometry = _geometry((_segment((_point(0.0, 0.0, 0.0), point)),))
    with pytest.raises(InvalidRouteGeometryError):
        analyze_route(geometry)


@pytest.mark.parametrize(
    "points",
    [
        (_point(0.0, 0.0, 1e308), _point(0.0, 0.001, -1e308)),
        (_point(0.0, 0.0, 1e308), _point(0.0, 0.001, 1e308)),
    ],
)
def test_extreme_elevations_raise_instead_of_nonfinite_output(
    points: tuple[RoutePoint, ...],
) -> None:
    with pytest.raises(InvalidRouteGeometryError, match="overflow"):
        analyze_route(_geometry((_segment(points),)), profile_bins=1)


@pytest.mark.parametrize(
    "geometry",
    [
        _geometry(()),
        _geometry((_segment((_point(0.0, 0.0, 0.0),)),)),
    ],
)
def test_empty_or_single_point_route_rejected(geometry: RouteGeometry) -> None:
    with pytest.raises(InvalidRouteGeometryError):
        analyze_route(geometry)


@pytest.mark.parametrize("profile_bins", [0, MAX_PROFILE_BINS + 1, True, 1.5])
def test_invalid_profile_bin_count_rejected(profile_bins: object) -> None:
    geometry = _geometry((_climbing_segment(latitude=47.0),))
    with pytest.raises(InvalidRouteParameterError):
        analyze_route(geometry, profile_bins=profile_bins)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Bounds and determinism
# ---------------------------------------------------------------------------


def test_segment_and_point_bounds_rejected() -> None:
    too_many_segments = tuple(
        _segment((_point(0.0, index * 0.001, 0.0),)) for index in range(MAX_SEGMENTS + 1)
    )
    with pytest.raises(InvalidRouteGeometryError):
        analyze_route(_geometry(too_many_segments))

    too_many_points = tuple(
        _point(0.0, (index % 180) * 0.001, None) for index in range(MAX_ROUTE_POINTS + 1)
    )
    with pytest.raises(InvalidRouteGeometryError):
        analyze_route(_geometry((_segment(too_many_points),)))


def test_output_bounds_and_sustained_feature_cap() -> None:
    segments = tuple(_climbing_segment(latitude=40.0 + index, point_count=8) for index in range(7))
    result = analyze_route(_geometry(segments), profile_bins=MAX_PROFILE_BINS)

    assert len(result.profile) == MAX_PROFILE_BINS
    assert len(result.climbs) <= MAX_SUSTAINED_FEATURES
    assert len(result.descents) <= MAX_SUSTAINED_FEATURES
    assert len(result.gradient_distribution) == 9
    assert "sustained_features_truncated" in result.missing_data


def test_analysis_is_deterministic() -> None:
    geometry = _geometry(
        (
            _climbing_segment(latitude=47.0),
            _climbing_segment(latitude=10.0),
        )
    )
    assert analyze_route(geometry) == analyze_route(geometry)


# ---------------------------------------------------------------------------
# Official versus derived values
# ---------------------------------------------------------------------------


def test_official_values_are_kept_separate_and_never_overwritten() -> None:
    official = OfficialCourseMetrics(
        distance_m=10_000.0,
        ascent_m=5_000.0,
        source="official_event",
    )
    result = analyze_route(
        _geometry((_climbing_segment(latitude=47.0),)),
        official=official,
    )

    assert result.official == official
    assert result.official is not None
    assert result.official.distance_m == pytest.approx(10_000.0)
    assert result.official.ascent_m == pytest.approx(5_000.0)
    assert result.derived.distance_m < 800.0
    assert result.derived.elevation_gain_m == pytest.approx(100.0)

    comparisons = {comparison.metric: comparison for comparison in result.official_vs_derived}
    assert set(comparisons) == {"distance_m", "ascent_m"}
    assert comparisons["distance_m"].official_value == pytest.approx(10_000.0)
    assert comparisons["distance_m"].derived_value == pytest.approx(result.derived.distance_m)
    assert comparisons["distance_m"].difference == pytest.approx(
        result.derived.distance_m - 10_000.0
    )
    assert comparisons["ascent_m"].official_value == pytest.approx(5_000.0)
    assert comparisons["ascent_m"].derived_value == pytest.approx(100.0)


def test_no_official_metrics_yields_no_comparison() -> None:
    result = analyze_route(_geometry((_climbing_segment(latitude=47.0),)))
    assert result.official is None
    assert result.official_vs_derived == ()


def test_official_source_is_validated_and_bounded() -> None:
    geometry = _geometry((_climbing_segment(latitude=47.0),))

    accepted = analyze_route(
        geometry,
        official=OfficialCourseMetrics(source="x" * MAX_OFFICIAL_SOURCE_CHARS),
    )
    assert accepted.official is not None
    assert accepted.official.source == "x" * MAX_OFFICIAL_SOURCE_CHARS

    with pytest.raises(InvalidRouteParameterError):
        analyze_route(geometry, official=OfficialCourseMetrics(source=123))  # type: ignore[arg-type]
    with pytest.raises(InvalidRouteParameterError):
        analyze_route(geometry, official=OfficialCourseMetrics(source="   "))
    with pytest.raises(InvalidRouteParameterError):
        analyze_route(
            geometry,
            official=OfficialCourseMetrics(source="x" * (MAX_OFFICIAL_SOURCE_CHARS + 1)),
        )


@pytest.mark.parametrize(
    "official",
    [
        OfficialCourseMetrics(distance_m=-1.0),
        OfficialCourseMetrics(ascent_m=-1.0),
        OfficialCourseMetrics(distance_m=math.inf),
        OfficialCourseMetrics(ascent_m=math.nan),
        OfficialCourseMetrics(distance_m=10**400),
        OfficialCourseMetrics(ascent_m=10**400),
    ],
)
def test_official_measurements_are_validated(official: OfficialCourseMetrics) -> None:
    geometry = _geometry((_climbing_segment(latitude=47.0),))
    with pytest.raises(InvalidRouteParameterError):
        analyze_route(geometry, official=official)


def test_official_percent_difference_stays_finite() -> None:
    points = (_point(0.0, 0.0, 0.0), _point(0.0, 0.001, 0.0))
    result = analyze_route(
        _geometry((_segment(points),)),
        official=OfficialCourseMetrics(distance_m=5e-324),
    )

    comparison = result.official_vs_derived[0]
    assert comparison.difference is not None
    assert math.isfinite(comparison.difference)
    assert comparison.percent_difference is None


# ---------------------------------------------------------------------------
# No coordinates or raw XML in results
# ---------------------------------------------------------------------------


def test_result_contains_no_coordinates_or_raw_xml() -> None:
    result = analyze_route(_geometry((_climbing_segment(latitude=47.0),)))
    payload = dataclasses.asdict(result)
    serialised = json.dumps(payload)

    forbidden_keys = {
        "latitude",
        "longitude",
        "raw_xml",
        "route_geojson",
        "coordinates",
    }

    def walk(value: object) -> None:
        if isinstance(value, dict):
            for key, item in value.items():
                assert key not in forbidden_keys
                walk(item)
        elif isinstance(value, (list, tuple)):
            for item in value:
                walk(item)
        elif isinstance(value, float):
            assert math.isfinite(value)
        elif isinstance(value, str):
            assert "<gpx" not in value.lower()
            assert "<trkpt" not in value.lower()

    walk(payload)
    assert "raw_xml" not in repr(result)
    assert "route_geojson" not in repr(result)
    assert serialised


# ---------------------------------------------------------------------------
# Existing safe parser remains the security boundary
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "fixture_name",
    ["malicious-dtd.gpx", "malformed.gpx", "no-points.gpx"],
)
def test_existing_parser_rejects_unsafe_or_unusable_gpx(fixture_name: str) -> None:
    xml = (FIXTURES / fixture_name).read_text(encoding="utf-8")
    with pytest.raises(InvalidGpxError):
        SafeGpxParser().parse(xml)


def test_existing_parser_rejects_oversized_gpx() -> None:
    parser = SafeGpxParser(max_bytes=64)
    xml = '<?xml version="1.0"?>\n<gpx>' + ("A" * 200) + "</gpx>"
    with pytest.raises(InvalidGpxError):
        parser.parse(xml)
