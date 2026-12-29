"""Garmin data flows through SQLite and the MCP read contracts."""

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from pacebase.adapters.mcp.server import create_server
from pacebase.adapters.sqlite.schema_v15 import ACTIVITY_COLUMNS, WELLNESS_COLUMNS
from pacebase.adapters.sqlite.schema_v16 import NEW_ACTIVITY_COLUMNS, NEW_WELLNESS_COLUMNS
from pacebase.application.query_service import QueryService
from pacebase.domain.entities import Activity, DailyWellness


async def test_garmin_measurements_and_summary_through_mcp(migrated_db):
    repo = migrated_db
    now = datetime(2026, 8, 11, 12, tzinfo=UTC)
    today = now.date()
    yesterday = today - timedelta(days=1)
    activity_values = {
        name: ("AEROBIC_BASE" if kind == "TEXT" else 2)
        for name, kind in (ACTIVITY_COLUMNS | NEW_ACTIVITY_COLUMNS).items()
    }
    wellness_values = {
        name: ("GOOD" if kind == "TEXT" else 4)
        for name, kind in (WELLNESS_COLUMNS | NEW_WELLNESS_COLUMNS).items()
    }
    wellness_values["weight_entries_json"] = '[{"weight":72}]'
    await repo.persist_page(
        raw_payloads=[],
        activities=[
            Activity(
                source="garmin",
                external_id="123",
                activity_type="run",
                start_time=now,
                duration=3600,
                training_load=999,
                perceived_effort=8,
                distance=10000,
            )
        ],
        wellness=[
            DailyWellness(date=today, hrv=28, hrv_type="garmin_overnight_average"),
            DailyWellness(date=yesterday, hrv=32, hrv_type="garmin_overnight_average"),
            DailyWellness(date=yesterday - timedelta(days=1), hrv=99, hrv_type="sdnn"),
        ],
        streams=None,
        cursor=None,
        metrics={
            "123": activity_values,
            (yesterday - timedelta(days=1)).isoformat(): wellness_values,
            today.isoformat(): wellness_values,
            yesterday.isoformat(): wellness_values,
        },
    )
    service = QueryService(repository=repo, tz=ZoneInfo("UTC"), source="garmin")
    service._now = lambda: now
    server = create_server(service)
    tools = {t.name: t for t in await server._inner.list_tools()}

    async def call(name, **kwargs):
        return (await tools[name].run(kwargs)).structured_content

    recent = await call("get_recent_activities", days=7)
    assert recent["schema_version"] == "3.0"
    row = recent["activities"][0]
    assert all(row[k] == v for k, v in activity_values.items())
    assert "training_load" not in row and "perceived_effort" not in row
    detail = await call("get_activity", activity_id=row["id"])
    assert detail["schema_version"] == "3.0"
    assert all(detail["activity"][k] == v for k, v in activity_values.items())
    wellness = await call("get_daily_wellness", start=yesterday.isoformat(), end=today.isoformat())
    assert wellness["schema_version"] == "3.0"
    assert all(
        wellness["wellness"][0][k] == v
        for k, v in wellness_values.items()
        if k != "weight_entries_json"
    )
    assert wellness["wellness"][0]["weight_entries"] == [{"weight": 72}]
    assert "weight_entries_json" not in wellness["wellness"][0]
    assert "readiness" not in wellness["wellness"][0]
    recovery = await call("get_recovery_status", target_date=today.isoformat())
    quality = (await call("get_recovery_quality", target_date=today.isoformat()))["hrv"]
    assert (
        quality["metric_type"]
        == recovery["hrv_type"]
        == wellness["wellness"][0]["hrv_type"]
        == "garmin_overnight_average"
    )
    assert quality["type_known"] and quality["deviation"] == -4
    assert recovery["hrv_baseline_mean"] == 32
    assert recovery["schema_version"] == "3.0"
    assert recovery["garmin_metrics"]["body_battery_charged"]["latest"] == 4
    summary = await call("get_training_summary", start=yesterday.isoformat(), end=today.isoformat())
    assert summary["schema_version"] == "3.0"
    assert summary["volume"]["days_7"]["all_garmin_training_load"] == 2
    assert summary["volume"]["days_7"]["aerobic_training_effect"] is not None
    assert summary["volume"]["days_7"]["hr_zone_1_seconds"]["total"] == 2
    assert summary["volume"]["days_28"]["daily_active_calories"]["total"] == 8
    assert recovery["garmin_metrics"]["stress_high_ms"]["sample_count"] == 3
    assert "garmin_hrv_status" not in recovery["garmin_metrics"]
