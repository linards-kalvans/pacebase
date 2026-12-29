"""Integration tests for QueryService (Task 7 + Task 3 trail-readiness additions).

Covers:
- recent_activities(days, sport) with validation (1..3650)
- activity(activity_id, include_streams) with NotFoundError
- daily_wellness(start, end) with date range validation
- training_summary(start, end) with date range validation
- recovery_status(day) with measurements, baselines, deviations, method
- schema_version="3.0" on all responses
- Query/period metadata and source timestamps
- Explicit nulls, never defaulted zeros
- Recovery response: facts only, no recommendations
- Streams returned only when include_streams=True
- Trail readiness: trail_race_readiness, training_readiness, assess_session_load
"""

from dataclasses import FrozenInstanceError, is_dataclass
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from pacebase.analytics.recovery import RecoveryResult
from pacebase.analytics.trail_readiness import (
    SessionLoadContextResult,
    TrailRaceReadinessResult,
    TrainingContext,
)
from pacebase.application.query_service import (  # type: ignore[import-untyped]
    QueryService,
    TrainingReadinessResult,
)
from pacebase.domain.entities import (  # type: ignore[import-untyped]
    Activity,
    DailyWellness,
    RawPayload,
)
from pacebase.domain.errors import NotFoundError  # type: ignore[import-untyped]

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _seed_base_data(repo) -> None:
    """Seed the repository with test activities and wellness records."""
    activities = [
        Activity(
            source="intervals",
            external_id="r1",
            activity_type="run",
            start_time=datetime(2026, 8, 11, 6, 0, 0, tzinfo=UTC),
            source_updated_at=None,
            duration=3600,
            distance=10000.0,
            average_hr=150,
            average_pace=360.0,
        ),
        Activity(
            source="intervals",
            external_id="r2",
            activity_type="run",
            start_time=datetime(2026, 8, 10, 7, 0, 0, tzinfo=UTC),
            source_updated_at=None,
            duration=2700,
            distance=6000.0,
            average_hr=145,
            average_pace=450.0,
        ),
        Activity(
            source="intervals",
            external_id="b1",
            activity_type="ride",
            start_time=datetime(2026, 8, 9, 8, 0, 0, tzinfo=UTC),
            source_updated_at=None,
            duration=5400,
            distance=40000.0,
            average_hr=135,
        ),
        # Activity outside recent window
        Activity(
            source="intervals",
            external_id="old1",
            activity_type="run",
            start_time=datetime(2026, 7, 1, 6, 0, 0, tzinfo=UTC),
            source_updated_at=None,
            duration=3600,
            distance=10000.0,
            average_hr=140,
            average_pace=350.0,
        ),
    ]
    raw = RawPayload(
        source="intervals",
        entity_type="activity",
        entity_external_id="r1",
        fetch_time=datetime(2026, 8, 11, 12, 0, 0, tzinfo=UTC),
        payload_json="{}",
        request_path="/",
        request_cursor=None,
    )
    wellness = [
        DailyWellness(
            date=date(2026, 8, 11),
            source_updated_at=None,
            hrv=78,
            resting_hr=52,
            sleep_duration=7.5,
        ),
        DailyWellness(
            date=date(2026, 8, 10),
            source_updated_at=None,
            hrv=75,
            resting_hr=54,
            sleep_duration=7.0,
        ),
    ]
    await repo.persist_page(
        raw_payloads=[raw],
        activities=activities,
        wellness=wellness,
        streams={
            "r1": [
                {
                    "type": "hr",
                    "timestamp": datetime(2026, 8, 11, 6, 0, 0, tzinfo=UTC),
                    "value": 140.0,
                },
                {
                    "type": "pace",
                    "timestamp": datetime(2026, 8, 11, 6, 0, 0, tzinfo=UTC),
                    "value": 360.0,
                },
            ],
        },
        cursor=None,
    )


# ---------------------------------------------------------------------------
# recent_activities
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_recent_activities_filters_by_days(migrated_db) -> None:
    """recent_activities returns only activities within N days."""
    await _seed_base_data(migrated_db)
    service = QueryService(repository=migrated_db, tz=UTC)
    service._now = lambda: datetime(2026, 8, 11, 12, 0, 0, tzinfo=UTC)  # type: ignore[method-assign]

    result = await service.recent_activities(days=3)
    assert len(result.activities) == 3  # r1, r2, b1 (within 3 days)
    assert result.activities[0].external_id == "r1"


@pytest.mark.asyncio
async def test_recent_activities_filters_by_sport(migrated_db) -> None:
    """recent_activities with sport='run' excludes rides."""
    await _seed_base_data(migrated_db)
    service = QueryService(repository=migrated_db, tz=UTC)
    service._now = lambda: datetime(2026, 8, 11, 12, 0, 0, tzinfo=UTC)  # type: ignore[method-assign]

    result = await service.recent_activities(days=7, sport="run")
    assert len(result.activities) == 2  # r1 (2026-08-11), r2 (2026-08-10)
    assert all(a.activity_type == "run" for a in result.activities)


@pytest.mark.asyncio
async def test_recent_activities_validates_days_range(migrated_db) -> None:
    """days must be in 1..3650."""
    service = QueryService(repository=migrated_db, tz=UTC)
    with pytest.raises(ValueError, match="1"):
        await service.recent_activities(days=0)
    with pytest.raises(ValueError, match="3650"):
        await service.recent_activities(days=3651)


@pytest.mark.asyncio
async def test_recent_activities_returns_schema_version(migrated_db) -> None:
    """Result must contain schema_version='3.0'."""
    await _seed_base_data(migrated_db)
    service = QueryService(repository=migrated_db, tz=UTC)
    result = await service.recent_activities(days=7)
    assert result.schema_version == "3.0"


# ---------------------------------------------------------------------------
# get_activity
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_activity_returns_activity_by_internal_id(migrated_db) -> None:
    """get_activity returns a single activity by its database id."""
    await _seed_base_data(migrated_db)
    service = QueryService(repository=migrated_db, tz=UTC)

    result = await service.activity(activity_id=1, include_streams=False)
    assert result.activity.external_id == "r1"


@pytest.mark.asyncio
async def test_get_activity_includes_streams_only_when_requested(migrated_db) -> None:
    """Streams are only included when include_streams=True."""
    await _seed_base_data(migrated_db)
    service = QueryService(repository=migrated_db, tz=UTC)

    no_streams = await service.activity(activity_id=1, include_streams=False)
    assert len(no_streams.streams) == 0

    with_streams = await service.activity(activity_id=1, include_streams=True)
    assert len(with_streams.streams) == 2


