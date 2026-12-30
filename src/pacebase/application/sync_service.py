"""Sync orchestration: shared date window, per-page persistence, exit semantics."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any

from pacebase.application.sync_window import DateWindowPlanner, SyncDateWindow
from pacebase.config import _redact, load_settings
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
    ConfigurationError,
    NotFoundError,
    SourceAuthenticationError,
    SourcePayloadError,
    SourceTransportError,
)
from pacebase.domain.types import MetricValues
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


def _combine_measurements(summary: MetricValues, streams: RunStreams) -> MetricValues:
    """Prefer summary measurements. A corrupt file cannot revise prior FIT values."""
    values = dict(summary)
    for key in ("avg_ground_contact_time_ms", "avg_vertical_oscillation_mm"):
        if key in values and values[key] is None:
            if streams.decode_failed:
                del values[key]
            else:
                values[key] = streams.dynamics.get(key)
    return values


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
        generic_hrv_type: str | None = None,
        bootstrap_oldest: date | None = None,
        defer_run_files: bool = False,
    ) -> None:
        # ``timezone`` is intentionally untyped so legacy callers
        # (and tests that pre-date the date-window model) can pass
        # ``None`` while CLI wires the real ``ZoneInfo``.
        self._source = source
        self._defer_run_files = defer_run_files
        self._bootstrap_oldest = bootstrap_oldest
        self._repository = repository
        self._window_planner = window_planner
        self._timezone = timezone
        self._generic_hrv_type = generic_hrv_type

    async def sync(self) -> SyncOutcome:
        """Run one full sync over activities and wellness."""
        window = await self._plan_window()
        run: SyncRun = await self._repository.start_sync_run()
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
            SourcePayloadError,
            NotFoundError,
        ) as exc:
            await self._repository.finish_sync_run(
                run.id or 0, "failed", error_summary=_safe_message(exc)
            )
            return SyncOutcome(exit_code=1)

    async def reimport(self, start: date, end: date) -> SyncOutcome:
        """Refresh one explicit inclusive athlete-local date range.

        Reimport is an in-place upsert, not a mirror or prune: provider
        identities are matched on ``(source, external_id)``, raw payloads
        append, and activities outside the requested range are untouched.

        Unlike :meth:`sync`, reimport never creates a sync run, never
        advances dataset cursors and therefore never changes the
        terminal-completion watermark used by scheduled syncs. This holds
        for both successful and failed provider requests.
        """
        if start > end:
            raise ConfigurationError(
                f"reimport start ({start.isoformat()}) must be on or before end ({end.isoformat()})"
            )
        athlete_today = self._athlete_local_today()
        if end > athlete_today:
            raise ConfigurationError(
                f"reimport end ({end.isoformat()}) is after athlete-local today "
                f"({athlete_today.isoformat()})"
            )

        window = SyncDateWindow(oldest=start, newest=end)
        try:
            activities = await self._sync_dataset(
                dataset="activities",
                entity_type="activity",
                window=window,
                persist_cursor=False,
                request_kind="reimport",
            )
            wellness = await self._sync_dataset(
                dataset="wellness",
                entity_type="wellness",
                window=window,
                persist_cursor=False,
                request_kind="reimport",
            )
        except (
            SourceAuthenticationError,
            SourceTransportError,
            SourcePayloadError,
            NotFoundError,
        ):
            return SyncOutcome(exit_code=1)

        item_error_count = activities.item_errors + wellness.item_errors
        return SyncOutcome(
            exit_code=2 if item_error_count > 0 else 0,
            raw_payloads_written=activities.raw_written + wellness.raw_written,
            activities_written=activities.projection_written,
            wellness_written=wellness.projection_written,
            streams_written=activities.streams_written,
            item_error_count=item_error_count,
        )

    def _athlete_local_today(self) -> date:
        """Return the athlete-local calendar date for request validation.

        An explicitly injected planner stays deterministic; production
        falls back to the configured timezone at call time.
        """
        if self._window_planner is not None:
            return self._window_planner.today
        from zoneinfo import ZoneInfo

        tz = self._timezone if isinstance(self._timezone, ZoneInfo) else load_settings().timezone
        return datetime.now(tz=tz).date()

    async def _plan_window(self) -> SyncDateWindow:
        """Plan the shared window from bootstrap setting or terminal baseline.

        An injected planner is used as-is and requires no settings
        lookup. Without a planner, an explicitly supplied timezone is
        enough for incremental windows; settings are loaded only when
        the timezone or configured bootstrap date is actually needed.
        """
        from zoneinfo import ZoneInfo

        completed = await self._repository.latest_terminal_completed_at()
        configured_tz = self._timezone if isinstance(self._timezone, ZoneInfo) else None

        if self._window_planner is not None:
            planner = self._window_planner
            if completed is None:
                return planner.plan_bootstrap(bootstrap_date=self._bootstrap_oldest)
            return planner.plan_incremental(
                now=completed,
                timezone=configured_tz or ZoneInfo("UTC"),
            )

        if completed is None and configured_tz is not None and self._bootstrap_oldest is not None:
            planner = DateWindowPlanner(today=datetime.now(tz=configured_tz).date())
            return planner.plan_bootstrap(bootstrap_date=self._bootstrap_oldest)

        if completed is not None and configured_tz is not None:
            planner = DateWindowPlanner(today=datetime.now(tz=configured_tz).date())
            return planner.plan_incremental(now=completed, timezone=configured_tz)

        settings = load_settings()
        planner_tz = configured_tz or settings.timezone
        planner = DateWindowPlanner(today=datetime.now(tz=planner_tz).date())
        if completed is not None:
            return planner.plan_incremental(now=completed, timezone=planner_tz)
        return planner.plan_bootstrap(bootstrap_date=settings.bootstrap_oldest)

    async def _sync_dataset(
        self,
        *,
        dataset: str,
        entity_type: str,
        window: SyncDateWindow,
        persist_cursor: bool = True,
        request_kind: str = "scheduled",
    ) -> _DatasetOutcome:
        raw_written = 0
        projection_written = 0
        item_errors = 0
        streams_written = 0

        attempt = await self._repository.start_dataset_attempt(
            dataset=dataset,
            request_kind=request_kind,
            requested_start=window.oldest,
            requested_end=window.newest,
        )

        try:
            if entity_type == "activity":
                page_iter = self._source.activity_pages(window)
            else:
                page_iter = self._source.wellness_pages(window)

            async for page in page_iter:
                items = list(page.items)
                metrics = dict(page.metrics)
                raw_payloads = (
                    list(page.raw_payloads)
                    if page.raw_payloads is not None
                    else [
                        RawPayload(
                            source=self._source.name,
                            entity_type=entity_type,
                            entity_external_id=self._source.external_id(item),
                            fetch_time=_utcnow(),
                            payload_json=json.dumps(item, default=str),
                            request_path=page.request_path
                            or ("/activities" if entity_type == "activity" else "/wellness"),
                            request_cursor=page.next_cursor,
                        )
                        for item in items
                    ]
                )
                raw_written += len(raw_payloads)

                valid_activities: list[Activity] = []
                valid_wellness: list[DailyWellness] = []
                streams_map: dict[str, RunStreams] = {}

                for item in items:
                    try:
                        if entity_type == "activity":
                            activity = self._source.map_activity(item, source=self._source.name)
                            valid_activities.append(activity)
                            if is_running_activity_type(activity.activity_type):
                                if self._defer_run_files and request_kind == "scheduled":
                                    # Detail repair owns originals. Keep previously decoded dynamics.
                                    if activity.external_id in metrics:
                                        metrics[activity.external_id] = _combine_measurements(
                                            metrics[activity.external_id],
                                            RunStreams(decode_failed=True),
                                        )
                                    continue
                                streams = await self._source.run_streams(activity.external_id)
                                if streams is not None:
                                    if streams.decode_failed:
                                        item_errors += 1
                                    else:
                                        streams_map[activity.external_id] = streams
                                    if activity.external_id in metrics:
                                        metrics[activity.external_id] = _combine_measurements(
                                            metrics[activity.external_id], streams
                                        )
                                    if streams.raw_payload is not None:
                                        raw_payloads.append(streams.raw_payload)
                                        raw_written += 1
                        else:
                            wellness = self._source.map_wellness(
                                item,
                                source=self._source.name,
                                generic_hrv_type=self._generic_hrv_type,
                            )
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
                if persist_cursor and page.next_cursor is not None:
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
                    metrics=metrics,
                )

                projection_written += len(valid_activities) + len(valid_wellness)
                streams_written += sum(len(s.hr) + len(s.pace) for s in streams_map.values())
        except Exception as exc:
            await self._repository.finish_dataset_attempt(
                attempt.id or 0,
                "failed",
                error_reason=_dataset_failure_reason(exc),
            )
            raise

        await self._repository.finish_dataset_attempt(
            attempt.id or 0,
            "partial" if item_errors > 0 else "clean",
        )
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


def _dataset_failure_reason(exc: BaseException) -> str:
    """Map an exception to a fixed, non-sensitive dataset failure reason.

    Raw exception text is never persisted for per-dataset metadata.
    """
    if isinstance(exc, SourceAuthenticationError):
        return "provider_auth"
    if isinstance(exc, SourceTransportError):
        return "provider_transport"
    if isinstance(exc, SourcePayloadError):
        return "provider_payload"
    if isinstance(exc, NotFoundError):
        return "provider_not_found"
    if isinstance(exc, ConfigurationError):
        return "configuration"
    return "internal_error"


def _safe_message(exc: BaseException) -> str:
    """Scrub either provider key before writing a bounded error summary."""
    return _redact(str(exc) or type(exc).__name__, os.environ)[:500]
