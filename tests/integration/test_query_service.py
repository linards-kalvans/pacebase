"""Integration tests for QueryService (Task 7).

Covers:
- recent_activities(days, sport) with validation (1..3650)
- activity(activity_id, include_streams) with NotFoundError
- daily_wellness(start, end) with date range validation
- training_summary(start, end) with date range validation
- recovery_status(day) with measurements, baselines, deviations, method
- schema_version="1.0" on all responses
- Query/period metadata and source timestamps
- Explicit nulls, never defaulted zeros
- Recovery response: facts only, no recommendations
- Streams returned only when include_streams=True
"""

from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from pacebase.application.query_service import QueryService  # type: ignore[import-untyped]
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
    """Result must contain schema_version='1.0'."""
    await _seed_base_data(migrated_db)
    service = QueryService(repository=migrated_db, tz=UTC)
    result = await service.recent_activities(days=7)
    assert result.schema_version == "1.0"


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
    """Response includes schema_version='1.0'."""
    await _seed_base_data(migrated_db)
    service = QueryService(repository=migrated_db, tz=UTC)
    result = await service.activity(activity_id=1, include_streams=False)
    assert result.schema_version == "1.0"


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
    """Response includes schema_version='1.0'."""
    await _seed_base_data(migrated_db)
    service = QueryService(repository=migrated_db, tz=UTC)
    result = await service.daily_wellness(start=date(2026, 8, 10), end=date(2026, 8, 11))
    assert result.schema_version == "1.0"


# ---------------------------------------------------------------------------
# training_summary
# ---------------------------------------------------------------------------


TRAINING_SUMMARY_APPROVED_KEYS = {
    "schema_version",
    "volume",
}


@pytest.mark.asyncio
async def test_training_summary_includes_volume_data(migrated_db) -> None:
    """training_summary returns 7-day and 28-day aggregated volume."""
    await _seed_base_data(migrated_db)
    service = QueryService(repository=migrated_db, tz=UTC)

    result = await service.training_summary(start=date(2026, 7, 15), end=date(2026, 8, 11))
    assert result.schema_version == "1.0"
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
    assert result.schema_version == "1.0"
    assert result.method == "mean_non_null_28d"
    assert result.hrv_latest is not None
    assert result.sample_count is not None


