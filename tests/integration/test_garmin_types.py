import json
from datetime import UTC, datetime

import pytest

from pacebase.adapters.garmin.mapper import map_activity
from pacebase.adapters.garmin.sports import refresh_hierarchy
from pacebase.adapters.sqlite.sports import replay_types
from pacebase.domain.entities import Activity, RawPayload
from pacebase.domain.errors import SourceTransportError


@pytest.mark.parametrize(
    "key,category",
    [
        *[
            (key, "running")
            for key in (
                "running",
                "trail_running",
                "treadmill_running",
                "track_running",
                "indoor_running",
                "street_running",
            )
        ],
        ("mountain_biking", "cycling"),
        ("strength_training", "strength"),
        ("novel", "other"),
    ],
)
def test_sports(key, category):
    row = map_activity(
        {"activityId": 1, "startTimeGMT": "2026-02-01", "activityType": {"typeKey": key}}
    )
    assert row.category == category
    assert row.provider_type == key


async def test_cached_types_and_replay(migrated_db):
    repo = migrated_db

    class Client:
        async def get_json(self, path):
            return [
                {"key": "hill", "parent": "steep"},
                {"key": "steep", "parent": "running"},
                {"key": "running", "parent": None},
            ]

    class Offline:
        async def get_json(self, path):
            raise SourceTransportError("offline")

    assert await refresh_hierarchy(Client(), repo) == await refresh_hierarchy(Offline(), repo)
    stamp = datetime(2026, 1, 1, tzinfo=UTC)
    for i, key, parent in [(1, "multi_sport", None), (2, "hill", 1), (3, "novel", None)]:
        raw = RawPayload(
            source="garmin",
            entity_type="activity",
            entity_external_id=str(i),
            fetch_time=stamp,
            request_path="/search",
            payload_json=json.dumps(
                {
                    "activityId": i,
                    "activityType": {"typeKey": key},
                    "startTimeGMT": stamp.isoformat(),
                    "parentId": parent,
                }
            ),
        )
        await repo.persist_page(
            raw_payloads=[raw],
            activities=[
                Activity(
                    source="garmin",
                    external_id=str(i),
                    activity_type=key,
                    start_time=stamp,
                    distance=100,
                )
            ],
            wellness=[],
            streams={},
            cursor=None,
        )
    identity = (await repo.get_activity("2")).id
    first = await replay_types(repo)
    second = await replay_types(repo)
    assert first["new_runs_missing_files"] == ["2"]
    assert second["new_runs_missing_files"] == []
    assert first["after"] == second["after"] == second["before"]
    assert first["after"]["hill"]["running_metres"] == 100
    assert first["unknown"] == {"novel": 1}
    assert (await repo.get_activity("2")).id == identity
    assert len(await repo.list_range(stamp, stamp)) == 2
