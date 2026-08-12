"""Test factories for domain entities.

All factories return domain records with sensible defaults. Every keyword
argument overrides the default value. Import paths reference the source
package layout: `src/pacebase/domain/`.

These imports will fail until the domain module exists (Task 2).
"""

from collections.abc import Mapping
from datetime import UTC, date, datetime, timedelta
from typing import Any

# Domain entity imports — expected to fail during red phase (source not yet written)
from pacebase.domain.entities import (  # type: ignore[import-untyped]
    Activity,
    ActivityStream,
    DailyWellness,
    RawPayload,
    RunStreams,
    SyncCursor,
    SyncRun,
)
from pacebase.domain.types import Page  # type: ignore[import-untyped]

# ---------------------------------------------------------------------------
# Shared defaults
# ---------------------------------------------------------------------------

DEFAULT_SOURCE = "intervals"
TZ_UTC = UTC
NOW = datetime(2026, 8, 11, 12, 0, 0, tzinfo=TZ_UTC)
TODAY = date(2026, 8, 11)


def make_activity(**overrides: Any) -> Activity:
    """Return an Activity with predictable defaults."""
    defaults: dict[str, Any] = {
        "source": DEFAULT_SOURCE,
        "external_id": "ext-001",
        "activity_type": "run",
        "start_time": NOW,
        "source_updated_at": None,
        "duration": 3600,
        "distance": 10000.0,
        "elevation_gain": 50.0,
        "average_hr": 150,
        "max_hr": 180,
        "average_pace": 360.0,  # 6:00 min/km
        "average_speed": 2.78,
        "training_load": None,
        "perceived_effort": None,
    }
    defaults.update(overrides)
    return Activity(**defaults)


def make_activity_stream(**overrides: Any) -> ActivityStream:
    """Return an ActivityStream record (hr or pace)."""
    defaults: dict[str, Any] = {
        "activity_id": 1,
        "type": "hr",
        "timestamp": NOW,
        "value": 145.0,
    }
    defaults.update(overrides)
    return ActivityStream(**defaults)


def make_wellness(**overrides: Any) -> DailyWellness:
    """Return a DailyWellness with most metrics filled."""
    defaults: dict[str, Any] = {
        "date": TODAY,
        "source_updated_at": None,
        "resting_hr": 52,
        "hrv": 78,
        "sleep_duration": 7.5,
        "sleep_score": 85.0,
        "stress": 22.0,
        "readiness": 80.0,
        "weight": 72.0,
        "vo2max": 55.0,
    }
    defaults.update(overrides)
    return DailyWellness(**defaults)


def make_raw_payload(**overrides: Any) -> RawPayload:
    """Return a RawPayload for an activity."""
    defaults: dict[str, Any] = {
        "source": DEFAULT_SOURCE,
        "entity_type": "activity",
        "entity_external_id": "ext-001",
        "fetch_time": NOW,
        "payload_json": '{"id":"ext-001","type":"Run"}',
        "request_path": "/athlete/0/activities",
        "request_cursor": None,
    }
    defaults.update(overrides)
    return RawPayload(**defaults)


def make_page(
    items: list[Mapping[str, Any]],
    next_cursor: str | None = None,
) -> Page[Mapping[str, Any]]:
    """Return a Page wrapping the given items and optional cursor."""
    return Page(items=items, next_cursor=next_cursor)


def make_run_streams(
    hr: list[tuple[datetime, float]] | None = None,
    pace: list[tuple[datetime, float]] | None = None,
) -> RunStreams:
    """Return RunStreams with given hr and pace samples."""
    if hr is None:
        hr = [
            (NOW, 140.0),
            (NOW + timedelta(seconds=60), 145.0),
        ]
    if pace is None:
        pace = [
            (NOW, 300.0),  # 5:00 min/km
            (NOW + timedelta(seconds=60), 310.0),
        ]
    return RunStreams(hr=hr, pace=pace)


def make_sync_run(**overrides: Any) -> SyncRun:
    """Return a SyncRun in 'started' status."""
    defaults: dict[str, Any] = {
        "started_at": NOW,
        "completed_at": None,
        "status": "started",
        "error_summary": None,
    }
    defaults.update(overrides)
    return SyncRun(**defaults)


def make_sync_cursor(**overrides: Any) -> SyncCursor:
    """Return a SyncCursor for the activities dataset."""
    defaults: dict[str, Any] = {
        "dataset": "activities",
        "last_cursor_value": "page-5",
        "last_synced_at": NOW,
    }
    defaults.update(overrides)
    return SyncCursor(**defaults)
