"""Read and retain Garmin's currently configured heart-rate zones.

The Personal API documents this endpoint as a list of HeartRateZonesDTOs.
A fetch describes the current configuration, not its historical start date.
"""

from __future__ import annotations

import json
import math
from datetime import UTC, datetime, tzinfo
from typing import Any, Protocol

from pacebase.domain.entities import RawPayload
from pacebase.domain.errors import SourcePayloadError

PATH = "/biometric-service/heartRateZones/v2"
_FIELDS = (
    "sport",
    "trainingMethod",
    "restingHeartRateUsed",
    "maxHeartRateUsed",
    "lactateThresholdHeartRateUsed",
    "zone1Floor",
    "zone2Floor",
    "zone3Floor",
    "zone4Floor",
    "zone5Floor",
    "restingHrAutoUpdateUsed",
)


class ZoneStore(Protocol):
    async def store_zone_observation(
        self, raw: RawPayload, configurations: list[dict[str, Any]], observed_date: str
    ) -> bool: ...


def project_zones(value: Any) -> list[dict[str, Any]]:
    """Keep documented fields and reject malformed non-finite numeric values."""
    if not isinstance(value, list) or not all(isinstance(row, dict) for row in value):
        raise SourcePayloadError("Invalid Garmin heart rate zones response")
    result = []
    for row in value:
        item = {}
        for field in _FIELDS:
            val = row.get(field)
            if field in {"sport", "trainingMethod"}:
                if val is not None and not isinstance(val, str):
                    raise SourcePayloadError("Invalid Garmin heart rate zone field")
            elif field == "restingHrAutoUpdateUsed":
                if val is not None and not isinstance(val, bool):
                    raise SourcePayloadError("Invalid Garmin heart rate zone field")
            elif val is not None and (
                isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val)
            ):
                raise SourcePayloadError("Invalid Garmin heart rate zone field")
            item[field] = val
        result.append(item)
    return sorted(result, key=lambda row: json.dumps(row, sort_keys=True, separators=(",", ":")))


async def refresh_zones(client: Any, repo: ZoneStore, tz: tzinfo) -> bool:
    """Archive an observation and create a snapshot only when its values change."""
    value = await client.get_json(PATH, params={"generateDefaults": "false"})
    configurations = project_zones(value)
    now = datetime.now(UTC)
    raw = RawPayload(
        source="garmin",
        entity_type="heart_rate_zones",
        entity_external_id="current",
        fetch_time=now,
        payload_json=json.dumps(value, allow_nan=False),
        request_path=PATH + "?generateDefaults=false",
    )
    return await repo.store_zone_observation(
        raw, configurations, now.astimezone(tz).date().isoformat()
    )