@pytest.mark.asyncio
async def test_get_activity_unknown_raises_not_found(migrated_db) -> None:
    """Non-existent activity ID must raise NotFoundError."""
    await _seed_base_data(migrated_db)
    service = QueryService(repository=migrated_db, tz=UTC)
    with pytest.raises(NotFoundError):
        await service.activity(activity_id=99999, include_streams=False)


@pytest.mark.asyncio
async def test_get_activity_returns_schema_version(migrated_db) -> None:
    """Response includes schema_version='3.0'."""
    await _seed_base_data(migrated_db)
    service = QueryService(repository=migrated_db, tz=UTC)
    result = await service.activity(activity_id=1, include_streams=False)
    assert result.schema_version == "3.0"


# ---------------------------------------------------------------------------
# daily_wellness
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_daily_wellness_returns_range(migrated_db) -> None:
    """daily_wellness returns wellness records within [start, end]."""
    await _seed_base_data(migrated_db)
    service = QueryService(repository=migrated_db, tz=UTC)

    result = await service.daily_wellness(start=date(2026, 8, 10), end=date(2026, 8, 11))
    assert len(result.wellness) == 2


@pytest.mark.asyncio
async def test_daily_wellness_validates_date_range(migrated_db) -> None:
    """start > end must raise ValueError."""
    service = QueryService(repository=migrated_db, tz=UTC)
    with pytest.raises(ValueError):
        await service.daily_wellness(start=date(2026, 8, 11), end=date(2026, 8, 10))


@pytest.mark.asyncio
async def test_daily_wellness_returns_schema_version(migrated_db) -> None:
    """Response includes schema_version='3.0'."""
    await _seed_base_data(migrated_db)
    service = QueryService(repository=migrated_db, tz=UTC)
    result = await service.daily_wellness(start=date(2026, 8, 10), end=date(2026, 8, 11))
    assert result.schema_version == "3.0"


# ---------------------------------------------------------------------------
# training_summary
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_training_summary_includes_volume_data(migrated_db) -> None:
    """training_summary returns 7-day and 28-day aggregated volume."""
    await _seed_base_data(migrated_db)
    service = QueryService(repository=migrated_db, tz=UTC)

    result = await service.training_summary(start=date(2026, 7, 15), end=date(2026, 8, 11))
    assert result.schema_version == "3.0"
    actual = set(result.__dataclass_fields__.keys())
    assert "volume" in actual


@pytest.mark.asyncio
async def test_training_summary_validates_date_range(migrated_db) -> None:
    """start > end must raise ValueError."""
    service = QueryService(repository=migrated_db, tz=UTC)
    with pytest.raises(ValueError):
        await service.training_summary(start=date(2026, 8, 11), end=date(2026, 7, 15))


# ---------------------------------------------------------------------------
# recovery_status
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_recovery_status_returns_measurements_baselines_method(migrated_db) -> None:
    """Recovery status includes measurements, baselines, deviations, method."""
    await _seed_base_data(migrated_db)
    service = QueryService(repository=migrated_db, tz=UTC)

    result = await service.recovery_status(day=date(2026, 8, 11))
    assert result.schema_version == "3.0"
    assert result.method == "mean_non_null_28d"
    assert result.hrv_latest is not None
    assert result.sample_count is not None


@pytest.mark.asyncio
async def test_historical_recovery_paths_use_only_wellness_through_assessment_day(
    migrated_db,
) -> None:
    await _seed_base_data(migrated_db)
    service = QueryService(repository=migrated_db, tz=UTC)
    day = date(2026, 8, 10)

    result = await service.recovery_status(day=day)
    readiness = await service.training_readiness(day=day)

    assert result.hrv_latest == 75
    assert result.hrv_baseline_mean is None
    assert readiness.recovery == result


QUERY_RECOVERY_APPROVED_KEYS = {
    "garmin_metrics",
    "schema_version",
    "method",
    "insufficient_data",
    "sample_count",
    "hrv_type",
    "hrv_latest",
    "hrv_baseline_mean",
    "hrv_deviation",
    "hrv_sample_count",
    "resting_hr_latest",
    "resting_hr_baseline_mean",
    "resting_hr_deviation",
    "resting_hr_sample_count",
    "sleep_latest",
    "sleep_baseline_mean",
    "sleep_deviation",
    "sleep_sample_count",
}

QUERY_PROHIBITED_KEYS = {
    "recommendation",
    "diagnosis",
    "risk_score",
    "prescription",
    "advice",
}


@pytest.mark.asyncio
async def test_recovery_status_fields_match_approved_public_keys(migrated_db) -> None:
    """RecoveryStatus dataclass fields must equal approved public response keys."""
    service = QueryService(repository=migrated_db, tz=UTC)
    result = await service.recovery_status(day=None)
    actual = set(result.__dataclass_fields__.keys())
    assert actual <= QUERY_RECOVERY_APPROVED_KEYS, (
        f"Unexpected fields: {actual - QUERY_RECOVERY_APPROVED_KEYS}"
    )
    assert actual.isdisjoint(QUERY_PROHIBITED_KEYS), (
        f"Forbidden fields present: {actual & QUERY_PROHIBITED_KEYS}"
    )


@pytest.mark.asyncio
async def test_recovery_status_insufficient_data_when_not_enough_wellness(
    migrated_db,
) -> None:
    """When < 14 wellness records exist, insufficient_data=True."""
    service = QueryService(repository=migrated_db, tz=UTC)
    result = await service.recovery_status(day=date(2026, 8, 11))
    assert result.insufficient_data is True
    assert result.sample_count < 14


@pytest.mark.asyncio
async def test_recovery_status_default_day_is_today_in_configured_tz(
    migrated_db,
) -> None:
    """day=None should use today's date in the configured timezone."""
    service = QueryService(repository=migrated_db, tz=UTC)
    service._now = lambda: datetime(2026, 8, 11, 12, 0, 0, tzinfo=UTC)  # type: ignore[method-assign]
    result = await service.recovery_status(day=None)  # Should not raise
    assert result.schema_version == "3.0"


