"""Offline zone observation checks against a disposable migrated database."""

import json
from datetime import UTC, datetime

import pytest

from pacebase.adapters.garmin.zones import project_zones, refresh_zones
from pacebase.domain.errors import SourcePayloadError


class Client:
    def __init__(self):
        self.value = [
            {
                "sport": "RUNNING",
                "trainingMethod": "LACTATE_THRESHOLD",
                "zone1Floor": 101,
                "zone2Floor": 120,
                "lactateThresholdHeartRateUsed": None,
            }
        ]

    async def get_json(self, path, params=None):
        assert path.endswith("/heartRateZones/v2")
        assert params == {"generateDefaults": "false"}
        return self.value


@pytest.mark.asyncio
async def test_zone_observations_and_historical_comparison(migrated_db):
    repo = migrated_db
    client = Client()
    assert await refresh_zones(client, repo, UTC)
    assert not await refresh_zones(client, repo, UTC)
    client.value[0]["zone2Floor"] = 125
    assert await refresh_zones(client, repo, UTC)
    cur = await repo._db.execute("SELECT COUNT(*) FROM garmin_zone_snapshots")
    assert (await cur.fetchone())[0] == 2
    cur = await repo._db.execute(
        "SELECT COUNT(*) FROM raw_payloads WHERE entity_type='heart_rate_zones'"
    )
    assert (await cur.fetchone())[0] == 3
    await repo._db.execute(
        "INSERT INTO activities(source,external_id,type,start_time) VALUES ('garmin','42','run',?)",
        (datetime(2020, 1, 1, tzinfo=UTC).isoformat(),),
    )
    await repo._db.execute(
        "INSERT INTO athlete_profile_zones(profile_id,position,zone_type,method,unit,lower_bound,upper_bound,source,effective_date) VALUES (1,0,'heart_rate','manual','bpm',100,120,'manual','2019-01-01')"
    )
    payload = {
        "lactateThresholdBpm": 170,
        "summaryDTO": {"lactateThresholdHeartRate": 171, "lactateThresholdSpeed": 3.2},
    }
    await repo._db.execute(
        "INSERT INTO raw_payloads(source,entity_type,entity_external_id,fetch_time,payload_json,request_path) VALUES ('garmin','activity_detail','42',?,?,?)",
        (datetime.now(UTC).isoformat(), json.dumps(payload), "/activity/42"),
    )
    await repo._db.commit()
    result = await repo.zone_comparison("42", UTC)
    assert result["garmin"] is None
    assert result["precedence"] == "manual"
    assert len(result["manual"]) == 1
    assert len(result["activity_threshold_observations"]) == 3
    assert result["activity_threshold_observations"][0]["unit"] == "bpm"
    await repo._db.execute(
        "INSERT INTO activities(source,external_id,type,start_time) VALUES ('garmin','43','run',?)",
        (datetime.now(UTC).isoformat(),),
    )
    await repo._db.commit()
    current = await repo.zone_comparison("43", UTC)
    assert current["garmin"]["configurations"][0]["zone2Floor"] == 125
    assert current["garmin"]["configurations"][0]["lactateThresholdHeartRateUsed"] is None
    cur = await repo._db.execute("SELECT count(*) FROM athlete_profile_zones")
    assert (await cur.fetchone())[0] == 1


def test_invalid_zones_are_rejected():
    with pytest.raises(SourcePayloadError):
        project_zones({"sport": "RUNNING"})
    with pytest.raises(SourcePayloadError):
        project_zones([{"zone1Floor": float("nan")}])


async def test_zone_snapshot_never_applies_before_its_instant(migrated_db):
    from zoneinfo import ZoneInfo

    from pacebase.domain.entities import Activity, RawPayload

    repo = migrated_db

    def at(hour):
        return datetime(2026, 1, 1, hour, tzinfo=UTC)

    for hour in (8, 18):
        raw = RawPayload(
            source="garmin",
            entity_type="heart_rate_zones",
            entity_external_id="current",
            fetch_time=at(hour),
            payload_json="[]",
            request_path="/zones",
        )
        await repo.store_zone_observation(raw, [{"zone1Floor": 100 + hour}], "2026-01-01")
    await repo.persist_page(
        raw_payloads=[],
        activities=[
            Activity(
                source="garmin", external_id=str(hour), activity_type="run", start_time=at(hour)
            )
            for hour in (7, 8, 17, 19)
        ],
        wellness=[],
        streams={},
        cursor=None,
    )
    for hour, expected in [(7, None), (8, 108), (17, 108), (19, 118)]:
        snapshot = (await repo.zone_comparison(str(hour), ZoneInfo("Europe/Riga")))["garmin"]
        assert (snapshot["configurations"][0]["zone1Floor"] if snapshot else None) == expected
