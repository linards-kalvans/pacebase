"""Offline tests for selecting Garmin without touching Intervals data."""

from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from pacebase import cli
from pacebase.config import load_settings
from pacebase.domain.errors import ConfigurationError


def test_source_selection(tmp_path):
    env = {"PACEBASE_DATABASE_PATH": str(tmp_path / "training.db"), "PACEBASE_SOURCE": "garmin"}
    with pytest.raises(ConfigurationError, match="GARMIN_PERSONAL_API_KEY"):
        load_settings(env)
    with pytest.raises(ConfigurationError, match="PACEBASE_SOURCE"):
        load_settings({**env, "PACEBASE_SOURCE": "unsupported"})
    settings = load_settings({**env, "GARMIN_PERSONAL_API_KEY": "private-key"})
    assert settings.source == "garmin"
    assert settings.database_path == tmp_path / "training.garmin.db"
    assert "private-key" not in repr(settings)
    assert settings.bootstrap_oldest == datetime.now(settings.timezone).date() - timedelta(days=29)


async def test_provider_isolation(tmp_path):
    env = {"PACEBASE_DATABASE_PATH": str(tmp_path / "training.db")}
    intervals = load_settings({**env, "INTERVALS_API_KEY": "test"})
    garmin = load_settings({**env, "PACEBASE_SOURCE": "garmin", "GARMIN_PERSONAL_API_KEY": "test"})
    for settings in (intervals, garmin):
        runtime = await cli.build_runtime(settings)
        await runtime.aclose()
    for selected, other in ((intervals, garmin), (garmin, intervals)):
        with pytest.raises(ConfigurationError, match="database"):
            await cli.build_runtime(replace(selected, database_path=other.database_path))