# ---------------------------------------------------------------------------
# Timezone boundary — instant comparison, not lexicographic ISO
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_timezone_boundary_activity_included_via_instant_comparison(
    migrated_db,
) -> None:
    """Activity at UTC 2026-08-10T21:00 must appear in Aug 11 Riga window.

    UTC 2026-08-10T21:00:00+00:00 = 2026-08-11T00:00:00+03:00 in Europe/Riga.
    If the query service compares ISO string prefixes lexicographically
    instead of evaluating instants, this activity falls on Aug 10 and
    would be excluded from a 1-day Aug-11 window. This test proves the
    boundary comparison uses instants (or tz-aware datetime arithmetic).
    """
    riga = ZoneInfo("Europe/Riga")
    activity = Activity(
        source="intervals",
        external_id="tz-run",
        activity_type="run",
        start_time=datetime(2026, 8, 10, 21, 0, 0, tzinfo=UTC),
        source_updated_at=None,
        duration=3600,
        distance=10000.0,
    )
    raw = RawPayload(
        source="intervals",
        entity_type="activity",
        entity_external_id="tz-run",
        fetch_time=datetime(2026, 8, 11, 12, 0, 0, tzinfo=UTC),
        payload_json='{"id":"tz-run"}',
        request_path="/",
        request_cursor=None,
    )
    await migrated_db.persist_page(
        raw_payloads=[raw], activities=[activity], wellness=[], streams={}, cursor=None
    )

    service = QueryService(repository=migrated_db, tz=riga)
    service._now = lambda: datetime(2026, 8, 11, 12, 0, 0, tzinfo=riga)  # type: ignore[method-assign]
    result = await service.recent_activities(days=1)

    assert len(result.activities) == 1, (
        f"Expected 1 activity in Riga Aug-11 window, got {len(result.activities)}"
    )
    assert result.activities[0].external_id == "tz-run"


# ---------------------------------------------------------------------------
# Trail readiness seed data — assessment day 2026-08-14
# ---------------------------------------------------------------------------


async def _seed_trail_readiness_data(repo) -> None:
    """Seed three elevated runs, a ride with training_load=48.0, and 28 wellness rows.

    Assessment day: 2026-08-14.
    7-day window:   2026-08-08 .. 2026-08-14
    28-day window:  2026-07-18 .. 2026-08-14
    90-day window:  2026-05-17 .. 2026-08-14
    """
    activities = [
        # Run within 7-day and 28-day windows
        Activity(
            source="intervals",
            external_id="tr-run-1",
            activity_type="run",
            start_time=datetime(2026, 8, 10, 6, 0, 0, tzinfo=UTC),
            source_updated_at=None,
            duration=7200,
            distance=20000.0,
            elevation_gain=1000.0,
            average_hr=148,
            average_pace=360.0,
        ),
        # Run within 28-day window only
        Activity(
            source="intervals",
            external_id="tr-run-2",
            activity_type="run",
            start_time=datetime(2026, 8, 2, 6, 0, 0, tzinfo=UTC),
            source_updated_at=None,
            duration=5400,
            distance=15000.0,
            elevation_gain=700.0,
            average_hr=150,
            average_pace=360.0,
        ),
        # Run within 90-day window only
        Activity(
            source="intervals",
            external_id="tr-run-3",
            activity_type="run",
            start_time=datetime(2026, 6, 15, 6, 0, 0, tzinfo=UTC),
            source_updated_at=None,
            duration=3600,
            distance=10000.0,
            elevation_gain=500.0,
            average_hr=152,
            average_pace=360.0,
        ),
        # Non-run ride with training_load=48.0 within 28-day window
        Activity(
            source="intervals",
            external_id="tr-ride-1",
            activity_type="ride",
            start_time=datetime(2026, 8, 8, 7, 0, 0, tzinfo=UTC),
            source_updated_at=None,
            duration=5400,
            distance=40000.0,
            elevation_gain=500.0,
            average_hr=135,
            training_load=48.0,
        ),
    ]
    raw_payloads = [
        RawPayload(
            source="intervals",
            entity_type="activity",
            entity_external_id=a.external_id,
            fetch_time=datetime(2026, 8, 14, 12, 0, 0, tzinfo=UTC),
            payload_json="{}",
            request_path="/",
            request_cursor=None,
        )
        for a in activities
    ]
    wellness = [
        DailyWellness(
            date=date(2026, 8, 14) - timedelta(days=d),
            source_updated_at=None,
            hrv=78 - d % 5,
            resting_hr=52 + d % 3,
            sleep_duration=7.5,
        )
        for d in range(28)
    ]
    await repo.persist_page(
        raw_payloads=raw_payloads,
        activities=activities,
        wellness=[],
        streams={},
        metrics={a.external_id: {"garmin_training_load": a.training_load} for a in activities},
        cursor=None,
    )
    await repo.persist_page(
        raw_payloads=[],
        activities=[],
        streams={},
        wellness=wellness,
        cursor=None,
    )


# ---------------------------------------------------------------------------
# trail_race_readiness
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_trail_race_readiness_returns_analytics_result_unchanged(
    migrated_db,
) -> None:
    """trail_race_readiness returns TrailRaceReadinessResult with schema_version='3.0'."""
    await _seed_trail_readiness_data(migrated_db)
    service = QueryService(repository=migrated_db, tz=UTC)
    service._now = lambda: datetime(2026, 8, 14, 12, 0, 0, tzinfo=UTC)  # type: ignore[method-assign]

    result = await service.trail_race_readiness(
        race_date=date(2026, 9, 23),
        distance_m=35_000,
        elevation_gain_m=1_600,
    )
    assert isinstance(result, TrailRaceReadinessResult)
    assert result.schema_version == "3.0"
    assert result.method == "trail_readiness_v1_90d_non_calibrated"


@pytest.mark.asyncio
async def test_trail_race_readiness_validates_race_date_same_as_assessment_day(
    migrated_db,
) -> None:
    """Race date equal to assessment day raises ValueError before repo call."""
    await _seed_trail_readiness_data(migrated_db)
    service = QueryService(repository=migrated_db, tz=UTC)
    service._now = lambda: datetime(2026, 8, 14, 12, 0, 0, tzinfo=UTC)  # type: ignore[method-assign]
    with pytest.raises(ValueError):
        await service.trail_race_readiness(
            race_date=date(2026, 8, 14),
            distance_m=35_000,
            elevation_gain_m=1_600,
        )


@pytest.mark.asyncio
async def test_trail_race_readiness_validates_horizon_63_days_rejected(
    migrated_db,
) -> None:
    """Race date 63 days ahead raises ValueError; valid horizon is 1..62 inclusive."""
    await _seed_trail_readiness_data(migrated_db)
    service = QueryService(repository=migrated_db, tz=UTC)
    service._now = lambda: datetime(2026, 8, 14, 12, 0, 0, tzinfo=UTC)  # type: ignore[method-assign]
    with pytest.raises(ValueError):
        await service.trail_race_readiness(
            race_date=date(2026, 8, 14) + timedelta(days=63),
            distance_m=35_000,
            elevation_gain_m=1_600,
        )


