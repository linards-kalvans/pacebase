"""Offline request-level Garmin repair scenarios."""

from datetime import UTC, date, datetime, timedelta

import pytest

from pacebase.adapters.garmin.repair import repair
from pacebase.application.garmin_repair import describe_repair, plan_repair
from pacebase.domain.entities import Activity
from pacebase.domain.errors import SourceTransportError


class Client:
    def __init__(self):
        self.calls = []
        self.fail = False

    async def get_json(self, path, params=None):
        self.calls.append(path)
        if self.fail and "dailyHeartRate" in path:
            raise SourceTransportError("offline")
        if "bodyBattery" in path:
            return []
        return None


@pytest.fixture
def store(migrated_db):
    return migrated_db


async def add(store, activity):
    await store.persist_page(
        raw_payloads=[], activities=[activity], wellness=[], streams={}, cursor=None
    )


async def test_bootstrap_inspection_and_late_activity(store):
    end = date(2026, 1, 30)
    for offset in range(2):
        day = (end - timedelta(days=offset)).isoformat()
        for kind in ("hrv", "heart_rate", "body_battery"):
            await store.set_repair_status(kind, day, "data")
    requests = await plan_repair(store, end - timedelta(days=29), end, UTC)
    report = describe_repair(requests)
    assert report["estimated_requests"] == 84
    assert report["missing_date_ranges"] == [{"start": "2026-01-01", "end": "2026-01-28"}]
    await add(
        store,
        Activity(
            source="garmin",
            external_id="1",
            activity_type="run",
            start_time=datetime(2026, 1, 30, 12, tzinfo=UTC),
        ),
    )
    requests = await plan_repair(store, end - timedelta(days=29), end, UTC)
    assert {r.kind for r in requests if r.identity == "1"} == {"activity", "file", "workout"}


async def test_resume_and_empty_chart(store):
    day = date(2026, 1, 1)
    client = Client()
    client.fail = True
    with pytest.raises(SourceTransportError):
        await repair(store, client, await plan_repair(store, day, day, UTC))
    assert await store.repair_statuses() == {
        ("hrv", "2026-01-01"): "empty",
        ("heart_rate", "2026-01-01"): "retryable",
    }
    client.fail = False
    assert await repair(store, client, await plan_repair(store, day, day, UTC)) == 2
    assert await plan_repair(store, day, day, UTC) == []
    assert len(await plan_repair(store, day, day, UTC, refresh_empty=True)) == 3
    assert sum("hrv-service" in path for path in client.calls) == 1


async def test_existing_archives_and_explicit_refresh(store):
    day = date(2026, 1, 1)
    await add(
        store,
        Activity(
            source="garmin",
            external_id="1",
            activity_type="run",
            start_time=datetime(2026, 1, 1, 12, tzinfo=UTC),
        ),
    )
    await store._db.execute(
        "INSERT INTO raw_payloads(source,entity_type,entity_external_id,fetch_time,payload_json,request_path) VALUES (?, ?, ?, '2026-01-01','{}','/file')",
        ("garmin", "activity_file", "1"),
    )
    await store._db.execute(
        "INSERT INTO garmin_details VALUES (?, ?, ?, ?, '2026-01-01')",
        ("activity_detail", "1", "/activity-service/activity/1", "{}"),
    )
    await store._db.commit()
    requests = await plan_repair(store, day, day, UTC)
    assert {r.kind for r in requests if r.identity == "1"} == {"workout", "local_replay"}
    assert describe_repair(requests)["estimated_requests"] == 4
    requests = await plan_repair(store, day, day, UTC, refresh_all=True)
    assert {r.kind for r in requests if r.identity == "1"} == {"activity", "file", "workout"}


async def test_request_limit(store):
    day = date(2026, 1, 1)
    client = Client()
    requests = await plan_repair(store, day, day, UTC)
    assert await repair(store, client, requests, limit=1) == 1
    assert len(client.calls) == 1
    assert len(await plan_repair(store, day, day, UTC)) == 2


async def test_empty_series_and_unsupported_endpoint(store):
    from pacebase.domain.errors import UnsupportedResourceError

    class Optional:
        async def get_json(self, path, params=None):
            if "bodyBattery" in path:
                raise UnsupportedResourceError("unavailable")
            return {"hrvReadings": [], "heartRateValues": []}

    day = date(2026, 1, 1)
    assert await repair(store, Optional(), await plan_repair(store, day, day, UTC)) == 3
    assert not await plan_repair(store, day, day, UTC)
    assert {r.kind for r in await plan_repair(store, day, day, UTC, refresh_empty=True)} == {
        "hrv",
        "heart_rate",
    }


