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


def decode_run_streams(data: bytes) -> RunStreams:
    messages = _decode_messages(data)
    try:
        result = RunStreams(dynamics=dynamics_from_messages(messages))
        for record in messages.get("record_mesgs", []):
            timestamp = record.get("timestamp")
            if not isinstance(timestamp, datetime):
                continue
            if timestamp.tzinfo is None:
                timestamp = timestamp.replace(tzinfo=UTC)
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
        return result
    except Exception as exc:
        raise SourcePayloadError("Unable to decode Garmin activity file") from exc