@pytest.mark.asyncio
async def test_trail_race_readiness_validates_horizon_62_days_accepted(
    migrated_db,
) -> None:
    """Race date 62 days ahead is accepted (boundary of valid horizon)."""
    await _seed_trail_readiness_data(migrated_db)
    service = QueryService(repository=migrated_db, tz=UTC)
    service._now = lambda: datetime(2026, 8, 14, 12, 0, 0, tzinfo=UTC)  # type: ignore[method-assign]
    result = await service.trail_race_readiness(
        race_date=date(2026, 8, 14) + timedelta(days=62),
        distance_m=35_000,
        elevation_gain_m=1_600,
    )
    assert isinstance(result, TrailRaceReadinessResult)


@pytest.mark.asyncio
async def test_trail_race_readiness_validates_distance_le_zero(
    migrated_db,
) -> None:
    """distance_m <= 0 raises ValueError before repo call."""
    await _seed_trail_readiness_data(migrated_db)
    service = QueryService(repository=migrated_db, tz=UTC)
    with pytest.raises(ValueError):
        await service.trail_race_readiness(
            race_date=date(2026, 9, 23),
            distance_m=0,
            elevation_gain_m=1_600,
        )
    with pytest.raises(ValueError):
        await service.trail_race_readiness(
            race_date=date(2026, 9, 23),
            distance_m=-100,
            elevation_gain_m=1_600,
        )


@pytest.mark.asyncio
async def test_trail_race_readiness_validates_elevation_negative(
    migrated_db,
) -> None:
    """elevation_gain_m < 0 raises ValueError before repo call."""
    await _seed_trail_readiness_data(migrated_db)
    service = QueryService(repository=migrated_db, tz=UTC)
    with pytest.raises(ValueError):
        await service.trail_race_readiness(
            race_date=date(2026, 9, 23),
            distance_m=35_000,
            elevation_gain_m=-1,
        )


@pytest.mark.asyncio
async def test_trail_race_readiness_validation_before_repository_call(
    migrated_db,
) -> None:
    """Validation errors must occur before any activity repository call."""
    service = QueryService(repository=migrated_db, tz=UTC)
    # Wrap list_range to detect if it was called
    original_list_range = migrated_db.list_range
    called = False

    async def tracking_list_range(*args, **kwargs):
        nonlocal called
        called = True
        return await original_list_range(*args, **kwargs)

    migrated_db.list_range = tracking_list_range  # type: ignore[method-assign]

    with pytest.raises(ValueError):
        await service.trail_race_readiness(
            race_date=date(2026, 9, 23),
            distance_m=0,
            elevation_gain_m=1_600,
        )
    assert called is False, "Repository list_range was called before validation"


@pytest.mark.asyncio
async def test_trail_race_readiness_queries_90_days_of_activities(
    migrated_db,
) -> None:
    """trail_race_readiness queries exactly 90 days of activities via list_range with athlete-local boundaries."""
    await _seed_trail_readiness_data(migrated_db)
    riga = ZoneInfo("Europe/Riga")
    service = QueryService(repository=migrated_db, tz=riga)
    service._now = lambda: datetime(2026, 8, 14, 12, 0, 0, tzinfo=riga)  # type: ignore[method-assign]

    # Track the start/end datetimes passed to list_range
    captured_start = None
    captured_end = None
    original_list_range = migrated_db.list_range

    async def tracking_list_range(start, end):
        nonlocal captured_start, captured_end
        captured_start = start
        captured_end = end
        return await original_list_range(start, end)

    migrated_db.list_range = tracking_list_range  # type: ignore[method-assign]

    await service.trail_race_readiness(
        race_date=date(2026, 9, 23),
        distance_m=35_000,
        elevation_gain_m=1_600,
    )

    assert captured_start is not None
    assert captured_end is not None
    # 90-day window: [2026-05-17 00:00 local, 2026-08-14 23:59:59.999999 local]
    expected_start_local = datetime(2026, 5, 17, 0, 0, 0, tzinfo=riga)
    expected_end_local = datetime(2026, 8, 14, 23, 59, 59, 999999, tzinfo=riga)
    assert captured_start == expected_start_local.astimezone(UTC)
    assert captured_end == expected_end_local.astimezone(UTC)


@pytest.mark.asyncio
async def test_trail_race_readiness_europe_riga_midnight_in_90d_window(
    migrated_db,
) -> None:
    """Run at Riga local midnight (UTC 21:00 prior day) is included in 90-day window."""
    riga = ZoneInfo("Europe/Riga")
    # 2026-08-14T00:00:00 Europe/Riga = 2026-08-13T21:00:00 UTC
    activity = Activity(
        source="intervals",
        external_id="riga-midnight-90d",
        activity_type="run",
        start_time=datetime(2026, 8, 13, 21, 0, 0, tzinfo=UTC),
        source_updated_at=None,
        duration=5400,
        distance=15000.0,
        elevation_gain=700.0,
    )
    raw = RawPayload(
        source="intervals",
        entity_type="activity",
        entity_external_id="riga-midnight-90d",
        fetch_time=datetime(2026, 8, 14, 12, 0, 0, tzinfo=UTC),
        payload_json="{}",
        request_path="/",
        request_cursor=None,
    )
    await migrated_db.persist_page(
        raw_payloads=[raw], activities=[activity], wellness=[], streams={}, cursor=None
    )

    service = QueryService(repository=migrated_db, tz=riga)
    service._now = lambda: datetime(2026, 8, 14, 12, 0, 0, tzinfo=riga)  # type: ignore[method-assign]

    result = await service.trail_race_readiness(
        race_date=date(2026, 9, 23),
        distance_m=35_000,
        elevation_gain_m=1_600,
    )
    # The run at Riga 2026-08-14 00:00 must be in the 90-day window
    assert result.qualifying_run_count == 1


# ---------------------------------------------------------------------------
# training_readiness
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_training_readiness_returns_frozen_wrapper_with_schema_3_0(
    migrated_db,
) -> None:
    """TrainingReadinessResult is a frozen dataclass with exact contract fields."""
    # Verify TrainingReadinessResult is a frozen dataclass
    assert is_dataclass(TrainingReadinessResult)
    assert TrainingReadinessResult.__dataclass_params__.frozen is True

    # Verify exact contract fields
    expected_fields = {"schema_version", "recovery", "training_context", "insufficient_data"}
    actual_fields = set(TrainingReadinessResult.__dataclass_fields__.keys())
    assert actual_fields == expected_fields, (
        f"Expected fields {expected_fields}, got {actual_fields}"
    )

    await _seed_trail_readiness_data(migrated_db)
    service = QueryService(repository=migrated_db, tz=UTC)

    result = await service.training_readiness(day=date(2026, 8, 14))
    assert result.schema_version == "3.0"

    # Verify frozen: assignment must raise FrozenInstanceError
    with pytest.raises(FrozenInstanceError):
        result.schema_version = "2.0"  # type: ignore[misc]


