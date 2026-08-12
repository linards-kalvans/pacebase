"""Unit tests for domain entities, errors, and types (Task 2).

Covers:
- Activity identity is exactly (source, external_id)
- Immutable keyword-only frozen dataclasses
- Missing metrics are None, never zero
- Timezone-aware timestamps
- Wellness date is athlete local date
- All domain errors: ConfigurationError, SourceAuthenticationError,
  SourceTransportError, SourcePayloadError (tied to external_id), NotFoundError
- Page generic type
- RunStreams structure
"""

import dataclasses
from datetime import UTC, date, datetime

import pytest

from pacebase.domain.entities import (  # type: ignore[import-untyped]
    Activity,
    ActivityStream,
    DailyWellness,
    RawPayload,
    RunStreams,
    SyncCursor,
    SyncRun,
)
from pacebase.domain.errors import (  # type: ignore[import-untyped]
    ConfigurationError,
    NotFoundError,
    SourceAuthenticationError,
    SourcePayloadError,
    SourceTransportError,
)
from pacebase.domain.types import Page  # type: ignore[import-untyped]

# ---------------------------------------------------------------------------
# Activity
# ---------------------------------------------------------------------------

UTC_NOW = datetime(2026, 8, 11, 12, 0, 0, tzinfo=UTC)


def test_activity_identity_is_source_and_external_id() -> None:
    """Activity identity must be (source, external_id)."""
    activity = Activity(
        source="intervals",
        external_id="abc123",
        activity_type="run",
        start_time=UTC_NOW,
        source_updated_at=None,
    )
    assert activity.identity == ("intervals", "abc123")


def test_activity_source_is_not_hardcoded_to_intervals() -> None:
    """Source is a parameter; identity works for any source value."""
    activity = Activity(
        source="garmin",
        external_id="g-42",
        activity_type="run",
        start_time=UTC_NOW,
        source_updated_at=None,
    )
    assert activity.identity == ("garmin", "g-42")


def test_activity_missing_optional_metrics_are_none() -> None:
    """Missing metrics must be None, never defaulted to zero."""
    activity = Activity(
        source="intervals",
        external_id="i1",
        activity_type="run",
        start_time=UTC_NOW,
        source_updated_at=None,
    )
    assert activity.duration is None
    assert activity.distance is None
    assert activity.average_hr is None
    assert activity.training_load is None
    assert activity.perceived_effort is None


def test_activity_with_full_metrics_retains_values() -> None:
    """Activity preserves supplied numerical metrics."""
    a = Activity(
        source="intervals",
        external_id="i2",
        activity_type="ride",
        start_time=UTC_NOW,
        source_updated_at=datetime(2026, 8, 11, 14, 0, 0, tzinfo=UTC),
        duration=5400,
        distance=40000.5,
        elevation_gain=300.0,
        average_hr=135,
        max_hr=165,
        average_pace=None,
        average_speed=7.69,
        training_load=120.0,
        perceived_effort=7,
    )
    assert a.duration == 5400
    assert a.distance == 40000.5
    assert a.activity_type == "ride"


def test_activity_is_frozen() -> None:
    """Activity must be immutable (frozen dataclass)."""
    a = Activity(
        source="intervals",
        external_id="i1",
        activity_type="run",
        start_time=UTC_NOW,
        source_updated_at=None,
    )
    with pytest.raises(dataclasses.FrozenInstanceError):
        a.distance = 999.0  # type: ignore[misc]


def test_activity_requires_keyword_arguments() -> None:
    """Activity must use keyword-only construction."""
    with pytest.raises(TypeError):
        Activity("intervals", "id", "run", UTC_NOW)  # type: ignore[misc]


def test_activity_timestamps_are_timezone_aware() -> None:
    """Activity start_time and source_updated_at must be tz-aware datetimes."""
    a = Activity(
        source="intervals",
        external_id="i1",
        activity_type="run",
        start_time=UTC_NOW,
        source_updated_at=datetime(2026, 8, 10, 6, 0, 0, tzinfo=UTC),
    )
    assert a.start_time.tzinfo is not None
    assert a.source_updated_at.tzinfo is not None  # type: ignore[union-attr]