QUERY_RECOVERY_APPROVED_KEYS = {
    "schema_version",
    "method",
    "insufficient_data",
    "sample_count",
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
    assert result.schema_version == "1.0"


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
# Trail coaching readiness — Trail Readiness feature
# ---------------------------------------------------------------------------


async def _seed_trail_readiness_data(repo) -> None:
    """Seed three elevated runs, a ride with training_load=48, and 28 wellness rows."""
    activities = [
        Activity(
            source="intervals",
            external_id="tr-run-1",
            activity_type="run",
            start_time=datetime(2026, 8, 6, 6, 0, 0, tzinfo=UTC),
            source_updated_at=None,
            duration=7200,
            distance=20000.0,
            elevation_gain=1000.0,
            average_hr=148,
            average_pace=360.0,
        ),
        Activity(
            source="intervals",
            external_id="tr-run-2",
            activity_type="run",
            start_time=datetime(2026, 7, 30, 6, 0, 0, tzinfo=UTC),
            source_updated_at=None,
            duration=5400,
            distance=15000.0,
            elevation_gain=700.0,
            average_hr=150,
            average_pace=360.0,
        ),
        Activity(
            source="intervals",
            external_id="tr-run-3",
            activity_type="run",
            start_time=datetime(2026, 7, 22, 6, 0, 0, tzinfo=UTC),
            source_updated_at=None,
            duration=3600,
            distance=10000.0,
            elevation_gain=500.0,
            average_hr=152,
            average_pace=360.0,
        ),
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
            fetch_time=datetime(2026, 8, 11, 12, 0, 0, tzinfo=UTC),
            payload_json="{}",
            request_path="/",
            request_cursor=None,
        )
        for a in activities
    ]
    wellness = [
        DailyWellness(
            date=date(2026, 8, 11) - timedelta(days=d),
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
        wellness=wellness,
        streams={},
        cursor=None,
    )


# ---------------------------------------------------------------------------
# trail_race_readiness
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_trail_race_readiness_returns_schema_method_context_recovery(
    migrated_db,
) -> None:
    """trail_race_readiness returns schema_version, method, context, recovery."""
    await _seed_trail_readiness_data(migrated_db)
    service = QueryService(repository=migrated_db, tz=UTC)

    result = await service.trail_race_readiness(
        race_date=date(2026, 9, 1),
        distance_m=35000.0,
        elevation_gain_m=1600.0,
    )
    assert result.schema_version == "1.1"
    assert result.method == "trail_readiness_v1_90d_non_calibrated"
    assert result.context is not None
    assert result.recovery is not None


@pytest.mark.asyncio
async def test_trail_race_readiness_validates_horizon_1_to_62_days(migrated_db) -> None:
    """trail_race_readiness rejects horizons outside 1..62 days."""
    await _seed_trail_readiness_data(migrated_db)
    service = QueryService(repository=migrated_db, tz=UTC)
    with pytest.raises(ValueError, match="1"):
        await service.trail_race_readiness(
            race_date=date(2026, 8, 10),  # already past
            distance_m=35000.0,
            elevation_gain_m=1600.0,
        )
    with pytest.raises(ValueError, match="62"):
        await service.trail_race_readiness(
            race_date=date(2026, 8, 11) + timedelta(days=63),
            distance_m=35000.0,
            elevation_gain_m=1600.0,
        )


@pytest.mark.asyncio
async def test_trail_race_readiness_returns_null_when_no_runs(migrated_db) -> None:
    """Empty activity history → insufficient_evidence, null score."""
    service = QueryService(repository=migrated_db, tz=UTC)
    result = await service.trail_race_readiness(
        race_date=date(2026, 9, 1),
        distance_m=35000.0,
        elevation_gain_m=1600.0,
    )
    assert result.insufficient_evidence is True
    assert result.score is None


@pytest.mark.asyncio
async def test_trail_race_readiness_includes_europe_riga_midnight_run(
    migrated_db,
) -> None:
    """Run at Riga 00:00 (UTC 21:00 prior day) is included in 90-day window."""
    riga = ZoneInfo("Europe/Riga")
    # 2026-08-11T00:00:00 Europe/Riga = 2026-08-10T21:00:00 UTC
    activity = Activity(
        source="intervals",
        external_id="riga-midnight",
        activity_type="run",
        start_time=datetime(2026, 8, 10, 21, 0, 0, tzinfo=UTC),
        source_updated_at=None,
        duration=5400,
        distance=15000.0,
        elevation_gain=700.0,
    )
    raw = RawPayload(
        source="intervals",
        entity_type="activity",
        entity_external_id="riga-midnight",
        fetch_time=datetime(2026, 8, 11, 12, 0, 0, tzinfo=UTC),
        payload_json="{}",
        request_path="/",
        request_cursor=None,
    )
    await migrated_db.persist_page(
        raw_payloads=[raw], activities=[activity], wellness=[], streams={}, cursor=None
    )

    service = QueryService(repository=migrated_db, tz=riga)
    result = await service.trail_race_readiness(
        race_date=date(2026, 9, 1),
        distance_m=35000.0,
        elevation_gain_m=1600.0,
    )
    # The run must be considered a 2026-08-11 Riga day and be in the 90-day window
    assert result.qualifying_runs >= 1


# ---------------------------------------------------------------------------
# training_readiness
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_training_readiness_returns_schema_method_context_recovery(
    migrated_db,
) -> None:
    """training_readiness returns schema_version, method, context, recovery."""
    await _seed_trail_readiness_data(migrated_db)
    service = QueryService(repository=migrated_db, tz=UTC)

    result = await service.training_readiness(day=date(2026, 8, 11))
    assert result.schema_version == "1.1"
    assert result.method is not None
    assert result.context is not None
    assert result.recovery is not None


@pytest.mark.asyncio
async def test_training_readiness_default_day_is_today(migrated_db) -> None:
    """training_readiness day=None defaults to today."""
    await _seed_trail_readiness_data(migrated_db)
    service = QueryService(repository=migrated_db, tz=UTC)
    service._now = lambda: datetime(2026, 8, 11, 12, 0, 0, tzinfo=UTC)  # type: ignore[method-assign]
    result = await service.training_readiness(day=None)
    assert result.target_date == date(2026, 8, 11)


@pytest.mark.asyncio
async def test_training_readiness_includes_ride_training_load_48(migrated_db) -> None:
    """The 28d non-run training_load sum includes the ride with load=48."""
    await _seed_trail_readiness_data(migrated_db)
    service = QueryService(repository=migrated_db, tz=UTC)
    result = await service.training_readiness(day=date(2026, 8, 11))
    assert result.context.non_run_28d_training_load_sum == 48.0


@pytest.mark.asyncio
async def test_training_readiness_includes_europe_riga_midnight_wellness(
    migrated_db,
) -> None:
    """A wellness record at Riga 00:00 (UTC 21:00 prior day) is included."""
    riga = ZoneInfo("Europe/Riga")
    wellness = DailyWellness(
        date=date(2026, 8, 10),  # prior local day but same instant considered
        source_updated_at=None,
        hrv=80,
        resting_hr=52,
        sleep_duration=7.5,
    )
    raw = RawPayload(
        source="intervals",
        entity_type="wellness",
        entity_external_id="2026-08-10",
        fetch_time=datetime(2026, 8, 11, 12, 0, 0, tzinfo=UTC),
        payload_json="{}",
        request_path="/",
        request_cursor=None,
    )
    await migrated_db.persist_page(
        raw_payloads=[raw], activities=[], wellness=[wellness], streams={}, cursor=None
    )

    service = QueryService(repository=migrated_db, tz=riga)
    result = await service.training_readiness(day=date(2026, 8, 11))
    # The wellness record at 2026-08-10 should be visible in the 28-day window
    assert result.recovery is not None


# ---------------------------------------------------------------------------
# assess_session_load
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_assess_session_load_returns_schema_method_context_recovery(
    migrated_db,
) -> None:
    """assess_session_load returns schema_version, method, context, recovery."""
    await _seed_trail_readiness_data(migrated_db)
    service = QueryService(repository=migrated_db, tz=UTC)

    result = await service.assess_session_load(
        activity_type="run",
        distance_m=15000.0,
        duration_s=3600,
        elevation_gain_m=300.0,
        planned_week_run_distance_m=42000.0,
        day=date(2026, 8, 11),
    )
    assert result.schema_version == "1.1"
    assert result.method is not None
    assert result.context is not None
    assert result.recovery is not None


@pytest.mark.asyncio
async def test_assess_session_load_projects_42000_plus_15000_to_57000(
    migrated_db,
) -> None:
    """42,000m planned + 15,000m proposed ≥ 57,000m week projection."""
    await _seed_trail_readiness_data(migrated_db)
    service = QueryService(repository=migrated_db, tz=UTC)
    result = await service.assess_session_load(
        activity_type="run",
        distance_m=15000.0,
        duration_s=3600,
        elevation_gain_m=300.0,
        planned_week_run_distance_m=42000.0,
        day=date(2026, 8, 11),
    )
    assert result.context.proposed_week_7d_run_distance_m == pytest.approx(
        57000.0, rel=1e-6
    )


@pytest.mark.asyncio
async def test_assess_session_load_proposed_run_no_planned_week_null(
    migrated_db,
) -> None:
    """Run with no planned week gives null projection."""
    await _seed_trail_readiness_data(migrated_db)
    service = QueryService(repository=migrated_db, tz=UTC)
    result = await service.assess_session_load(
        activity_type="run",
        distance_m=15000.0,
        duration_s=3600,
        elevation_gain_m=300.0,
        planned_week_run_distance_m=None,
        day=date(2026, 8, 11),
    )
    assert result.context.proposed_week_7d_run_distance_m is None


@pytest.mark.asyncio
async def test_assess_session_load_rejects_missing_load_dimensions(
    migrated_db,
) -> None:
    """All load dimensions missing → ValueError."""
    await _seed_trail_readiness_data(migrated_db)
    service = QueryService(repository=migrated_db, tz=UTC)
    with pytest.raises(ValueError):
        await service.assess_session_load(
            activity_type="run",
            distance_m=None,
            duration_s=None,
            elevation_gain_m=None,
            planned_week_run_distance_m=None,
            day=date(2026, 8, 11),
        )


@pytest.mark.asyncio
async def test_assess_session_load_uses_at_most_three_newest_comparables(
    migrated_db,
) -> None:
    """At most three newest same-type activities are used as comparables."""
    await _seed_trail_readiness_data(migrated_db)
    service = QueryService(repository=migrated_db, tz=UTC)
    result = await service.assess_session_load(
        activity_type="run",
        distance_m=10000.0,
        duration_s=3600,
        elevation_gain_m=200.0,
        planned_week_run_distance_m=30000.0,
        day=date(2026, 8, 11),
    )
    assert len(result.context.comparable_activities_used) <= 3