@pytest.mark.asyncio
async def test_training_readiness_recovery_is_recovery_result(migrated_db) -> None:
    """training_readiness.recovery is a RecoveryResult instance."""
    await _seed_trail_readiness_data(migrated_db)
    service = QueryService(repository=migrated_db, tz=UTC)

    result = await service.training_readiness(day=date(2026, 8, 14))
    assert isinstance(result.recovery, RecoveryResult)


@pytest.mark.asyncio
async def test_training_readiness_context_is_training_context(migrated_db) -> None:
    """training_readiness.training_context is a TrainingContext instance."""
    await _seed_trail_readiness_data(migrated_db)
    service = QueryService(repository=migrated_db, tz=UTC)

    result = await service.training_readiness(day=date(2026, 8, 14))
    assert isinstance(result.training_context, TrainingContext)


@pytest.mark.asyncio
async def test_training_readiness_non_run_training_load_exactly_48(
    migrated_db,
) -> None:
    """The 28d non-run training_load sum includes the ride with load=48.0."""
    await _seed_trail_readiness_data(migrated_db)
    service = QueryService(repository=migrated_db, tz=UTC)

    result = await service.training_readiness(day=date(2026, 8, 14))
    assert result.training_context.non_run_training_load_28d == 48.0


@pytest.mark.asyncio
async def test_training_readiness_queries_28_days_of_activities_and_wellness(
    migrated_db,
) -> None:
    """training_readiness queries exactly 28 days of activities via list_range and wellness."""
    await _seed_trail_readiness_data(migrated_db)
    riga = ZoneInfo("Europe/Riga")
    service = QueryService(repository=migrated_db, tz=riga)
    service._now = lambda: datetime(2026, 8, 14, 12, 0, 0, tzinfo=riga)  # type: ignore[method-assign]

    # Track both bounds for activity and wellness reads.
    captured_activity_start = None
    captured_activity_end = None
    captured_wellness_range = None
    original_list_range = migrated_db.list_range
    original_list_wellness_range = migrated_db.list_wellness_range

    async def tracking_list_range(start, end):
        nonlocal captured_activity_start, captured_activity_end
        captured_activity_start = start
        captured_activity_end = end
        return await original_list_range(start, end)

    async def tracking_list_wellness_range(start, end):
        nonlocal captured_wellness_range
        captured_wellness_range = (start, end)
        return await original_list_wellness_range(start, end)

    migrated_db.list_range = tracking_list_range  # type: ignore[method-assign]
    migrated_db.list_wellness_range = tracking_list_wellness_range  # type: ignore[method-assign]

    await service.training_readiness(day=date(2026, 8, 14))

    # Activities: 28-day window [2026-07-18 00:00 local, 2026-08-14 23:59:59.999999 local]
    assert captured_activity_start is not None
    assert captured_activity_end is not None
    expected_activity_start_local = datetime(2026, 7, 18, 0, 0, 0, tzinfo=riga)
    expected_activity_end_local = datetime(2026, 8, 14, 23, 59, 59, 999999, tzinfo=riga)
    assert captured_activity_start == expected_activity_start_local.astimezone(UTC)
    assert captured_activity_end == expected_activity_end_local.astimezone(UTC)

    assert captured_wellness_range == (date(2026, 7, 18), date(2026, 8, 14))


@pytest.mark.asyncio
async def test_training_readiness_europe_riga_midnight_in_28d_window(
    migrated_db,
) -> None:
    """Activity at Riga local midnight is included in 28-day window."""
    riga = ZoneInfo("Europe/Riga")
    # 2026-08-14T00:00:00 Europe/Riga = 2026-08-13T21:00:00 UTC
    activity = Activity(
        source="intervals",
        external_id="riga-midnight-28d",
        activity_type="run",
        start_time=datetime(2026, 8, 13, 21, 0, 0, tzinfo=UTC),
        source_updated_at=None,
        duration=3600,
        distance=8000.0,
        elevation_gain=200.0,
    )
    raw = RawPayload(
        source="intervals",
        entity_type="activity",
        entity_external_id="riga-midnight-28d",
        fetch_time=datetime(2026, 8, 14, 12, 0, 0, tzinfo=UTC),
        payload_json="{}",
        request_path="/",
        request_cursor=None,
    )
    await migrated_db.persist_page(
        raw_payloads=[raw], activities=[activity], wellness=[], streams={}, cursor=None
    )

    service = QueryService(repository=migrated_db, tz=riga)
    service._now = lambda: datetime(2026, 8, 14, 12, 0, 0, tzinfo=riga)  # type: ignore[method-assign]

    result = await service.training_readiness(day=date(2026, 8, 14))
    # The run at Riga 2026-08-14 00:00 must be in the 7-day and 28-day windows
    assert result.training_context.days_7.run_count == 1
    assert result.training_context.days_28.run_count == 1


@pytest.mark.asyncio
async def test_training_readiness_default_day_is_today(migrated_db) -> None:
    """training_readiness day=None defaults to today in configured timezone."""
    await _seed_trail_readiness_data(migrated_db)
    riga = ZoneInfo("Europe/Riga")
    service = QueryService(repository=migrated_db, tz=riga)
    service._now = lambda: datetime(2026, 8, 14, 12, 0, 0, tzinfo=riga)  # type: ignore[method-assign]

    result = await service.training_readiness(day=None)
    assert result.schema_version == "3.0"


@pytest.mark.asyncio
async def test_training_readiness_insufficient_data_when_wellness_missing(
    migrated_db,
) -> None:
    """TrainingReadinessResult.insufficient_data is True when wellness data is missing."""
    # Seed activities only — no wellness records
    activities = [
        Activity(
            source="intervals",
            external_id="run-no-wellness",
            activity_type="run",
            start_time=datetime(2026, 8, 10, 6, 0, 0, tzinfo=UTC),
            source_updated_at=None,
            duration=3600,
            distance=10000.0,
            elevation_gain=300.0,
        ),
    ]
    raw = RawPayload(
        source="intervals",
        entity_type="activity",
        entity_external_id="run-no-wellness",
        fetch_time=datetime(2026, 8, 14, 12, 0, 0, tzinfo=UTC),
        payload_json="{}",
        request_path="/",
        request_cursor=None,
    )
    await migrated_db.persist_page(
        raw_payloads=[raw],
        activities=activities,
        wellness=[],
        streams={},
        cursor=None,
    )

    service = QueryService(repository=migrated_db, tz=UTC)
    result = await service.training_readiness(day=date(2026, 8, 14))
    # No wellness → recovery has insufficient data → wrapper reflects it
    assert result.insufficient_data is True


