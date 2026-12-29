"""Detail sync, provenance, analysis and MCP projection using a local source."""

from datetime import UTC, date, datetime
from functools import partial

import pytest

from pacebase.adapters.garmin.details import fetch_activity, fetch_day, project_detail
from pacebase.adapters.mcp.server import create_server
from pacebase.application.detail_sync import sync_details
from pacebase.application.query_service import QueryService
from pacebase.domain.entities import Activity, DailyWellness
from pacebase.domain.errors import SourceTransportError


class Client:
    fail = False

    async def get_json(self, path, params=None):
        if "activity-service" in path:
            return {
                "summaryDTO": {"totalWork": 200, "startLatitude": 55},
                "splitSummaries": [{"splitType": "RUN", "distance": 500}],
            }
        if "hrv-service" in path:
            return {"hrvReadings": [{"hrvValue": 30}, {"hrvValue": 40}]}
        if "dailyHeartRate" in path:
            return {"heartRateValues": [[1000, 60], [2000, None], [3000, 70]]}
        if self.fail:
            raise SourceTransportError("offline")
        return [{"bodyBatteryValuesArray": [[1000, 80], [2000, 0]]}]


async def test_detail_replay_and_mcp(migrated_db):
    repo = migrated_db
    day = date(2026, 1, 1)
    await repo.persist_page(
        raw_payloads=[],
        activities=[
            Activity(
                source="garmin",
                external_id="1",
                activity_type="run",
                start_time=datetime(2026, 1, 1, 12, tzinfo=UTC),
            )
        ],
        wellness=[DailyWellness(date=day)],
        cursor=None,
        streams=None,
    )
    client = Client()
    run = partial(
        sync_details,
        repo,
        start=day,
        end=day,
        tz=UTC,
        activity=partial(fetch_activity, client),
        daily=partial(fetch_day, client),
        project=project_detail,
    )
    client.fail = True
    with pytest.raises(SourceTransportError):
        await run()
    assert await repo.raw_payload_count("activity_detail", "1") == 1
    assert await repo.raw_payload_count("wellness_detail", day.isoformat()) == 0
    client.fail = False
    assert await run() == 3
    assert await run() == 0
    assert await run(refresh=True) == 4
    assert await repo.raw_payload_count("wellness_detail", day.isoformat()) == 6
    server = create_server(QueryService(repository=repo, tz=UTC, source="garmin"))
    tools = {t.name: t for t in await server._inner.list_tools()}

    async def call(name, **args):
        return (await tools[name].run(args)).structured_content

    activity = await repo.get_activity_by_source("garmin", "1")
    result = await call("get_activity", activity_id=activity.id)
    assert result["activity"]["garmin_detail"]["activity_summary"] == {"totalWork": 200}
    assert "startLatitude" not in repr(result)
    args = {"start": day.isoformat(), "end": day.isoformat()}
    assert "intraday" not in await call("get_daily_wellness", **args)
    result = await call("get_daily_wellness", **args, include_intraday=True)
    data = result["intraday"][day.isoformat()]
    assert len(data["hrv_readings"]) == 2
    assert data["statistics"]["heart_rate_bpm"]["mean"] == 65
    assert data["statistics"]["hrv_ms"]["mean"] == 35
    assert data["statistics"]["body_battery"]["min"] == 0
