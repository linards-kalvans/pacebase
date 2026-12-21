"""Integration coverage for dataset attempt metadata and quality reads.

Coaching v2 Phase 1, increment 2:
- per-dataset attempts persist requested bounds and outcome
- legacy rows remain unknown, reimport metadata stays non-scheduled
- coverage comes only from clean completed requests
- data quality keeps current operational metadata separate from as-of observations
- HRV provenance never mixes measurement types
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest

from pacebase.adapters.sqlite.repositories import SQLiteRepository  # type: ignore[import-untyped]
from pacebase.application.query_service import QueryService  # type: ignore[import-untyped]
from pacebase.application.sync_service import SyncService  # type: ignore[import-untyped]
from pacebase.application.sync_window import (  # type: ignore[import-untyped]
    DateWindowPlanner,
    SyncDateWindow,
)
from pacebase.cli import build_runtime  # type: ignore[import-untyped]
from pacebase.domain.entities import (  # type: ignore[import-untyped]
    Activity,
    DailyWellness,
    DatasetCoverage,
    RawPayload,
)
from pacebase.domain.errors import ConfigurationError  # type: ignore[import-untyped]
from pacebase.domain.types import Page  # type: ignore[import-untyped]
from tests.integration.conftest import FakeSourceAdapter

AS_OF = date(2026, 8, 11)


def _activity(
    external_id: str,
    *,
    start: datetime,
    distance: float | None = 10000.0,
) -> Activity:
    return Activity(
        source="intervals",
        external_id=external_id,
        activity_type="run",
        start_time=start,
        source_updated_at=None,
        duration=3600,
        distance=distance,
        training_load=50.0,
    )


def _wellness(
    day: date,
    *,
    hrv: int | None = None,
    hrv_type: str | None = None,
    resting_hr: int | None = 50,
) -> DailyWellness:
    return DailyWellness(
        date=day,
        source_updated_at=None,
        resting_hr=resting_hr,
        hrv=hrv,
        hrv_type=hrv_type,
        sleep_duration=7.5,
    )


async def _persist(repo: SQLiteRepository, **kwargs: Any) -> None:
    await repo.persist_page(
        raw_payloads=kwargs.get("raw_payloads", []),
        activities=kwargs.get("activities", []),
        wellness=kwargs.get("wellness", []),
        streams={},
        cursor=None,
    )


@pytest.mark.asyncio
async def test_build_runtime_honors_configured_bootstrap_oldest(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    """Real runtime wiring must apply PACEBASE_BOOTSTRAP_OLDEST.

    An injected planner in tests remains deterministic; production
    ``build_runtime`` must not silently ignore the configured bootstrap
    date by pre-injecting a planner.
    """
    monkeypatch.setenv("INTERVALS_API_KEY", "test-key")
    monkeypatch.setenv("PACEBASE_DATABASE_PATH", str(tmp_path / "runtime.db"))
    monkeypatch.setenv("PACEBASE_BOOTSTRAP_OLDEST", "2020-01-01")
    monkeypatch.setenv("PACEBASE_TIMEZONE", "UTC")

    runtime = await build_runtime()
    try:
        window = await runtime.sync_service._plan_window()
    finally:
        await runtime.aclose()

    assert window.oldest == date(2020, 1, 1)
    assert window.newest == datetime.now(tz=UTC).date()


@pytest.mark.asyncio
async def test_build_runtime_wires_configured_generic_hrv_type(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    """Real runtime wiring must flow PACEBASE_GENERIC_HRV_TYPE into sync."""
    monkeypatch.setenv("INTERVALS_API_KEY", "test-key")
    monkeypatch.setenv("PACEBASE_DATABASE_PATH", str(tmp_path / "runtime.db"))
    monkeypatch.setenv("PACEBASE_TIMEZONE", "UTC")
    monkeypatch.setenv("PACEBASE_GENERIC_HRV_TYPE", "rmssd")

    runtime = await build_runtime()
    try:
        assert runtime.settings.generic_hrv_type == "rmssd"
        assert runtime.sync_service._generic_hrv_type == "rmssd"
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
async def test_clean_sync_records_bounds_and_derives_coverage(
    migrated_db: SQLiteRepository,
    fake_source: FakeSourceAdapter,
) -> None:
    planner = DateWindowPlanner(today=AS_OF)
    planned = planner.plan_bootstrap()
    service = SyncService(
        source=fake_source,
        repository=migrated_db,
        window_planner=planner,
    )
    fake_source.activities_pages = [Page(items=[], next_cursor=None)]
    fake_source.wellness_pages = [Page(items=[], next_cursor=None)]

    outcome = await service.sync()

    assert outcome.exit_code == 0
    for dataset in ("activities", "wellness"):
        attempt = await migrated_db.latest_dataset_attempt(dataset)
        assert attempt is not None
        assert attempt.request_kind == "scheduled"
        assert attempt.requested_start == planned.oldest
        assert attempt.requested_end == planned.newest
        assert attempt.outcome == "clean"
        assert attempt.completed_at is not None
        coverage = await migrated_db.list_clean_coverage(dataset)
        assert coverage == [
            DatasetCoverage(
                dataset=dataset,
                start=planned.oldest,
                end=planned.newest,
            )
        ]


@pytest.mark.asyncio
async def test_empty_success_is_clean_and_distinct_from_failure(
    migrated_db: SQLiteRepository,
    fake_source: FakeSourceAdapter,
) -> None:
    # A second scheduled sync uses the terminal completion watermark, so
    # anchor the planner to the real athlete-local today for this test.
    today = datetime.now(tz=UTC).date()
    service = SyncService(
        source=fake_source,
        repository=migrated_db,
        window_planner=DateWindowPlanner(today=today),
    )
    fake_source.activities_pages = [Page(items=[], next_cursor=None)]
    fake_source.wellness_pages = [Page(items=[], next_cursor=None)]
    assert (await service.sync()).exit_code == 0

    fake_source.failure_mode = "transport"
    failed = await service.sync()

    assert failed.exit_code == 1
    latest_activities = await migrated_db.latest_dataset_attempt("activities")
    latest_wellness = await migrated_db.latest_dataset_attempt("wellness")
    assert latest_activities is not None
    assert latest_activities.outcome == "failed"
    # The later run failed before wellness started: no fabricated attempt.
    assert latest_wellness is not None
    assert latest_wellness.outcome == "clean"

    quality = await QueryService(repository=migrated_db, tz=UTC).data_quality(as_of=today)
    assert quality.operational["activities"].status == "failed"
    # A clean fetch that completed today cannot prove today was fully observed,
    # so coverage stops at yesterday and freshness reports the one-day gap. The
    # empty successful run is still "clean", never "failed".
    assert quality.observations["activities"].freshness == "delayed"
    assert "coverage_does_not_reach_as_of" in quality.observations["activities"].warnings


@pytest.mark.asyncio
async def test_partial_attempt_does_not_contribute_coverage(
    migrated_db: SQLiteRepository,
    fake_source: FakeSourceAdapter,
) -> None:
    service = SyncService(
        source=fake_source,
        repository=migrated_db,
        window_planner=DateWindowPlanner(today=AS_OF),
    )
    fake_source.activities_pages = [
        Page(
            items=[
                {
                    "id": "ok",
                    "type": "Run",
                    "start_date_local": "2026-08-11T06:00:00",
                    "elapsed_time": 3600,
                    "distance": 10000,
                },
                {"id": "bad", "type": "Run"},
            ],
            next_cursor=None,
        )
    ]
    fake_source.wellness_pages = [Page(items=[], next_cursor=None)]

    outcome = await service.sync()

    assert outcome.exit_code == 2
    attempt = await migrated_db.latest_dataset_attempt("activities")
    assert attempt is not None
    assert attempt.outcome == "partial"
    assert await migrated_db.list_clean_coverage("activities") == []
    wellness_attempt = await migrated_db.latest_dataset_attempt("wellness")
    assert wellness_attempt is not None
    assert wellness_attempt.outcome == "clean"

    quality = await QueryService(repository=migrated_db, tz=UTC).data_quality(as_of=AS_OF)
    assert quality.observations["activities"].freshness == "unknown"
    assert "no_clean_coverage" in quality.observations["activities"].warnings


@pytest.mark.asyncio
async def test_coverage_merges_overlapping_and_adjacent_clean_windows(
    migrated_db: SQLiteRepository,
) -> None:
    first = await migrated_db.start_dataset_attempt(
        dataset="activities",
        request_kind="scheduled",
        requested_start=date(2026, 8, 1),
        requested_end=date(2026, 8, 5),
    )
    await migrated_db.finish_dataset_attempt(first.id or 0, "clean")
    adjacent = await migrated_db.start_dataset_attempt(
        dataset="activities",
        request_kind="scheduled",
        requested_start=date(2026, 8, 6),
        requested_end=date(2026, 8, 10),
    )
    await migrated_db.finish_dataset_attempt(adjacent.id or 0, "clean")
    overlapping = await migrated_db.start_dataset_attempt(
        dataset="activities",
        request_kind="reimport",
        requested_start=date(2026, 8, 8),
        requested_end=date(2026, 8, 12),
    )
    await migrated_db.finish_dataset_attempt(overlapping.id or 0, "clean")
    failed = await migrated_db.start_dataset_attempt(
        dataset="activities",
        request_kind="scheduled",
        requested_start=date(2026, 8, 20),
        requested_end=date(2026, 8, 25),
    )
    await migrated_db.finish_dataset_attempt(failed.id or 0, "failed")

    coverage = await migrated_db.list_clean_coverage("activities")

    assert [(c.start, c.end) for c in coverage] == [
        (date(2026, 8, 1), date(2026, 8, 12)),
    ]


@pytest.mark.asyncio
async def test_clean_coverage_excludes_completion_day_but_keeps_history(
    migrated_db: SQLiteRepository,
) -> None:
    """Only fully elapsed days are proven covered by a clean attempt.

    A same-day clean fetch leaves the completion day partially observed, while a
    historical request that finished later stays fully covered.
    """
    today = datetime.now(tz=UTC).date()
    current = await migrated_db.start_dataset_attempt(
        dataset="activities",
        request_kind="scheduled",
        requested_start=today - timedelta(days=3),
        requested_end=today,
    )
    await migrated_db.finish_dataset_attempt(current.id or 0, "clean")
    historical = await migrated_db.start_dataset_attempt(
        dataset="activities",
        request_kind="scheduled",
        requested_start=today - timedelta(days=10),
        requested_end=today - timedelta(days=5),
    )
    await migrated_db.finish_dataset_attempt(historical.id or 0, "clean")

    coverage = await migrated_db.list_clean_coverage("activities", timezone=UTC)

    assert [(item.start, item.end) for item in coverage] == [
        (today - timedelta(days=10), today - timedelta(days=5)),
        (today - timedelta(days=3), today - timedelta(days=1)),
    ]


@pytest.mark.asyncio
async def test_clean_coverage_never_extends_past_completion(
    migrated_db: SQLiteRepository,
) -> None:
    """A future requested end is capped at the day before completion."""
    today = datetime.now(tz=UTC).date()
    attempt = await migrated_db.start_dataset_attempt(
        dataset="activities",
        request_kind="scheduled",
        requested_start=today - timedelta(days=2),
        requested_end=today + timedelta(days=5),
    )
    await migrated_db.finish_dataset_attempt(attempt.id or 0, "clean")

    coverage = await migrated_db.list_clean_coverage("activities", timezone=UTC)

    assert [(item.start, item.end) for item in coverage] == [
        (today - timedelta(days=2), today - timedelta(days=1))
    ]


@pytest.mark.asyncio
async def test_interrupted_attempt_is_visible_and_grants_no_coverage(
    migrated_db: SQLiteRepository,
) -> None:
    await migrated_db.start_dataset_attempt(
        dataset="wellness",
        request_kind="scheduled",
        requested_start=date(2026, 8, 1),
        requested_end=AS_OF,
    )

    quality = await QueryService(repository=migrated_db, tz=UTC).data_quality(as_of=AS_OF)

    assert quality.operational["wellness"].status == "interrupted"
    assert quality.operational["wellness"].last_attempt is not None
    assert quality.operational["wellness"].last_attempt.outcome is None
    assert quality.operational["wellness"].coverage == []
    assert "latest_attempt_interrupted" in quality.observations["wellness"].warnings


@pytest.mark.asyncio
async def test_legacy_rows_have_unknown_metadata_but_real_observations(
    migrated_db: SQLiteRepository,
) -> None:
    await _persist(
        migrated_db,
        activities=[_activity("today", start=datetime(2026, 8, 11, 6, 0, tzinfo=UTC))],
        wellness=[_wellness(AS_OF, hrv=70)],
    )

    quality = await QueryService(repository=migrated_db, tz=UTC).data_quality(as_of=AS_OF)

    assert quality.operational["activities"].status == "unknown"
    assert quality.operational["wellness"].status == "unknown"
    assert quality.observations["activities"].freshness == "unknown"
    assert quality.observations["activities"].last_observed_date == AS_OF
    assert quality.observations["wellness"].freshness == "fresh"
    assert "dataset_metadata_unknown" in quality.observations["activities"].warnings
    assert "dataset_metadata_unknown" in quality.observations["wellness"].warnings
    assert quality.observations["wellness"].covered_days is None
    assert quality.observations["wellness"].observed_days_within_coverage is None
    assert quality.observations["wellness"].gap_days is None


@pytest.mark.asyncio
async def test_data_quality_does_not_claim_freshness_before_known_coverage(
    migrated_db: SQLiteRepository,
) -> None:
    attempt = await migrated_db.start_dataset_attempt(
        dataset="activities",
        request_kind="scheduled",
        requested_start=date(2026, 8, 1),
        requested_end=date(2026, 8, 5),
    )
    await migrated_db.finish_dataset_attempt(attempt.id or 0, "clean")

    quality = await QueryService(repository=migrated_db, tz=UTC).data_quality(
        as_of=date(2026, 7, 1)
    )

    observations = quality.observations["activities"]
    assert observations.freshness == "unknown"
    assert "coverage_starts_after_as_of" in observations.warnings
    # Current operational metadata is still shown separately.
    assert quality.operational["activities"].status == "clean"


@pytest.mark.asyncio
async def test_wellness_gap_counts_use_clean_coverage_minus_observed_days(
    migrated_db: SQLiteRepository,
) -> None:
    attempt = await migrated_db.start_dataset_attempt(
        dataset="wellness",
        request_kind="scheduled",
        requested_start=date(2026, 8, 1),
        requested_end=date(2026, 8, 5),
    )
    await migrated_db.finish_dataset_attempt(attempt.id or 0, "clean")
    await _persist(
        migrated_db,
        wellness=[
            _wellness(date(2026, 8, 1), hrv=70),
            _wellness(date(2026, 8, 2), hrv=71),
            _wellness(date(2026, 8, 4), hrv=72),
            # Outside clean coverage: must not reduce the gap count.
            _wellness(date(2026, 7, 30), hrv=69),
        ],
    )

    quality = await QueryService(repository=migrated_db, tz=UTC).data_quality(as_of=AS_OF)

    wellness = quality.observations["wellness"]
    assert wellness.covered_days == 5
    assert wellness.observed_days_within_coverage == 3
    assert wellness.gap_days == 2


@pytest.mark.asyncio
async def test_wellness_gap_counts_clip_clean_coverage_to_as_of(
    migrated_db: SQLiteRepository,
) -> None:
    attempt = await migrated_db.start_dataset_attempt(
        dataset="wellness",
        request_kind="scheduled",
        requested_start=date(2026, 8, 1),
        requested_end=date(2026, 8, 10),
    )
    await migrated_db.finish_dataset_attempt(attempt.id or 0, "clean")
    await _persist(
        migrated_db,
        wellness=[
            _wellness(date(2026, 8, 1), hrv=70),
            _wellness(date(2026, 8, 3), hrv=71),
        ],
    )

    quality = await QueryService(repository=migrated_db, tz=UTC).data_quality(
        as_of=date(2026, 8, 5)
    )

    wellness = quality.observations["wellness"]
    assert wellness.covered_days == 5
    assert wellness.observed_days_within_coverage == 2
    assert wellness.gap_days == 3


@pytest.mark.asyncio
async def test_data_quality_as_of_excludes_future_observations(
    migrated_db: SQLiteRepository,
) -> None:
    await _persist(
        migrated_db,
        activities=[
            _activity("past", start=datetime(2026, 8, 11, 6, 0, tzinfo=UTC)),
            _activity("future", start=datetime(2026, 8, 20, 6, 0, tzinfo=UTC)),
        ],
        wellness=[
            _wellness(date(2026, 8, 11), hrv=70),
            _wellness(date(2026, 8, 20), hrv=99),
        ],
    )

    quality = await QueryService(repository=migrated_db, tz=UTC).data_quality(as_of=AS_OF)

    assert quality.observations["wellness"].last_observed_date == AS_OF
    assert quality.observations["activities"].last_observed_date == AS_OF
    assert quality.observations["wellness"].observed_record_count == 1
    assert quality.observations["activities"].observed_record_count == 1


@pytest.mark.asyncio
async def test_reimport_metadata_is_separate_from_scheduled_state(
    migrated_db: SQLiteRepository,
    fake_source: FakeSourceAdapter,
) -> None:
    planner = DateWindowPlanner(today=AS_OF)
    service = SyncService(
        source=fake_source,
        repository=migrated_db,
        window_planner=planner,
    )
    fake_source.activities_pages = [Page(items=[], next_cursor="scheduled")]
    fake_source.wellness_pages = [Page(items=[], next_cursor=None)]
    assert (await service.sync()).exit_code == 0
    scheduled_clean = await migrated_db.latest_clean_dataset_attempt(
        "activities", request_kind="scheduled"
    )
    scheduled_cursor = await migrated_db.cursor_value("activities")
    scheduled_watermark = await migrated_db.latest_terminal_completed_at()

    fake_source.activities_pages = [Page(items=[], next_cursor="reimport")]
    fake_source.wellness_pages = [Page(items=[], next_cursor="reimport")]
    reimport = await service.reimport(
        start=date(2026, 8, 10),
        end=date(2026, 8, 11),
    )

    assert reimport.exit_code == 0
    latest = await migrated_db.latest_dataset_attempt("activities")
    assert latest is not None
    assert latest.request_kind == "reimport"
    assert latest.outcome == "clean"
    assert latest.requested_start == date(2026, 8, 10)
    assert latest.requested_end == date(2026, 8, 11)
    assert (
        await migrated_db.latest_clean_dataset_attempt("activities", request_kind="scheduled")
        == scheduled_clean
    )
    quality = await QueryService(repository=migrated_db, tz=UTC).data_quality(as_of=AS_OF)
    operational = quality.operational["activities"]
    assert operational.last_attempt is not None
    assert operational.last_attempt.request_kind == "reimport"
    assert operational.last_scheduled_attempt == scheduled_clean
    assert await migrated_db.cursor_value("activities") == scheduled_cursor
    assert await migrated_db.latest_terminal_completed_at() == scheduled_watermark
    # No sync run was created by reimport.
    assert scheduled_watermark is not None


@pytest.mark.asyncio
async def test_reimport_rejects_future_end_before_network(
    migrated_db: SQLiteRepository,
    fake_source: FakeSourceAdapter,
) -> None:
    service = SyncService(
        source=fake_source,
        repository=migrated_db,
        window_planner=DateWindowPlanner(today=date(2026, 8, 10)),
    )
    fake_source.activities_pages = [
        Page(
            items=[
                {
                    "id": "future",
                    "type": "Run",
                    "start_date_local": "2026-08-11T06:00:00",
                    "elapsed_time": 3600,
                    "distance": 10000,
                }
            ],
            next_cursor=None,
        )
    ]
    fake_source.wellness_pages = [Page(items=[], next_cursor=None)]

    with pytest.raises(ConfigurationError, match="athlete-local today"):
        await service.reimport(start=date(2026, 8, 10), end=date(2026, 8, 11))

    assert await migrated_db.activity_count() == 0
    assert await migrated_db.wellness_count() == 0
    assert await migrated_db.latest_dataset_attempt("activities") is None
    assert await migrated_db.latest_dataset_attempt("wellness") is None


@pytest.mark.asyncio
async def test_failed_attempt_persists_only_fixed_reason_code(
    migrated_db: SQLiteRepository,
    fake_source: FakeSourceAdapter,
) -> None:
    secret_text = "raw provider failure detail"
    fake_source.failure_mode = "transport"
    fake_source.failure_message = secret_text
    service = SyncService(
        source=fake_source,
        repository=migrated_db,
        window_planner=DateWindowPlanner(today=AS_OF),
    )

    outcome = await service.sync()

    assert outcome.exit_code == 1
    attempt = await migrated_db.latest_dataset_attempt("activities")
    assert attempt is not None
    assert attempt.outcome == "failed"
    assert attempt.error_reason == "provider_transport"
    assert secret_text not in (attempt.error_reason or "")

    quality = await QueryService(repository=migrated_db, tz=UTC).data_quality(as_of=AS_OF)
    serialized_attempt = quality.operational["activities"].last_attempt
    assert serialized_attempt is not None
    assert serialized_attempt.error_reason == "provider_transport"


@pytest.mark.asyncio
async def test_hrv_provenance_round_trips_through_sqlite(
    migrated_db: SQLiteRepository,
) -> None:
    await _persist(
        migrated_db,
        wellness=[
            _wellness(AS_OF - timedelta(days=1), hrv=60, hrv_type="sdnn"),
            _wellness(AS_OF, hrv=70, hrv_type=None),
        ],
    )

    latest = await migrated_db.get_wellness(AS_OF)
    previous = await migrated_db.get_wellness(AS_OF - timedelta(days=1))

    assert latest is not None
    assert previous is not None
    assert latest.hrv_type is None
    assert previous.hrv_type == "sdnn"


@pytest.mark.asyncio
async def test_recovery_quality_does_not_mix_hrv_types(
    migrated_db: SQLiteRepository,
) -> None:
    wellness: list[DailyWellness] = []
    for offset in range(20):
        if offset == 0:
            wellness.append(_wellness(AS_OF, hrv=80, hrv_type=None))
        else:
            wellness.append(_wellness(AS_OF - timedelta(days=offset), hrv=60, hrv_type="sdnn"))
    await _persist(migrated_db, wellness=wellness)

    result = await QueryService(repository=migrated_db, tz=UTC).recovery_quality(day=AS_OF)

    assert result.hrv.value == 80
    assert result.hrv.type_known is False
    assert result.hrv.baseline.sample_count == 0
    assert result.hrv.deviation is None
    assert result.hrv.reasons == ["hrv_type_unknown"]


@pytest.mark.asyncio
async def test_repository_raw_payloads_remain_append_only(
    migrated_db: SQLiteRepository,
) -> None:
    """Dataset metadata writes must not replace immutable raw payloads."""
    raw = RawPayload(
        source="intervals",
        entity_type="activity",
        entity_external_id="a1",
        fetch_time=datetime(2026, 8, 11, 12, 0, tzinfo=UTC),
        payload_json="{}",
        request_path="/activities",
        request_cursor=None,
    )
    await _persist(migrated_db, raw_payloads=[raw])
    attempt = await migrated_db.start_dataset_attempt(
        dataset="activities",
        request_kind="scheduled",
        requested_start=AS_OF,
        requested_end=AS_OF,
    )
    await migrated_db.finish_dataset_attempt(attempt.id or 0, "clean")

    assert await migrated_db.raw_payload_count("activity", "a1") == 1


def test_fully_observed_day_end_excludes_in_day_completion() -> None:
    """A fetch completed during a past day cannot prove that whole day.

    The rule is date-relative, not wall-clock-relative, so a historical
    assessment day whose only sync finished earlier that day is still partial
    while a later sync fully covers it.
    """
    from pacebase.adapters.sqlite.repositories import _fully_observed_day_end

    assert _fully_observed_day_end(
        date(2026, 1, 5), datetime(2026, 1, 5, 8, 0, tzinfo=UTC), UTC
    ) == date(2026, 1, 4)
    assert _fully_observed_day_end(
        date(2026, 1, 5), datetime(2026, 1, 6, 0, 30, tzinfo=UTC), UTC
    ) == date(2026, 1, 5)
    # A requested end after the completion day is capped, never invented.
    assert _fully_observed_day_end(
        date(2026, 1, 10), datetime(2026, 1, 5, 8, 0, tzinfo=UTC), UTC
    ) == date(2026, 1, 4)


def test_sync_date_window_is_inclusive() -> None:
    """Requested bounds are inclusive athlete-local calendar dates."""
    window = SyncDateWindow(oldest=date(2026, 8, 10), newest=date(2026, 8, 11))
    assert window.oldest <= window.newest
