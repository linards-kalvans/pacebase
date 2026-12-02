"""Safe GPX parser — defusedxml + gpxpy with strict validation.

Rejects malformed XML, DTD/external entities, GPX with no usable
route points, and inputs exceeding 25 MiB. Returns a domain
``GpxRoute`` with distance, ascent, and GeoJSON LineString.

No HTTP or filesystem reads. The XML is held only inside the
returned ``GpxRoute`` (which is the application's pointer to the
parsed geometry); the parser never logs or echoes the raw XML.
"""

from __future__ import annotations

import gpxpy
from defusedxml import DefusedXmlException, DTDForbidden, EntitiesForbidden
from defusedxml.common import DTDForbidden as CommonDTDForbidden
from defusedxml.common import EntitiesForbidden as CommonEntitiesForbidden
from defusedxml.ElementTree import (
    DTDForbidden as ElementTreeDTDForbidden,
)
from defusedxml.ElementTree import (
    EntitiesForbidden as ElementTreeEntitiesForbidden,
)
from defusedxml.ElementTree import (
    XMLParser,
)
from gpxpy.gpx import GPX as _GPX

from pacebase.domain.entities import GpxRoute

MAX_XML_BYTES = 25 * 1024 * 1024  # 25 MiB hard cap


class InvalidGpxError(ValueError):
    """Raised when GPX cannot be parsed or fails safety/validation checks."""


class SafeGpxParser:
    """Validate raw XML and parse it into a domain GPX route.

    The parser is deliberately stateless beyond the configured byte
    cap. It uses ``defusedxml`` to forbid DTDs and external entity
    references before handing the document to ``gpxpy``. Malformed
    XML, oversize input, and empty routes all raise
    ``InvalidGpxError``.
    """

    def __init__(self, *, max_bytes: int = MAX_XML_BYTES) -> None:
        self._max_bytes = max_bytes

    def parse(self, raw_xml: str) -> GpxRoute:
        """Parse a raw GPX XML string into a ``GpxRoute``.

        Raises ``InvalidGpxError`` when the input is empty, exceeds
        the size cap, has DTD/external-entity references, is
        malformed XML, or contains no usable route points.
        """
        if not isinstance(raw_xml, str):
            raise InvalidGpxError("raw_xml must be a string")
        raw_bytes = raw_xml.encode("utf-8", errors="replace")
        if len(raw_bytes) > self._max_bytes:
            raise InvalidGpxError(
                f"GPX input exceeds {self._max_bytes} bytes ({len(raw_bytes)} bytes received)"
            )

        defused_parser = XMLParser(forbid_dtd=True, forbid_entities=True)

        from xml.etree import ElementTree as ET  # local import for clarity

        try:
            ET.fromstring(raw_xml, parser=defused_parser)
        except (DTDForbidden, ElementTreeDTDForbidden, CommonDTDForbidden) as exc:
            raise InvalidGpxError(f"DTD/external entity forbidden: {exc}") from exc
        except (
            EntitiesForbidden,
            ElementTreeEntitiesForbidden,
            CommonEntitiesForbidden,
        ) as exc:
            raise InvalidGpxError(f"DTD/external entity forbidden: {exc}") from exc
        except DefusedXmlException as exc:
            raise InvalidGpxError(f"malformed XML: {exc}") from exc
        except ET.ParseError as exc:
            raise InvalidGpxError(f"malformed XML: {exc}") from exc
        except Exception as exc:
            # Catch parser-level errors from the stdlib XML parser too.
            # We never leak the raw XML back to the caller.
            raise InvalidGpxError(f"malformed XML: {exc}") from exc

        try:
            gpx: _GPX = gpxpy.parse(raw_xml)
        except gpxpy.gpx.GPXException as exc:
            raise InvalidGpxError(f"gpxpy parse failed: {exc}") from exc
        except Exception as exc:
            raise InvalidGpxError(f"gpxpy parse failed: {exc}") from exc

        points = self._collect_points(gpx)
        if not points:
            raise InvalidGpxError("GPX contains no usable route points")

        distance_m = float(gpx.length_3d() or gpx.length_2d() or 0.0)
        has_elevation = any(elevation is not None for _, _, elevation in points)
        if has_elevation:
            ascent_m: float | None = float(gpx.get_uphill_downhill().uphill or 0.0)
        else:
            ascent_m = None
        coordinates = self._points_to_coordinates(points)
        return GpxRoute(
            raw_xml=raw_xml,
            distance_m=distance_m,
            ascent_m=ascent_m,
            route_geojson={"type": "LineString", "coordinates": coordinates},
        )

    @staticmethod
    def _collect_points(gpx: _GPX) -> list[tuple[float, float, float | None]]:
        """Return list of (lat, lon, elevation) tuples from all tracks."""
        collected: list[tuple[float, float, float | None]] = []
        for track in gpx.tracks:
            for segment in track.segments:
                for point in segment.points:
                    collected.append(
                        (float(point.latitude), float(point.longitude), point.elevation)
                    )
        # Routes and waypoints are not used for distance/ascent; tracks
        # are the canonical source.
        return collected

    @staticmethod
    def _points_to_coordinates(
        points: list[tuple[float, float, float | None]],
    ) -> list[list[float]]:
        """Render points as GeoJSON coordinate lists ordered [lon, lat, ele?]."""
        coords: list[list[float]] = []
        for lat, lon, elevation in points:
            if elevation is None:
                coords.append([lon, lat])
            else:
                coords.append([lon, lat, float(elevation)])
        return coords
