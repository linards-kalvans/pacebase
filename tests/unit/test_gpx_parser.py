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
