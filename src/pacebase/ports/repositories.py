"""Repository protocols — split between write and read surfaces."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date, datetime, tzinfo
from typing import Protocol, runtime_checkable

from pacebase.domain.entities import (
    Activity,
    ActivityStream,
    DailyWellness,
    DatasetCoverage,
    DatasetSyncAttempt,
    Goal,
    RawPayload,
    RunStreams,
    SyncCursor,
    SyncRun,
)
from pacebase.domain.types import MetricValues


@runtime_checkable
class ActivityReader(Protocol):
    """Read-only access to activities and their streams."""

    async def get_activity(self, external_id: str) -> Activity | None:
        """Return one activity by ``external_id`` or ``None``."""
        ...

    async def get_activity_by_id(self, activity_id: int) -> Activity | None:
        """Return one activity by internal numeric id, or ``None``."""
        ...

    async def list_range(self, start: datetime, end: datetime) -> Sequence[Activity]:
        """Return activities whose ``start_time`` is within ``[start, end]``."""
        ...

    async def list_recent(self, since: datetime, sport: str | None = None) -> Sequence[Activity]:
        """Return recent activities, optionally filtered by sport."""
        ...

    async def activity_count(self) -> int:
        """Return total activity count."""
        ...

    async def latest_activity_start_time(self, *, on_or_before: datetime) -> datetime | None:
        """Return the newest activity start at or before an instant."""
        ...

    async def stream_count(self, activity_id: int) -> int:
        """Return number of stored stream samples for one activity."""
        ...

    async def get_streams(self, activity_id: int) -> list[ActivityStream]:
        """Return stored stream samples for one activity."""
        ...


@runtime_checkable
class WellnessReader(Protocol):
    """Read-only access to daily wellness."""

    async def get_wellness(self, day: date) -> DailyWellness | None:
        """Return one wellness record for a local calendar date."""
        ...

    async def list_wellness_range(self, start: date, end: date) -> Sequence[DailyWellness]:
        """Return wellness records within ``[start, end]`` inclusive."""
        ...

    async def list_wellness_recent(self, since: date) -> Sequence[DailyWellness]:
        """Return wellness records on or after ``since``."""
        ...

    async def wellness_count(self) -> int:
        """Return total wellness record count."""
        ...

    async def latest_wellness_date(self, *, on_or_before: date) -> date | None:
        """Return the newest wellness date at or before an athlete-local day."""
        ...


@runtime_checkable
class SyncStateReader(Protocol):
    """Read-only access to sync lifecycle."""

    async def get_cursor(self, dataset: str) -> SyncCursor | None:
        """Return the cursor for a dataset or ``None``."""
        ...

    async def cursor_value(self, dataset: str) -> str | None:
        """Return only the ``last_cursor_value`` for a dataset or ``None``."""
        ...

    async def get_sync_run(self, run_id: int) -> SyncRun | None:
        """Return one sync run by id."""
        ...

    async def latest_terminal_completed_at(self) -> datetime | None:
        """Return the most recent ``succeeded``/``partial-failure`` completion.

        ``None`` when no prior terminal run exists, so the planner can
        fall back to bootstrap mode. Failed runs do not advance the
        terminal baseline.
        """
        ...

    async def latest_dataset_attempt(
        self, dataset: str, *, request_kind: str | None = None
    ) -> DatasetSyncAttempt | None:
        """Return the newest attempt for a dataset, optionally by request kind."""
        ...

    async def latest_clean_dataset_attempt(
        self, dataset: str, *, request_kind: str | None = None
    ) -> DatasetSyncAttempt | None:
        """Return the newest clean completed attempt, optionally by request kind."""
        ...

    async def list_clean_coverage(
        self, dataset: str, *, timezone: tzinfo | None = None
    ) -> Sequence[DatasetCoverage]:
        """Return merged inclusive intervals proven fully observed by clean attempts.

        Only ``outcome='clean'`` rows with a completion timestamp count. The
        completion day is excluded unless a later clean attempt re-covers it:
        a fetch that finishes during a day cannot prove that day's remainder
        was observed. ``timezone`` anchors the completion day to the athlete's
        calendar; it defaults to UTC. Empty, overlapping, and adjacent
        intervals are merged.
        """
        ...


@runtime_checkable
class SyncStateWriter(Protocol):
    """Write access to sync lifecycle and atomic page persistence."""

    async def start_sync_run(self) -> SyncRun:
        """Create a new sync run with status ``started``."""
        ...

    async def finish_sync_run(
        self, run_id: int, status: str, error_summary: str | None = None
    ) -> None:
        """Transition a sync run to a final status."""
        ...

    async def set_cursor(self, dataset: str, value: str, synced_at: datetime | None = None) -> None:
        """Set or replace a dataset cursor."""
        ...

    async def start_dataset_attempt(
        self,
        *,
        dataset: str,
        request_kind: str,
        requested_start: date,
        requested_end: date,
    ) -> DatasetSyncAttempt:
        """Persist a started per-dataset attempt with its requested bounds."""
        ...

    async def finish_dataset_attempt(
        self,
        attempt_id: int,
        outcome: str,
        error_reason: str | None = None,
        *,
        completed_at: datetime | None = None,
    ) -> None:
        """Record a terminal ``clean``/``partial``/``failed`` outcome.

        ``error_reason`` is a fixed safe code, never raw exception text.
        ``completed_at`` defaults to the current instant; tests inject a fixed
        value to keep coverage fixtures coherent with their virtual dates.
        """
        ...

    async def raw_payload_count(self, entity_type: str, entity_external_id: str) -> int:
        """Count raw payloads for one entity (append-only check)."""
        ...

    async def persist_page(
        self,
        *,
        raw_payloads: Sequence[RawPayload],
        activities: Sequence[Activity],
        wellness: Sequence[DailyWellness],
        streams: Mapping[str, Sequence[Mapping[str, object]]] | Mapping[str, RunStreams] | None,
        cursor: SyncCursor | None,
        metrics: Mapping[str, MetricValues] | None = None,
    ) -> None:
        """Atomically persist one page and advance the cursor."""
        ...


@runtime_checkable
class GoalReader(Protocol):
    """Bounded, date-ordered access to active race goals."""

    async def list_upcoming_race_goals(
        self,
        *,
        as_of: date,
        limit: int,
        offset: int = 0,
    ) -> list[Goal]:
        """Return active race goals on or after ``as_of`` ordered by date then id.

        Callers pass ``limit + 1`` when they need to detect truncation.
        """
        ...


@runtime_checkable
class RepositoryProtocol(
    ActivityReader, WellnessReader, SyncStateReader, SyncStateWriter, Protocol
):
    """Composite protocol that satisfies all reader/writer roles."""
