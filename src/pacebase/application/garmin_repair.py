"""Plan and resume bounded Garmin repairs without affecting core cursors."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, tzinfo
from typing import Any

from pacebase.domain.entities import Activity


def detail_sport(activity: Activity) -> str | None:
    if activity.category in ("cycling", "strength"):
        return activity.category
    if activity.activity_type == "hike":
        return "hiking"
    if activity.activity_type in ("multi_sport", "multisport", "triathlon", "duathlon"):
        return "multisport"
    return None


@dataclass(frozen=True)
class RepairRequest:
    kind: str
    identity: str
    day: date


async def plan_repair(
    store: Any,
    start: date,
    end: date,
    tz: tzinfo,
    *,
    refresh_empty: bool = False,
    refresh_all: bool = False,
    sports_only: bool = False,
) -> list[RepairRequest]:
    if start > end:
        raise ValueError("Invalid detail date range")
    statuses = await store.repair_statuses()
    activities = await store.list_repair_activities(
        datetime.combine(start, time.min, tz), datetime.combine(end, time.max, tz)
    )
    requests = []
    for activity in activities:
        if activity.source != "garmin":
            continue
        day = activity.start_time.astimezone(tz).date()
        sport = detail_sport(activity)
        kinds = [] if sports_only else ["activity"]
        if sport:
            kinds.append(sport + "_file")
        if not sports_only and activity.category == "running":
            kinds.extend(("file", "workout"))
        for kind in kinds:
            if (
                kind == "file"
                and not refresh_all
                and statuses.get((kind, activity.external_id)) == "archived"
            ):
                kind = "local_replay"
            requests.append(RepairRequest(kind, activity.external_id, day))

    def needed(d: date) -> bool:
        state = statuses.get(("vo2_day", str(d)))
        return refresh_all or state in (None, "retryable") or (refresh_empty and state == "empty")

    day = end
    while day >= start:
        if sports_only:
            if needed(day):
                last = day
                while day > start and (last - day).days < 29 and needed(day - timedelta(days=1)):
                    day -= timedelta(days=1)
                requests.append(RepairRequest("vo2", str(day), last))
            if day == start:
                break
            day -= timedelta(days=1)
            continue
        for kind in ("hrv", "heart_rate", "body_battery"):
            requests.append(RepairRequest(kind, day.isoformat(), day))
        if day == start:
            break
        day -= timedelta(days=1)
    requests.sort(key=lambda item: (item.day, item.kind, item.identity), reverse=True)
    return [
        request
        for request in requests
        if refresh_all
        or statuses.get((request.kind, request.identity)) in (None, "retryable")
        or (refresh_empty and statuses.get((request.kind, request.identity)) == "empty")
    ]


def describe_repair(requests: list[RepairRequest]) -> dict[str, Any]:
    counts = dict(sorted(Counter(request.kind for request in requests).items()))
    days = sorted(
        {
            request.day - timedelta(days=i)
            for request in requests
            for i in range(
                1 + (request.day - date.fromisoformat(request.identity)).days
                if request.kind == "vo2"
                else 1
            )
        }
    )
    ranges: list[dict[str, str]] = []
    for day in days:
        if ranges and date.fromisoformat(ranges[-1]["end"]) + timedelta(days=1) == day:
            ranges[-1]["end"] = day.isoformat()
        else:
            ranges.append({"start": day.isoformat(), "end": day.isoformat()})
    return {
        "counts": counts,
        "estimated_requests": len(requests) - counts.get("local_replay", 0),
        "missing_date_ranges": ranges,
    }