async def test_real_runtime_sync_and_revisions(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    import io
    import zipfile
    from pathlib import Path
    from urllib.parse import urlparse

    import httpx

    from pacebase.adapters.garmin.client import BASE_URL, TOKEN_PATH

    settings = load_settings(
        {
            "PACEBASE_SOURCE": "garmin",
            "GARMIN_PERSONAL_API_KEY": "private-key",
            "PACEBASE_TIMEZONE": "Europe/Riga",
            "PACEBASE_DATABASE_PATH": str(tmp_path / "test.db"),
        }
    )
    today = datetime.now(settings.timezone).date()
    key = today.isoformat()
    previous = (today - timedelta(days=1)).isoformat()
    run = {
        "activityId": 15,
        "activityType": {"typeKey": "running"},
        "startTimeGMT": f"{previous} 23:00:00",
        "averageSpeed": 4,
        "activityTrainingLoad": 123.5,
        "avgPower": 245,
        "avgVerticalOscillation": 8.5,
    }
    ride = {**run, "activityId": 16, "activityType": {"typeKey": "cycling"}}
    future = {**run, "activityId": 17, "startTimeGMT": f"{key} 23:00:00"}
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as output:
        output.writestr(
            "run.fit",
            (Path(__file__).parents[1] / "fixtures/garmin/synthetic_run.fit").read_bytes(),
        )
    original = archive.getvalue()
    failed = False
    downloads = []
    steps = 5000

    async def request(self, method, url, *, headers, params):
        assert url.startswith(BASE_URL + "/")
        path = urlparse(url).path
        if method == "POST":
            assert path == TOKEN_PATH and headers["Authorization"] == "ApiKey private-key"
            return httpx.Response(200, text="access")
        assert headers["Authorization"] == "Bearer access"
        if path.startswith("/activitylist-service/"):
            return httpx.Response(200, json=[run, ride, future])
        if path.startswith("/download-service/"):
            downloads.append(path)
            return httpx.Response(200, content=original)
        if failed:
            return httpx.Response(403, text="private-key")
        if path == "/usersummary-service/v2/dailysummaries":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "calendarDate": key,
                            "heartRate": {"restingValue": 50},
                            "movement": {"steps": {"value": steps}},
                            "bodyBattery": {"chargedValue": 0},
                            "stress": {"avgLevel": 0},
                        }
                    ]
                },
            )
        if path == "/sleep-service/sleep/dailySleepSummariesByDate":
            return httpx.Response(
                200,
                json=[
                    {
                        "calendarDate": key,
                        "sleepTimeSeconds": 28800,
                        "sleepScores": {"overall": {"value": 75}},
                    }
                ],
            )
        if path.startswith("/hrv-service/hrv/daily/"):
            return httpx.Response(
                200, json={"hrvSummaries": [{"calendarDate": key, "lastNightAvg": 40}]}
            )
        if path.startswith("/weight-service/weight/range/"):
            return httpx.Response(
                200,
                json={
                    "dailyWeightSummaries": [{"summaryDate": key, "latestWeight": {"weight": 72.5}}]
                },
            )
        assert path.startswith("/metrics-service/metrics/maxmet/daily/")
        return httpx.Response(
            200, json=[{"generic": {"calendarDate": key, "vo2MaxPreciseValue": 52.3}}]
        )

    monkeypatch.setattr(httpx.AsyncClient, "request", request)
    runtime = await cli.build_runtime(settings)
    try:
        repo = runtime.repository
        result = await runtime.sync_service.sync()
        assert result.exit_code == 0
        assert (result.activities_written, result.streams_written, result.wellness_written) == (
            2,
            4,
            1,
        )
        baseline = await repo.latest_terminal_completed_at()
        assert baseline is not None

        async def measurements():
            a = await repo._db.execute(
                "SELECT garmin_training_load, training_load, avg_power_watts, avg_vertical_oscillation_mm FROM activities WHERE external_id='15'"
            )
            w = await repo._db.execute(
                "SELECT daily_steps, body_battery_charged, daily_spo2_avg_percent FROM daily_wellness"
            )
            return tuple(await a.fetchone()), tuple(await w.fetchone())

        assert await measurements() == ((123.5, None, 245, 85), (5000, 0, None))
        run["activityTrainingLoad"] = 0
        run.pop("avgPower")
        steps = 6000
        run["distance"] = 5000
        result = await runtime.sync_service.reimport(today, today)
        assert result.exit_code == 0
        assert await repo.activity_count() == 2
        activity = await repo.get_activity_by_source("garmin", "15")
        assert activity.distance == 5000 and activity.average_pace == 250
        assert len(await repo.get_streams(activity.id)) == 4
        assert await repo.raw_payload_count("activity_file", "15") == 2
        assert downloads == ["/download-service/files/activity/15"] * 2
        assert await repo.wellness_count() == 1
        day = await repo.get_wellness(today)
        assert (
            day.resting_hr,
            day.stress,
            day.hrv,
            day.sleep_duration,
            day.sleep_score,
            day.weight,
            day.vo2max,
        ) == (50, 0, 40, 8, 75, 72.5, 52.3)
        assert day.hrv_type == "garmin_overnight_average"
        quality = await runtime.query_service.data_quality(as_of=today)
        assert quality.observations["wellness"].source == "garmin"
        expected = ((0, None, None, 85), (6000, 0, None))
        assert await measurements() == expected
        from pacebase.backfill import backfill_metrics

        await repo._db.execute("UPDATE activities SET garmin_training_load=NULL")
        await repo._db.execute("UPDATE daily_wellness SET daily_steps=NULL, hrv_type=NULL")
        await repo._db.commit()
        for _ in range(2):
            assert await backfill_metrics(repo._db) == (2, 1)
            assert await measurements() == expected
            assert (await repo.get_wellness(today)).hrv_type == "garmin_overnight_average"
        assert await repo.raw_payload_count("activity_file", "15") == 2
        await repo._db.execute(
            "UPDATE activities SET avg_ground_contact_time_ms=240 WHERE external_id='15'"
        )
        await repo._db.commit()
        original = b"invalid"
        assert (await runtime.sync_service.reimport(today, today)).exit_code == 2
        assert await repo.raw_payload_count("activity_file", "15") == 3
        assert len(await repo.get_streams(activity.id)) == 4
        contact = await repo._db.execute(
            "SELECT avg_ground_contact_time_ms FROM activities WHERE external_id='15'"
        )
        assert (await contact.fetchone())[0] == 240
        assert await backfill_metrics(repo._db) == (2, 1)
        assert await measurements() == expected
        failed = True
        assert (await runtime.sync_service.sync()).exit_code == 1
        assert await repo.latest_terminal_completed_at() == baseline
    finally:
        await runtime.aclose()


def test_garmin_cli_missing_key(monkeypatch, capsys):
    monkeypatch.setenv("PACEBASE_SOURCE", "garmin")
    monkeypatch.delenv("GARMIN_PERSONAL_API_KEY", raising=False)
    assert cli.main(["sync"]) == 1
    error = capsys.readouterr().err
    assert "GARMIN_PERSONAL_API_KEY" in error
    assert "Traceback" not in error
