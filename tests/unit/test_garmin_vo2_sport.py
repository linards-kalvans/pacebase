import json
from datetime import UTC, date, datetime

import pytest

from pacebase.adapters.garmin.vo2 import fetch_vo2, parse_vo2
from pacebase.domain.entities import RawPayload
from pacebase.domain.errors import SourcePayloadError


def raw(value):
    return RawPayload(
        source="garmin",
        entity_type="vo2_history",
        entity_external_id="vo2/2026-01-01/2026-01-31",
        fetch_time=datetime(2026, 1, 1, tzinfo=UTC),
        request_path="/metrics",
        payload_json=json.dumps(value),
    )


def test_distinct_sport_series_and_missing_values():
    value = [
        {
            "generic": {"calendarDate": "2026-01-02", "vo2MaxPreciseValue": 52.5},
            "cycling": {"calendarDate": "2026-01-02", "vo2MaxValue": 48},
            "rowing": {"calendarDate": "2026-01-02"},
        }
    ]
    assert parse_vo2(raw(value)) == [
        ("2026-01-02", "running", 52.5),
        ("2026-01-02", "cycling", 48.0),
    ]


@pytest.mark.parametrize(
    "value",
    [
        [{"generic": {"calendarDate": "2026-02-01", "vo2MaxValue": 50}}],
        [{"cycling": {"calendarDate": "bad", "vo2MaxValue": 50}}],
        [{"cycling": {"calendarDate": "2026-01-02", "vo2MaxValue": float("nan")}}],
        [{"cycling": {"calendarDate": "2026-01-02", "vo2MaxValue": True}}],
        [
            {"generic": {"calendarDate": "2026-01-02", "vo2MaxValue": 50}},
            {"generic": {"calendarDate": "2026-01-02", "vo2MaxValue": 51}},
        ],
    ],
)
def test_reject_invalid_or_duplicate_measurements(value):
    with pytest.raises(SourcePayloadError):
        parse_vo2(raw(value))


async def test_fetch_retains_request_provenance():
    class Client:
        async def get_json(self, path, params):
            assert path == "/metrics-service/metrics/maxmet/daily/2026-01-01/2026-01-31"
            assert params == {"sport": ["RUNNING", "CYCLING", "ROWING"]}
            return [{"cycling": {"calendarDate": "2026-01-02", "vo2MaxValue": 48}}]

    result = await fetch_vo2(Client(), date(2026, 1, 1), date(2026, 1, 31))
    assert result.entity_type == "vo2_history"
    assert result.entity_external_id == "vo2/2026-01-01/2026-01-31"
    assert result.request_path.endswith("?sport=RUNNING&sport=CYCLING&sport=ROWING")
    assert parse_vo2(result) == [("2026-01-02", "cycling", 48.0)]


async def test_core_wellness_fetch_preserves_running_contract_and_all_series():
    from zoneinfo import ZoneInfo

    from pacebase.adapters.garmin.mapper import map_wellness
    from pacebase.adapters.garmin.source import GarminAdapter
    from pacebase.application.sync_window import SyncDateWindow

    class Client:
        async def get_json(self, path, params):
            if "dailysummaries" in path:
                return {"data": []}
            if "/sleep/" in path:
                return []
            if "/hrv/" in path:
                return {"hrvSummaries": []}
            if "/weight/" in path:
                return {"dailyWeightSummaries": []}
            assert params == {"sport": ["RUNNING", "CYCLING", "ROWING"]}
            return [
                {
                    "generic": {"calendarDate": "2026-01-02", "vo2MaxPreciseValue": 52.5},
                    "cycling": {"calendarDate": "2026-01-02", "vo2MaxPreciseValue": 49.0},
                }
            ]

    adapter = GarminAdapter(client=Client(), timezone=ZoneInfo("UTC"))
    page = await anext(
        adapter.wellness_pages(SyncDateWindow(oldest=date(2026, 1, 1), newest=date(2026, 1, 30)))
    )
    assert map_wellness(page.items[0]).vo2max == 52.5
    vo2_raw = next(row for row in page.raw_payloads if row.entity_external_id.startswith("vo2/"))
    assert vo2_raw.entity_type == "wellness"
    assert parse_vo2(vo2_raw) == [("2026-01-02", "running", 52.5), ("2026-01-02", "cycling", 49.0)]