# ---------------------------------------------------------------------------
# ActivityStream
# ---------------------------------------------------------------------------


def test_activity_stream_stores_type_and_value() -> None:
    """ActivityStream captures stream point data."""
    stream = ActivityStream(
        activity_id=1,
        type="hr",
        timestamp=UTC_NOW,
        value=145.0,
    )
    assert stream.type == "hr"
    assert stream.value == 145.0


def test_activity_stream_type_allows_hr_and_pace() -> None:
    """ActivityStream type must be 'hr' or 'pace'."""
    hr_stream = ActivityStream(activity_id=1, type="hr", timestamp=UTC_NOW, value=140.0)
    pace_stream = ActivityStream(activity_id=1, type="pace", timestamp=UTC_NOW, value=300.0)
    assert hr_stream.type == "hr"
    assert pace_stream.type == "pace"


def test_activity_stream_timestamp_is_timezone_aware() -> None:
    """ActivityStream timestamp must be tz-aware."""
    s = ActivityStream(activity_id=1, type="hr", timestamp=UTC_NOW, value=150.0)
    assert s.timestamp.tzinfo is not None


# ---------------------------------------------------------------------------
# DailyWellness
# ---------------------------------------------------------------------------


def test_wellness_preserves_missing_measurements() -> None:
    """Missing wellness values must be None, never zero."""
    wellness = DailyWellness(
        date=date(2026, 8, 11),
        source_updated_at=None,
        hrv=None,
        resting_hr=None,
    )
    assert wellness.hrv is None
    assert wellness.resting_hr is None
    assert wellness.sleep_duration is None


def test_wellness_date_is_calendar_date_not_datetime() -> None:
    """Wellness date is a local calendar date, not a datetime."""
    w = DailyWellness(
        date=date(2026, 8, 11),
        source_updated_at=None,
        hrv=78,
        resting_hr=52,
    )
    assert isinstance(w.date, date)
    assert not hasattr(w.date, "tzinfo")


def test_wellness_full_record() -> None:
    """DailyWellness preserves all supplied fields."""
    w = DailyWellness(
        date=date(2026, 8, 11),
        source_updated_at=UTC_NOW,
        resting_hr=52,
        hrv=78,
        sleep_duration=7.5,
        sleep_score=85.0,
        stress=22.0,
        readiness=80.0,
        weight=72.0,
        vo2max=55.0,
    )
    assert w.resting_hr == 52
    assert w.hrv == 78
    assert w.sleep_duration == 7.5
    assert w.vo2max == 55.0


def test_wellness_is_frozen() -> None:
    """DailyWellness must be immutable."""
    w = DailyWellness(date=date(2026, 8, 11), source_updated_at=None, hrv=None, resting_hr=None)
    with pytest.raises(dataclasses.FrozenInstanceError):
        w.hrv = 100  # type: ignore[misc]


# ---------------------------------------------------------------------------
# RawPayload
# ---------------------------------------------------------------------------


def test_raw_payload_stores_provider_json_and_fetch_provenance() -> None:
    """RawPayload retains the original provider JSON plus fetch context."""
    payload = RawPayload(
        source="intervals",
        entity_type="activity",
        entity_external_id="ext-001",
        fetch_time=UTC_NOW,
        payload_json='{"id":"ext-001","type":"Run"}',
        request_path="/athlete/0/activities",
        request_cursor="page-3",
    )
    assert payload.source == "intervals"
    assert payload.entity_type == "activity"
    assert payload.entity_external_id == "ext-001"
    assert payload.payload_json == '{"id":"ext-001","type":"Run"}'
    assert payload.request_path == "/athlete/0/activities"
    assert payload.request_cursor == "page-3"


