"""Translate Garmin type keys, using the last valid hierarchy when offline."""

import logging
from typing import Any

from pacebase.adapters.garmin.details import _raw
from pacebase.domain.errors import (
    SourceAuthenticationError,
    SourcePayloadError,
    SourceTransportError,
)

_PATH = "/activity-service/activity/activityTypes/simple"
_FALLBACK = {
    "running": "run",
    "trail_running": "trailrun",
    "treadmill_running": "treadmill",
    "track_running": "run",
    "indoor_running": "run",
    "street_running": "run",
    "ultra_run": "run",
    "virtual_run": "run",
    "obstacle_run": "run",
    "cycling": "ride",
    "mountain_biking": "mountainbike",
    "gravel_cycling": "gravelride",
    "indoor_cycling": "ride",
    "road_biking": "ride",
    "virtual_ride": "virtualride",
    "walking": "walk",
    "hiking": "hike",
    "swimming": "swim",
    "lap_swimming": "poolswim",
    "open_water_swimming": "openwaterswim",
    "strength_training": "strengthtraining",
}


def normalize_type(key: str, hierarchy: dict[str, str] | None = None) -> str:
    return _FALLBACK.get(key, (hierarchy or {}).get(key, key or "unknown"))


def parse_hierarchy(rows: Any) -> dict[str, str]:
    if not isinstance(rows, list):
        raise SourcePayloadError("Invalid activity type list")
    parents: dict[str, str | None] = {}
    for row in rows:
        if not isinstance(row, dict):
            raise SourcePayloadError("Invalid activity type")
        key, parent = row.get("key"), row.get("parent")
        if (
            not isinstance(key, str)
            or not key
            or key in parents
            or (parent is not None and not isinstance(parent, str))
        ):
            raise SourcePayloadError("Invalid activity hierarchy")
        parents[key] = parent
    if "running" not in parents:
        raise SourcePayloadError("Incomplete activity hierarchy")
    mapping: dict[str, str] = {}
    for key in parents:
        seen = set()
        current: str | None = key
        while current:
            if current in seen:
                raise SourcePayloadError("Cyclic activity hierarchy")
            seen.add(current)
            if current in _FALLBACK:
                mapping[key] = _FALLBACK[current]
                break
            current = parents.get(current)
    return mapping


async def cached_hierarchy(repo: Any) -> dict[str, str]:
    return (await repo.read_details("activity_types", "simple", "simple")).get("simple", {})


async def refresh_hierarchy(client: Any, repo: Any) -> dict[str, str]:
    try:
        value = await client.get_json(_PATH)
        mapping = parse_hierarchy(value)
    except SourceAuthenticationError, SourceTransportError, SourcePayloadError:
        logging.getLogger(__name__).warning(
            "Activity hierarchy unavailable, using cached types and offline defaults"
        )
        return await cached_hierarchy(repo)
    await repo.store_details([(_raw("activity_types", "simple", _PATH, value), mapping)])
    return mapping
