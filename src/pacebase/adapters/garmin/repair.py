"""Execute individual optional Garmin detail requests."""

from datetime import date, timedelta
from typing import Any

from pacebase.application.garmin_repair import RepairRequest
from pacebase.domain.errors import (
    SourceAuthenticationError,
    SourcePayloadError,
    SourceTransportError,
    UnsupportedResourceError,
)


async def repair(
    store: Any, client: Any, requests: list[RepairRequest], *, limit: int | None = None
) -> int:
    from zoneinfo import ZoneInfo

    from pacebase.adapters.garmin.details import fetch_activity, fetch_daily_chart, project_detail
    from pacebase.adapters.garmin.source import GarminAdapter
    from pacebase.adapters.garmin.workouts import fetch_workout

    done = 0
    for request in requests[:limit]:
        try:
            if request.kind == "vo2":
                from pacebase.adapters.garmin.vo2 import fetch_vo2

                raw = await fetch_vo2(client, date.fromisoformat(request.identity), request.day)
                await store.persist_page(
                    raw_payloads=[raw], activities=[], wellness=[], streams=None, cursor=None
                )
            elif request.kind.endswith("_file"):
                from pacebase.adapters.garmin.multisport import save_download

                await save_download(
                    store, client, request.identity, request.kind.removesuffix("_file")
                )
            elif request.kind == "local_replay":
                await store.replay_fit(request.identity)
            elif request.kind == "file":
                streams = await GarminAdapter(client=client, timezone=ZoneInfo("UTC")).run_streams(
                    request.identity
                )
                if streams is None:
                    await store.set_repair_status(request.kind, request.identity, "empty")
                else:
                    await store.save_fit(request.identity, streams)
            else:
                if request.kind == "activity":
                    records = [
                        (raw, project_detail(raw))
                        for raw in await fetch_activity(client, request.identity)
                    ]
                elif request.kind == "workout":
                    raw, projection = await fetch_workout(client, request.identity)
                    records = [(raw, projection)]
                else:
                    raw = await fetch_daily_chart(client, request.day, request.kind)
                    records = [(raw, project_detail(raw))]
                await store.store_details(records)
            done += 1
        except UnsupportedResourceError:
            if request.kind == "vo2":
                first = date.fromisoformat(request.identity)
                for i in range((request.day - first).days + 1):
                    await store.set_repair_status(
                        "vo2_day", str(first + timedelta(days=i)), "unsupported"
                    )
            else:
                await store.set_repair_status(request.kind, request.identity, "unsupported")
            done += 1
        except SourceAuthenticationError, SourcePayloadError, SourceTransportError:
            await store.set_repair_status(request.kind, request.identity, "retryable")
            raise
    return done
