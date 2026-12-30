"""Garmin Personal API source adapter."""

from __future__ import annotations

import base64
import json
from collections.abc import AsyncIterator, Mapping
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import Any
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from pacebase.adapters.garmin.mapper import activity_start, map_activity, map_wellness
from pacebase.adapters.garmin.metrics import activity_metrics, wellness_metrics
from pacebase.application.sync_window import SyncDateWindow
from pacebase.domain.entities import Activity, RawPayload, RunStreams
from pacebase.domain.errors import SourcePayloadError
from pacebase.domain.types import Page


class GarminAdapter:
    name = "garmin"

    def map_activity(self, item: Mapping[str, Any], *, source: str = "garmin") -> Activity:
        return map_activity(item, source=source, hierarchy=self.hierarchy)

    map_wellness = staticmethod(map_wellness)

    def __init__(self, *, client: Any, timezone: ZoneInfo) -> None:
        self.hierarchy: dict[str, str] = {}
        self._client = client
        self._timezone = timezone

    @property
    def capabilities(self) -> set[str]:
        return {"activities", "wellness", "run_streams"}

    @staticmethod
    def external_id(item: Mapping[str, Any]) -> str:
        value = item.get("activityId", item.get("id"))
        if value is None:
            raise SourcePayloadError("Missing Garmin identity")
        return str(value)

    async def activity_pages(
        self, window: SyncDateWindow
    ) -> AsyncIterator[Page[Mapping[str, Any]]]:
        start = 0
        limit = 99
        path = "/activitylist-service/activities/search/activities"
        seen: set[str] = set()
        while True:
            params = {
                "start": start,
                "limit": limit,
                "startDate": (window.oldest - timedelta(days=1)).isoformat(),
                "endDate": (window.newest + timedelta(days=1)).isoformat(),
            }
            data = await self._client.get_json(path, params=params)
            if not isinstance(data, list) or not all(
                isinstance(item, Mapping) and item.get("activityId") is not None for item in data
            ):
                raise SourcePayloadError("Invalid Garmin activities response")
            items = []
            for item in data:
                identity = self.external_id(item)
                if identity in seen:
                    raise SourcePayloadError("Repeated Garmin activity during pagination")
                seen.add(identity)
                try:
                    timestamp = activity_start(item)
                except SourcePayloadError:
                    # Preserve malformed records for the service's per-item error handling.
                    items.append(item)
                    continue
                if window.oldest <= timestamp.astimezone(self._timezone).date() <= window.newest:
                    items.append(item)
            yield Page(
                items=items,
                request_path=path + "?" + urlencode(params),
                metrics={self.external_id(item): activity_metrics(item) for item in items},
            )
            if len(data) < limit:
                break
            start += len(data)

    async def wellness_pages(
        self, window: SyncDateWindow
    ) -> AsyncIterator[Page[Mapping[str, Any]]]:
        day = window.oldest
        while day <= window.newest:
            end = min(day + timedelta(days=29), window.newest)
            start_key, end_key = day.isoformat(), end.isoformat()
            params = {"startDate": start_key, "endDate": end_key}
            raw: list[RawPayload] = []
            responses = {}
            for name, path, query in (
                ("summary", "/usersummary-service/v2/dailysummaries", params),
                ("sleep", "/sleep-service/sleep/dailySleepSummariesByDate", params),
                ("hrv", f"/hrv-service/hrv/daily/{start_key}/{end_key}", {}),
                (
                    "weight",
                    f"/weight-service/weight/range/{start_key}/{end_key}",
                    {"includeAll": "true"},
                ),
            ):
                response = await self._client.get_json(path, params=query)
                responses[name] = response
                raw.append(
                    RawPayload(
                        source=self.name,
                        entity_type="wellness",
                        entity_external_id=f"{name}/{start_key}/{end_key}",
                        fetch_time=datetime.now(UTC),
                        payload_json=json.dumps(response),
                        request_path=path + ("?" + urlencode(query) if query else ""),
                    )
                )
            # Keep the existing wellness archive shape so offline backfill continues
            # to reconstruct the same running projection.
            from pacebase.adapters.garmin.vo2 import fetch_vo2

            vo2_raw = await fetch_vo2(self._client, day, end)
            responses["vo2"] = json.loads(vo2_raw.payload_json)
            raw.append(replace(vo2_raw, entity_type="wellness"))
            items = wellness_items(responses, day, end)
            yield Page(
                items=items,
                raw_payloads=raw,
                metrics={item["id"]: wellness_metrics(item) for item in items},
            )
            day = end + timedelta(days=1)

    async def run_streams(self, external_id: str) -> RunStreams | None:
        from pacebase.adapters.garmin.fit import decode_run_streams

        if not external_id.isascii() or not external_id.isdecimal() or int(external_id) <= 0:
            raise SourcePayloadError("Invalid Garmin activity ID")
        path = f"/download-service/files/activity/{external_id}"
        data = await self._client.get_bytes(path)
        if not data:
            return None
        raw = RawPayload(
            source="garmin",
            entity_type="activity_file",
            entity_external_id=external_id,
            fetch_time=datetime.now(UTC),
            payload_json=json.dumps({"zip_base64": base64.b64encode(data).decode("ascii")}),
            request_path=path,
        )
        try:
            return replace(decode_run_streams(data), raw_payload=raw)
        except SourcePayloadError:
            # Unsupported or damaged originals must not erase previously valid samples.
            return RunStreams(raw_payload=raw, decode_failed=True)


def wellness_items(responses: dict[str, Any], day: date, end: date) -> list[dict[str, Any]]:
    """Join original wellness records by Garmin's local calendar date."""
    summary, sleep, hrv, weight, vo2 = (
        responses[k] for k in ("summary", "sleep", "hrv", "weight", "vo2")
    )
    for document, field in (
        (summary, "data"),
        (hrv, "hrvSummaries"),
        (weight, "dailyWeightSummaries"),
    ):
        if document is not None and (not isinstance(document, Mapping) or field not in document):
            raise SourcePayloadError("Invalid Garmin wellness response")
    groups: dict[str, dict[str, Any]] = {}

    def add(name: str, rows: Any, date_field: str) -> None:
        if rows is None:
            return
        if not isinstance(rows, list):
            raise SourcePayloadError("Invalid Garmin wellness response rows")
        for row in rows:
            if not isinstance(row, Mapping) or not isinstance(row.get(date_field), str):
                raise SourcePayloadError("Invalid Garmin wellness date")
            key = row[date_field]
            try:
                date_value = date.fromisoformat(key)
            except ValueError as exc:
                raise SourcePayloadError("Invalid Garmin wellness date") from exc
            if not day <= date_value <= end:
                raise SourcePayloadError("Garmin wellness date outside requested range")
            target = groups.setdefault(key, {"id": key})
            if name in target:
                raise SourcePayloadError("Duplicate Garmin wellness record for date")
            target[name] = row

    add("summary", (summary or {}).get("data"), "calendarDate")
    add("sleep", sleep, "calendarDate")
    add("hrv", (hrv or {}).get("hrvSummaries"), "calendarDate")
    add("weight", (weight or {}).get("dailyWeightSummaries"), "summaryDate")
    if vo2 is not None and not isinstance(vo2, list):
        raise SourcePayloadError("Invalid Garmin VO2 response")
    generic = []
    for row in vo2 or []:
        if not isinstance(row, Mapping):
            raise SourcePayloadError("Invalid Garmin VO2 row")
        if row.get("generic") is not None:
            generic.append(row["generic"])
    add("vo2", generic, "calendarDate")
    return [groups[key] for key in sorted(groups)]
