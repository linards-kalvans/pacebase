"""Fetch and project Garmin detail responses with bounded field exposure."""

from __future__ import annotations

import json
import math
from datetime import UTC, date, datetime
from typing import Any
from urllib.parse import urlencode

from pacebase.domain.entities import RawPayload
from pacebase.domain.errors import SourcePayloadError


def _raw(kind: str, identity: str, path: str, value: Any) -> RawPayload:
    return RawPayload(
        source="garmin",
        entity_type=kind,
        entity_external_id=identity,
        request_path=path,
        fetch_time=datetime.now(UTC),
        payload_json=json.dumps(value),
    )


async def fetch_activity(client: Any, external_id: str) -> list[RawPayload]:
    if not external_id.isascii() or not external_id.isdecimal() or int(external_id) <= 0:
        raise SourcePayloadError("Invalid Garmin activity ID")
    path = f"/activity-service/activity/{external_id}"
    value = await client.get_json(path)
    if value is not None and not isinstance(value, dict):
        raise SourcePayloadError("Invalid Garmin activity detail")
    return [_raw("activity_detail", external_id, path, value)]


async def fetch_day(client: Any, day: date) -> list[RawPayload]:
    return [
        await fetch_daily_chart(client, day, kind) for kind in ("hrv", "heart_rate", "body_battery")
    ]


async def fetch_daily_chart(client: Any, day: date, kind: str) -> RawPayload:
    """Fetch one chart independently so a later failure can resume at that chart."""
    key = day.isoformat()
    if kind == "body_battery":
        return await fetch_body_battery(client, day)
    if kind == "hrv":
        path, params = f"/hrv-service/hrv/{key}", {}
    elif kind == "heart_rate":
        path, params = "/wellness-service/wellness/dailyHeartRate", {"date": key}
    else:
        raise ValueError("Unknown Garmin chart")
    value = await client.get_json(path, params=params)
    if value is not None and not isinstance(value, dict):
        raise SourcePayloadError("Invalid Garmin daily detail")
    return _raw("wellness_detail", key, path + ("?" + urlencode(params) if params else ""), value)


async def fetch_body_battery(client: Any, day: date) -> RawPayload:
    """Request extrema per ten-minute interval instead of Garmin's coarse default."""
    key = day.isoformat()
    path = "/wellness-service/wellness/bodyBattery/reports/daily"
    params = {"startDate": key, "endDate": key, "chunks": "144"}
    value = await client.get_json(path, params=params)
    if value is not None and not isinstance(value, list):
        raise SourcePayloadError("Invalid Garmin Body Battery response")
    return _raw("wellness_detail", key, path + "?" + urlencode(params), value)


_ACTIVITY = (
    "distance",
    "duration",
    "movingDuration",
    "elapsedDuration",
    "elevationGain",
    "elevationLoss",
    "maxSpeed",
    "calories",
    "averageHR",
    "maxHR",
    "steps",
    "strideLength",
    "trainingEffect",
    "anaerobicTrainingEffect",
    "activityTrainingLoad",
    "avgRespirationRate",
    "maxPower",
    "averagePower",
    "groundContactTime",
    "verticalOscillation",
    "recoveryHeartRate",
    "totalWork",
    "normalizedPower",
    "minHR",
    "avgGradeAdjustedSpeed",
    "splitType",
    "noOfSplits",
    "averageSpeed",
    "averageRunCadence",
    "startTimeGMT",
    "startTimeLocal",
)
_HRV_READING = ("hrvValue", "readingTimeGMT", "readingTimeLocal")
_HR = (
    "calendarDate",
    "startTimestampGMT",
    "endTimestampGMT",
    "maxHeartRate",
    "minHeartRate",
    "restingHeartRate",
    "heartRateValues",
)
_BATTERY = (
    "date",
    "charged",
    "drained",
    "startTimestampGMT",
    "endTimestampGMT",
    "bodyBatteryValuesArray",
)


def _primitive(value: Any) -> bool:
    return (
        value is None
        or isinstance(value, str)
        or (
            not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value)
        )
    )


def _fields(value: Any, fields: tuple[str, ...]) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    result: dict[str, Any] = {}
    for name in fields:
        item = value.get(name)
        if name not in value:
            continue
        if name in ("heartRateValues", "bodyBatteryValuesArray"):
            if isinstance(item, list):
                result[name] = [
                    row for row in item if isinstance(row, list) and all(_primitive(x) for x in row)
                ]
        elif _primitive(item):
            result[name] = item
    return result


def _validate_date(value: Any, expected: str) -> None:
    if value is not None and (not isinstance(value, str) or value[:10] != expected):
        raise SourcePayloadError("Garmin detail date mismatch")


def project_detail(raw: RawPayload) -> dict[str, Any]:
    """Return explicitly allowed measurements while checking provider identity."""
    value = json.loads(raw.payload_json)
    path = raw.request_path
    if raw.entity_type == "activity_detail":
        if isinstance(value, dict):
            identity = value.get("activityId")
            if identity is not None and str(identity) != raw.entity_external_id:
                raise SourcePayloadError("Garmin activity detail identity mismatch")
            splits = value.get("splitSummaries", [])
            return {
                "activity_summary": _fields(value.get("summaryDTO"), _ACTIVITY),
                "activity_splits": [_fields(v, _ACTIVITY) for v in splits]
                if isinstance(splits, list)
                else [],
            }
        return {"activity_summary": None, "activity_splits": []}
    if "/hrv-service/" in path:
        if isinstance(value, dict):
            summary = value.get("hrvSummary")
            if isinstance(summary, dict):
                _validate_date(summary.get("calendarDate"), raw.entity_external_id)
        readings = value.get("hrvReadings", []) if isinstance(value, dict) else []
        return {
            "hrv_readings": [_fields(v, _HRV_READING) for v in readings]
            if isinstance(readings, list)
            else []
        }
    if "dailyHeartRate" in path:
        if isinstance(value, dict):
            _validate_date(value.get("calendarDate"), raw.entity_external_id)
        return {"daily_heart_rate": _fields(value, _HR)}
    if "bodyBattery/reports/daily" in path:
        if isinstance(value, list):
            for row in value:
                if isinstance(row, dict):
                    _validate_date(row.get("date"), raw.entity_external_id)
        return {
            "body_battery": [_fields(v, _BATTERY) for v in value] if isinstance(value, list) else []
        }
    raise SourcePayloadError("Unknown Garmin detail payload")
