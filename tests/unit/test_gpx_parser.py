"""Safe GPX parser unit tests.

Covers:
- Valid GPX file parses to distance_m, ascent_m, and GeoJSON LineString
- Malformed XML raises InvalidGpxError
- DTD/entity/external-reference XML raises InvalidGpxError
- XML with no route points raises InvalidGpxError
- Oversize text (>25 MB) rejected before parsing
"""

from __future__ import annotations

from pathlib import Path

import pytest

from pacebase.adapters.gpx.parser import (  # type: ignore[import-not-found]
    GpxTooLargeError,
    InvalidGpxError,
    SafeGpxParser,
)

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "gpx"


# ---------------------------------------------------------------------------
# Valid route
# ---------------------------------------------------------------------------


def test_valid_gpx_parses_distance_ascent_geojson() -> None:
    """valid-trail.gpx yields positive distance, non-negative ascent, and LineString."""
    xml = (FIXTURES / "valid-trail.gpx").read_text(encoding="utf-8")
    parser = SafeGpxParser()
    result = parser.parse(xml)
    assert result.distance_m > 0.0
    assert result.ascent_m >= 0.0
    assert result.route_geojson is not None
    assert result.route_geojson["type"] == "LineString"
    coords = result.route_geojson["coordinates"]
    assert isinstance(coords, list)
    assert len(coords) == 4
    # Each coordinate is [lon, lat] or [lon, lat, ele]
    for coord in coords:
        assert isinstance(coord, list)
        assert len(coord) >= 2


# ---------------------------------------------------------------------------
# Malformed XML
# ---------------------------------------------------------------------------


def test_malformed_xml_rejected() -> None:
    """Malformed XML raises InvalidGpxError."""
    xml = (FIXTURES / "malformed.gpx").read_text(encoding="utf-8")
    parser = SafeGpxParser()
    with pytest.raises(InvalidGpxError):
        parser.parse(xml)


# ---------------------------------------------------------------------------
# DTD / external entities
# ---------------------------------------------------------------------------


def test_dtd_external_entity_rejected() -> None:
    """XML with DTD or external entity references raises InvalidGpxError."""
    xml = (FIXTURES / "malicious-dtd.gpx").read_text(encoding="utf-8")
    parser = SafeGpxParser()
    with pytest.raises(InvalidGpxError):
        parser.parse(xml)


# ---------------------------------------------------------------------------
# No route points
# ---------------------------------------------------------------------------


def test_no_route_points_rejected() -> None:
    """GPX with no track points raises InvalidGpxError."""
    xml = (FIXTURES / "no-points.gpx").read_text(encoding="utf-8")
    parser = SafeGpxParser()
    with pytest.raises(InvalidGpxError):
        parser.parse(xml)


# ---------------------------------------------------------------------------
# Segment-preserving geometry
# ---------------------------------------------------------------------------

MULTI_SEGMENT_GPX = """<?xml version="1.0" encoding="UTF-8"?>
<gpx version="1.1" creator="pacebase-test"
     xmlns="http://www.topografix.com/GPX/1/1">
  <trk>
    <trkseg>
      <trkpt lat="47.000000" lon="11.000000"><ele>600.0</ele></trkpt>
      <trkpt lat="47.001000" lon="11.001000"><ele>620.0</ele></trkpt>
    </trkseg>
    <trkseg>
      <trkpt lat="47.002000" lon="11.002000"><ele>610.0</ele></trkpt>
      <trkpt lat="47.003000" lon="11.003000"><ele>640.0</ele></trkpt>
    </trkseg>
  </trk>
</gpx>
"""


def test_parse_geometry_preserves_track_segment_boundaries() -> None:
    """parse_geometry keeps trkseg boundaries instead of one flattened line."""
    parser = SafeGpxParser()
    geometry = parser.parse_geometry(MULTI_SEGMENT_GPX)
    assert len(geometry.segments) == 2
    assert [len(segment.points) for segment in geometry.segments] == [2, 2]
    assert geometry.segments[0].points[1].elevation_m == pytest.approx(620.0)
    assert geometry.segments[1].points[1].elevation_m == pytest.approx(640.0)


def test_parse_geometry_applies_the_same_security_limits() -> None:
    """Segment parsing rejects malformed and DTD-bearing input identically."""
    parser = SafeGpxParser()
    with pytest.raises(InvalidGpxError):
        parser.parse_geometry((FIXTURES / "malformed.gpx").read_text(encoding="utf-8"))
    with pytest.raises(InvalidGpxError):
        parser.parse_geometry((FIXTURES / "malicious-dtd.gpx").read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# Oversize text — built in-test, not as fixture
# ---------------------------------------------------------------------------


def test_oversize_gpx_rejected() -> None:
    """GPX text exceeding 25 MB is rejected before any parsing."""
    # Build a 26 MB string without creating a fixture file.
    header = '<?xml version="1.0" encoding="UTF-8"?>\n<gpx>\n'
    padding = "A" * (26 * 1024 * 1024)
    footer = "</gpx>\n"
    xml = header + padding + footer
    parser = SafeGpxParser()
    with pytest.raises(InvalidGpxError):
        parser.parse(xml)


def test_oversize_gpx_raises_distinct_subclass() -> None:
    """Callers can report an oversized reason without string matching."""
    parser = SafeGpxParser(max_bytes=16)
    with pytest.raises(GpxTooLargeError):
        parser.parse_geometry("<gpx>padding-over-cap</gpx>")
