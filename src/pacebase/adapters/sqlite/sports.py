"""In-place replay of Garmin sport metadata, leaving measurements and links alone."""

import json
from collections import Counter
from typing import Any

from pacebase.adapters.garmin.mapper import map_activity
from pacebase.adapters.garmin.sports import cached_hierarchy
from pacebase.adapters.sqlite.repositories import SQLiteRepository
from pacebase.domain.activity_categories import category_for_activity_type
from pacebase.domain.errors import SourcePayloadError


async def replay_types(repo: SQLiteRepository) -> dict[str, Any]:
    db = repo._db

    async def counts():
        totals = {}
        unknown = Counter()
        async with db.execute(
            "SELECT coalesce(provider_type,type),type,distance FROM counted_activities WHERE source='garmin' ORDER BY id"
        ) as rows:
            async for key, sport, metres in rows:
                category = category_for_activity_type(sport)
                if category == "other":
                    unknown[key] += 1
                entry = totals.setdefault(
                    key, {"count": 0, "running_metres": None, "category": category}
                )
                entry["count"] += 1
                if category == "running" and metres is not None:
                    entry["running_metres"] = (entry["running_metres"] or 0) + metres
        return totals, dict(unknown)

    async with repo._write_transaction():
        hierarchy = await cached_hierarchy(repo)
        before, _ = await counts()
        updated = set()
        new_missing = []
        missing = []
        malformed = 0
        async with db.execute("""SELECT a.id,a.external_id,a.type,r.payload_json,
            EXISTS(SELECT 1 FROM raw_payloads f WHERE f.source='garmin' AND
            f.entity_type='activity_file' AND f.entity_external_id=a.external_id)
            FROM activities a JOIN raw_payloads r ON r.source=a.source AND r.entity_external_id=a.external_id
            WHERE a.source='garmin' AND r.entity_type='activity' ORDER BY r.id DESC""") as rows:
            async for identity, key, old, payload, has_file in rows:
                if identity in updated:
                    continue
                try:
                    value = json.loads(payload)
                    if not isinstance(value, dict) or str(value.get("activityId")) != key:
                        raise ValueError
                    row = map_activity(value, hierarchy=hierarchy)
                except ValueError, TypeError, SourcePayloadError, OverflowError:
                    malformed += 1
                    continue
                updated.add(identity)
                if row.category == "running" and not has_file:
                    missing.append(key)
                    if category_for_activity_type(old) != "running":
                        new_missing.append(key)
                await repo._update_garmin_type(row)
        after, unknown = await counts()
    return {
        "before": before,
        "after": after,
        "unknown": unknown,
        "missing_files": sorted(missing),
        "new_runs_missing_files": sorted(new_missing),
        "invalid_summaries": malformed,
    }
