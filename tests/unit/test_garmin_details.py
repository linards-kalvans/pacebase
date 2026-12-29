"""Garmin detail requests retain originals and expose only selected values."""

from datetime import date

import pytest

from pacebase.adapters.garmin.details import fetch_activity, fetch_day, project_detail
from pacebase.domain.errors import SourcePayloadError


class Client:
    async def get_json(self, path, params=None):
        if "activity-service" in path:
            return {"summaryDTO": {"distance": 100, "startLatitude": 1}, "description": "private"}
        if "hrv-service" in path:
            return {
                "hrvReadings": [
                    {"hrvValue": 30, "readingTimeGMT": "2026-01-02T00:00:00", "userProfilePk": 5}
                ],
                "userProfilePk": 5,
            }
        if "dailyHeartRate" in path:
            return {"heartRateValues": [[1000, 60]], "userProfilePK": 5}
        return [{"bodyBatteryValuesArray": [[1000, 80]], "date": "2026-01-02", "secret": 1}]


async def test_requests_and_allowlisted_projection():
    a = (await fetch_activity(Client(), "123"))[0]
    assert project_detail(a) == {"activity_summary": {"distance": 100}, "activity_splits": []}
    assert "startLatitude" in a.payload_json
    h, r, b = await fetch_day(Client(), date(2026, 1, 2))
    assert project_detail(h)["hrv_readings"][0] == {
        "hrvValue": 30,
        "readingTimeGMT": "2026-01-02T00:00:00",
    }
    assert project_detail(r)["daily_heart_rate"]["heartRateValues"] == [[1000, 60]]
    assert project_detail(b)["body_battery"][0]["bodyBatteryValuesArray"] == [[1000, 80]]
    assert len({x.request_path for x in (h, r, b)}) == 3
    with pytest.raises(SourcePayloadError):
        await fetch_activity(Client(), "../bad")


async def test_identity_validation_and_private_fields():
    import json
    from dataclasses import replace

    activity = (await fetch_activity(Client(), "123"))[0]
    content = {
        "activityId": 123,
        "summaryDTO": {
            "totalWork": 12,
            "minHR": 42,
            "recoveryHeartRate": 22,
            "normalizedPower": 100,
            "avgGradeAdjustedSpeed": 2,
            "startLatitude": 1,
        },
        "splitSummaries": [{"distance": 10, "startLongitude": 2}],
    }
    projected = project_detail(replace(activity, payload_json=json.dumps(content)))
    assert projected["activity_summary"]["recoveryHeartRate"] == 22
    assert projected["activity_splits"] == [{"distance": 10}]
    content["activityId"] = 999
    with pytest.raises(SourcePayloadError):
        project_detail(replace(activity, payload_json=json.dumps(content)))
    h, r, b = await fetch_day(Client(), date(2026, 1, 2))
    with pytest.raises(SourcePayloadError):
        project_detail(
            replace(h, payload_json=json.dumps({"hrvSummary": {"calendarDate": "2026-01-03"}}))
        )
    with pytest.raises(SourcePayloadError):
        project_detail(replace(r, payload_json=json.dumps({"calendarDate": "2026-01-03"})))
    with pytest.raises(SourcePayloadError):
        project_detail(replace(b, payload_json=json.dumps([{"date": "2026-01-03"}])))
    cleaned = project_detail(
        replace(r, payload_json=json.dumps({"heartRateValues": [[1, 55], [2, {"private": 1}]]}))
    )
    assert cleaned["daily_heart_rate"]["heartRateValues"] == [[1, 55]]