async def test_late_run_across_dst_and_bounded_download(store):
    from pathlib import Path
    from zoneinfo import ZoneInfo

    tz = ZoneInfo("Europe/Riga")
    day = date(2026, 3, 29)
    await add(
        store,
        Activity(
            source="garmin",
            external_id="42",
            activity_type="run",
            start_time=datetime(2026, 3, 28, 22, 10, tzinfo=UTC),
        ),
    )

    class Download(Client):
        async def get_bytes(self, path):
            self.calls.append(path)
            return (Path(__file__).parents[1] / "fixtures/garmin/synthetic_run.fit").read_bytes()

    client = Download()
    assert await repair(store, client, await plan_repair(store, day, day, tz)) == 6
    assert len((await store.fit_detail("42"))["samples"]) == 2
    assert await plan_repair(store, day, day, tz) == []
    assert len(client.calls) == 6


async def test_migration_rolls_back_after_partial_ddl(tmp_path, monkeypatch):
    from pacebase.adapters.sqlite import fit
    from pacebase.adapters.sqlite.database import open_database, run_migrations

    async def fail(db):
        raise RuntimeError("interrupted")

    async with open_database(tmp_path / "trial.db") as db:
        with monkeypatch.context() as m:
            m.setattr(fit, "apply_fit_schema", fail)
            with pytest.raises(RuntimeError, match="interrupted"):
                await run_migrations(db)
        assert (await db.execute_fetchall("pragma user_version"))[0][0] == 16
        assert "provider_type" not in {
            r[1] for r in await db.execute_fetchall("pragma table_info(activities)")
        }
        await run_migrations(db)
        assert (await db.execute_fetchall("pragma user_version"))[0][0] == 18


def test_scheduled_cli_repair_and_offline_preview(tmp_path, monkeypatch, capsys):
    import json
    from pathlib import Path

    from pacebase import cli
    from pacebase.adapters.garmin.client import GarminClient

    calls = []

    async def fetched(self, path, params=None):
        calls.append(path)
        if path.endswith("/simple"):
            return [{"key": "running"}, {"key": "custom_run", "parent": "running"}]
        if path.endswith("search/activities"):
            return [
                {
                    "activityId": 42,
                    "activityType": {"typeKey": "custom_run"},
                    "startTimeGMT": datetime.now(UTC).isoformat(),
                }
            ]
        if path.endswith("dailysummaries"):
            return {"data": []}
        if "/hrv/daily/" in path:
            return {"hrvSummaries": []}
        if "/weight/range/" in path:
            return {"dailyWeightSummaries": []}
        if (
            "/maxmet/" in path
            or "/sleep/" in path
            or "bodyBattery" in path
            or path.endswith(("/workouts", "Zones/v2"))
        ):
            return []
        return None

    async def download(self, path):
        calls.append(path)
        return (Path(__file__).parents[1] / "fixtures/garmin/synthetic_run.fit").read_bytes()

    monkeypatch.setattr(GarminClient, "get_json", fetched)
    monkeypatch.setattr(GarminClient, "get_bytes", download)
    monkeypatch.setenv("PACEBASE_SOURCE", "garmin")
    monkeypatch.setenv("PACEBASE_TIMEZONE", "UTC")
    monkeypatch.setenv("GARMIN_PERSONAL_API_KEY", "test")
    monkeypatch.setenv(
        "PACEBASE_BOOTSTRAP_OLDEST", (datetime.now(UTC).date() - timedelta(days=29)).isoformat()
    )
    assert cli.main(["sync"]) == 0
    assert sum("download-service" in path for path in calls) == 1
    assert sum("bodyBattery" in path for path in calls) <= 9
    assert cli.main(["sync"]) == 0
    assert sum("download-service" in path for path in calls) == 1
    assert sum(path.endswith("/workouts") for path in calls) == 1
    calls.clear()
    monkeypatch.delenv("GARMIN_PERSONAL_API_KEY")
    capsys.readouterr()
    assert cli.main(["garmin-replay"]) == 0
    assert json.loads(capsys.readouterr().out)["fit"]["decoded"] == 1
    assert (
        cli.main(["garmin-details", "--start", "2026-01-01", "--end", "2026-01-02", "--dry-run"])
        == 0
    )
    assert json.loads(capsys.readouterr().out)["estimated_requests"] == 6
    assert calls == []
