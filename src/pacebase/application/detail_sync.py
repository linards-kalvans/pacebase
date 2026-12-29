"""Independent, restartable provider-detail reads over stored activity identities."""

from collections.abc import Awaitable, Callable, Sequence
from datetime import date, datetime, time, timedelta, tzinfo
from typing import Any, Protocol

from pacebase.domain.entities import Activity, RawPayload


class DetailStore(Protocol):
    async def list_range(self, start: datetime, end: datetime) -> Sequence[Activity]: ...
    async def store_details(self, records: Sequence[tuple[RawPayload, dict[str, Any]]]) -> None: ...
    async def read_details(self, kind: str, start: str, end: str) -> dict[str, dict[str, Any]]: ...


async def sync_details(
    store: DetailStore,
    *,
    start: date,
    end: date,
    tz: tzinfo,
    activity: Callable[[str], Awaitable[list[RawPayload]]],
    daily: Callable[[date], Awaitable[list[RawPayload]]],
    project: Callable[[RawPayload], dict[str, Any]],
    refresh: bool = False,
) -> int:
    """Commit a complete day or activity at a time. Never advance core cursors."""
    if start > end:
        raise ValueError("Invalid detail date range")
    count = 0

    async def save(records: list[RawPayload]) -> None:
        nonlocal count
        await store.store_details([(record, project(record)) for record in records])
        count += len(records)

    activities = await store.list_range(
        datetime.combine(start, time.min, tz), datetime.combine(end, time.max, tz)
    )
    for row in activities:
        key = row.external_id
        if row.source == "garmin" and (
            refresh or not await store.read_details("activity_detail", key, key)
        ):
            await save(await activity(key))
    day = end
    while day >= start:
        key = day.isoformat()
        if refresh or not await store.read_details("wellness_detail", key, key):
            await save(await daily(day))
        if day == start:
            break
        day -= timedelta(days=1)
    return count
