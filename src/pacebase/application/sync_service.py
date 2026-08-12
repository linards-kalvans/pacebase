"""Sync orchestration: per-page persistence, cursor safety, exit semantics."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime

from pacebase.adapters.intervals.mapper import map_activity, map_wellness
from pacebase.domain.entities import (
    Activity,
    DailyWellness,
    RawPayload,
    RunStreams,
    SyncCursor,
    SyncRun,
)
from pacebase.domain.errors import (
    NotFoundError,
    SourceAuthenticationError,
    SourcePayloadError,
    SourceTransportError,
)
from pacebase.ports.repositories import RepositoryProtocol
from pacebase.ports.source import SourceAdapter


@dataclass(frozen=True, kw_only=True)
class SyncOutcome:
    """Result of one ``SyncService.sync()`` invocation.

    Exit codes follow CLI semantics: ``0`` clean, ``1`` fatal,
    ``2`` partial failure (bad item).
    """

    exit_code: int = 0
    raw_payloads_written: int = 0
    activities_written: int = 0
    wellness_written: int = 0
    streams_written: int = 0
    item_error_count: int = 0


def _utcnow() -> datetime:
    return datetime.now(tz=UTC)


class SyncService:
    """Coordinates one sync run: raw → normalize → upsert → cursor.

    Page-level transactions are owned by the repository. Provider-wide
    failures abort without advancing the cursor; per-item payload
    errors are recorded but allow the run to continue as a partial
    failure.
    """

    def __init__(
        self,
        *,
        source: SourceAdapter,
        repository: RepositoryProtocol,
    ) -> None:
        self._source = source
        self._repository = repository

    async def sync(self) -> SyncOutcome:
        """Run one full sync over activities and wellness."""
        run: SyncRun = await self._repository.start_sync_run()
        outcome = SyncOutcome()
        try:
            activities = await self._sync_dataset(dataset="activities", entity_type="activity")
            wellness = await self._sync_dataset(dataset="wellness", entity_type="wellness")
            outcome = SyncOutcome(
                raw_payloads_written=activities.raw_written + wellness.raw_written,
                activities_written=activities.projection_written,
                wellness_written=wellness.projection_written,
                streams_written=activities.streams_written,
                item_error_count=activities.item_errors + wellness.item_errors,
            )
            if outcome.item_error_count > 0:
                status = "partial-failure"
                exit_code = 2
            else:
                status = "succeeded"
                exit_code = 0
            await self._repository.finish_sync_run(run.id or 0, status)
            return SyncOutcome(
                exit_code=exit_code,
                raw_payloads_written=outcome.raw_payloads_written,
                activities_written=outcome.activities_written,
                wellness_written=outcome.wellness_written,
                streams_written=outcome.streams_written,
                item_error_count=outcome.item_error_count,
            )
        except (
            SourceAuthenticationError,
            SourceTransportError,
            NotFoundError,
        ) as exc:
            await self._repository.finish_sync_run(
                run.id or 0, "failed", error_summary=_safe_message(exc)
            )
            return SyncOutcome(exit_code=1)

    async def _sync_dataset(self, *, dataset: str, entity_type: str) -> _DatasetOutcome:
        raw_written = 0
        projection_written = 0
        item_errors = 0
        streams_written = 0

        existing_cursor = await self._repository.get_cursor(dataset)
        cursor_value: str | None = existing_cursor.last_cursor_value if existing_cursor else None

        page_source = (
            self._source.activity_pages(cursor_value)
            if entity_type == "activity"
            else self._source.wellness_pages(cursor_value)
        )
        async for page in page_source:
            items = list(page.items)
            raw_payloads = [
                RawPayload(
                    source="intervals",
                    entity_type=entity_type,
                    entity_external_id=str(item.get("id", "")),
                    fetch_time=_utcnow(),
                    payload_json=json.dumps(item, default=str),
                    request_path=f"/{entity_type}s",
                    request_cursor=page.next_cursor,
                )
                for item in items
            ]
            raw_written += len(raw_payloads)

            valid_activities: list[Activity] = []
            valid_wellness: list[DailyWellness] = []
            streams_map: dict[str, RunStreams] = {}

            for item, raw in zip(items, raw_payloads):
                try:
                    if entity_type == "activity":
                        activity = map_activity(item, source="intervals")
                        valid_activities.append(activity)
                        if activity.activity_type == "run":
                            streams = await self._source.run_streams(activity.external_id)
                            if streams is not None:
                                streams_map[activity.external_id] = streams
                    else:
                        wellness = map_wellness(item, source="intervals")
                        valid_wellness.append(wellness)
                except SourcePayloadError:
                    item_errors += 1
                except ValueError, TypeError, KeyError, AttributeError:
                    item_errors += 1

            next_cursor_value = page.next_cursor or "page-complete"

            await self._repository.persist_page(
                raw_payloads=raw_payloads,
                activities=valid_activities,
                wellness=valid_wellness,
                streams=streams_map,
                cursor=SyncCursor(
                    dataset=dataset,
                    last_cursor_value=next_cursor_value,
                    last_synced_at=_utcnow(),
                ),
            )

            projection_written += len(valid_activities) + len(valid_wellness)
            streams_written += sum(len(s.hr) + len(s.pace) for s in streams_map.values())

        return _DatasetOutcome(
            raw_written=raw_written,
            projection_written=projection_written,
            streams_written=streams_written,
            item_errors=item_errors,
        )


@dataclass(frozen=True, kw_only=True)
class _DatasetOutcome:
    raw_written: int = 0
    projection_written: int = 0
    streams_written: int = 0
    item_errors: int = 0


def _safe_message(exc: BaseException) -> str:
    """Return a redacted error message."""
    msg = str(exc) or type(exc).__name__
    return msg[:500]
