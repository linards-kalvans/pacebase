"""Fetch and validate Garmin's dated sport-specific VO₂ max observations."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from datetime import UTC, date, datetime
from typing import Any
from urllib.parse import urlencode

from pacebase.domain.entities import RawPayload
from pacebase.domain.errors import SourcePayloadError

SPORTS = ("RUNNING", "CYCLING", "ROWING")


def parse_vo2(raw: RawPayload) -> list[tuple[str, str, float]]:
    """Return recorded values with separate sports and validate the requested window.

    Garmin labels its running series ``generic``. Precise values take precedence
    over rounded values. Missing observations remain absent.
    """
    try:
        prefix, start_text, end_text = raw.entity_external_id.split("/")
        start, end = date.fromisoformat(start_text), date.fromisoformat(end_text)
        if prefix != "vo2" or start > end:
            raise ValueError
        payload = json.loads(raw.payload_json)
        if payload is None:
            return []
        if not isinstance(payload, list):
            raise TypeError
        result: list[tuple[str, str, float]] = []
        seen: set[tuple[str, str]] = set()
        for row in payload:
            if not isinstance(row, Mapping):
                raise TypeError
            for key, sport in (
                ("generic", "running"),
                ("cycling", "cycling"),
                ("rowing", "rowing"),
            ):
                item = row.get(key)
                if item is None:
                    continue
                if not isinstance(item, Mapping):
                    raise TypeError
                day = date.fromisoformat(item["calendarDate"])
                if not start <= day <= end:
                    raise ValueError
                identity = (day.isoformat(), sport)
                if identity in seen:
                    raise ValueError
                seen.add(identity)
                value = item.get("vo2MaxPreciseValue")
                if value is None:
                    value = item.get("vo2MaxValue")
                if value is None:
                    continue
                if (
                    isinstance(value, bool)
                    or not isinstance(value, (int, float))
                    or not math.isfinite(value)
                ):
                    raise ValueError
                result.append((*identity, float(value)))
        return result
    except (TypeError, ValueError, KeyError, OverflowError) as exc:
        raise SourcePayloadError("Invalid Garmin VO2 response") from exc


async def fetch_vo2(client: Any, start: date, end: date) -> RawPayload:
    """Fetch all supported sport series, preserving response and request scope."""
    if start > end:
        raise ValueError("Invalid VO2 date range")
    start_key, end_key = start.isoformat(), end.isoformat()
    path = f"/metrics-service/metrics/maxmet/daily/{start_key}/{end_key}"
    params = {"sport": list(SPORTS)}
    response = await client.get_json(path, params=params)
    raw = RawPayload(
        source="garmin",
        entity_type="vo2_history",
        entity_external_id=f"vo2/{start_key}/{end_key}",
        fetch_time=datetime.now(UTC),
        payload_json=json.dumps(response),
        request_path=path + "?" + urlencode(params, doseq=True),
    )
    parse_vo2(raw)
    return raw