def test_raw_payload_is_frozen() -> None:
    """RawPayload must be immutable."""
    p = RawPayload(
        source="intervals",
        entity_type="activity",
        entity_external_id="x",
        fetch_time=UTC_NOW,
        payload_json="{}",
        request_path="/",
        request_cursor=None,
    )
    with pytest.raises(dataclasses.FrozenInstanceError):
        p.payload_json = "changed"  # type: ignore[misc]


# ---------------------------------------------------------------------------
# SyncRun
# ---------------------------------------------------------------------------


def test_sync_run_tracks_status_and_error_summary() -> None:
    """SyncRun captures sync lifecycle state."""
    run = SyncRun(
        started_at=UTC_NOW,
        completed_at=None,
        status="started",
        error_summary=None,
    )
    assert run.status == "started"
    assert run.completed_at is None
    assert run.error_summary is None


def test_sync_run_status_values() -> None:
    """SyncRun status is one of: started, succeeded, failed, partial-failure."""
    for status in ("started", "succeeded", "failed", "partial-failure"):
        run = SyncRun(started_at=UTC_NOW, completed_at=None, status=status, error_summary=None)
        assert run.status == status


# ---------------------------------------------------------------------------
# SyncCursor
# ---------------------------------------------------------------------------


def test_sync_cursor_stores_dataset_and_cursor_value() -> None:
    """SyncCursor tracks per-dataset checkpoint info."""
    cursor = SyncCursor(
        dataset="activities",
        last_cursor_value="page-10",
        last_synced_at=UTC_NOW,
    )
    assert cursor.dataset == "activities"
    assert cursor.last_cursor_value == "page-10"


# ---------------------------------------------------------------------------
# Page[T]
# ---------------------------------------------------------------------------


def test_page_wraps_items_and_optional_next_cursor() -> None:
    """Page is a generic container for paginated results."""
    items = [{"id": "a"}, {"id": "b"}]
    page = Page(items=items, next_cursor="page-2")
    assert page.items == items
    assert page.next_cursor == "page-2"


def test_page_next_cursor_none_for_last_page() -> None:
    """Page.next_cursor is None when there are no more pages."""
    page = Page(items=[], next_cursor=None)
    assert page.next_cursor is None


# ---------------------------------------------------------------------------
# RunStreams
# ---------------------------------------------------------------------------


def test_run_streams_has_hr_and_pace_lists() -> None:
    """RunStreams carries hr and pace sample tuples."""
    hr_samples = [(UTC_NOW, 140.0)]
    pace_samples = [(UTC_NOW, 300.0)]
    streams = RunStreams(hr=hr_samples, pace=pace_samples)
    assert streams.hr == hr_samples
    assert streams.pace == pace_samples


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


def test_configuration_error_is_base_exception() -> None:
    """ConfigurationError is raiseable."""
    with pytest.raises(ConfigurationError):
        raise ConfigurationError("missing key")


def test_source_authentication_error_is_raiseable() -> None:
    """SourceAuthenticationError for 401/403."""
    with pytest.raises(SourceAuthenticationError):
        raise SourceAuthenticationError("unauthorized")


def test_source_transport_error_is_raiseable() -> None:
    """SourceTransportError for transport failures."""
    with pytest.raises(SourceTransportError):
        raise SourceTransportError("timeout")


def test_source_payload_error_is_tied_to_external_id() -> None:
    """SourcePayloadError must carry the offending external_id."""
    err = SourcePayloadError("malformed time", external_id="abc-123")
    assert err.external_id == "abc-123"  # type: ignore[attr-defined]
    assert "abc-123" in str(err)


def test_source_payload_error_is_raiseable() -> None:
    """SourcePayloadError for malformed provider data."""
    with pytest.raises(SourcePayloadError):
        raise SourcePayloadError("bad field", external_id="x")


def test_not_found_error_is_raiseable() -> None:
    """NotFoundError for missing entities."""
    with pytest.raises(NotFoundError):
        raise NotFoundError("activity not found")
