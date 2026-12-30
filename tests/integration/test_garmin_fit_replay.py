import base64
import json
from datetime import UTC, datetime
from pathlib import Path

from pacebase.domain.entities import Activity, RawPayload


async def test_replay_is_idempotent_and_damaged_file_preserves_samples(migrated_db):
    repo = migrated_db
    fit = (Path(__file__).parents[1] / "fixtures/garmin/synthetic_run.fit").read_bytes()

    def raw(data):
        return RawPayload(
            source="garmin",
            entity_type="activity_file",
            entity_external_id="1",
            fetch_time=datetime(2026, 1, 1, tzinfo=UTC),
            payload_json=json.dumps({"zip_base64": base64.b64encode(data).decode()}),
            request_path="/file/1",
        )

    await repo.persist_page(
        raw_payloads=[raw(fit)],
        activities=[
            Activity(
                source="garmin",
                external_id="1",
                activity_type="run",
                start_time=datetime(2026, 1, 1, tzinfo=UTC),
            )
        ],
        wellness=[],
        streams=None,
        cursor=None,
    )
    assert await repo.replay_fit() == {"decoded": 1, "failed": 0, "skipped": 0}
    first = await repo.fit_detail("1", 0, 1)
    assert len(first["samples"]) == 1
    assert first["next_offset"] == 1
    assert await repo.replay_fit() == {"decoded": 1, "failed": 0, "skipped": 0}
    assert await repo.fit_detail("1", 0, 1) == first
    await repo.persist_page(
        raw_payloads=[raw(b"damaged")], activities=[], wellness=[], streams=None, cursor=None
    )
    assert await repo.replay_fit() == {"decoded": 0, "failed": 1, "skipped": 0}
    assert await repo.fit_detail("1", 0, 1) == {**first, "status": "retained_previous"}

    # With no G2 projection (a schema 16 archive), try earlier revisions.
    await repo._db.execute("DELETE FROM garmin_fit_records")
    await repo._db.commit()
    assert await repo.replay_fit() == {"decoded": 1, "failed": 1, "skipped": 0}
    assert await repo.fit_detail("1", 0, 1) == {**first, "status": "recovered_previous"}

    from dataclasses import replace

    await repo.persist_page(
        raw_payloads=[replace(raw(b"bad"), entity_external_id="2")],
        activities=[
            Activity(
                source="garmin",
                external_id="2",
                activity_type="run",
                start_time=datetime(2026, 1, 1, tzinfo=UTC),
            )
        ],
        wellness=[],
        streams=None,
        cursor=None,
    )
    assert (await repo.fit_detail("2"))["status"] == "archived"
    await repo.replay_fit()
    assert (await repo.fit_detail("2"))["status"] == "decode_failed"
    assert (await repo.repair_statuses())["file", "2"] == "retryable"


async def test_mcp_execution_is_bounded_and_separate(migrated_db):
    from zoneinfo import ZoneInfo

    import pytest

    from pacebase.adapters.garmin.source import GarminAdapter
    from pacebase.adapters.garmin.workouts import fetch_workout
    from pacebase.adapters.mcp.server import create_server
    from pacebase.application.query_service import QueryService

    repo = migrated_db
    stamp = datetime(2026, 1, 1, tzinfo=UTC)
    await repo.persist_page(
        raw_payloads=[],
        activities=[
            Activity(source="garmin", external_id="42", activity_type="run", start_time=stamp)
        ],
        wellness=[],
        streams={},
        cursor=None,
    )

    class Client:
        async def get_bytes(self, path):
            return (Path(__file__).parents[1] / "fixtures/garmin/synthetic_run.fit").read_bytes()

        async def get_json(self, path):
            return [
                {
                    "steps": [
                        {
                            "stepIndex": 1,
                            "notes": "private",
                            "durationType": "TIME",
                            "durationValue": 30,
                        }
                    ]
                }
            ]

    assert (await repo.fit_detail("42"))["status"] == "not_requested"
    source = GarminAdapter(client=Client(), timezone=ZoneInfo("UTC"))
    await repo.save_fit("42", await source.run_streams("42"))
    await repo.store_details([await fetch_workout(Client(), "42")])
    query = QueryService(repository=repo, tz=UTC, source="garmin")
    server = create_server(query)
    tool = next(t for t in await server._inner.list_tools() if t.name == "get_run_execution")
    identity = (await repo.get_activity("42")).id
    response = (await tool.run({"activity_id": identity, "limit": 1})).structured_content
    assert response["fit"]["status"] == "decoded"
    assert response["fit"]["next_offset"] == 1
    assert len(response["fit"]["samples"]) == 1
    assert "private" not in json.dumps(response)
    assert response["zones"]["garmin"] is None
    assert response["execution"]["steps"][0]["actual"] is None
    with pytest.raises(ValueError):
        await query.run_execution(identity, 0, 1001)


