from datetime import UTC, date, datetime

from pacebase.adapters.garmin.mapper import map_activity
from pacebase.adapters.garmin.repair import repair
from pacebase.adapters.mcp.server import create_server
from pacebase.application.garmin_repair import plan_repair
from pacebase.application.query_service import QueryService

DAY = date(2026, 1, 1)
STAMP = datetime(2026, 1, 1, 12, tzinfo=UTC)


async def test_sport_projection_and_history(migrated_db, monkeypatch):
    repo = migrated_db
    rows = [
        map_activity(
            {
                "activityId": i,
                "startTimeGMT": STAMP.isoformat(),
                "activityType": sport,
                "parentId": 1 if i in (2, 3) else None,
                "distance": distance,
            }
        )
        for i, sport, distance in [
            (1, "multi_sport", 3000),
            (2, "running", 1000),
            (3, "cycling", 2000),
            (4, "strength_training", None),
        ]
    ]
    await repo.persist_page(
        raw_payloads=[],
        activities=rows,
        wellness=[],
        streams={},
        cursor=None,
        metrics={"3": {"avg_running_cadence_spm": 99}, "4": {}, "1": {}, "2": {}},
    )
    counted = await repo.list_range(STAMP, STAMP)
    assert sum(a.distance or 0 for a in counted) == 3000
    assert sum(a.distance or 0 for a in counted if a.category == "running") == 1000
    assert (await repo.get_activity("3")).parent_external_id == "1"
    assert (await repo.get_activity("3")).metrics["avg_running_cadence_spm"] is None

    class Client:
        async def get_bytes(self, path):
            return b"fixture"

        async def get_json(self, path, params):
            return [
                {
                    "generic": {"calendarDate": DAY.isoformat(), "vo2MaxPreciseValue": 51.1},
                    "cycling": {"calendarDate": DAY.isoformat(), "vo2MaxPreciseValue": 48.2},
                }
            ]

    monkeypatch.setattr(
        "pacebase.adapters.garmin.sport_fit.decode_sport_fit",
        lambda data, sport: [{"sport": sport, "weight_kg": None}],
    )
    for refresh in (False, True):
        requests = await plan_repair(repo, DAY, DAY, UTC, sports_only=True, refresh_all=refresh)
        assert len(requests) == 4
        await repair(repo, Client(), requests)
        assert not await plan_repair(repo, DAY, DAY, UTC, sports_only=True)
    service = QueryService(repository=repo, tz=UTC, source="garmin")
    tools = {t.name: t for t in await create_server(service)._inner.list_tools()}

    async def read(key):
        row = await repo.get_activity(key)
        assert await repo.get_streams(row.id) == []
        return (await tools["get_sport_detail"].run({"activity_id": row.id})).structured_content

    assert (await read("4"))["records"] == [{"sport": "strength", "weight_kg": None}]
    assert (await read("3"))["parent_external_id"] == "1"
    assert (await read("1"))["records"][0]["sport"] == "multisport"
    assert (await read("1"))["child_external_ids"] == ["2", "3"]
    result = (
        await tools["get_sport_vo2max"].run({"start": str(DAY), "end": str(DAY)})
    ).structured_content
    assert {r["sport"]: r["vo2max"] for r in result["measurements"]} == {
        "running": 51.1,
        "cycling": 48.2,
    }


async def test_core_vo2_and_failed_revisions(migrated_db):
    import json
    from unittest.mock import AsyncMock
    from zoneinfo import ZoneInfo

    from pacebase.adapters.garmin.multisport import save_download
    from pacebase.adapters.garmin.source import GarminAdapter
    from pacebase.application.sync_window import SyncDateWindow
    from pacebase.domain.entities import RawPayload

    repo = migrated_db
    client = AsyncMock()
    client.get_json.side_effect = [
        {"data": []},
        [],
        None,
        {"dailyWeightSummaries": []},
        [
            {
                "generic": {"calendarDate": str(DAY), "vo2MaxValue": 45},
                "cycling": {"calendarDate": str(DAY), "vo2MaxValue": 49},
            }
        ],
    ]
    page = await anext(
        GarminAdapter(client=client, timezone=ZoneInfo("UTC")).wellness_pages(
            SyncDateWindow(oldest=DAY, newest=DAY)
        )
    )
    assert page.items[0]["vo2"]["vo2MaxValue"] == 45
    ride = map_activity(
        {"activityId": 3, "activityType": "cycling", "startTimeGMT": STAMP.isoformat()}
    )
    await repo.persist_page(
        raw_payloads=page.raw_payloads, activities=[ride], wellness=[], streams={}, cursor=None
    )
    assert len(await repo.sport_vo2max(DAY, DAY)) == 2
    raw = RawPayload(
        source="garmin",
        entity_type="sport_file",
        entity_external_id="3",
        fetch_time=STAMP,
        payload_json=json.dumps({"sport": "cycling", "zip_base64": ""}),
        request_path="/file",
    )
    await repo.save_sport_file(raw, "cycling", [{"cadence_rpm": 80}])
    client.get_bytes.return_value = b"damaged"
    await save_download(repo, client, "3", "cycling")
    assert (await repo.sport_detail("3", "cycling", 0, 10))["records"] == [{"cadence_rpm": 80}]


