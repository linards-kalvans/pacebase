"""Decode Garmin activity files into running streams."""

from __future__ import annotations

import io
import math
import zipfile
from datetime import UTC, datetime
from typing import Any

from garmin_fit_sdk import Decoder, Stream

from pacebase.adapters.garmin.dynamics import dynamics_from_messages
from pacebase.domain.entities import RunStreams
from pacebase.domain.errors import SourcePayloadError

_MAX_FILE_SIZE = 64 * 1024 * 1024


def _decode_messages(data: bytes) -> dict[str, Any]:
    """Decode a FIT file or Garmin's ZIP download, rejecting incomplete files."""
    try:
        if len(data) > _MAX_FILE_SIZE:
            raise ValueError("Activity file exceeds size limit")
        if zipfile.is_zipfile(io.BytesIO(data)):
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                files = [
                    entry for entry in archive.infolist() if entry.filename.lower().endswith(".fit")
                ]
                if len(files) != 1 or files[0].file_size > _MAX_FILE_SIZE:
                    raise ValueError("Expected one FIT file within size limit")
                data = archive.read(files[0])
        messages, errors = Decoder(Stream.from_byte_array(bytearray(data))).read()
        if errors:
            raise ValueError("FIT decoding failed")
        return dict(messages)
    except Exception as exc:
        raise SourcePayloadError("Unable to decode Garmin activity file") from exc


def running_dynamics(data: bytes) -> dict[str, float]:
    return dynamics_from_messages(_decode_messages(data))


def _time(value: Any) -> str | None:
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.isoformat()


def _fields(message: dict[str, Any], names: tuple[str, ...]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for name in names:
        value = message.get(name)
        if isinstance(value, datetime):
            result[name] = _time(value)
        elif (
            isinstance(value, str)
            or isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(value)
        ):
            result[name] = value
    return result


def decode_run_streams(data: bytes) -> RunStreams:
    messages = _decode_messages(data)
    try:
        # Do not project cycling records in a multisport or mislabelled original.
        if any(
            s.get("sport") not in (None, "running", "generic")
            for s in messages.get("session_mesgs", [])
        ):
            raise ValueError("Not a running file")
        result = RunStreams(dynamics=dynamics_from_messages(messages))
        for record in messages.get("record_mesgs", []):
            timestamp = record.get("timestamp")
            if not isinstance(timestamp, datetime):
                continue
            if timestamp.tzinfo is None:
                timestamp = timestamp.replace(tzinfo=UTC)
            sample = _fields(
                record,
                (
                    "timestamp",
                    "distance",
                    "power",
                    "temperature",
                    "cadence",
                    "fractional_cadence",
                    "vertical_oscillation",
                    "stance_time",
                    "heart_rate",
                ),
            )
            for field in ("enhanced_altitude", "altitude"):
                value = record.get(field)
                if (
                    isinstance(value, (int, float))
                    and not isinstance(value, bool)
                    and math.isfinite(value)
                ):
                    sample["altitude"] = value
                    sample["altitude_source"] = field
                    break
            for field in ("enhanced_speed", "speed"):
                value = record.get(field)
                if (
                    isinstance(value, (int, float))
                    and not isinstance(value, bool)
                    and math.isfinite(value)
                    and value >= 0
                ):
                    sample["speed"] = value
                    sample["speed_source"] = field
                    break
            if "cadence" in sample:
                sample["cadence_spm"] = 2 * (
                    sample["cadence"] + sample.get("fractional_cadence", 0)
                )
            if "distance" in sample:
                sample["distance_source"] = "distance"
            result.fit_samples.append(sample)
            heart_rate = record.get("heart_rate")
            if (
                isinstance(heart_rate, (int, float))
                and math.isfinite(heart_rate)
                and heart_rate > 0
            ):
                result.hr.append((timestamp, float(heart_rate)))
            speed = record.get("enhanced_speed")
            if speed is None:
                speed = record.get("speed")
            if isinstance(speed, (int, float)) and math.isfinite(speed) and speed > 0:
                result.pace.append((timestamp, 1000.0 / speed))
        summary_fields = (
            "start_time",
            "timestamp",
            "total_elapsed_time",
            "total_timer_time",
            "total_distance",
            "avg_heart_rate",
            "avg_speed",
            "enhanced_avg_speed",
            "message_index",
            "lap_trigger",
            "wkt_step_index",
            "intensity",
        )
        for source, target in (
            ("lap_mesgs", result.fit_laps),
            ("session_mesgs", result.fit_sessions),
        ):
            for message in messages.get(source, []):
                if isinstance(message, dict):
                    target.append(_fields(message, summary_fields))
        for message in messages.get("event_mesgs", []):
            if isinstance(message, dict):
                event = _fields(message, ("timestamp", "event", "event_type", "event_group"))
                if event.get("event") == "timer" and "timestamp" in event:
                    result.fit_events.append(event)
        if not result.fit_samples:
            raise ValueError("No timestamped FIT records")
        return result
    except Exception as exc:
        raise SourcePayloadError("Unable to decode Garmin activity file") from exc