async def test_fit_dynamics_revision_respects_summary(migrated_db):
    from pacebase.domain.entities import RunStreams

    repo = migrated_db
    stamp = datetime(2026, 1, 1, tzinfo=UTC)

    def raw(kind, data):
        return RawPayload(
            source="garmin",
            entity_type=kind,
            entity_external_id="1",
            fetch_time=stamp,
            payload_json=json.dumps(data),
            request_path="/1",
        )

    await repo.persist_page(
        raw_payloads=[
            raw(
                "activity",
                {
                    "activityId": 1,
                    "startTimeGMT": stamp.isoformat(),
                    "activityType": "running",
                    "avgVerticalOscillation": 8.5,
                },
            )
        ],
        activities=[
            Activity(source="garmin", external_id="1", activity_type="run", start_time=stamp)
        ],
        wellness=[],
        streams=None,
        cursor=None,
    )
    for contact in (200, 250):
        await repo.save_fit(
            "1",
            RunStreams(
                raw_payload=raw("activity_file", {}),
                dynamics={"avg_ground_contact_time_ms": contact, "avg_vertical_oscillation_mm": 99},
            ),
        )
        metrics = (await repo.get_activity("1")).metrics
        assert metrics["avg_ground_contact_time_ms"] == contact
        assert metrics["avg_vertical_oscillation_mm"] == 85


async def test_reclassification_removes_only_normalized_run_streams(migrated_db):
    from dataclasses import replace

    from pacebase.adapters.sqlite.sports import replay_types

    repo = migrated_db
    stamp = datetime(2026, 1, 1, tzinfo=UTC)
    fit = (Path(__file__).parents[1] / "fixtures/garmin/synthetic_run.fit").read_bytes()
    file = RawPayload(
        source="garmin",
        entity_type="activity_file",
        entity_external_id="1",
        fetch_time=stamp,
        payload_json=json.dumps({"zip_base64": base64.b64encode(fit).decode()}),
        request_path="/1",
    )
    run = Activity(source="garmin", external_id="1", activity_type="run", start_time=stamp)
    ride = replace(run, activity_type="ride")
    revision = replace(
        file,
        entity_type="activity",
        payload_json=json.dumps(
            {"activityId": 1, "startTimeGMT": stamp.isoformat(), "activityType": "cycling"}
        ),
    )

    async def write(activities, raw):
        await repo.persist_page(
            raw_payloads=raw, activities=activities, wellness=[], streams=None, cursor=None
        )

    await write([run], [file])
    identity = (await repo.get_activity("1")).id
    for offline in (False, True):
        await write([run], [])
        await repo.replay_fit()
        assert await repo.stream_count(identity) == 4
        if offline:
            await write([], [revision])
            await replay_types(repo)
        else:
            await write([ride], [revision])
        assert await repo.stream_count(identity) == 0
        assert not (await repo.fit_detail("1"))["samples"]
        assert await repo.raw_payload_count("activity_file", "1") == 1

    # A later scheduled revision restores the archived run without a download.
    from pacebase.adapters.garmin.repair import repair
    from pacebase.application.garmin_repair import plan_repair

    await write([run], [])
    requests = await plan_repair(repo, stamp.date(), stamp.date(), UTC)
    local = [r for r in requests if r.kind == "local_replay"]
    assert await repair(repo, None, local) == 1
    assert await repo.stream_count(identity) == 4
    assert len((await repo.fit_detail("1"))["samples"]) == 2
    assert await repo.raw_payload_count("activity_file", "1") == 1