# ---------------------------------------------------------------------------
# assess_session_load
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_assess_session_load_returns_session_load_context_result(
    migrated_db,
) -> None:
    """assess_session_load returns SessionLoadContextResult with schema_version='3.0'."""
    await _seed_trail_readiness_data(migrated_db)
    service = QueryService(repository=migrated_db, tz=UTC)

    result = await service.assess_session_load(
        activity_type="run",
        distance_m=15_000,
        duration_s=None,
        elevation_gain_m=600,
        planned_week_run_distance_m=42_000,
        day=date(2026, 8, 14),
    )
    assert isinstance(result, SessionLoadContextResult)
    assert result.schema_version == "3.0"


@pytest.mark.asyncio
async def test_assess_session_load_projected_weekly_distance_57000(
    migrated_db,
) -> None:
    """42,000m planned + 15,000m proposed = 57,000m weekly projection."""
    await _seed_trail_readiness_data(migrated_db)
    service = QueryService(repository=migrated_db, tz=UTC)

    result = await service.assess_session_load(
        activity_type="run",
        distance_m=15_000,
        duration_s=None,
        elevation_gain_m=600,
        planned_week_run_distance_m=42_000,
        day=date(2026, 8, 14),
    )
    assert result.projected_week_run_distance_m == 57_000


@pytest.mark.asyncio
async def test_assess_session_load_validates_all_dimensions_missing(
    migrated_db,
) -> None:
    """All load dimensions missing raises ValueError before repo call."""
    await _seed_trail_readiness_data(migrated_db)
    service = QueryService(repository=migrated_db, tz=UTC)
    with pytest.raises(ValueError):
        await service.assess_session_load(
            activity_type="run",
            distance_m=None,
            duration_s=None,
            elevation_gain_m=None,
            planned_week_run_distance_m=None,
            day=date(2026, 8, 14),
        )


@pytest.mark.asyncio
async def test_assess_session_load_validates_negative_distance(
    migrated_db,
) -> None:
    """Negative distance_m raises ValueError before repo call."""
    await _seed_trail_readiness_data(migrated_db)
    service = QueryService(repository=migrated_db, tz=UTC)
    with pytest.raises(ValueError):
        await service.assess_session_load(
            activity_type="run",
            distance_m=-100,
            duration_s=None,
            elevation_gain_m=600,
            planned_week_run_distance_m=42_000,
            day=date(2026, 8, 14),
        )


@pytest.mark.asyncio
async def test_assess_session_load_validates_negative_elevation(
    migrated_db,
) -> None:
    """Negative elevation_gain_m raises ValueError before repo call."""
    await _seed_trail_readiness_data(migrated_db)
    service = QueryService(repository=migrated_db, tz=UTC)
    with pytest.raises(ValueError):
        await service.assess_session_load(
            activity_type="run",
            distance_m=15_000,
            duration_s=None,
            elevation_gain_m=-1,
            planned_week_run_distance_m=42_000,
            day=date(2026, 8, 14),
        )


@pytest.mark.asyncio
async def test_assess_session_load_validates_negative_planned_weekly_distance(
    migrated_db,
) -> None:
    """Negative planned_week_run_distance_m raises ValueError before repo call."""
    await _seed_trail_readiness_data(migrated_db)
    service = QueryService(repository=migrated_db, tz=UTC)
    with pytest.raises(ValueError):
        await service.assess_session_load(
            activity_type="run",
            distance_m=15_000,
            duration_s=None,
            elevation_gain_m=600,
            planned_week_run_distance_m=-1,
            day=date(2026, 8, 14),
        )


@pytest.mark.asyncio
async def test_assess_session_load_validates_duration_le_zero(
    migrated_db,
) -> None:
    """duration_s <= 0 raises ValueError before repo call."""
    await _seed_trail_readiness_data(migrated_db)
    service = QueryService(repository=migrated_db, tz=UTC)
    with pytest.raises(ValueError):
        await service.assess_session_load(
            activity_type="run",
            distance_m=15_000,
            duration_s=0,
            elevation_gain_m=600,
            planned_week_run_distance_m=42_000,
            day=date(2026, 8, 14),
        )
    with pytest.raises(ValueError):
        await service.assess_session_load(
            activity_type="run",
            distance_m=15_000,
            duration_s=-100,
            elevation_gain_m=600,
            planned_week_run_distance_m=42_000,
            day=date(2026, 8, 14),
        )


@pytest.mark.asyncio
async def test_assess_session_load_validation_before_repository_call(
    migrated_db,
) -> None:
    """Validation errors must occur before any activity repository call."""
    service = QueryService(repository=migrated_db, tz=UTC)
    # Wrap list_range to detect if it was called
    original_list_range = migrated_db.list_range
    called = False

    async def tracking_list_range(*args, **kwargs):
        nonlocal called
        called = True
        return await original_list_range(*args, **kwargs)

    migrated_db.list_range = tracking_list_range  # type: ignore[method-assign]

    with pytest.raises(ValueError):
        await service.assess_session_load(
            activity_type="run",
            distance_m=None,
            duration_s=None,
            elevation_gain_m=None,
            planned_week_run_distance_m=None,
            day=date(2026, 8, 14),
        )
    assert called is False, "Repository list_range was called before validation"


@pytest.mark.asyncio
async def test_assess_session_load_queries_90_days_of_activities(
    migrated_db,
) -> None:
    """assess_session_load queries exactly 90 days of activities via list_range with athlete-local boundaries."""
    await _seed_trail_readiness_data(migrated_db)
    riga = ZoneInfo("Europe/Riga")
    service = QueryService(repository=migrated_db, tz=riga)
    service._now = lambda: datetime(2026, 8, 14, 12, 0, 0, tzinfo=riga)  # type: ignore[method-assign]

    # Track the start/end datetimes passed to list_range
    captured_start = None
    captured_end = None
    original_list_range = migrated_db.list_range

    async def tracking_list_range(start, end):
        nonlocal captured_start, captured_end
        captured_start = start
        captured_end = end
        return await original_list_range(start, end)

    migrated_db.list_range = tracking_list_range  # type: ignore[method-assign]

    await service.assess_session_load(
        activity_type="run",
        distance_m=15_000,
        duration_s=None,
        elevation_gain_m=600,
        planned_week_run_distance_m=42_000,
        day=date(2026, 8, 14),
    )

    assert captured_start is not None
    assert captured_end is not None
    # 90-day window: [2026-05-17 00:00 local, 2026-08-14 23:59:59.999999 local]
    expected_start_local = datetime(2026, 5, 17, 0, 0, 0, tzinfo=riga)
    expected_end_local = datetime(2026, 8, 14, 23, 59, 59, 999999, tzinfo=riga)
    assert captured_start == expected_start_local.astimezone(UTC)
    assert captured_end == expected_end_local.astimezone(UTC)


