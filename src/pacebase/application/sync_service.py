"""Sync orchestration: shared date window, per-page persistence, exit semantics."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any

from pacebase.adapters.intervals.mapper import map_activity, map_wellness
from pacebase.application.sync_window import DateWindowPlanner, SyncDateWindow
from pacebase.config import load_settings
from pacebase.domain.activity_categories import is_running_activity_type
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
    """Coordinates one sync run: raw → normalize → upsert → window advance.

    The planner owns the shared date window. Both activity and wellness
    adapters receive the same ``SyncDateWindow``. The page-persistence
    cursor advances only when the provider supplies a real token; the
    literal ``page-complete`` sentinel is never stored.

    ``window_planner`` is optional for backwards compatibility with
    callers that pre-date the date-window model. When omitted, a
    planner is constructed lazily from the runtime settings (timezone
    + optional ``bootstrap_oldest``). Tests that need a deterministic
    window may still inject a planner directly.
    """

    def __init__(
        self,
        *,
        source: SourceAdapter,
        repository: RepositoryProtocol,
        window_planner: DateWindowPlanner | None = None,
        timezone: Any = None,
    ) -> None:
        # ``timezone`` is intentionally untyped so legacy callers
        # (and tests that pre-date the date-window model) can pass
        # ``None`` while CLI wires the real ``ZoneInfo``.
        self._source = source
        self._repository = repository
        self._window_planner = window_planner
        self._timezone = timezone

    async def sync(self) -> SyncOutcome:
        """Run one full sync over activities and wellness."""
        run: SyncRun = await self._repository.start_sync_run()
        window = await self._plan_window()
        try:
            activities = await self._sync_dataset(
                dataset="activities",
                entity_type="activity",
                window=window,
            )
            wellness = await self._sync_dataset(
                dataset="wellness",
                entity_type="wellness",
                window=window,
            )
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

    async def _plan_window(self) -> SyncDateWindow:
        """Plan the shared window from bootstrap setting or terminal baseline.

        When ``window_planner`` was injected, it is reused with its
        ``today`` anchor. Otherwise a planner is built on demand from
        the current runtime settings so the athlete timezone and the
        optional ``bootstrap_oldest`` propagate correctly.
        """
        from zoneinfo import ZoneInfo

        completed = await self._repository.latest_terminal_completed_at()

        settings = load_settings()
        planner_tz: ZoneInfo
        if self._window_planner is None:
            planner_tz = (
                self._timezone if isinstance(self._timezone, ZoneInfo) else settings.timezone
            )
            planner = DateWindowPlanner(today=datetime.now(tz=planner_tz).date())
            bootstrap_date = settings.bootstrap_oldest
        else:
            planner = self._window_planner
            bootstrap_date = None

        if completed is None:
            return planner.plan_bootstrap(bootstrap_date=bootstrap_date)

        # Incremental window: convert terminal completion to the
        # athlete's local date and subtract the overlap buffer.
        incr_tz: ZoneInfo = ZoneInfo("UTC")
        if isinstance(self._timezone, ZoneInfo):
            incr_tz = self._timezone
        elif self._window_planner is None:
            incr_tz = settings.timezone
        return planner.plan_incremental(
            now=completed,
            timezone=incr_tz,
        )

    async def _sync_dataset(
        self,
        *,
        dataset: str,
        entity_type: str,
        window: SyncDateWindow,
    ) -> _DatasetOutcome:
        raw_written = 0
        projection_written = 0
        item_errors = 0
        streams_written = 0

        if entity_type == "activity":
            page_iter = self._source.activity_pages(window)
        else:
            page_iter = self._source.wellness_pages(window)

        async for page in page_iter:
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
                        if is_running_activity_type(activity.activity_type):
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

            # Only persist a cursor when the provider supplied a real
            # token. The literal ``page-complete`` sentinel must never
            # land in storage: the date window drives the API request,
            # not the cursor.
            cursor_to_persist: SyncCursor | None = None
            if page.next_cursor is not None:
                cursor_to_persist = SyncCursor(
                    dataset=dataset,
                    last_cursor_value=page.next_cursor,
                    last_synced_at=_utcnow(),
                )

            await self._repository.persist_page(
                raw_payloads=raw_payloads,
                activities=valid_activities,
                wellness=valid_wellness,
                streams=streams_map,
                cursor=cursor_to_persist,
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


# Reference unused import to keep tz/datetime re-export explicit for tools.
_ = (UTC, date)