async def test_sport_replay_preserves_history_and_missing_fields(migrated_db, monkeypatch):
    from unittest.mock import AsyncMock

    from pacebase.adapters.garmin.multisport import save_download

    repo = migrated_db
    row = map_activity(
        {"activityId": 4, "activityType": "strength_training", "startTimeGMT": STAMP.isoformat()}
    )
    await repo.persist_page(raw_payloads=[], activities=[row], wellness=[], streams={}, cursor=None)
    client = AsyncMock()
    client.get_bytes.return_value = b"fixture"
    monkeypatch.setattr(
        "pacebase.adapters.garmin.sport_fit._decode_messages",
        lambda data: {
            "set_mesgs": [
                {"set_type": "active", "repetitions": 10},
                {"set_type": "rest", "duration": 36},
            ]
        },
    )
    await save_download(repo, client, "4", "strength")
    for _ in range(2):
        assert await repo.replay_sports() == {"data": 1}
        detail = await repo.sport_detail("4", "strength", 0, 10)
        assert len(detail["records"]) == 2 and detail["records"][0]["weight_kg"] is None
        assert detail["records"][1]["duration_s"] == 36
        assert await repo.raw_payload_count("sport_file", "4") == 1


async def test_vo2_revisions(migrated_db):
    import json
    from dataclasses import replace
    from datetime import timedelta

    from pacebase.domain.entities import RawPayload

    repo = migrated_db
    value = {"calendarDate": str(DAY), "vo2MaxValue": 45}
    raw = RawPayload(
        source="garmin",
        entity_type="vo2_history",
        entity_external_id=f"vo2/{DAY}/{DAY}",
        fetch_time=STAMP,
        request_path="/?sport=RUNNING&sport=CYCLING&sport=ROWING",
        payload_json=json.dumps([{"generic": value, "cycling": value}]),
    )

    async def put(item):
        await repo.persist_page(
            raw_payloads=[item], activities=[], wellness=[], streams={}, cursor=None
        )

    await put(raw)
    await put(
        replace(
            raw,
            fetch_time=STAMP + timedelta(seconds=1),
            payload_json=json.dumps([{"generic": value}]),
        )
    )
    assert [r["sport"] for r in await repo.sport_vo2max(DAY, DAY)] == ["running"]
    await put(replace(raw, fetch_time=STAMP + timedelta(seconds=2), payload_json="[]"))
    await put(raw)
    await repo.replay_sports()
    assert await repo.sport_vo2max(DAY, DAY) == []
    assert (await repo.repair_statuses())[("vo2_day", str(DAY))] == "empty"


async def test_rebuild_after_corrupt_revision_and_reclassification(migrated_db, monkeypatch):
    from unittest.mock import AsyncMock

    from pacebase.adapters.garmin.multisport import save_download
    from pacebase.domain.errors import SourcePayloadError

    repo = migrated_db

    async def classify(sport):
        row = map_activity(
            {"activityId": 4, "activityType": sport, "startTimeGMT": STAMP.isoformat()}
        )
        await repo.persist_page(
            raw_payloads=[], activities=[row], wellness=[], streams={}, cursor=None
        )

    def decode(data, sport):
        if data == b"bad":
            raise SourcePayloadError("invalid")
        return [{"weight_kg": 12}]

    monkeypatch.setattr("pacebase.adapters.garmin.sport_fit.decode_sport_fit", decode)
    client = AsyncMock()
    client.get_bytes.side_effect = [b"ok", b"bad"]
    await classify("strength_training")
    for _ in range(2):
        await save_download(repo, client, "4", "strength")
    await repo._db.execute("DELETE FROM sport_records")
    await repo._db.commit()
    await repo.replay_sports()
    assert (await repo.sport_detail("4", "strength", 0, 10))["records"] == [{"weight_kg": 12}]
    await classify("cycling")
    await classify("strength_training")
    assert not (await repo.sport_detail("4", "strength", 0, 10))["records"]
    assert any(
        r.kind == "strength_file" for r in await plan_repair(repo, DAY, DAY, UTC, sports_only=True)
    )