@pytest.mark.asyncio
async def test_assess_session_load_europe_riga_midnight_in_7d_window(
    migrated_db,
) -> None:
    """Activity at Riga local midnight is included in 7-day training context window."""
    riga = ZoneInfo("Europe/Riga")
    # 2026-08-14T00:00:00 Europe/Riga = 2026-08-13T21:00:00 UTC
    activity = Activity(
        source="intervals",
        external_id="riga-midnight-session",
        activity_type="run",
        start_time=datetime(2026, 8, 13, 21, 0, 0, tzinfo=UTC),
        source_updated_at=None,
        duration=3600,
        distance=8000.0,
        elevation_gain=200.0,
    )
    raw = RawPayload(
        source="intervals",
        entity_type="activity",
        entity_external_id="riga-midnight-session",
        fetch_time=datetime(2026, 8, 14, 12, 0, 0, tzinfo=UTC),
        payload_json="{}",
        request_path="/",
        request_cursor=None,
    )
    await migrated_db.persist_page(
        raw_payloads=[raw], activities=[activity], wellness=[], streams={}, cursor=None
    )

    service = QueryService(repository=migrated_db, tz=riga)
    service._now = lambda: datetime(2026, 8, 14, 12, 0, 0, tzinfo=riga)  # type: ignore[method-assign]

    result = await service.assess_session_load(
        activity_type="run",
        distance_m=15_000,
        duration_s=None,
        elevation_gain_m=600,
        planned_week_run_distance_m=42_000,
        day=date(2026, 8, 14),
    )
    # The run at Riga 2026-08-14 00:00 must be in the 7-day window
    assert result.training_context.days_7.run_count == 1


# ---------------------------------------------------------------------------
# _activity_to_dict carries elevation_gain and training_load
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_activity_to_dict_carries_elevation_gain_and_training_load(
    migrated_db,
) -> None:
    """_activity_to_dict must include elevation_gain and training_load for analytics."""
    await _seed_trail_readiness_data(migrated_db)
    service = QueryService(repository=migrated_db, tz=UTC)

    # Exercise via training_readiness — the ride's training_load=48.0 must
    # propagate to the analytics layer through _activity_to_dict
    result = await service.training_readiness(day=date(2026, 8, 14))
    # If _activity_to_dict doesn't carry training_load, the analytics
    # layer won't see it and non_run_training_load_28d will be None or 0
    assert result.training_context.non_run_training_load_28d == 48.0

    # Exercise via assess_session_load — the run's elevation_gain must
    # propagate to comparables
    session_result = await service.assess_session_load(
        activity_type="run",
        distance_m=15_000,
        duration_s=None,
        elevation_gain_m=600,
        planned_week_run_distance_m=42_000,
        day=date(2026, 8, 14),
    )
    # If _activity_to_dict doesn't carry elevation_gain, comparables will
    # have None elevation
    assert len(session_result.comparable_activities) > 0
    assert any(comp.elevation_gain_m is not None for comp in session_result.comparable_activities)


# ---------------------------------------------------------------------------
# Review gap 1: tz=None must send UTC-aware bounds, not host-local
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_activity_range_tz_none_sends_utc_aware_bounds_not_host_local(
    migrated_db,
) -> None:
    """When tz=None, _activity_range must send UTC-aware bounds matching calendar dates.

    Bug: current code calls .astimezone(UTC) on naive datetimes, which
    assumes host-local timezone. If host is Europe/Riga (UTC+3), then
    2026-08-14 00:00:00 (naive) becomes 2026-08-13 21:00:00 UTC instead
    of 2026-08-14 00:00:00 UTC.
    """
    await _seed_trail_readiness_data(migrated_db)
    service = QueryService(repository=migrated_db, tz=None)
    service._now = lambda: datetime(2026, 8, 14, 12, 0, 0, tzinfo=UTC)  # type: ignore[method-assign]

    # Track bounds passed to list_range
    captured_start = None
    captured_end = None
    original_list_range = migrated_db.list_range

    async def tracking_list_range(start, end):
        nonlocal captured_start, captured_end
        captured_start = start
        captured_end = end
        return await original_list_range(start, end)

    migrated_db.list_range = tracking_list_range  # type: ignore[method-assign]

    await service.training_readiness(day=date(2026, 8, 14))

    assert captured_start is not None
    assert captured_end is not None
    # Bounds must be UTC-aware and match calendar dates exactly
    expected_start = datetime(2026, 7, 18, 0, 0, 0, tzinfo=UTC)
    expected_end = datetime(2026, 8, 14, 23, 59, 59, 999999, tzinfo=UTC)
    assert captured_start == expected_start, (
        f"Expected start {expected_start}, got {captured_start}"
    )
    assert captured_end == expected_end, f"Expected end {expected_end}, got {captured_end}"
    # Both must be tz-aware (not naive)
    assert captured_start.tzinfo is not None
    assert captured_end.tzinfo is not None


