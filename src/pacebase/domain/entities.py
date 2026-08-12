"""Domain entities — frozen, keyword-only dataclasses representing core fitness records."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime


@dataclass(frozen=True, kw_only=True)
class Activity:
    """A normalized activity record.

    Identity is exactly ``(source, external_id)``. All optional metrics
    are explicit ``None`` when not reported by the provider — never
    defaulted to zero. ``id`` is the internal SQLite primary key set
    by the repository; it is ``None`` for unpersisted entities.
    """

    id: int | None = None
    source: str = "intervals"
    external_id: str = ""
    activity_type: str = ""
    start_time: datetime | None = None
    source_updated_at: datetime | None = None
    duration: int | None = None  # seconds
    distance: float | None = None  # meters
    elevation_gain: float | None = None  # meters
    average_hr: int | None = None
    max_hr: int | None = None
    average_pace: float | None = None  # seconds per km
    average_speed: float | None = None  # m/s
    training_load: float | None = None
    perceived_effort: int | None = None

    @property
    def identity(self) -> tuple[str, str]:
        """Identity tuple ``(source, external_id)``."""
        return (self.source, self.external_id)


@dataclass(frozen=True, kw_only=True)
class ActivityStream:
    """A single HR or pace stream sample for an activity.

    Streams are only retained for run-type activities.
    """

    id: int | None = None
    activity_id: int = 0
    type: str = "hr"  # 'hr' or 'pace'
    timestamp: datetime | None = None
    value: float = 0.0


@dataclass(frozen=True, kw_only=True)
class DailyWellness:
    """A daily wellness record.

    Date is the athlete's local calendar date. Source timestamps
    are retained in their original form. Missing metrics remain
    explicit ``None``, never zero.
    """

    id: int | None = None
    date: date | None = None
    source_updated_at: datetime | None = None
    resting_hr: int | None = None
    hrv: int | None = None
    sleep_duration: float | None = None  # hours
    sleep_score: float | None = None
    stress: float | None = None
    readiness: float | None = None
    weight: float | None = None  # kg
    vo2max: float | None = None


@dataclass(frozen=True, kw_only=True)
class RawPayload:
    """An immutable record of an upstream provider payload.

    Each fetch appends a new row. The original JSON is preserved
    with retrieval provenance for reproducible calculations.
    """

    id: int | None = None
    source: str = ""
    entity_type: str = ""  # 'activity' | 'wellness'
    entity_external_id: str = ""
    fetch_time: datetime | None = None
    payload_json: str = ""
    request_path: str = ""
    request_cursor: str | None = None


@dataclass(frozen=True, kw_only=True)
class SyncRun:
    """A sync invocation lifecycle record."""

    id: int | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None
    status: str = "started"  # 'started' | 'succeeded' | 'failed' | 'partial-failure'
    error_summary: str | None = None


@dataclass(frozen=True, kw_only=True)
class SyncCursor:
    """Per-dataset incremental sync checkpoint."""

    id: int | None = None
    dataset: str = ""
    last_cursor_value: str = ""
    last_synced_at: datetime | None = None


@dataclass(frozen=True, kw_only=True)
class SyncItemError:
    """A per-record sync error that does not abort the run."""

    entity_type: str = ""
    external_id: str = ""
    message: str = ""


@dataclass(frozen=True, kw_only=True)
class RunStreams:
    """HR and pace stream samples for a single run activity.

    Each sample is a tuple ``(timestamp, value)``. ``pace`` is
    seconds per kilometre; ``hr`` is beats per minute.
    """

    hr: list[tuple[datetime, float]] = field(default_factory=list)
    pace: list[tuple[datetime, float]] = field(default_factory=list)
