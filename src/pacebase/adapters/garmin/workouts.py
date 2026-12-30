"""Archive Garmin's activity workouts and expose only documented fields."""

from __future__ import annotations

import json
import math
from datetime import UTC, datetime
from typing import Any

from pacebase.domain.entities import RawPayload
from pacebase.domain.errors import SourcePayloadError

_WORKOUT_FIELDS = (
    "index",
    "workoutName",
    "timeCreated",
    "sport",
    "manufacturer",
    "multisportSet",
    "workoutPhrase",
)
_STEP_FIELDS = (
    "stepIndex",
    "intensity",
    "durationType",
    "durationValue",
    "targetType",
    "targetValue",
    "targetValueLow",
    "targetValueHigh",
    "equipmentType",
    "exerciseCategory",
    "exerciseName",
    "exerciseWeightValue",
    "weightDisplayUnit",
)


def _fields(value: dict[str, Any], names: tuple[str, ...]) -> dict[str, Any]:
    result = {}
    for key in names:
        item = value.get(key)
        if key in value and (
            item is None
            or isinstance(item, str)
            or (
                isinstance(item, (int, float))
                and not isinstance(item, bool)
                and math.isfinite(item)
            )
        ):
            result[key] = item
    return result


def project_workouts(value: Any) -> dict[str, Any]:
    """Keep documented workout data, rejecting malformed container shapes."""
    if value is None:
        value = []
    if not isinstance(value, list) or not all(isinstance(row, dict) for row in value):
        raise SourcePayloadError("Invalid Garmin activity workouts")
    result = []
    for row in value:
        steps = row.get("steps")
        if steps is None:
            steps = []
        if not isinstance(steps, list) or not all(isinstance(step, dict) for step in steps):
            raise SourcePayloadError("Invalid Garmin activity workout steps")
        projected = _fields(row, _WORKOUT_FIELDS)
        projected["steps"] = [_fields(step, _STEP_FIELDS) for step in steps]
        result.append(projected)
    return {"workouts": result}


async def fetch_workout(client: Any, external_id: str) -> tuple[RawPayload, dict[str, Any]]:
    if not external_id.isascii() or not external_id.isdecimal() or int(external_id) <= 0:
        raise SourcePayloadError("Invalid Garmin activity ID")
    path = f"/activity-service/activity/{external_id}/workouts"
    value = await client.get_json(path)
    projection = project_workouts(value)
    raw = RawPayload(
        source="garmin",
        entity_type="activity_workout",
        entity_external_id=external_id,
        fetch_time=datetime.now(UTC),
        payload_json=json.dumps(value, allow_nan=False),
        request_path=path,
    )
    return raw, projection