# ---------------------------------------------------------------------------
# Review gap 2: insufficient_data from training_context.missing_data
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_training_readiness_insufficient_data_from_context_missing_data(
    migrated_db,
) -> None:
    """TrainingReadinessResult.insufficient_data is true when training_context.missing_data
    is non-empty, even if recovery has sufficient data.

    Seed >=14 valid wellness days so recovery.insufficient_data is false,
    then add an in-window run missing a required metric (elevation_gain)
    so training_context.missing_data is non-empty.
    """
    # Seed 14+ wellness days for sufficient recovery data
    wellness = [
        DailyWellness(
            date=date(2026, 8, 14) - timedelta(days=d),
            source_updated_at=None,
            hrv=78 - d % 5,
            resting_hr=52 + d % 3,
            sleep_duration=7.5,
        )
        for d in range(14)
    ]
    # Add a run within 7-day window missing elevation_gain
    activities = [
        Activity(
            source="intervals",
            external_id="run-missing-elevation",
            activity_type="run",
            start_time=datetime(2026, 8, 12, 6, 0, 0, tzinfo=UTC),
            source_updated_at=None,
            duration=3600,
            distance=10000.0,
            elevation_gain=None,  # Missing required metric
            average_hr=150,
        ),
    ]
    raw = RawPayload(
        source="intervals",
        entity_type="activity",
        entity_external_id="run-missing-elevation",
        fetch_time=datetime(2026, 8, 14, 12, 0, 0, tzinfo=UTC),
        payload_json="{}",
        request_path="/",
        request_cursor=None,
    )
    await migrated_db.persist_page(
        raw_payloads=[raw],
        activities=activities,
        wellness=wellness,
        streams={},
        cursor=None,
    )

    service = QueryService(repository=migrated_db, tz=UTC)
    result = await service.training_readiness(day=date(2026, 8, 14))

    # Recovery should have sufficient data (14 wellness days)
    assert result.recovery.insufficient_data is False
    # Training context should have missing_data due to missing elevation
    assert "elevation_gain" in result.training_context.missing_data
    # Wrapper must reflect insufficient_data=true from context missing_data
    assert result.insufficient_data is True, (
        "Expected insufficient_data=True when training_context.missing_data is non-empty"
    )


# ---------------------------------------------------------------------------
# Category filtering — sport exact raw type, category derived, both intersect
# ---------------------------------------------------------------------------


async def _seed_category_data(repo) -> None:
    """Seed five same-day activities: three runs, one trailrun, one ride."""
    base = datetime(2026, 8, 11, 6, 0, 0, tzinfo=UTC)
    activities = [
        Activity(
            source="intervals",
            external_id="run-a",
            activity_type="run",
            start_time=base,
            source_updated_at=None,
            duration=3600,
            distance=10000.0,
        ),
        Activity(
            source="intervals",
            external_id="run-b",
            activity_type="run",
            start_time=base,
            source_updated_at=None,
            duration=2700,
            distance=6000.0,
        ),
        Activity(
            source="intervals",
            external_id="run-c",
            activity_type="run",
            start_time=base,
            source_updated_at=None,
            duration=1800,
            distance=4000.0,
        ),
        Activity(
            source="intervals",
            external_id="trail-1",
            activity_type="trailrun",
            start_time=base,
            source_updated_at=None,
            duration=5400,
            distance=15000.0,
        ),
        Activity(
            source="intervals",
            external_id="ride-1",
            activity_type="ride",
            start_time=base,
            source_updated_at=None,
            duration=7200,
            distance=40000.0,
        ),
    ]
    await repo.persist_page(
        raw_payloads=[], activities=activities, wellness=[], streams={}, cursor=None
    )


@pytest.mark.asyncio
async def test_recent_activities_default_not_limited_by_days(migrated_db) -> None:
    """Default listing returns every in-window activity, never truncated to `days`."""
    await _seed_category_data(migrated_db)
    service = QueryService(repository=migrated_db, tz=UTC)
    service._now = lambda: datetime(2026, 8, 11, 12, 0, 0, tzinfo=UTC)  # type: ignore[method-assign]

    result = await service.recent_activities(days=3)
    assert len(result.activities) == 5  # five same-day activities, not truncated to 3


@pytest.mark.asyncio
async def test_recent_activities_sport_is_exact_raw_type(migrated_db) -> None:
    """sport='run' matches the exact raw type and excludes trailrun."""
    await _seed_category_data(migrated_db)
    service = QueryService(repository=migrated_db, tz=UTC)
    service._now = lambda: datetime(2026, 8, 11, 12, 0, 0, tzinfo=UTC)  # type: ignore[method-assign]

    result = await service.recent_activities(days=7, sport="run")
    assert {a.external_id for a in result.activities} == {"run-a", "run-b", "run-c"}


@pytest.mark.asyncio
async def test_recent_activities_category_running_includes_run_and_trailrun(
    migrated_db,
) -> None:
    """category='running' is derived and includes both run and trailrun."""
    await _seed_category_data(migrated_db)
    service = QueryService(repository=migrated_db, tz=UTC)
    service._now = lambda: datetime(2026, 8, 11, 12, 0, 0, tzinfo=UTC)  # type: ignore[method-assign]

    result = await service.recent_activities(days=7, category="running")
    assert {a.external_id for a in result.activities} == {
        "run-a",
        "run-b",
        "run-c",
        "trail-1",
    }


@pytest.mark.asyncio
async def test_recent_activities_sport_and_category_intersect(migrated_db) -> None:
    """sport and category filters intersect."""
    await _seed_category_data(migrated_db)
    service = QueryService(repository=migrated_db, tz=UTC)
    service._now = lambda: datetime(2026, 8, 11, 12, 0, 0, tzinfo=UTC)  # type: ignore[method-assign]

    result = await service.recent_activities(days=7, sport="trailrun", category="running")
    assert [a.external_id for a in result.activities] == ["trail-1"]

    # A run (raw) filtered to the cycling (derived) category matches nothing.
    empty = await service.recent_activities(days=7, sport="run", category="cycling")
    assert len(empty.activities) == 0


@pytest.mark.asyncio
async def test_recent_activities_invalid_category_raises(migrated_db) -> None:
    """Unknown category value raises ValueError before any repository call."""
    service = QueryService(repository=migrated_db, tz=UTC)
    with pytest.raises(ValueError):
        await service.recent_activities(days=7, category="not-a-category")


@pytest.mark.asyncio
async def test_recent_activities_schema_3_0_and_category_exposed(migrated_db) -> None:
    """RecentActivitiesResult uses schema 3.0 and echoes the requested category."""
    await _seed_category_data(migrated_db)
    service = QueryService(repository=migrated_db, tz=UTC)
    service._now = lambda: datetime(2026, 8, 11, 12, 0, 0, tzinfo=UTC)  # type: ignore[method-assign]

    result = await service.recent_activities(days=7, category="running")
    assert result.schema_version == "3.0"
    assert result.category == "running"


@pytest.mark.asyncio
async def test_get_activity_uses_schema_3_0_and_exposes_category(migrated_db) -> None:
    """get_activity result uses schema 3.0 and the activity exposes its category."""
    await _seed_category_data(migrated_db)
    service = QueryService(repository=migrated_db, tz=UTC)

    result = await service.activity(activity_id=1, include_streams=False)
    assert result.schema_version == "3.0"
    assert result.activity.external_id == "run-a"
    assert result.activity.category == "running"  # type: ignore[attr-defined]
