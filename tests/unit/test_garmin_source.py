"""Offline Personal API date windows, pagination and original response retention."""

import json
from datetime import date
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest

from pacebase.adapters.garmin.source import GarminAdapter
from pacebase.application.sync_window import SyncDateWindow
from pacebase.domain.errors import SourcePayloadError

WINDOW = SyncDateWindow(oldest=date(2026, 1, 1), newest=date(2026, 1, 31))


async def test_activity_next_offset_and_repeated_pages():
    rows = [{"activityId": i, "startTimeGMT": "2026-01-02 10:00:00"} for i in range(1, 100)]
    client = AsyncMock()
    source = GarminAdapter(client=client, timezone=ZoneInfo("UTC"))
    client.get_json.side_effect = [rows, [{"activityId": 100, "startTimeGMT": "bad"}]]
    pages = [page async for page in source.activity_pages(WINDOW)]
    assert [len(p.items) for p in pages] == [99, 1]
    assert client.get_json.call_args.kwargs["params"]["start"] == 99

    client.get_json.side_effect = [rows, rows]
    with pytest.raises(SourcePayloadError, match="Repeated"):
        async for _ in source.activity_pages(WINDOW):
            pass


async def test_wellness_batch_boundaries_and_original_responses():
    client = AsyncMock()
    source = GarminAdapter(client=client, timezone=ZoneInfo("UTC"))
    weight = {"dailyWeightSummaries": [], "previousDateWeight": {"weight": 70}}
    first = [{"data": []}, [], None, weight, []]
    second = [
        {"data": []},
        [],
        {"hrvSummaries": [{"calendarDate": "2026-01-31", "lastNightAvg": 40}]},
        None,
        [],
    ]
    client.get_json.side_effect = first + second
    pages = [page async for page in source.wellness_pages(WINDOW)]
    assert len(pages) == 2 and not pages[0].items
    assert "includeAll=true" in pages[0].raw_payloads[3].request_path
    assert [json.loads(p.payload_json) for p in pages[0].raw_payloads] == first
    assert "endDate=2026-01-30" in pages[0].raw_payloads[0].request_path
    assert "startDate=2026-01-31" in pages[1].raw_payloads[0].request_path
    assert source.map_wellness(pages[1].items[0]).hrv == 40


async def test_malformed_wellness_is_not_clean_coverage():
    client = AsyncMock()
    client.get_json.side_effect = [{"data": [{"calendarDate": "2026-02-01"}]}, [], None, None, []]
    source = GarminAdapter(client=client, timezone=ZoneInfo("UTC"))
    with pytest.raises(SourcePayloadError, match="outside requested range"):
        await anext(source.wellness_pages(WINDOW))
