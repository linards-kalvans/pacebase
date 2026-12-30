"""Decode sport-specific FIT records without exposing positions or run streams.

The Garmin FIT SDK returns already-scaled values. Cycling cadence is in rpm,
altitude in metres, exercise weight in kilograms, and set duration in seconds.
"""

from __future__ import annotations

import math
from datetime import UTC, datetime
from typing import Any

from pacebase.adapters.garmin.fit import _decode_messages
from pacebase.domain.errors import SourcePayloadError


def _timestamp(value: Any) -> datetime | None:
    if not isinstance(value, datetime):
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _number(value: Any) -> int | float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return value


def _rows(messages: dict[str, Any], key: str) -> list[dict[str, Any]]:
    rows = messages.get(key, [])
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ValueError("Malformed FIT message collection")
    return rows


def _category(sport: Any, sub_sport: Any) -> str | None:
    if sport == "cycling":
        return "cycling"
    if sport == "hiking" or (sport == "walking" and sub_sport in ("hiking", "trail")):
        return "hiking"
    if sport in ("training", "strength_training"):
        return "strength"
    if sport == "running":
        return "running"
    return None


def _sample(record: dict[str, Any], sport: str) -> dict[str, Any] | None:
    timestamp = _timestamp(record.get("timestamp"))
    if timestamp is None:
        return None
    output: dict[str, Any] = {"kind": "sample", "sport": sport, "timestamp": timestamp.isoformat()}
    if sport == "cycling":
        cadence = _number(record.get("cadence"))
        fractional = _number(record.get("fractional_cadence"))
        if cadence is not None and cadence >= 0:
            output["cadence_rpm"] = cadence + (
                fractional if fractional is not None and 0 <= fractional < 1 else 0
            )
        power = _number(record.get("power"))
        if power is not None and power >= 0:
            output["power_watts"] = power
    elif sport == "hiking":
        for field in ("enhanced_altitude", "altitude"):
            elevation = _number(record.get(field))
            if elevation is not None:
                output["elevation_m"] = elevation
                output["elevation_source"] = field
                break
        distance = _number(record.get("distance"))
        if distance is not None and distance >= 0:
            output["distance_m"] = distance
    return output if len(output) > 3 else None


def _set(message: dict[str, Any]) -> dict[str, Any]:
    output: dict[str, Any] = {"kind": "set", "sport": "strength"}
    for key in ("start_time", "timestamp"):
        stamp = _timestamp(message.get(key))
        if stamp is not None:
            output[key] = stamp.isoformat()
    for source, target in (
        ("duration", "duration_s"),
        ("weight", "weight_kg"),
        ("repetitions", "repetitions"),
    ):
        value = _number(message.get(source))
        output[target] = value if value is not None and value >= 0 else None
    for key in ("set_type", "category", "category_subtype", "message_index"):
        value = message.get(key)
        if (
            isinstance(value, (str, int))
            and not isinstance(value, bool)
            or isinstance(value, list)
            and all(isinstance(item, (str, int)) and not isinstance(item, bool) for item in value)
        ):
            output[key] = value
    return output


def decode_sport_fit(data: bytes, sport: str) -> list[dict[str, Any]]:
    """Return portable typed records for one validated sport-specific original.

    Multisport samples are attributed only inside exactly one session's time
    bounds. Session boundary points are omitted to avoid assigning a shared
    timestamp to two efforts. Running records remain in the running contract.
    """
    if sport not in {"cycling", "hiking", "strength", "multisport"}:
        raise SourcePayloadError("Unsupported FIT sport")
    messages = _decode_messages(data)
    try:
        sessions = _rows(messages, "session_mesgs")
        records = _rows(messages, "record_mesgs")
        sets = _rows(messages, "set_mesgs")
        if not sessions and not records and not sets:
            raise ValueError("No supported FIT messages")
        if sport != "multisport":
            observed = {
                _category(s.get("sport"), s.get("sub_sport"))
                for s in sessions
                if s.get("sport") not in (None, "generic")
            }
            if observed and observed != {sport}:
                raise ValueError("FIT sport does not match activity")
            result = (
                [_set(item) for item in sets]
                if sport == "strength"
                else [sample for r in records if (sample := _sample(r, sport)) is not None]
            )
            if not result and not observed:
                raise ValueError("No supported sport records")
            return result
        result = []
        windows = []
        for session in sessions:
            category = _category(session.get("sport"), session.get("sub_sport"))
            start, end = _timestamp(session.get("start_time")), _timestamp(session.get("timestamp"))
            if start is None or end is None or end < start:
                continue
            item: dict[str, Any] = {
                "kind": "session",
                "sport": category or "other",
                "start_time": start.isoformat(),
                "timestamp": end.isoformat(),
            }
            for field in ("total_elapsed_time", "total_timer_time", "total_distance"):
                value = _number(session.get(field))
                if value is not None and value >= 0:
                    item[field] = value
            result.append(item)
            windows.append((start, end, category))
        for record in records:
            stamp = _timestamp(record.get("timestamp"))
            matches = [
                category
                for start, end, category in windows
                if stamp is not None and start < stamp < end
            ]
            if len(matches) == 1 and matches[0] in ("cycling", "hiking"):
                sample = _sample(record, matches[0])
                if sample:
                    result.append(sample)
        for item in sets:
            stamp = _timestamp(item.get("start_time")) or _timestamp(item.get("timestamp"))
            matches = [
                category
                for start, end, category in windows
                if stamp is not None and start < stamp < end
            ]
            if matches == ["strength"]:
                result.append(_set(item))
        if not result:
            raise ValueError("No valid multisport sessions")
        return result
    except (ValueError, TypeError, OverflowError) as exc:
        raise SourcePayloadError("Unable to decode sport-specific FIT records") from exc
