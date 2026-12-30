"""Map Garmin Personal API data to the fitness domain."""

from __future__ import annotations

import math
from collections.abc import Mapping
from datetime import UTC, date, datetime
from typing import Any

from pacebase.adapters.garmin.sports import normalize_type
from pacebase.domain.entities import Activity, DailyWellness
from pacebase.domain.errors import SourcePayloadError


def _optional_number(value: Any) -> int | float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise SourcePayloadError("Invalid Garmin numeric field")
    return value


def garmin_weight_kg(value: Any) -> float | None:
    """Normalize documented kg or Garmin historical gram measurements."""
    number = _optional_number(value)
    if number is None:
        return None
    return float(number) / 1000 if abs(number) > 1000 else float(number)


def _optional_int(value: Any) -> int | None:
    number = _optional_number(value)
    return int(number) if number is not None else None


def activity_start(payload: Mapping[str, Any]) -> datetime:
    external_id = str(payload.get("activityId", ""))
    raw_start = payload.get("startTimeGMT")
    if not isinstance(raw_start, str):
        raise SourcePayloadError("Garmin activity missing startTimeGMT", external_id=external_id)
    try:
        start = datetime.fromisoformat(raw_start)
    except ValueError as exc:
        raise SourcePayloadError(
            "Invalid Garmin activity start time", external_id=external_id
        ) from exc
    if start.tzinfo is None:
        start = start.replace(tzinfo=UTC)
    return start.astimezone(UTC)


def map_activity(
    payload: Mapping[str, Any], *, source: str = "garmin", hierarchy: dict[str, str] | None = None
) -> Activity:
    raw_id = payload.get("activityId")
    if not isinstance(raw_id, int) or isinstance(raw_id, bool) or raw_id <= 0:
        raise SourcePayloadError("Garmin activity missing activityId")
    external_id = str(raw_id)
    start = activity_start(payload)
    activity_type = payload.get("activityType")
    activity_type = (
        activity_type.get("typeKey") if isinstance(activity_type, Mapping) else activity_type
    )
    activity_type = activity_type if isinstance(activity_type, str) else "unknown"
    parent = payload.get("parentId")
    parent_id = str(parent) if type(parent) is int and parent > 0 and parent != raw_id else None
    speed = _optional_number(payload.get("averageSpeed"))
    return Activity(
        source=source,
        external_id=external_id,
        activity_type=normalize_type(activity_type, hierarchy),
        provider_type=activity_type,
        parent_external_id=parent_id,
        start_time=start,
        duration=_optional_int(payload.get("duration")),
        distance=_optional_number(payload.get("distance")),
        elevation_gain=_optional_number(payload.get("elevationGain")),
        average_hr=_optional_int(payload.get("averageHR")),
        max_hr=_optional_int(payload.get("maxHR")),
        average_speed=speed,
        average_pace=1000 / speed if speed is not None and speed > 0 else None,
    )


def map_wellness(
    payload: Mapping[str, Any], *, source: str = "garmin", generic_hrv_type: str | None = None
) -> DailyWellness:
    del source, generic_hrv_type
    try:
        day = date.fromisoformat(str(payload["id"]))
    except (KeyError, ValueError) as exc:
        raise SourcePayloadError("Invalid Garmin wellness date") from exc
    summary = payload.get("summary") or {}
    sleep = payload.get("sleep") or {}
    hrv = payload.get("hrv") or {}
    if not all(isinstance(item, Mapping) for item in (summary, sleep, hrv)):
        raise SourcePayloadError("Invalid Garmin wellness payload")
    sleep_seconds = _optional_number(sleep.get("sleepTimeSeconds"))
    heart = summary.get("heartRate") or {}
    stress = summary.get("stress") or {}
    scores = sleep.get("sleepScores") or {}
    overall = scores.get("overall") or {}
    weight = payload.get("weight") or {}
    latest_weight = weight.get("latestWeight") or {}
    vo2 = payload.get("vo2") or {}
    # Garmin HrvSummaryDTO identifies the overnight series but does not specify RMSSD or SDNN.
    overnight = _optional_int(hrv.get("lastNightAvg"))
    return DailyWellness(
        date=day,
        resting_hr=_optional_int(heart.get("restingValue")),
        hrv=overnight,
        hrv_type="garmin_overnight_average" if overnight is not None else None,
        sleep_duration=float(sleep_seconds) / 3600 if sleep_seconds is not None else None,
        sleep_score=_optional_number(overall.get("value")),
        stress=_optional_number(stress.get("avgLevel")),
        weight=garmin_weight_kg(latest_weight.get("weight")),
        vo2max=_optional_number(
            vo2.get("vo2MaxPreciseValue")
            if vo2.get("vo2MaxPreciseValue") is not None
            else vo2.get("vo2MaxValue")
        ),
    )
