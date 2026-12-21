"""Summarize running dynamics in SDK-scaled milliseconds and millimetres."""

import math
import statistics
from typing import Any


def _positive(value: object) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value > 0
    )


def dynamics_from_messages(messages: dict[str, Any]) -> dict[str, float]:
    """Extract SDK-decoded values from a single session."""
    sessions = messages.get("session_mesgs", [])
    if len(sessions) != 1:
        return {}
    session = sessions[0]
    result = {}
    for field, record_field, column in (
        ("avg_stance_time", "stance_time", "avg_ground_contact_time_ms"),
        ("avg_vertical_oscillation", "vertical_oscillation", "avg_vertical_oscillation_mm"),
    ):
        value = session.get(field)
        if _positive(value):
            result[column] = float(value)
            continue
        values = [
            float(v)
            for record in messages.get("record_mesgs", [])
            if _positive(v := record.get(record_field))
        ]
        if values:
            result[column] = statistics.fmean(values)
    return result
