"""Offline integration contracts for Phase 3 performance analytics.

These tests exercise the real SQLite repository, the standalone analytics
modules and the FastMCP adapter end to end with synthetic persisted evidence.
No provider calls or live credentials are used.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from pacebase.adapters.gpx.parser import SafeGpxParser  # type: ignore[import-untyped]
from pacebase.adapters.mcp.server import create_server  # type: ignore[import-untyped]
from pacebase.adapters.sqlite.repositories import SQLiteRepository  # type: ignore[import-untyped]
from pacebase.application import performance_service as performance_service_module
from pacebase.application.activity_feedback_service import (  # type: ignore[import-untyped]
    ActivityFeedbackService,
)
from pacebase.application.performance_service import (
    PerformanceService,  # type: ignore[import-untyped]
)
from pacebase.application.plan_adherence_service import (  # type: ignore[import-untyped]
    PlanAdherenceService,
)
from pacebase.application.planning_service import PlanningService  # type: ignore[import-untyped]
from pacebase.application.query_service import QueryService  # type: ignore[import-untyped]
from pacebase.domain.entities import (  # type: ignore[import-untyped]
    Activity,
    AthleteProfile,
    Goal,
    PlannedWorkout,
    PlanWeek,
    RaceResult,
    RunStreams,
    TrainingPlan,
    TrainingZone,
)

UTC_ZONE = ZoneInfo("UTC")
PERFORMANCE_TOOLS = {
    "get_activity_analysis",
    "get_intensity_distribution",
    "get_fitness_trends",
    "get_personal_bests",
    "get_race_course_analysis",
    "get_race_preparation_evidence",
    "link_race_result",
    "correct_race_result",
    "retract_race_result",
    "get_race_retrospective",
    "get_progress_report",
}

MULTI_SEGMENT_GPX = """<?xml version="1.0" encoding="UTF-8"?>
<gpx version="1.1" creator="pacebase-test"
     xmlns="http://www.topografix.com/GPX/1/1">
  <trk>
    <name>Two segments</name>
    <trkseg>
      <trkpt lat="47.000000" lon="11.000000"><ele>600.0</ele></trkpt>
      <trkpt lat="47.001000" lon="11.001000"><ele>620.0</ele></trkpt>
    </trkseg>
    <trkseg>
      <trkpt lat="47.002000" lon="11.002000"><ele>610.0</ele></trkpt>
      <trkpt lat="47.003000" lon="11.003000"><ele>640.0</ele></trkpt>
    </trkseg>
  </trk>
</gpx>
"""


def _make_server(repository: SQLiteRepository) -> Any:
    query = QueryService(repository=repository, tz=UTC_ZONE)
    performance = PerformanceService(
        repository=repository,
        gpx_parser=SafeGpxParser(),
        tz=UTC_ZONE,
    )
    return create_server(query, performance_service=performance)


def _make_server_with_clock(
    repository: SQLiteRepository,
    fixed_today: date,
    *,
    tz: ZoneInfo | None = UTC_ZONE,
    adherence: Any = None,
) -> Any:
    """Build a performance server whose athlete-local clock is deterministic."""
    query = QueryService(repository=repository, tz=tz)
    performance = PerformanceService(
        repository=repository,
        gpx_parser=SafeGpxParser(),
        tz=tz,
        plan_adherence_service=adherence,
    )
    performance._today = lambda: fixed_today  # type: ignore[method-assign]
    fixed_now = datetime(
        fixed_today.year,
        fixed_today.month,
        fixed_today.day,
        12,
        0,
        tzinfo=tz or UTC,
    )
    performance._now = lambda: fixed_now  # type: ignore[method-assign]
    return create_server(query, performance_service=performance)


async def _tool(server: Any, name: str) -> Any:
    for tool in await server._inner.list_tools():
        if tool.name == name:
            return tool
    raise AssertionError(f"tool {name!r} not registered")


async def _invoke(server: Any, name: str, **kwargs: Any) -> dict[str, Any]:
    tool = await _tool(server, name)
    result = await tool.run(kwargs)
    assert result.structured_content is not None
    return result.structured_content


async def _seed_page(
    repository: SQLiteRepository,
    activities: Sequence[Activity],
    streams: dict[str, RunStreams] | None = None,
) -> None:
    await repository.persist_page(
        raw_payloads=[],
        activities=list(activities),
        wellness=[],
        streams=streams or {},
        cursor=None,
    )


async def _cover(
    repository: SQLiteRepository,
    start: date,
    end: date,
    *,
    completed_at: datetime | None = None,
) -> None:
    """Record one clean completed activity request covering an inclusive range.

    The completion instant is explicit so coverage does not depend on the real
    wall clock. The default completes after ``end``, proving it fully observed.
    """
    attempt = await repository.start_dataset_attempt(
        dataset="activities",
        request_kind="scheduled",
        requested_start=start,
        requested_end=end,
    )
    if completed_at is None:
        completed_at = datetime(end.year, end.month, end.day, 12, 0, tzinfo=UTC) + timedelta(days=1)
    await repository.finish_dataset_attempt(attempt.id or 0, "clean", completed_at=completed_at)


async def _seed_hr_zones(repository: SQLiteRepository) -> None:
    await repository.save_athlete_profile(
        AthleteProfile(
            version=0,
            zones=[
                TrainingZone(
                    zone_type="heart_rate",
                    method="manual_hr",
                    unit="bpm",
                    lower_bound=100.0,
                    upper_bound=140.0,
                    source="manual",
                    effective_date=date(2026, 1, 1),
                    description="easy",
                ),
                TrainingZone(
                    zone_type="heart_rate",
                    method="manual_hr",
                    unit="bpm",
                    lower_bound=140.0,
                    upper_bound=200.0,
                    source="manual",
                    effective_date=date(2026, 1, 1),
                    description="hard",
                ),
            ],
        ),
        expected_version=0,
    )


def _activity(
    *,
    external_id: str,
    start_time: datetime,
    duration: int = 3600,
    distance: float = 10000.0,
    elevation_gain: float = 50.0,
    average_hr: int = 150,
    average_speed: float = 2.777,
    activity_type: str = "run",
) -> Activity:
    return Activity(
        source="intervals",
        external_id=external_id,
        activity_type=activity_type,
        start_time=start_time,
        duration=duration,
        distance=distance,
        elevation_gain=elevation_gain,
        average_hr=average_hr,
        max_hr=180,
        average_pace=None,
        average_speed=average_speed,
    )


async def _seed_zones(repository: SQLiteRepository, zones: Sequence[TrainingZone]) -> None:
    await repository.save_athlete_profile(
        AthleteProfile(version=0, zones=list(zones)),
        expected_version=0,
    )


def _zone(
    *,
    zone_type: str,
    method: str,
    unit: str,
    lower: float,
    upper: float,
    effective_date: date,
) -> TrainingZone:
    return TrainingZone(
        zone_type=zone_type,
        method=method,
        unit=unit,
        lower_bound=lower,
        upper_bound=upper,
        source="manual",
        effective_date=effective_date,
    )


def _constant_stream(
    start: datetime, *, value: float, sample_type: str, duration_s: int = 60
) -> RunStreams:
    samples = [
        (start + timedelta(seconds=index * 10), value) for index in range(duration_s // 10 + 1)
    ]
    if sample_type == "hr":
        return RunStreams(hr=samples, pace=[])
    return RunStreams(hr=[], pace=samples)


# ---------------------------------------------------------------------------
# Tool registration compatibility
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_performance_tools_are_optional_and_additive(migrated_db: SQLiteRepository) -> None:
    """A performance service adds only its own tools; the base server is unchanged."""
    base = create_server(QueryService(repository=migrated_db, tz=UTC_ZONE))
    base_names = {tool.name for tool in await base.list_tools()}
    assert PERFORMANCE_TOOLS.isdisjoint(base_names)

    server = _make_server(migrated_db)
    names = {tool.name for tool in await server.list_tools()}
    assert names == base_names | PERFORMANCE_TOOLS


# ---------------------------------------------------------------------------
# Workout analysis
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_activity_analysis_uses_persisted_streams_without_steady_claim(
    migrated_db: SQLiteRepository,
) -> None:
    start = datetime(2026, 11, 2, 8, 0, tzinfo=UTC)
    activity = _activity(external_id="run-analysis", start_time=start, duration=1200, distance=4000)
    hr = [(start + timedelta(seconds=10 * index), 150.0) for index in range(121)]
    pace = [(start + timedelta(seconds=10 * index), 300.0) for index in range(121)]
    await _seed_page(
        migrated_db,
        [activity],
        {"run-analysis": RunStreams(hr=hr, pace=pace)},
    )
    stored = await migrated_db.get_activity_by_source("intervals", "run-analysis")
    assert stored is not None and stored.id is not None

    payload = await _invoke(
        _make_server(migrated_db),
        "get_activity_analysis",
        activity_id=stored.id,
    )

    assert payload["schema_version"] == "3.0"
    assert payload["summary"]["activity_id"] == stored.id
    assert payload["summary"]["distance_m"] == 4000.0
    assert payload["eligibility"]["hr"] is True
    assert payload["eligibility"]["pace"] is True
    assert payload["decoupling"] is None
    assert "decoupling_suitability_not_established" in payload["eligibility"]["reasons"]
    assert payload["segments"] == []
    assert payload["segments_requested"] is False

    with_segments = await _invoke(
        _make_server(migrated_db),
        "get_activity_analysis",
        activity_id=stored.id,
        include_segments=True,
    )
    assert with_segments["segments_requested"] is True
    assert len(with_segments["segments"]) == 4
    assert all(
        segment["distance_m"] == pytest.approx(1000.0) for segment in with_segments["segments"]
    )


# ---------------------------------------------------------------------------
# Intensity distribution
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_intensity_distribution_is_time_weighted_and_keeps_missing_streams_visible(
    migrated_db: SQLiteRepository,
) -> None:
    await _seed_hr_zones(migrated_db)
    start = datetime(2026, 11, 2, 8, 0, tzinfo=UTC)
    with_stream = _activity(external_id="run-zones", start_time=start, duration=60, distance=200)
    without_stream = _activity(
        external_id="run-no-stream",
        start_time=start + timedelta(days=1),
        duration=60,
        distance=200,
    )
    hr = [
        (start, 120.0),
        (start + timedelta(seconds=10), 120.0),
        (start + timedelta(seconds=20), 120.0),
        (start + timedelta(seconds=30), 150.0),
        (start + timedelta(seconds=40), 150.0),
        (start + timedelta(seconds=50), 150.0),
    ]
    await _seed_page(
        migrated_db,
        [with_stream, without_stream],
        {"run-zones": RunStreams(hr=hr, pace=[])},
    )

    payload = await _invoke(
        _make_server(migrated_db),
        "get_intensity_distribution",
        start="2026-11-01",
        end="2026-11-08",
        sport="running",
        group_by="calendar_week",
        method="manual_hr",
    )

    assert payload["schema_version"] == "1.0"
    assert payload["group_by"] == "calendar_week"
    assert payload["activity_count"] == 2
    assert len(payload["groups"]) == 1
    group = payload["groups"][0]
    assert group["start_date"] == "2026-11-02"
    assert group["end_date"] == "2026-11-08"
    assert group["activity_count"] == 2
    assert len(group["distributions"]) == 1
    distribution = group["distributions"][0]
    assert distribution["metric"] == "heart_rate"
    assert distribution["zone_method"] == "manual_hr"
    assert distribution["zone_effective_date"] == "2026-01-01"
    assert distribution["known_seconds"] == pytest.approx(60.0)
    assert distribution["total_seconds"] == pytest.approx(120.0)
    assert distribution["unobserved_seconds"] == pytest.approx(60.0)
    assert distribution["coverage"] == pytest.approx(0.5)
    assert distribution["coverage_basis"] == "window"
    assert [zone["seconds"] for zone in distribution["zone_times"]] == [
        pytest.approx(30.0),
        pytest.approx(30.0),
    ]
    assert "no_stream" in distribution["missing_data"]
    assert "partial_coverage" in distribution["missing_data"]
    assert payload["timezone"] == "UTC"


@pytest.mark.asyncio
async def test_intensity_distribution_keeps_effective_dated_zone_revisions_separate(
    migrated_db: SQLiteRepository,
) -> None:
    await _seed_zones(
        migrated_db,
        [
            _zone(
                zone_type="heart_rate",
                method="manual_hr",
                unit="bpm",
                lower=100,
                upper=140,
                effective_date=date(2026, 1, 1),
            ),
            _zone(
                zone_type="heart_rate",
                method="manual_hr",
                unit="bpm",
                lower=140,
                upper=200,
                effective_date=date(2026, 1, 1),
            ),
            _zone(
                zone_type="heart_rate",
                method="manual_hr",
                unit="bpm",
                lower=100,
                upper=130,
                effective_date=date(2026, 7, 1),
            ),
            _zone(
                zone_type="heart_rate",
                method="manual_hr",
                unit="bpm",
                lower=130,
                upper=160,
                effective_date=date(2026, 7, 1),
            ),
            _zone(
                zone_type="heart_rate",
                method="manual_hr",
                unit="bpm",
                lower=160,
                upper=200,
                effective_date=date(2026, 7, 1),
            ),
        ],
    )
    jan_start = datetime(2026, 2, 2, 8, 0, tzinfo=UTC)
    jul_start = datetime(2026, 8, 3, 8, 0, tzinfo=UTC)
    await _seed_page(
        migrated_db,
        [
            _activity(external_id="rev-jan", start_time=jan_start, duration=60, distance=200),
            _activity(external_id="rev-jul", start_time=jul_start, duration=60, distance=200),
        ],
        {
            "rev-jan": _constant_stream(jan_start, value=120.0, sample_type="hr"),
            "rev-jul": _constant_stream(jul_start, value=150.0, sample_type="hr"),
        },
    )

    payload = await _invoke(
        _make_server(migrated_db),
        "get_intensity_distribution",
        start="2026-01-01",
        end="2026-12-31",
        sport="running",
        group_by="none",
        method="manual_hr",
    )

    assert len(payload["groups"]) == 1
    distributions = payload["groups"][0]["distributions"]
    assert len(distributions) == 2
    by_effective_date = {
        distribution["zone_effective_date"]: distribution for distribution in distributions
    }
    assert set(by_effective_date) == {"2026-01-01", "2026-07-01"}
    january = by_effective_date["2026-01-01"]
    july = by_effective_date["2026-07-01"]
    assert len(january["zone_times"]) == 2
    assert len(july["zone_times"]) == 3
    assert january["known_seconds"] == pytest.approx(60.0)
    assert july["known_seconds"] == pytest.approx(60.0)
    assert [zone["seconds"] for zone in january["zone_times"]] == [
        pytest.approx(60.0),
        pytest.approx(0.0),
    ]
    assert [zone["seconds"] for zone in july["zone_times"]] == [
        pytest.approx(0.0),
        pytest.approx(60.0),
        pytest.approx(0.0),
    ]


@pytest.mark.asyncio
async def test_intensity_distribution_does_not_merge_sports_or_metrics(
    migrated_db: SQLiteRepository,
) -> None:
    await _seed_zones(
        migrated_db,
        [
            _zone(
                zone_type="heart_rate",
                method="manual_hr",
                unit="bpm",
                lower=100,
                upper=140,
                effective_date=date(2026, 1, 1),
            ),
            _zone(
                zone_type="heart_rate",
                method="manual_hr",
                unit="bpm",
                lower=140,
                upper=200,
                effective_date=date(2026, 1, 1),
            ),
            _zone(
                zone_type="pace",
                method="manual_pace",
                unit="s/km",
                lower=250,
                upper=350,
                effective_date=date(2026, 1, 1),
            ),
        ],
    )
    start = datetime(2026, 2, 2, 8, 0, tzinfo=UTC)
    await _seed_page(
        migrated_db,
        [
            _activity(external_id="run-hr", start_time=start, duration=60, distance=200),
            _activity(
                external_id="run-pace",
                start_time=start + timedelta(hours=1),
                duration=60,
                distance=200,
            ),
            _activity(
                external_id="ride-no-stream",
                start_time=start + timedelta(hours=2),
                duration=60,
                distance=200,
                activity_type="ride",
            ),
        ],
        {
            "run-hr": _constant_stream(start, value=120.0, sample_type="hr"),
            "run-pace": _constant_stream(
                start + timedelta(hours=1), value=300.0, sample_type="pace"
            ),
        },
    )

    payload = await _invoke(
        _make_server(migrated_db),
        "get_intensity_distribution",
        start="2026-02-01",
        end="2026-02-03",
        group_by="none",
    )

    distributions = payload["groups"][0]["distributions"]
    keys = {(item["sport"], item["metric"]) for item in distributions}
    assert keys == {
        ("cycling", "heart_rate"),
        ("running", "heart_rate"),
        ("running", "pace"),
    }
    assert payload["activity_count"] == 3
    cycling = next(item for item in distributions if item["sport"] == "cycling")
    assert "no_stream" in cycling["missing_data"]
    assert cycling["known_seconds"] == pytest.approx(0.0)
    assert cycling["total_seconds"] == pytest.approx(60.0)


# ---------------------------------------------------------------------------
# Fitness trends and personal benchmarks
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fitness_trends_do_not_invent_steady_effort(migrated_db: SQLiteRepository) -> None:
    start = datetime(2026, 1, 1, 8, 0, tzinfo=UTC)
    sample_dates = [
        start,
        datetime(2026, 1, 15, 8, 0, tzinfo=UTC),
        datetime(2026, 2, 1, 8, 0, tzinfo=UTC),
        datetime(2026, 5, 1, 8, 0, tzinfo=UTC),
        datetime(2026, 5, 15, 8, 0, tzinfo=UTC),
        datetime(2026, 6, 1, 8, 0, tzinfo=UTC),
    ]
    activities = [
        _activity(
            external_id=f"trend-{index}",
            start_time=sample_start,
            average_hr=150,
            average_speed=3.0 - index * 0.01,
        )
        for index, sample_start in enumerate(sample_dates)
    ]
    await _seed_page(migrated_db, activities)

    payload = await _invoke(
        _make_server(migrated_db),
        "get_fitness_trends",
        start="2026-01-01",
        end="2026-06-30",
    )

    assert payload["schema_version"] == "1.0"
    assert payload["sufficient_evidence"] is False
    assert "cohorts_insufficient_evidence" in payload["insufficient_reasons"]
    assert len(payload["cohorts"]) == 1
    cohort = payload["cohorts"][0]
    assert cohort["earlier"]["sample_size"] == 3
    assert cohort["later"]["sample_size"] == 3
    assert cohort["direction"] is None
    assert cohort["steady_intensity_evidence"] == "unknown"
    assert "steady_intensity_evidence_unknown" in cohort["insufficient_reasons"]
    assert "steady_intensity_verified" not in cohort


@pytest.mark.asyncio
async def test_personal_bests_are_range_scoped_inferred_activity_totals(
    migrated_db: SQLiteRepository,
) -> None:
    await _seed_page(
        migrated_db,
        [
            _activity(
                external_id="benchmark-10k",
                start_time=datetime(2026, 5, 1, 8, 0, tzinfo=UTC),
                duration=3000,
                distance=10000.0,
                average_speed=3.333,
            )
        ],
    )

    payload = await _invoke(
        _make_server(migrated_db),
        "get_personal_bests",
        start="2026-01-01",
        end="2026-12-31",
    )

    assert payload["schema_version"] == "1.0"
    assert payload["stream_data_used"] is False
    assert len(payload["benchmarks"]) == 1
    benchmark = payload["benchmarks"][0]
    assert benchmark["distance_label"] == "10k"
    assert benchmark["distance_m"] == 10000.0
    assert benchmark["duration_s"] == 3000
    assert benchmark["evidence_type"] == "inferred"
    assert benchmark["distance_basis"] == "provider_reported_activity_total"
    assert benchmark["official_result"] is None
    assert benchmark["segment_derived"] is False
    assert (
        "official_benchmark_requires_explicit_race_result_link_and_reported_elapsed_time"
        in payload["unsupported"]
    )


@pytest.mark.asyncio
async def test_personal_bests_include_linked_official_race_results(
    migrated_db: SQLiteRepository,
) -> None:
    """Explicit finished results appear as confirmed, separate from inferred bests."""
    goal = await migrated_db.save_goal(
        Goal(
            event="Official 10k",
            goal_type="race",
            target_date=date(2026, 5, 1),
            distance_m=10_200.0,
            official_distance_m=10_000.0,
            distance_source="gpx",
            status="active",
            category="running",
        )
    )
    assert goal.id is not None
    await migrated_db.save_race_result(
        RaceResult(
            goal_id=goal.id,
            completion_status="finished",
            elapsed_time_s=3000,
            official_result="Chip time 50:00",
            source="official_results",
            recorded_at=datetime(2026, 5, 2, 9, 0, tzinfo=UTC),
        )
    )
    await migrated_db.save_race_result(
        RaceResult(
            goal_id=goal.id,
            completion_status="dnf",
            elapsed_time_s=3100,
            source="official_results",
            recorded_at=datetime(2026, 5, 2, 10, 0, tzinfo=UTC),
        )
    )

    payload = await _invoke(
        _make_server(migrated_db),
        "get_personal_bests",
        start="2026-01-01",
        end="2026-12-31",
    )

    assert payload["benchmarks"] == []
    official = payload["official_benchmarks"]
    assert len(official) == 1
    entry = official[0]
    assert entry["distance_label"] == "10k"
    assert entry["elapsed_time_s"] == 3000
    assert entry["distance_m"] == 10_000.0
    assert entry["distance_basis"] == "official_event_distance"
    assert entry["evidence_type"] == "official_user_confirmed"
    assert entry["official_result_label"] == "Chip time 50:00"


@pytest.mark.asyncio
async def test_personal_bests_confirmed_effective_distance_is_not_official(
    migrated_db: SQLiteRepository,
) -> None:
    """A GPX/legacy effective distance is user-confirmed but not called official."""
    goal = await migrated_db.save_goal(
        Goal(
            event="Effective-distance 10k",
            goal_type="race",
            target_date=date(2026, 6, 1),
            distance_m=10_000.0,
            distance_source="legacy_unknown",
            status="active",
            category="running",
        )
    )
    assert goal.id is not None
    await migrated_db.save_race_result(
        RaceResult(
            goal_id=goal.id,
            completion_status="finished",
            elapsed_time_s=3200,
            source="manual",
            recorded_at=datetime(2026, 6, 2, 9, 0, tzinfo=UTC),
        )
    )
    outside = await migrated_db.save_goal(
        Goal(
            event="Out-of-range race",
            goal_type="race",
            target_date=date(2025, 6, 1),
            distance_m=10_000.0,
            official_distance_m=10_000.0,
            distance_source="official",
            status="active",
            category="running",
        )
    )
    assert outside.id is not None
    await migrated_db.save_race_result(
        RaceResult(
            goal_id=outside.id,
            completion_status="finished",
            elapsed_time_s=2800,
            source="manual",
            recorded_at=datetime(2025, 6, 2, 9, 0, tzinfo=UTC),
        )
    )
    unknown_category = await migrated_db.save_goal(
        Goal(
            event="Unknown-category race",
            goal_type="race",
            target_date=date(2026, 7, 1),
            distance_m=10_000.0,
            official_distance_m=10_000.0,
            distance_source="official",
            status="active",
        )
    )
    assert unknown_category.id is not None
    await migrated_db.save_race_result(
        RaceResult(
            goal_id=unknown_category.id,
            completion_status="finished",
            elapsed_time_s=2700,
            source="manual",
            recorded_at=datetime(2026, 7, 2, 9, 0, tzinfo=UTC),
        )
    )

    payload = await _invoke(
        _make_server(migrated_db),
        "get_personal_bests",
        start="2026-01-01",
        end="2026-12-31",
    )

    assert len(payload["official_benchmarks"]) == 1
    entry = payload["official_benchmarks"][0]
    assert entry["goal_id"] == goal.id
    assert entry["elapsed_time_s"] == 3200
    assert entry["distance_basis"] == "goal_effective_distance"


# ---------------------------------------------------------------------------
# Race course analysis
# ---------------------------------------------------------------------------


def _race_goal(*, gpx_xml: str | None) -> Goal:
    return Goal(
        event="Synthetic trail race",
        goal_type="race",
        target_date=date(2026, 12, 20),
        distance_m=5000.0,
        ascent_m=300.0,
        status="active",
        gpx_xml=gpx_xml,
        priority="A",
        terrain="trail",
    )


@pytest.mark.asyncio
async def test_race_course_analysis_preserves_segments_and_separates_stored_values(
    migrated_db: SQLiteRepository,
) -> None:
    saved = await migrated_db.save_goal(_race_goal(gpx_xml=MULTI_SEGMENT_GPX))
    assert saved.id is not None
    server = _make_server(migrated_db)

    payload = await _invoke(server, "get_race_course_analysis", goal_id=saved.id)
    assert payload["schema_version"] == "1.0"
    assert payload["goal_id"] == saved.id
    assert payload["stored_distance_m"] == 5000.0
    assert payload["stored_ascent_m"] == 300.0
    assert payload["stored_measurement_provenance"] == "unknown_not_official"
    assert payload["gpx_provenance"] == "goal_stored_gpx_xml"
    assert payload["geometry_provenance"] == "safe_gpx_parser_segment_preserving"
    course = payload["course"]
    assert course["schema_version"] == "1.1"
    assert course["method"] == "race_route_analysis_v2"
    assert course["provenance"]["segment_count"] == 2
    assert course["official"] is None
    assert course["official_vs_derived"] == []
    assert course["derived"]["distance_m"] > 0.0
    comparison = {item["metric"]: item for item in payload["stored_vs_derived"]}
    assert comparison["distance_m"]["stored_value"] == 5000.0
    assert comparison["distance_m"]["derived_value"] == pytest.approx(
        course["derived"]["distance_m"]
    )
    assert "official_value" not in comparison["distance_m"]
    assert course["segments"] == []
    serialized = json.dumps(payload)
    assert "raw_xml" not in serialized
    assert '"coordinates":' not in serialized

    with_segments = await _invoke(
        server,
        "get_race_course_analysis",
        goal_id=saved.id,
        include_segments=True,
    )
    assert len(with_segments["course"]["segments"]) == 2
    assert with_segments["course"]["segments"][0]["point_count"] == 2
    assert with_segments["course"]["segments"][1]["point_count"] == 2


@pytest.mark.asyncio
async def test_race_course_analysis_reports_missing_gpx_without_geometry(
    migrated_db: SQLiteRepository,
) -> None:
    saved = await migrated_db.save_goal(_race_goal(gpx_xml=None))
    assert saved.id is not None

    payload = await _invoke(
        _make_server(migrated_db),
        "get_race_course_analysis",
        goal_id=saved.id,
    )

    assert payload["course"] is None
    assert payload["missing_data"] == ["gpx_missing"]
    assert payload["stored_distance_m"] == 5000.0


@pytest.mark.asyncio
async def test_race_course_analysis_reports_unusable_geometry_without_inventing_metrics(
    migrated_db: SQLiteRepository,
) -> None:
    one_point = """<?xml version="1.0"?>
<gpx version="1.1" xmlns="http://www.topografix.com/GPX/1/1">
  <trk><trkseg><trkpt lat="47.0" lon="11.0"><ele>600.0</ele></trkpt></trkseg></trk>
</gpx>"""
    saved = await migrated_db.save_goal(_race_goal(gpx_xml=one_point))
    assert saved.id is not None

    payload = await _invoke(
        _make_server(migrated_db),
        "get_race_course_analysis",
        goal_id=saved.id,
    )

    assert payload["course"] is None
    assert payload["missing_data"] == ["invalid_route_geometry"]
    assert payload["stored_distance_m"] == 5000.0
    assert payload["gpx_provenance"] == "goal_stored_gpx_xml"
    assert payload["geometry_provenance"] == "safe_gpx_parser_segment_preserving"


@pytest.mark.asyncio
async def test_race_course_analysis_reports_malformed_gpx_as_unusable(
    migrated_db: SQLiteRepository,
) -> None:
    saved = await migrated_db.save_goal(_race_goal(gpx_xml="<gpx><trk>"))
    assert saved.id is not None

    payload = await _invoke(
        _make_server(migrated_db),
        "get_race_course_analysis",
        goal_id=saved.id,
    )

    assert payload["course"] is None
    assert payload["missing_data"] == ["gpx_unusable"]
    assert payload["gpx_provenance"] == "goal_stored_gpx_xml"
    assert payload["stored_vs_derived"] == []


@pytest.mark.asyncio
async def test_race_course_analysis_honors_parser_size_bound(
    migrated_db: SQLiteRepository,
) -> None:
    saved = await migrated_db.save_goal(_race_goal(gpx_xml=MULTI_SEGMENT_GPX))
    assert saved.id is not None
    query = QueryService(repository=migrated_db, tz=UTC_ZONE)
    performance = PerformanceService(
        repository=migrated_db,
        gpx_parser=SafeGpxParser(max_bytes=16),
        tz=UTC_ZONE,
    )
    server = create_server(query, performance_service=performance)

    payload = await _invoke(server, "get_race_course_analysis", goal_id=saved.id)

    assert payload["course"] is None
    assert payload["missing_data"] == ["gpx_oversized"]
    assert payload["stored_distance_m"] == 5000.0


@pytest.mark.asyncio
async def test_race_course_analysis_wires_official_measurements_independently(
    migrated_db: SQLiteRepository,
) -> None:
    """Official distance/ascent stay separate from the GPX-derived effective values."""
    saved = await migrated_db.save_goal(
        Goal(
            event="Official-measured race",
            goal_type="race",
            target_date=date(2026, 12, 20),
            distance_m=5200.0,
            ascent_m=310.0,
            official_distance_m=5000.0,
            official_ascent_m=300.0,
            distance_source="gpx",
            ascent_source="gpx",
            status="active",
            gpx_xml=MULTI_SEGMENT_GPX,
            terrain="trail",
        )
    )
    assert saved.id is not None

    payload = await _invoke(_make_server(migrated_db), "get_race_course_analysis", goal_id=saved.id)

    assert payload["official_distance_m"] == 5000.0
    assert payload["official_ascent_m"] == 300.0
    assert payload["official_measurement_provenance"] == "caller_supplied_official"
    assert payload["stored_distance_m"] == 5200.0
    assert payload["stored_distance_source"] == "gpx"
    assert payload["stored_ascent_source"] == "gpx"
    assert payload["stored_distance_attribution"] == "current_gpx"
    assert payload["stored_ascent_attribution"] == "current_gpx"
    # Legacy combined field remains conservative for compatibility.
    assert payload["stored_measurement_provenance"] == "unknown_not_official"

    course = payload["course"]
    assert course["official"]["distance_m"] == 5000.0
    assert course["official"]["ascent_m"] == 300.0
    official_metrics = {item["metric"] for item in course["official_vs_derived"]}
    assert official_metrics == {"distance_m", "ascent_m"}
    assert {item["metric"] for item in payload["stored_vs_derived"]} == {
        "distance_m",
        "ascent_m",
    }


@pytest.mark.asyncio
async def test_race_course_analysis_official_distance_only_leaves_ascent_unknown(
    migrated_db: SQLiteRepository,
) -> None:
    """Official fields integrate independently; a missing one stays null."""
    saved = await migrated_db.save_goal(
        Goal(
            event="Distance-only official race",
            goal_type="race",
            target_date=date(2026, 12, 20),
            distance_m=5000.0,
            ascent_m=300.0,
            official_distance_m=5000.0,
            distance_source="official",
            ascent_source="gpx",
            status="active",
            gpx_xml=MULTI_SEGMENT_GPX,
        )
    )
    assert saved.id is not None

    payload = await _invoke(_make_server(migrated_db), "get_race_course_analysis", goal_id=saved.id)

    assert payload["official_distance_m"] == 5000.0
    assert payload["official_ascent_m"] is None
    course = payload["course"]
    assert course["official"]["distance_m"] == 5000.0
    assert course["official"]["ascent_m"] is None
    assert [item["metric"] for item in course["official_vs_derived"]] == ["distance_m"]


@pytest.mark.asyncio
async def test_race_course_analysis_never_labels_legacy_unknown_official(
    migrated_db: SQLiteRepository,
) -> None:
    """A migrated effective value is compared but never promoted to official."""
    saved = await migrated_db.save_goal(
        Goal(
            event="Historical race",
            goal_type="race",
            target_date=date(2026, 12, 20),
            distance_m=5000.0,
            ascent_m=300.0,
            distance_source="legacy_unknown",
            ascent_source="legacy_unknown",
            status="active",
            gpx_xml=MULTI_SEGMENT_GPX,
        )
    )
    assert saved.id is not None

    payload = await _invoke(_make_server(migrated_db), "get_race_course_analysis", goal_id=saved.id)

    assert payload["official_distance_m"] is None
    assert payload["official_ascent_m"] is None
    assert payload["official_measurement_provenance"] == "not_recorded"
    assert payload["stored_distance_attribution"] == "legacy_unknown"
    assert payload["stored_ascent_attribution"] == "legacy_unknown"
    assert payload["course"]["official"] is None
    assert payload["course"]["official_vs_derived"] == []


@pytest.mark.asyncio
async def test_race_course_analysis_marks_retained_prior_gpx_ascent(
    migrated_db: SQLiteRepository,
) -> None:
    """An elevation-less current route cannot explain a retained GPX ascent."""
    elevationless = """<?xml version="1.0"?>
<gpx version="1.1" xmlns="http://www.topografix.com/GPX/1/1">
  <trk><trkseg>
    <trkpt lat="47.000000" lon="11.000000" />
    <trkpt lat="47.001000" lon="11.001000" />
  </trkseg></trk>
</gpx>"""
    saved = await migrated_db.save_goal(
        Goal(
            event="Elevation-less replacement",
            goal_type="race",
            target_date=date(2026, 12, 20),
            distance_m=140.0,
            ascent_m=300.0,
            distance_source="gpx",
            ascent_source="gpx",
            status="active",
            gpx_xml=elevationless,
        )
    )
    assert saved.id is not None

    payload = await _invoke(_make_server(migrated_db), "get_race_course_analysis", goal_id=saved.id)

    assert payload["course"] is not None
    assert payload["course"]["derived"]["elevation_gain_m"] is None
    assert payload["stored_distance_attribution"] == "current_gpx"
    assert payload["stored_ascent_attribution"] == "retained_gpx_history"
    assert payload["official_ascent_m"] is None


@pytest.mark.asyncio
async def test_race_course_analysis_marks_cleared_gpx_values_as_retained(
    migrated_db: SQLiteRepository,
) -> None:
    """Clearing the GPX keeps effective values but they are historical."""
    saved = await migrated_db.save_goal(
        Goal(
            event="Cleared route",
            goal_type="race",
            target_date=date(2026, 12, 20),
            distance_m=5000.0,
            ascent_m=300.0,
            distance_source="gpx",
            ascent_source="gpx",
            status="active",
            gpx_xml=None,
        )
    )
    assert saved.id is not None

    payload = await _invoke(_make_server(migrated_db), "get_race_course_analysis", goal_id=saved.id)

    assert payload["course"] is None
    assert payload["missing_data"] == ["gpx_missing"]
    assert payload["stored_distance_attribution"] == "retained_gpx_history"
    assert payload["stored_ascent_attribution"] == "retained_gpx_history"
    assert payload["official_distance_m"] is None


# ---------------------------------------------------------------------------
# Race preparation, explicit result linkage and retrospective
# ---------------------------------------------------------------------------


def _dated_race_goal(
    *,
    target_date: date,
    distance_m: float = 10_000.0,
    ascent_m: float = 100.0,
    terrain: str = "road",
    category: str | None = "running",
    status: str = "active",
) -> Goal:
    return Goal(
        event="Dated synthetic race",
        goal_type="race",
        target_date=target_date,
        distance_m=distance_m,
        ascent_m=ascent_m,
        status=status,
        priority="A",
        terrain=terrain,
        category=category,
    )


@pytest.mark.asyncio
async def test_race_preparation_evidence_defers_far_future_and_assesses_near_race(
    migrated_db: SQLiteRepository,
) -> None:
    today = datetime.now(tz=UTC).date()
    run_start = datetime.combine(today - timedelta(days=10), datetime.min.time(), tzinfo=UTC)
    await _seed_page(
        migrated_db,
        [
            _activity(
                external_id="prep-near",
                start_time=run_start.replace(hour=8),
                distance=30_000.0,
                duration=10_800,
                elevation_gain=800.0,
                activity_type="trailrun",
            )
        ],
    )
    far = await migrated_db.save_goal(
        _dated_race_goal(target_date=today + timedelta(days=200), terrain="trail", ascent_m=2_000)
    )
    near = await migrated_db.save_goal(
        _dated_race_goal(target_date=today + timedelta(days=30), terrain="trail", ascent_m=2_000)
    )
    assert far.id is not None and near.id is not None
    server = _make_server(migrated_db)

    far_payload = await _invoke(server, "get_race_preparation_evidence", goal_id=far.id)
    assert far_payload["schema_version"] == "1.0"
    assert far_payload["method"] == "race_preparation_evidence_v2_individual_dimensions"
    assert far_payload["assessment_state"] == "deferred_far_future"
    assert far_payload["primary_limiter"] is None
    for dimension in (
        "distance_exposure",
        "elevation_exposure",
        "recent_volume",
        "terrain_specificity",
        "preparation_history",
    ):
        assert far_payload[dimension]["assessment"] == "not_assessed"
    assert far_payload["distance_exposure"]["longest_distance_m"] == 30_000.0

    near_payload = await _invoke(server, "get_race_preparation_evidence", goal_id=near.id)
    assert near_payload["assessment_state"] == "assessed"
    assert near_payload["distance_exposure"]["assessment"] in {"supported", "partial"}
    assert near_payload["terrain_specificity"]["comparable_session_count"] == 1
    assert "finish_probability" not in near_payload
    assert "readiness_score" not in near_payload


@pytest.mark.asyncio
async def test_race_preparation_evidence_rejects_non_race_goal(
    migrated_db: SQLiteRepository,
) -> None:
    volume = await migrated_db.save_goal(
        Goal(
            event="Weekly volume",
            goal_type="volume",
            metric="run_distance",
            unit="m",
            period="calendar_week",
            target_min=20_000.0,
        )
    )
    assert volume.id is not None

    with pytest.raises(RuntimeError, match="not a race goal"):
        await _invoke(_make_server(migrated_db), "get_race_preparation_evidence", goal_id=volume.id)


@pytest.mark.asyncio
async def test_link_race_result_is_idempotent_and_retrospective_uses_race_date_as_of(
    migrated_db: SQLiteRepository,
) -> None:
    today = datetime.now(tz=UTC).date()
    race_date = today - timedelta(days=2)
    goal = await migrated_db.save_goal(_dated_race_goal(target_date=race_date))
    assert goal.id is not None
    activity = _activity(
        external_id="race-recording",
        start_time=datetime(race_date.year, race_date.month, race_date.day, 9, 0, tzinfo=UTC),
        distance=10_050.0,
        duration=3_000,
        elevation_gain=90.0,
    )
    await _seed_page(migrated_db, [activity])
    stored = await migrated_db.get_activity_by_source("intervals", "race-recording")
    assert stored is not None and stored.id is not None
    server = _make_server(migrated_db)

    first = await _invoke(
        server,
        "link_race_result",
        goal_id=goal.id,
        activity_id=stored.id,
        completion_status="finished",
        elapsed_time_s=3_000,
    )
    second = await _invoke(
        server,
        "link_race_result",
        goal_id=goal.id,
        activity_id=stored.id,
        completion_status="finished",
        elapsed_time_s=3_000,
    )
    assert first["id"] == second["id"]
    assert first["goal_id"] == goal.id
    assert first["completion_status"] == "finished"

    unchanged = await migrated_db.get_goal(goal.id)
    assert unchanged is not None and unchanged.status == "active"

    payload = await _invoke(server, "get_race_retrospective", goal_id=goal.id)
    assert payload["schema_version"] == "1.0"
    assert payload["method"] == "race_retrospective_v1"
    assert payload["goal_status"] == "active"
    assert payload["expected_distance_m"] == 10_000.0
    assert len(payload["results"]) == 1
    assert payload["selected_result"]["id"] == first["id"]
    assert payload["result_activities"][0]["external_activity_id"] == "race-recording"
    assert payload["preparation_as_of_date"] == (race_date - timedelta(days=1)).isoformat()
    assert payload["preparation"]["assessment_date"] == (race_date - timedelta(days=1)).isoformat()
    assert payload["preparation"]["assessment_state"] == "assessed"
    assert "gpx_missing" in payload["course"]["missing_data"]
    assert "no_linked_plan" in payload["missing_data"]


@pytest.mark.asyncio
async def test_retrospective_future_race_uses_today_as_history_cutoff(
    migrated_db: SQLiteRepository,
) -> None:
    """A future race must not use its future date as the as-of revision cutoff."""
    today = date(2026, 3, 1)
    race_date = date(2026, 6, 1)
    goal = await migrated_db.save_goal(_dated_race_goal(target_date=race_date))
    assert goal.id is not None
    server = _make_server_with_clock(migrated_db, today)

    payload = await _invoke(server, "get_race_retrospective", goal_id=goal.id)

    assert payload["preparation_as_of_date"] == today.isoformat()
    assert payload["plan_history_cutoff"] == "2026-03-01T12:00:00+00:00"
    assert "race_not_yet_occurred" in payload["missing_data"]
    assert payload["preparation"]["assessment_date"] == today.isoformat()


@pytest.mark.asyncio
async def test_retrospective_future_race_includes_revisions_created_earlier_today(
    migrated_db: SQLiteRepository,
) -> None:
    """A future race cutoff is now, not midnight, so today's revisions count."""
    fixed_today = date(2026, 3, 1)
    fixed_now = datetime(2026, 3, 1, 15, 0, tzinfo=UTC)
    race_date = date(2026, 6, 1)
    goal = await migrated_db.save_goal(_dated_race_goal(target_date=race_date))
    assert goal.id is not None
    week_start = fixed_today - timedelta(days=fixed_today.weekday())
    revision_time = datetime(2026, 3, 1, 8, 0, tzinfo=UTC)
    plan = await migrated_db.create_plan_v2(
        TrainingPlan(
            title="Future race preparation",
            goal_ids=[goal.id],
            status="draft",
            structure_version=2,
            created_at=revision_time,
            updated_at=revision_time,
            weeks=[
                PlanWeek(
                    week_start=week_start,
                    purpose="Current week",
                    workouts=[
                        PlannedWorkout(
                            week_start=week_start,
                            scheduled_date=fixed_today,
                            sport="running",
                            workout_type="easy",
                            purpose="Easy run",
                            status="planned",
                        )
                    ],
                )
            ],
        )
    )
    assert plan.id is not None

    query = QueryService(repository=migrated_db, tz=UTC_ZONE)
    planning = PlanningService(
        repository=migrated_db,
        gpx_parser=SafeGpxParser(),
        tz=UTC_ZONE,
        progress_source=query,
    )
    adherence = PlanAdherenceService(
        planning_service=planning,
        query_service=query,
        tz=UTC_ZONE,
    )
    performance = PerformanceService(
        repository=migrated_db,
        gpx_parser=SafeGpxParser(),
        tz=UTC_ZONE,
        plan_adherence_service=adherence,
    )
    performance._today = lambda: fixed_today  # type: ignore[method-assign]
    performance._now = lambda: fixed_now  # type: ignore[method-assign]
    server = create_server(query, performance_service=performance)

    payload = await _invoke(server, "get_race_retrospective", goal_id=goal.id)

    assert payload["plan_history_cutoff"] == "2026-03-01T15:00:00+00:00"
    assert len(payload["plan_adherence"]) == 1
    summary = payload["plan_adherence"][0]
    assert summary["current_revision"] == 1
    assert summary["as_of"] == fixed_today.isoformat()


@pytest.mark.asyncio
async def test_link_race_result_naive_recorded_at_keeps_legacy_utc_normalization(
    migrated_db: SQLiteRepository,
) -> None:
    """The MCP adapter still accepts a naive instant as UTC for compatibility."""
    goal = await migrated_db.save_goal(_dated_race_goal(target_date=date(2026, 5, 1)))
    assert goal.id is not None

    payload = await _invoke(
        _make_server(migrated_db),
        "link_race_result",
        goal_id=goal.id,
        completion_status="finished",
        elapsed_time_s=3000,
        recorded_at="2026-05-02T09:00:00",
    )

    assert payload["recorded_at"] == "2026-05-02T09:00:00+00:00"


@pytest.mark.asyncio
async def test_retrospective_discloses_current_activity_and_link_limitations(
    migrated_db: SQLiteRepository,
) -> None:
    today = datetime.now(tz=UTC).date()
    goal = await migrated_db.save_goal(_dated_race_goal(target_date=today - timedelta(days=2)))
    assert goal.id is not None

    payload = await _invoke(_make_server(migrated_db), "get_race_retrospective", goal_id=goal.id)

    limitations = " ".join(payload["limitations"])
    assert "current stored activity rows" in limitations
    assert "later imports, edits or deletions" in limitations
    assert "current goal-plan links" in limitations


@pytest.mark.asyncio
async def test_retrospective_supports_legacy_adherence_reader_without_tz(
    migrated_db: SQLiteRepository,
) -> None:
    from types import SimpleNamespace

    from pacebase.domain.plan_revisions import plan_snapshot

    week_start = date(2026, 3, 2)
    plan = TrainingPlan(
        id=1,
        title="Legacy reader plan",
        weeks=[PlanWeek(week_start=week_start)],
        current_revision=1,
    )
    snapshot = plan_snapshot(plan)
    revision = SimpleNamespace(
        revision=1,
        created_at=datetime(2026, 2, 1, 12, 0, tzinfo=UTC),
    )

    class _Reader:
        async def list_plans_for_goal(self, goal_id: int) -> list[TrainingPlan]:
            return [plan]

        async def list_plan_revisions(
            self, plan_id: int, *, limit: int = 50, offset: int = 0
        ) -> list[Any]:
            return [revision] if offset == 0 else []

        async def get_plan_revision(self, plan_id: int, revision_number: int) -> Any:
            return SimpleNamespace(snapshot=snapshot)

    class _LegacyAdherence:
        def __init__(self) -> None:
            self.called = False

        async def get_plan_adherence(
            self,
            plan_id: int,
            *,
            start: date,
            end: date,
            revision: int | None = None,
            as_of: date | None = None,
        ) -> dict[str, Any]:
            self.called = True
            return {"totals": {}, "window": {"as_of": as_of.isoformat() if as_of else None}}

    legacy = _LegacyAdherence()
    performance = PerformanceService(
        repository=_Reader(),  # type: ignore[arg-type]
        gpx_parser=SafeGpxParser(),
        tz=UTC_ZONE,
        plan_adherence_service=legacy,
    )

    summaries, _missing = await performance._plan_adherence_summaries(
        goal_id=1,
        race_date=date(2026, 3, 10),
        fallback_date=date(2026, 3, 10),
    )

    assert legacy.called is True
    assert len(summaries) == 1
    assert summaries[0].plan_id == 1


@pytest.mark.asyncio
async def test_retrospective_missing_revision_is_disclosed_not_raised() -> None:
    from types import SimpleNamespace

    from pacebase.domain.errors import NotFoundError

    week_start = date(2026, 3, 2)
    plan = TrainingPlan(
        id=1,
        title="Missing revision plan",
        weeks=[PlanWeek(week_start=week_start)],
        current_revision=1,
    )
    revision = SimpleNamespace(
        revision=1,
        created_at=datetime(2026, 2, 1, 12, 0, tzinfo=UTC),
    )

    class _Reader:
        async def list_plans_for_goal(self, goal_id: int) -> list[TrainingPlan]:
            return [plan]

        async def list_plan_revisions(
            self, plan_id: int, *, limit: int = 50, offset: int = 0
        ) -> list[Any]:
            return [revision] if offset == 0 else []

        async def get_plan_revision(self, plan_id: int, revision_number: int) -> Any:
            raise NotFoundError(f"revision {revision_number} missing")

    class _Adherence:
        async def get_plan_adherence(self, *args: Any, **kwargs: Any) -> Any:
            raise AssertionError("adherence must not be called without a revision snapshot")

    performance = PerformanceService(
        repository=_Reader(),  # type: ignore[arg-type]
        gpx_parser=SafeGpxParser(),
        tz=UTC_ZONE,
        plan_adherence_service=_Adherence(),
    )

    summaries, missing = await performance._plan_adherence_summaries(
        goal_id=1,
        race_date=date(2026, 3, 10),
        fallback_date=date(2026, 3, 10),
    )

    assert summaries == ()
    assert "plan_adherence_history_unavailable" in missing


def test_uninspectable_callable_does_not_accept_tz() -> None:
    from pacebase.application.performance_service import _accepts_tz_kwarg

    class _Uninspectable:
        __signature__ = object()

        def __call__(self) -> None:
            raise AssertionError("not called")

    assert _accepts_tz_kwarg(_Uninspectable()) is False


@pytest.mark.asyncio
async def test_retrospective_does_not_select_ambiguous_multiple_recordings(
    migrated_db: SQLiteRepository,
) -> None:
    today = datetime.now(tz=UTC).date()
    race_date = today - timedelta(days=2)
    goal = await migrated_db.save_goal(_dated_race_goal(target_date=race_date))
    assert goal.id is not None
    await _seed_page(
        migrated_db,
        [
            _activity(
                external_id="race-a",
                start_time=datetime(
                    race_date.year, race_date.month, race_date.day, 9, 0, tzinfo=UTC
                ),
                duration=3_100,
            ),
            _activity(
                external_id="race-b",
                start_time=datetime(
                    race_date.year, race_date.month, race_date.day, 9, 0, tzinfo=UTC
                ),
                duration=3_200,
            ),
        ],
    )
    first = await migrated_db.get_activity_by_source("intervals", "race-a")
    second = await migrated_db.get_activity_by_source("intervals", "race-b")
    assert first is not None and first.id is not None
    assert second is not None and second.id is not None
    server = _make_server(migrated_db)
    await _invoke(server, "link_race_result", goal_id=goal.id, activity_id=first.id)
    await _invoke(server, "link_race_result", goal_id=goal.id, activity_id=second.id)

    ambiguous = await _invoke(server, "get_race_retrospective", goal_id=goal.id)
    assert len(ambiguous["results"]) == 2
    assert ambiguous["selected_result"] is None
    assert ambiguous["selected_result_reason"] == "multiple_results_without_primary"

    await _invoke(
        server,
        "link_race_result",
        goal_id=goal.id,
        activity_id=second.id,
        is_primary=True,
    )
    primary = await _invoke(server, "get_race_retrospective", goal_id=goal.id)
    assert primary["selected_result"]["activity_source"] == "intervals"
    assert primary["selected_result"]["external_activity_id"] == "race-b"
    assert len(primary["results"]) == 2


@pytest.mark.asyncio
async def test_reported_result_without_activity_is_explicit_and_selectable(
    migrated_db: SQLiteRepository,
) -> None:
    today = datetime.now(tz=UTC).date()
    goal = await migrated_db.save_goal(
        _dated_race_goal(target_date=today - timedelta(days=5), terrain="trail")
    )
    assert goal.id is not None
    server = _make_server(migrated_db)

    linked = await _invoke(
        server,
        "link_race_result",
        goal_id=goal.id,
        completion_status="finished",
        elapsed_time_s=9_000,
        official_result="Official chip time 2:30:00",
        notes="Reported at the finish",
        source="official",
    )
    assert linked["activity_source"] is None
    assert linked["official_result"] == "Official chip time 2:30:00"

    payload = await _invoke(server, "get_race_retrospective", goal_id=goal.id)
    assert payload["selected_result"]["id"] == linked["id"]
    assert payload["result_activities"] == []


@pytest.mark.asyncio
async def test_reported_result_is_corrected_in_place_by_result_id(
    migrated_db: SQLiteRepository,
) -> None:
    today = datetime.now(tz=UTC).date()
    goal = await migrated_db.save_goal(_dated_race_goal(target_date=today - timedelta(days=5)))
    other_goal = await migrated_db.save_goal(
        _dated_race_goal(target_date=today - timedelta(days=4))
    )
    assert goal.id is not None and other_goal.id is not None
    server = _make_server(migrated_db)

    linked = await _invoke(
        server,
        "link_race_result",
        goal_id=goal.id,
        completion_status="finished",
        elapsed_time_s=9_000,
        official_result="Old chip time",
        source="official",
    )
    corrected = await _invoke(
        server,
        "link_race_result",
        goal_id=goal.id,
        result_id=linked["id"],
        elapsed_time_s=8_800,
        official_result="Corrected chip time",
    )

    assert corrected["id"] == linked["id"]
    assert corrected["elapsed_time_s"] == 8_800
    assert corrected["official_result"] == "Corrected chip time"
    # Unspecified fields are preserved by the in-place correction.
    assert corrected["completion_status"] == "finished"
    assert corrected["source"] == "official"

    payload = await _invoke(server, "get_race_retrospective", goal_id=goal.id)
    assert len(payload["results"]) == 1
    assert payload["selected_result"]["id"] == linked["id"]

    # Ownership is enforced: a result id cannot be updated through another goal.
    with pytest.raises(RuntimeError, match="not found for goal"):
        await _invoke(
            server,
            "link_race_result",
            goal_id=other_goal.id,
            result_id=linked["id"],
            elapsed_time_s=1,
        )


@pytest.mark.asyncio
async def test_activity_linked_result_rejects_result_id_identity_mismatch(
    migrated_db: SQLiteRepository,
) -> None:
    today = datetime.now(tz=UTC).date()
    race_date = today - timedelta(days=3)
    goal = await migrated_db.save_goal(_dated_race_goal(target_date=race_date))
    assert goal.id is not None
    await _seed_page(
        migrated_db,
        [
            _activity(
                external_id="result-id-race-a",
                start_time=datetime(race_date.year, race_date.month, race_date.day, 9, tzinfo=UTC),
            ),
            _activity(
                external_id="result-id-race-b",
                start_time=datetime(race_date.year, race_date.month, race_date.day, 9, tzinfo=UTC),
            ),
        ],
    )
    first = await migrated_db.get_activity_by_source("intervals", "result-id-race-a")
    second = await migrated_db.get_activity_by_source("intervals", "result-id-race-b")
    assert first is not None and first.id is not None
    assert second is not None and second.id is not None
    server = _make_server(migrated_db)

    linked = await _invoke(server, "link_race_result", goal_id=goal.id, activity_id=first.id)
    assert linked["activity_source"] == "intervals"

    with pytest.raises(RuntimeError, match="different activity identity"):
        await _invoke(
            server,
            "link_race_result",
            goal_id=goal.id,
            result_id=linked["id"],
            activity_id=second.id,
        )


@pytest.mark.asyncio
async def test_link_race_result_requires_explicit_evidence(
    migrated_db: SQLiteRepository,
) -> None:
    today = datetime.now(tz=UTC).date()
    goal = await migrated_db.save_goal(_dated_race_goal(target_date=today))
    assert goal.id is not None

    with pytest.raises(RuntimeError, match="requires an activity reference"):
        await _invoke(_make_server(migrated_db), "link_race_result", goal_id=goal.id)


@pytest.mark.asyncio
async def test_retrospective_uses_pre_race_plan_revision_and_ignores_later_edits(
    migrated_db: SQLiteRepository,
) -> None:
    today = datetime.now(tz=UTC).date()
    race_date = today - timedelta(days=2)
    goal = await migrated_db.save_goal(_dated_race_goal(target_date=race_date))
    assert goal.id is not None
    week_start = race_date - timedelta(days=race_date.weekday())
    created_at = datetime.combine(race_date - timedelta(days=30), datetime.min.time(), tzinfo=UTC)
    plan = await migrated_db.create_plan_v2(
        TrainingPlan(
            title="Race preparation",
            goal_ids=[goal.id],
            status="draft",
            structure_version=2,
            created_at=created_at,
            updated_at=created_at,
            weeks=[
                PlanWeek(
                    week_start=week_start,
                    purpose="Race week",
                    workouts=[
                        PlannedWorkout(
                            week_start=week_start,
                            scheduled_date=race_date,
                            sport="running",
                            workout_type="race",
                            purpose="Race day",
                            status="planned",
                        )
                    ],
                )
            ],
        )
    )
    assert plan.id is not None
    current = await migrated_db.get_plan(plan.id)
    assert current is not None
    later = await migrated_db.apply_plan_revision(
        replace(current, title="Post-race title"),
        expected_version=0,
        reason="post-race plan edit",
        actor=None,
        source=None,
        idempotency_key=None,
        request_fingerprint="post-race-plan-edit",
        changes=[],
    )
    assert later.revision == 2

    query = QueryService(repository=migrated_db, tz=UTC_ZONE)
    planning = PlanningService(
        repository=migrated_db,
        gpx_parser=SafeGpxParser(),
        tz=UTC_ZONE,
        progress_source=query,
    )
    adherence = PlanAdherenceService(
        planning_service=planning,
        query_service=query,
        tz=UTC_ZONE,
    )
    performance = PerformanceService(
        repository=migrated_db,
        gpx_parser=SafeGpxParser(),
        tz=UTC_ZONE,
        plan_adherence_service=adherence,
    )
    server = create_server(query, performance_service=performance)

    payload = await _invoke(server, "get_race_retrospective", goal_id=goal.id)

    assert len(payload["plan_adherence"]) == 1
    summary = payload["plan_adherence"][0]
    assert summary["plan_id"] == plan.id
    assert summary["title"] == "Race preparation"
    assert summary["window_start"] == week_start.isoformat()
    assert summary["window_end"] == race_date.isoformat()
    assert summary["as_of"] == race_date.isoformat()
    assert summary["current_revision"] == 1
    assert isinstance(summary["totals"], dict)


@pytest.mark.asyncio
async def test_retrospective_does_not_use_live_legacy_plan_as_history(
    migrated_db: SQLiteRepository,
) -> None:
    today = datetime.now(tz=UTC).date()
    race_date = today - timedelta(days=2)
    goal = await migrated_db.save_goal(_dated_race_goal(target_date=race_date))
    assert goal.id is not None
    week_start = race_date - timedelta(days=race_date.weekday())
    plan = await migrated_db.save_plan(
        TrainingPlan(
            title="Legacy plan without revisions",
            goal_ids=[goal.id],
            weeks=[PlanWeek(week_start=week_start)],
        )
    )
    assert plan.id is not None
    query = QueryService(repository=migrated_db, tz=UTC_ZONE)
    planning = PlanningService(
        repository=migrated_db,
        gpx_parser=SafeGpxParser(),
        tz=UTC_ZONE,
        progress_source=query,
    )
    adherence = PlanAdherenceService(
        planning_service=planning,
        query_service=query,
        tz=UTC_ZONE,
    )
    performance = PerformanceService(
        repository=migrated_db,
        gpx_parser=SafeGpxParser(),
        tz=UTC_ZONE,
        plan_adherence_service=adherence,
    )
    server = create_server(query, performance_service=performance)

    payload = await _invoke(server, "get_race_retrospective", goal_id=goal.id)

    assert payload["plan_adherence"] == []
    assert "plan_adherence_history_unavailable" in payload["missing_data"]


@pytest.mark.asyncio
async def test_relinking_activity_preserves_unspecified_result_fields(
    migrated_db: SQLiteRepository,
) -> None:
    today = datetime.now(tz=UTC).date()
    race_date = today - timedelta(days=2)
    goal = await migrated_db.save_goal(_dated_race_goal(target_date=race_date))
    assert goal.id is not None
    await _seed_page(
        migrated_db,
        [
            _activity(
                external_id="relink-race",
                start_time=datetime(
                    race_date.year, race_date.month, race_date.day, 9, 0, tzinfo=UTC
                ),
                duration=3_000,
            )
        ],
    )
    stored = await migrated_db.get_activity_by_source("intervals", "relink-race")
    assert stored is not None and stored.id is not None
    server = _make_server(migrated_db)
    recorded_at = f"{race_date.isoformat()}T12:00:00+00:00"

    first = await _invoke(
        server,
        "link_race_result",
        goal_id=goal.id,
        activity_id=stored.id,
        completion_status="finished",
        elapsed_time_s=3_000,
        official_result="Chip 50:00",
        notes="Controlled effort",
        source="official",
        recorded_at=recorded_at,
        is_primary=True,
    )
    relinked = await _invoke(
        server,
        "link_race_result",
        goal_id=goal.id,
        activity_id=stored.id,
    )
    assert relinked["id"] == first["id"]
    assert relinked["completion_status"] == "finished"
    assert relinked["elapsed_time_s"] == 3_000
    assert relinked["official_result"] == "Chip 50:00"
    assert relinked["notes"] == "Controlled effort"
    assert relinked["source"] == "official"
    assert relinked["recorded_at"] == recorded_at
    assert relinked["is_primary"] is True

    changed = await _invoke(
        server,
        "link_race_result",
        goal_id=goal.id,
        activity_id=stored.id,
        elapsed_time_s=3_100,
        is_primary=False,
    )
    assert changed["elapsed_time_s"] == 3_100
    assert changed["completion_status"] == "finished"
    assert changed["official_result"] == "Chip 50:00"
    assert changed["notes"] == "Controlled effort"
    assert changed["source"] == "official"
    assert changed["is_primary"] is False


@pytest.mark.asyncio
async def test_retrospective_preparation_excludes_race_day_and_linked_result(
    migrated_db: SQLiteRepository,
) -> None:
    today = datetime.now(tz=UTC).date()
    race_date = today - timedelta(days=2)
    goal = await migrated_db.save_goal(_dated_race_goal(target_date=race_date))
    assert goal.id is not None
    prior_start = datetime.combine(
        race_date - timedelta(days=10), datetime.min.time(), tzinfo=UTC
    ).replace(hour=8)
    race_start = datetime.combine(race_date, datetime.min.time(), tzinfo=UTC).replace(hour=9)
    await _seed_page(
        migrated_db,
        [
            _activity(
                external_id="prep-long-run",
                start_time=prior_start,
                distance=20_000.0,
                duration=7_200,
                elevation_gain=300.0,
            ),
            _activity(
                external_id="race-day-recording",
                start_time=race_start,
                distance=50_000.0,
                duration=18_000,
                elevation_gain=1_500.0,
            ),
        ],
    )
    race_activity = await migrated_db.get_activity_by_source("intervals", "race-day-recording")
    assert race_activity is not None and race_activity.id is not None
    server = _make_server(migrated_db)
    await _invoke(
        server,
        "link_race_result",
        goal_id=goal.id,
        activity_id=race_activity.id,
        completion_status="finished",
    )

    payload = await _invoke(server, "get_race_retrospective", goal_id=goal.id)

    assert payload["preparation_as_of_date"] == (race_date - timedelta(days=1)).isoformat()
    assert payload["preparation"]["distance_exposure"]["longest_distance_m"] == 20_000.0
    assert (
        payload["preparation"]["distance_exposure"]["longest_session"]["external_id"]
        == "prep-long-run"
    )
    assert payload["preparation"]["recent_volume"]["window_total_distance_m"] == 20_000.0


@pytest.mark.asyncio
async def test_retrospective_includes_feedback_for_explicitly_linked_activity(
    migrated_db: SQLiteRepository,
) -> None:
    today = datetime.now(tz=UTC).date()
    race_date = today - timedelta(days=2)
    goal = await migrated_db.save_goal(_dated_race_goal(target_date=race_date))
    assert goal.id is not None
    await _seed_page(
        migrated_db,
        [
            _activity(
                external_id="feedback-race",
                start_time=datetime(
                    race_date.year, race_date.month, race_date.day, 9, 0, tzinfo=UTC
                ),
            )
        ],
    )
    stored = await migrated_db.get_activity_by_source("intervals", "feedback-race")
    assert stored is not None and stored.id is not None
    feedback_service = ActivityFeedbackService(repository=migrated_db)
    await feedback_service.record_activity_feedback(
        activity_source="intervals",
        external_activity_id="feedback-race",
        session_rpe=8,
        enjoyment=5,
        notes="Strong finish",
    )
    query = QueryService(repository=migrated_db, tz=UTC_ZONE)
    performance = PerformanceService(
        repository=migrated_db,
        gpx_parser=SafeGpxParser(),
        tz=UTC_ZONE,
        activity_feedback_service=feedback_service,
    )
    server = create_server(query, performance_service=performance)
    await _invoke(server, "link_race_result", goal_id=goal.id, activity_id=stored.id)

    payload = await _invoke(server, "get_race_retrospective", goal_id=goal.id)

    assert len(payload["feedback"]) == 1
    view = payload["feedback"][0]
    assert view["feedback"]["notes"] == "Strong finish"
    assert view["feedback"]["session_rpe"] == 8
    assert view["recorded_activity_found"] is True


@pytest.mark.asyncio
async def test_retrospective_excludes_same_day_plan_revision_after_race_start_unknown(
    migrated_db: SQLiteRepository,
) -> None:
    today = datetime.now(tz=UTC).date()
    race_date = today - timedelta(days=2)
    goal = await migrated_db.save_goal(_dated_race_goal(target_date=race_date))
    assert goal.id is not None
    week_start = race_date - timedelta(days=race_date.weekday())
    created_at = datetime.combine(race_date - timedelta(days=30), datetime.min.time(), tzinfo=UTC)
    plan = await migrated_db.create_plan_v2(
        TrainingPlan(
            title="Original pre-race plan",
            goal_ids=[goal.id],
            status="draft",
            structure_version=2,
            created_at=created_at,
            updated_at=created_at,
            weeks=[PlanWeek(week_start=week_start)],
        )
    )
    assert plan.id is not None
    current = await migrated_db.get_plan(plan.id)
    assert current is not None
    await migrated_db.apply_plan_revision(
        replace(current, title="Same-day post-race edit"),
        expected_version=0,
        reason="same-day post-race edit",
        actor=None,
        source=None,
        idempotency_key=None,
        request_fingerprint="same-day-post-race-edit",
        changes=[],
    )
    same_day = datetime.combine(race_date, datetime.min.time(), tzinfo=UTC).replace(hour=8)
    await migrated_db._db.execute(
        "UPDATE plan_revisions SET created_at = ? WHERE plan_id = ? AND revision = 2",
        (same_day.isoformat(), plan.id),
    )
    await migrated_db._db.commit()

    query = QueryService(repository=migrated_db, tz=UTC_ZONE)
    planning = PlanningService(
        repository=migrated_db,
        gpx_parser=SafeGpxParser(),
        tz=UTC_ZONE,
        progress_source=query,
    )
    adherence = PlanAdherenceService(
        planning_service=planning,
        query_service=query,
        tz=UTC_ZONE,
    )
    performance = PerformanceService(
        repository=migrated_db,
        gpx_parser=SafeGpxParser(),
        tz=UTC_ZONE,
        plan_adherence_service=adherence,
    )
    server = create_server(query, performance_service=performance)

    payload = await _invoke(server, "get_race_retrospective", goal_id=goal.id)

    assert len(payload["plan_adherence"]) == 1
    summary = payload["plan_adherence"][0]
    assert summary["title"] == "Original pre-race plan"
    assert summary["current_revision"] == 1
    assert payload["plan_history_cutoff"] == (
        datetime.combine(race_date, datetime.min.time(), tzinfo=UTC).isoformat()
    )


# ---------------------------------------------------------------------------
# Composed progress report (coaching-v2 section 2.4)
# ---------------------------------------------------------------------------

CURRENT_START = date(2026, 3, 2)
CURRENT_END = date(2026, 3, 8)
COMPARISON_START = date(2026, 2, 23)
COMPARISON_END = date(2026, 3, 1)


def _volume_goal() -> Goal:
    return Goal(
        event="Weekly volume",
        goal_type="volume",
        status="active",
        metric="run_distance",
        unit="m",
        period="calendar_week",
        target_min=10_000.0,
    )


@pytest.mark.asyncio
async def test_progress_report_composes_category_metrics_and_goals(
    migrated_db: SQLiteRepository,
) -> None:
    await _seed_page(
        migrated_db,
        [
            _activity(
                external_id="progress-run-current",
                start_time=datetime(2026, 3, 2, 8, 0, tzinfo=UTC),
                distance=10_000.0,
                duration=3_600,
                elevation_gain=100.0,
            ),
            _activity(
                external_id="progress-ride-current",
                start_time=datetime(2026, 3, 3, 8, 0, tzinfo=UTC),
                distance=20_000.0,
                activity_type="ride",
            ),
            _activity(
                external_id="progress-strength-current",
                start_time=datetime(2026, 3, 4, 8, 0, tzinfo=UTC),
                distance=None,
                duration=1_800,
                activity_type="weighttraining",
            ),
            _activity(
                external_id="progress-run-comparison",
                start_time=datetime(2026, 2, 24, 8, 0, tzinfo=UTC),
                distance=8_000.0,
                duration=3_000,
            ),
        ],
    )
    await _cover(migrated_db, COMPARISON_START, CURRENT_END)
    await migrated_db.save_goal(_volume_goal())

    payload = await _invoke(
        _make_server(migrated_db),
        "get_progress_report",
        start=CURRENT_START.isoformat(),
        end=CURRENT_END.isoformat(),
        comparison_start=COMPARISON_START.isoformat(),
        comparison_end=COMPARISON_END.isoformat(),
        as_of=CURRENT_END.isoformat(),
    )

    assert payload["schema_version"] == "3.0"
    assert payload["method"] == "progress_report_composition_v1"
    assert payload["requested_start"] == CURRENT_START.isoformat()
    assert payload["requested_end"] == CURRENT_END.isoformat()
    assert payload["timezone"] == "UTC"

    current = payload["current"]["summary"]["by_category"]
    assert (
        "garmin_training_load" in current["running"] and "training_load" not in current["running"]
    )
    assert current["running"]["distance_m"] == 10_000.0
    assert current["cycling"]["distance_m"] == 20_000.0
    assert current["strength"]["activity_count"] == 1
    assert current["strength"]["distance_m"] is None
    # Sport-specific totals: there is no mixed-sport aggregate distance.
    assert "distance_m" not in payload["current"]["summary"]

    status = payload["comparison_status"]
    assert status["requested"] is True
    assert status["comparable"] is True
    assert status["relationship"] == "equal_length"
    assert status["totals_comparable"] is True
    assert payload["comparison"]["summary"]["by_category"]["running"]["distance_m"] == 8_000.0

    goals = payload["goals"]
    assert goals["available"] is True
    assert len(goals["goals"]) == 1
    assert goals["goals"][0]["actual"] == 10_000.0
    assert goals["goals"][0]["target_met"] is True

    # No active plan exists and no adherence service is wired.
    assert payload["adherence"]["available"] is False
    assert payload["adherence"]["reason"] == "no_active_plan_for_adherence"

    # Computed intensity stays visible but reports missing zone definitions.
    assert payload["intensity"]["available"] is True
    assert "athlete_zones_not_configured" in payload["intensity"]["payload"]["missing_data"]

    assert payload["benchmarks"]["available"] is True
    current_benchmarks = payload["benchmarks"]["payload"]["current"]
    assert current_benchmarks["start"] == CURRENT_START.isoformat()
    assert current_benchmarks["end"] == CURRENT_END.isoformat()
    labels = [item["distance_label"] for item in current_benchmarks["personal_bests"]["benchmarks"]]
    assert "10k" in labels
    # The comparison window has its own inferred bests, not a statistical trend.
    comparison_benchmarks = payload["benchmarks"]["payload"]["comparison"]
    assert comparison_benchmarks["start"] == COMPARISON_START.isoformat()
    assert comparison_benchmarks["end"] == COMPARISON_END.isoformat()
    assert comparison_benchmarks["personal_bests"]["schema_version"] == "1.0"
    assert isinstance(comparison_benchmarks["personal_bests"]["benchmarks"], list)


@pytest.mark.asyncio
async def test_progress_report_rejects_half_supplied_comparison(
    migrated_db: SQLiteRepository,
) -> None:
    with pytest.raises(RuntimeError, match="supplied together"):
        await _invoke(
            _make_server(migrated_db),
            "get_progress_report",
            start=CURRENT_START.isoformat(),
            end=CURRENT_END.isoformat(),
            comparison_start=COMPARISON_START.isoformat(),
        )


@pytest.mark.asyncio
async def test_progress_report_non_comparable_and_incomplete_coverage(
    migrated_db: SQLiteRepository,
) -> None:
    await _cover(migrated_db, CURRENT_START, CURRENT_END)

    unequal = await _invoke(
        _make_server(migrated_db),
        "get_progress_report",
        start=CURRENT_START.isoformat(),
        end=CURRENT_END.isoformat(),
        comparison_start=date(2026, 2, 20).isoformat(),
        comparison_end=date(2026, 2, 24).isoformat(),
        as_of=CURRENT_END.isoformat(),
    )
    status = unequal["comparison_status"]
    assert status["comparable"] is False
    assert "period_lengths_not_comparable" in status["reasons"]
    assert status["totals_comparable"] is False

    incomplete = await _invoke(
        _make_server(migrated_db),
        "get_progress_report",
        start=CURRENT_START.isoformat(),
        end=CURRENT_END.isoformat(),
        comparison_start=COMPARISON_START.isoformat(),
        comparison_end=COMPARISON_END.isoformat(),
        as_of=CURRENT_END.isoformat(),
    )
    status = incomplete["comparison_status"]
    assert status["comparable"] is True
    assert status["totals_comparable"] is False
    assert "comparison_coverage_incomplete" in status["warnings"]
    assert incomplete["comparison"]["summary"]["coverage_status"] == "uncovered"


@pytest.mark.asyncio
async def test_progress_report_partial_current_period_blocks_totals_comparison(
    migrated_db: SQLiteRepository,
) -> None:
    await _seed_page(
        migrated_db,
        [
            _activity(
                external_id="progress-partial-run",
                start_time=datetime(2026, 3, 2, 8, 0, tzinfo=UTC),
                distance=10_000.0,
            )
        ],
    )
    await _cover(migrated_db, COMPARISON_START, CURRENT_END)

    payload = await _invoke(
        _make_server(migrated_db),
        "get_progress_report",
        start=CURRENT_START.isoformat(),
        end=CURRENT_END.isoformat(),
        comparison_start=COMPARISON_START.isoformat(),
        comparison_end=COMPARISON_END.isoformat(),
        as_of=date(2026, 3, 5).isoformat(),
    )

    assert payload["current"]["is_partial"] is True
    assert payload["current"]["observed_end"] == "2026-03-05"
    status = payload["comparison_status"]
    assert status["comparable"] is True
    assert status["totals_comparable"] is False
    assert "current_period_exceeds_as_of" in status["warnings"]


@pytest.mark.asyncio
async def test_progress_report_uses_athlete_local_day_boundaries(
    migrated_db: SQLiteRepository,
) -> None:
    berlin = ZoneInfo("Europe/Berlin")
    # 2026-03-01T23:30Z is 2026-03-02 00:30 local (inside the current week);
    # 2026-03-08T23:30Z is 2026-03-09 00:30 local (outside it).
    await _seed_page(
        migrated_db,
        [
            _activity(
                external_id="progress-tz-edge-in",
                start_time=datetime(2026, 3, 1, 23, 30, tzinfo=UTC),
                distance=5_000.0,
            ),
            _activity(
                external_id="progress-tz-edge-out",
                start_time=datetime(2026, 3, 8, 23, 30, tzinfo=UTC),
                distance=99_000.0,
            ),
        ],
    )
    await _cover(migrated_db, CURRENT_START, CURRENT_END)

    query = QueryService(repository=migrated_db, tz=berlin)
    performance = PerformanceService(
        repository=migrated_db,
        gpx_parser=SafeGpxParser(),
        tz=berlin,
    )
    server = create_server(query, performance_service=performance)

    payload = await _invoke(
        server,
        "get_progress_report",
        start=CURRENT_START.isoformat(),
        end=CURRENT_END.isoformat(),
        as_of=CURRENT_END.isoformat(),
    )

    assert payload["timezone"] == "Europe/Berlin"
    running = payload["current"]["summary"]["by_category"]["running"]
    assert running["activity_count"] == 1
    assert running["distance_m"] == 5_000.0


@pytest.mark.asyncio
async def test_progress_report_uses_active_plan_adherence(
    migrated_db: SQLiteRepository,
) -> None:
    await _seed_page(
        migrated_db,
        [
            _activity(
                external_id="progress-plan-run",
                start_time=datetime(2026, 3, 2, 8, 0, tzinfo=UTC),
                distance=10_000.0,
                duration=3_600,
            )
        ],
    )
    await _cover(migrated_db, CURRENT_START, CURRENT_END)
    plan = await migrated_db.create_plan_v2(
        TrainingPlan(
            title="Active plan",
            status="active",
            structure_version=2,
            weeks=[
                PlanWeek(
                    week_start=CURRENT_START,
                    workouts=[
                        PlannedWorkout(
                            week_start=CURRENT_START,
                            scheduled_date=CURRENT_START,
                            sport="running",
                            workout_type="easy",
                            distance_min_m=10_000.0,
                            distance_max_m=10_000.0,
                        )
                    ],
                )
            ],
        )
    )
    assert plan.id is not None

    query = QueryService(repository=migrated_db, tz=UTC_ZONE)
    planning = PlanningService(
        repository=migrated_db,
        gpx_parser=SafeGpxParser(),
        tz=UTC_ZONE,
        progress_source=query,
    )
    adherence = PlanAdherenceService(
        planning_service=planning,
        query_service=query,
        tz=UTC_ZONE,
    )
    performance = PerformanceService(
        repository=migrated_db,
        gpx_parser=SafeGpxParser(),
        tz=UTC_ZONE,
        plan_adherence_service=adherence,
    )
    server = create_server(query, performance_service=performance)

    payload = await _invoke(
        server,
        "get_progress_report",
        start=CURRENT_START.isoformat(),
        end=CURRENT_END.isoformat(),
        as_of=CURRENT_END.isoformat(),
    )

    assert payload["adherence"]["available"] is True
    adherence_payload = payload["adherence"]["payload"]
    assert adherence_payload["totals"]["actual"]["distance_m"] == 10_000.0
    assert adherence_payload["totals"]["planned_to_date"]["distance_m"] == 10_000.0


@pytest.mark.asyncio
async def test_progress_report_passes_its_timezone_to_adherence_reader(
    migrated_db: SQLiteRepository,
) -> None:
    fixed_today = date(2026, 3, 8)
    await migrated_db.create_plan_v2(
        TrainingPlan(
            title="Timezone plan",
            status="active",
            structure_version=2,
            weeks=[PlanWeek(week_start=CURRENT_START)],
        )
    )
    berlin = ZoneInfo("Europe/Berlin")
    seen_timezones: list[Any] = []

    class _RecordingAdherence:
        async def get_plan_adherence(
            self,
            plan_id: int,
            *,
            start: date,
            end: date,
            revision: int | None = None,
            as_of: date | None = None,
            tz: Any | None = None,
        ) -> dict[str, Any]:
            seen_timezones.append(tz)
            return {"totals": {}}

    payload = await _invoke(
        _make_server_with_clock(
            migrated_db,
            fixed_today,
            tz=berlin,
            adherence=_RecordingAdherence(),
        ),
        "get_progress_report",
        start=CURRENT_START.isoformat(),
        end=CURRENT_END.isoformat(),
        as_of=CURRENT_END.isoformat(),
    )

    assert payload["adherence"]["available"] is True
    assert seen_timezones == [berlin]


@pytest.mark.asyncio
async def test_progress_report_reports_active_goal_truncation(
    migrated_db: SQLiteRepository,
) -> None:
    await _cover(migrated_db, CURRENT_START, CURRENT_END)
    for _ in range(21):
        await migrated_db.save_goal(_volume_goal())

    payload = await _invoke(
        _make_server(migrated_db),
        "get_progress_report",
        start=CURRENT_START.isoformat(),
        end=CURRENT_END.isoformat(),
        as_of=CURRENT_END.isoformat(),
    )

    assert "active_goals_truncated" in payload["warnings"]
    assert len(payload["goals"]["goals"]) == 20


@pytest.mark.asyncio
async def test_progress_report_wholly_future_range_has_no_observed_summary(
    migrated_db: SQLiteRepository,
) -> None:
    fixed_today = date(2026, 2, 20)
    await _seed_page(
        migrated_db,
        [
            _activity(
                external_id="future-dated-run",
                start_time=datetime(2026, 3, 2, 8, 0, tzinfo=UTC),
                distance=5_000.0,
            )
        ],
    )
    await _cover(migrated_db, CURRENT_START, CURRENT_END)

    payload = await _invoke(
        _make_server_with_clock(migrated_db, fixed_today),
        "get_progress_report",
        start=CURRENT_START.isoformat(),
        end=CURRENT_END.isoformat(),
    )

    assert payload["as_of"] == fixed_today.isoformat()
    assert payload["current"]["summary"] is None
    assert payload["current"]["observed_start"] is None
    assert payload["current"]["observed_end"] is None
    assert payload["current"]["is_partial"] is True
    assert payload["comparison"] is None
    assert payload["intensity"]["available"] is False
    assert payload["intensity"]["reason"] == "current_period_not_observed"
    assert payload["benchmarks"]["available"] is False
    assert payload["benchmarks"]["reason"] == "current_period_not_observed"
    assert payload["adherence"]["reason"] == "current_period_not_observed"
    assert "report_period_not_yet_observed" in payload["warnings"]
    assert "current_period_not_observed" in payload["warnings"]
    assert "future_dated_evidence_excluded" in payload["warnings"]


@pytest.mark.asyncio
async def test_progress_report_future_end_with_today_as_of_discloses_exclusion(
    migrated_db: SQLiteRepository,
) -> None:
    fixed_today = date(2026, 3, 5)
    await _seed_page(
        migrated_db,
        [
            _activity(
                external_id="today-run",
                start_time=datetime(2026, 3, 5, 8, 0, tzinfo=UTC),
                distance=5_000.0,
            ),
            _activity(
                external_id="future-run-only-activity",
                start_time=datetime(2026, 3, 7, 8, 0, tzinfo=UTC),
                distance=90_000.0,
            ),
        ],
    )
    # Coverage stops today, so the future-exclusion warning must come from the
    # future-dated activity row rather than future coverage.
    await _cover(migrated_db, CURRENT_START, fixed_today)

    payload = await _invoke(
        _make_server_with_clock(migrated_db, fixed_today),
        "get_progress_report",
        start=CURRENT_START.isoformat(),
        end=CURRENT_END.isoformat(),
        as_of=fixed_today.isoformat(),
    )

    assert payload["as_of"] == fixed_today.isoformat()
    assert payload["current"]["observed_end"] == fixed_today.isoformat()
    assert payload["current"]["is_partial"] is True
    assert "report_period_not_yet_observed" in payload["warnings"]
    assert "future_dated_evidence_excluded" in payload["warnings"]
    running = payload["current"]["summary"]["by_category"]["running"]
    assert running["activity_count"] == 1
    assert running["distance_m"] == 5_000.0


@pytest.mark.asyncio
async def test_progress_report_explicit_future_as_of_never_observes_future(
    migrated_db: SQLiteRepository,
) -> None:
    fixed_today = date(2026, 3, 5)
    await _seed_page(
        migrated_db,
        [
            _activity(
                external_id="past-run",
                start_time=datetime(2026, 3, 2, 8, 0, tzinfo=UTC),
                distance=5_000.0,
            ),
            _activity(
                external_id="future-run",
                start_time=datetime(2026, 3, 7, 8, 0, tzinfo=UTC),
                distance=90_000.0,
            ),
            _activity(
                external_id="comparison-run",
                start_time=datetime(2026, 2, 24, 8, 0, tzinfo=UTC),
                distance=8_000.0,
            ),
        ],
    )
    await _cover(migrated_db, COMPARISON_START, CURRENT_END)

    payload = await _invoke(
        _make_server_with_clock(migrated_db, fixed_today),
        "get_progress_report",
        start=CURRENT_START.isoformat(),
        end=CURRENT_END.isoformat(),
        comparison_start=COMPARISON_START.isoformat(),
        comparison_end=COMPARISON_END.isoformat(),
        as_of=CURRENT_END.isoformat(),
    )

    assert payload["as_of"] == fixed_today.isoformat()
    assert payload["current"]["observed_end"] == fixed_today.isoformat()
    assert payload["current"]["is_partial"] is True
    assert payload["current"]["summary"]["coverage_status"] == "complete"
    running = payload["current"]["summary"]["by_category"]["running"]
    assert running["activity_count"] == 1
    assert running["distance_m"] == 5_000.0
    assert payload["comparison"]["summary"]["by_category"]["running"]["distance_m"] == 8_000.0
    status = payload["comparison_status"]
    assert status["comparable"] is True
    assert status["totals_comparable"] is False
    assert "current_period_exceeds_as_of" in status["warnings"]
    assert "report_period_not_yet_observed" in payload["warnings"]
    assert "future_dated_evidence_excluded" in payload["warnings"]


@pytest.mark.asyncio
async def test_progress_report_reports_observed_comparison_benchmarks_when_current_unobserved(
    migrated_db: SQLiteRepository,
) -> None:
    fixed_today = date(2026, 3, 5)
    comparison_start = date(2026, 2, 23)
    comparison_end = date(2026, 3, 1)
    await _seed_page(
        migrated_db,
        [
            _activity(
                external_id="observed-comparison-run",
                start_time=datetime(2026, 2, 24, 8, 0, tzinfo=UTC),
                distance=8_000.0,
            )
        ],
    )
    await _cover(migrated_db, comparison_start, comparison_end)

    payload = await _invoke(
        _make_server_with_clock(migrated_db, fixed_today),
        "get_progress_report",
        start=date(2026, 3, 10).isoformat(),
        end=date(2026, 3, 16).isoformat(),
        comparison_start=comparison_start.isoformat(),
        comparison_end=comparison_end.isoformat(),
    )

    assert payload["current"]["summary"] is None
    assert payload["comparison"]["summary"] is not None
    assert payload["intensity"]["available"] is False
    assert payload["intensity"]["reason"] == "current_period_not_observed"
    assert payload["benchmarks"]["available"] is True
    assert "current" not in payload["benchmarks"]["payload"]
    comparison_benchmarks = payload["benchmarks"]["payload"]["comparison"]
    assert comparison_benchmarks["start"] == comparison_start.isoformat()
    assert comparison_benchmarks["end"] == comparison_end.isoformat()


@pytest.mark.asyncio
async def test_progress_report_future_only_comparison_uses_comparison_status(
    migrated_db: SQLiteRepository,
) -> None:
    fixed_today = date(2026, 3, 5)
    current_start = date(2026, 3, 1)
    current_end = date(2026, 3, 4)
    comparison_start = date(2026, 3, 6)
    comparison_end = date(2026, 3, 9)
    await _cover(migrated_db, current_start, current_end)

    payload = await _invoke(
        _make_server_with_clock(migrated_db, fixed_today),
        "get_progress_report",
        start=current_start.isoformat(),
        end=current_end.isoformat(),
        comparison_start=comparison_start.isoformat(),
        comparison_end=comparison_end.isoformat(),
        as_of=current_end.isoformat(),
    )

    # The current report period is fully observed, so the report-level warning
    # would be misleading; the future comparison is named by its own verdict.
    assert "report_period_not_yet_observed" not in payload["warnings"]
    status = payload["comparison_status"]
    assert "comparison_period_exceeds_as_of" in status["reasons"]
    assert "comparison_period_not_observed" in status["reasons"]
    assert status["totals_comparable"] is False


@pytest.mark.asyncio
async def test_progress_report_absent_timezone_uses_utc_dates_and_reasons(
    migrated_db: SQLiteRepository,
) -> None:
    # The repository normalizes activity timestamps to UTC. With no configured
    # timezone, history aggregation therefore uses UTC dates; an activity at
    # 2026-03-08T23:30Z is inside the current week while 2026-03-09T00:30Z is
    # outside it.
    await _seed_page(
        migrated_db,
        [
            _activity(
                external_id="progress-no-tz-in",
                start_time=datetime(2026, 3, 8, 23, 30, tzinfo=UTC),
                distance=5_000.0,
            ),
            _activity(
                external_id="progress-no-tz-out",
                start_time=datetime(2026, 3, 9, 0, 30, tzinfo=UTC),
                distance=99_000.0,
            ),
        ],
    )
    await _cover(migrated_db, CURRENT_START, CURRENT_END)
    await migrated_db.save_goal(_volume_goal())

    query = QueryService(repository=migrated_db, tz=None)
    performance = PerformanceService(
        repository=migrated_db,
        gpx_parser=SafeGpxParser(),
        tz=None,
    )
    server = create_server(query, performance_service=performance)

    payload = await _invoke(
        server,
        "get_progress_report",
        start=CURRENT_START.isoformat(),
        end=CURRENT_END.isoformat(),
        as_of=CURRENT_END.isoformat(),
    )

    assert payload["timezone"] is None
    assert payload["goals"]["available"] is False
    assert payload["goals"]["reason"] == "timezone_required_for_goal_progress"
    assert payload["adherence"]["available"] is False
    assert payload["adherence"]["reason"] == "timezone_required_for_adherence"
    running = payload["current"]["summary"]["by_category"]["running"]
    assert running["activity_count"] == 1
    assert running["distance_m"] == 5_000.0


@pytest.mark.asyncio
async def test_progress_report_distinguishes_missing_adherence_service(
    migrated_db: SQLiteRepository,
) -> None:
    await migrated_db.create_plan_v2(
        TrainingPlan(
            title="Active plan without adherence service",
            status="active",
            structure_version=2,
            weeks=[PlanWeek(week_start=CURRENT_START)],
        )
    )

    payload = await _invoke(
        _make_server(migrated_db),
        "get_progress_report",
        start=CURRENT_START.isoformat(),
        end=CURRENT_END.isoformat(),
        as_of=CURRENT_END.isoformat(),
    )

    assert payload["adherence"]["available"] is False
    assert payload["adherence"]["reason"] == "adherence_service_unavailable"


@pytest.mark.asyncio
async def test_progress_report_reports_adherence_window_limit(
    migrated_db: SQLiteRepository,
) -> None:
    payload = await _invoke(
        _make_server(migrated_db),
        "get_progress_report",
        start=date(2025, 1, 1).isoformat(),
        end=date(2026, 3, 1).isoformat(),
        as_of=date(2026, 3, 1).isoformat(),
    )

    assert payload["adherence"]["available"] is False
    assert payload["adherence"]["reason"] == "adherence_window_exceeds_limit"


@pytest.mark.asyncio
async def test_progress_report_bounds_old_one_off_goal_history(
    migrated_db: SQLiteRepository,
) -> None:
    await _cover(migrated_db, CURRENT_START, CURRENT_END)
    await migrated_db.save_goal(
        Goal(
            event="Decade-long volume",
            goal_type="volume",
            status="active",
            metric="run_distance",
            unit="m",
            period="once",
            effective_start=date(2010, 1, 1),
            target_date=date(2026, 4, 1),
            target_min=1_000_000.0,
        )
    )

    payload = await _invoke(
        _make_server(migrated_db),
        "get_progress_report",
        start=CURRENT_START.isoformat(),
        end=CURRENT_END.isoformat(),
        as_of=CURRENT_END.isoformat(),
    )

    assert any(
        warning.startswith("goal_history_exceeds_lookback:") for warning in payload["warnings"]
    )
    assert payload["goals"]["available"] is True
    assert payload["goals"]["goals"] == []
    # An active goal exists but is outside the bounded lookback; do not report
    # a false "no active goals" condition.
    assert "no_active_goals" not in payload["warnings"]


# ---------------------------------------------------------------------------
# Workout integration: intensity, comparables, linked workout and feedback
# ---------------------------------------------------------------------------

ANALYSIS_START = datetime(2026, 11, 2, 8, 0, tzinfo=UTC)


def _steady_streams(
    start: datetime, *, pace: float = 300.0, hr: float = 150.0, duration_s: int = 1800
) -> RunStreams:
    count = duration_s // 10 + 1
    return RunStreams(
        hr=[(start + timedelta(seconds=10 * index), hr) for index in range(count)],
        pace=[(start + timedelta(seconds=10 * index), pace) for index in range(count)],
    )


async def _seed_analysis_activity(repository: SQLiteRepository) -> Activity:
    activity = _activity(
        external_id="analysis-positive",
        start_time=ANALYSIS_START,
        duration=1800,
        distance=6000.0,
        elevation_gain=100.0,
    )
    priors = [
        _activity(
            external_id=f"analysis-prior-{index}",
            start_time=ANALYSIS_START - timedelta(days=10 * (index + 1)),
            duration=1800,
            distance=6000.0,
            elevation_gain=100.0,
            average_speed=1000.0 / (320.0 + index * 5),
        )
        for index in range(3)
    ]
    await _seed_page(
        repository,
        [activity, *priors],
        {"analysis-positive": _steady_streams(ANALYSIS_START)},
    )
    stored = await repository.get_activity_by_source("intervals", "analysis-positive")
    assert stored is not None and stored.id is not None
    return stored


@pytest.mark.asyncio
async def test_activity_analysis_composes_intensity_comparables_and_links(
    migrated_db: SQLiteRepository,
) -> None:
    await _seed_hr_zones(migrated_db)
    stored = await _seed_analysis_activity(migrated_db)
    await migrated_db.create_plan_v2(
        TrainingPlan(
            title="Analysis plan",
            status="active",
            structure_version=2,
            weeks=[
                PlanWeek(
                    week_start=ANALYSIS_START.date(),
                    workouts=[
                        PlannedWorkout(
                            week_start=ANALYSIS_START.date(),
                            scheduled_date=ANALYSIS_START.date(),
                            sport="running",
                            workout_type="long",
                            purpose="Aerobic endurance",
                            status="completed",
                            activity_source="intervals",
                            external_activity_id="analysis-positive",
                            link_method="explicit",
                            linked_at=ANALYSIS_START,
                            completion_method="linked_activity",
                            distance_min_m=5900.0,
                            distance_max_m=6100.0,
                            duration_min_s=1700,
                            duration_max_s=1900,
                        )
                    ],
                )
            ],
        )
    )
    feedback_service = ActivityFeedbackService(repository=migrated_db)
    await feedback_service.record_activity_feedback(
        activity_source="intervals",
        external_activity_id="analysis-positive",
        session_rpe=6,
        notes="Controlled aerobic effort",
    )

    payload = await _invoke(
        _make_server(migrated_db),
        "get_activity_analysis",
        activity_id=stored.id,
    )

    assert payload["eligibility"]["intensity"] is True
    assert payload["intensity"]["metric"] == "heart_rate"
    assert payload["intensity"]["known_seconds"] == pytest.approx(1800.0)
    assert payload["intensity"]["coverage"] == pytest.approx(1.0)

    comparables = payload["comparables"]
    assert comparables["sample_size"] == 3
    assert comparables["sufficient_evidence"] is True
    assert comparables["median_pace_s_per_km"] is not None
    assert {item["external_id"] for item in comparables["items"]} == {
        "analysis-prior-0",
        "analysis-prior-1",
        "analysis-prior-2",
    }

    assert payload["linked_workout_status"] == "linked"
    assert payload["linked_workout"]["workout_type"] == "long"
    assert payload["linked_workout"]["purpose"] == "Aerobic endurance"
    assert payload["planned_vs_actual"]["distance_within_planned_range"] is True
    assert payload["planned_vs_actual"]["duration_within_planned_range"] is True

    assert payload["feedback_status"] == "recorded"
    assert payload["feedback"][0]["feedback"]["session_rpe"] == 6
    assert payload["feedback"][0]["feedback"]["notes"] == "Controlled aerobic effort"


@pytest.mark.asyncio
async def test_activity_analysis_reports_missing_evidence_explicitly(
    migrated_db: SQLiteRepository,
) -> None:
    activity = _activity(
        external_id="analysis-sparse",
        start_time=ANALYSIS_START,
        duration=1800,
        distance=6000.0,
    )
    await _seed_page(migrated_db, [activity])
    stored = await migrated_db.get_activity_by_source("intervals", "analysis-sparse")
    assert stored is not None and stored.id is not None

    payload = await _invoke(
        _make_server(migrated_db),
        "get_activity_analysis",
        activity_id=stored.id,
    )

    assert payload["intensity"] is None
    assert payload["eligibility"]["intensity"] is False
    assert "intensity_zone_definition_unavailable" in payload["eligibility"]["reasons"]
    assert "athlete_training_zones" in payload["data_quality"]["missing"]
    assert "hr_stream" in payload["data_quality"]["missing"]

    assert payload["comparables"]["sample_size"] == 0
    assert payload["comparables"]["sufficient_evidence"] is False
    assert "insufficient_comparable_samples" in payload["comparables"]["insufficient_reasons"]

    assert payload["linked_workout"] is None
    assert payload["linked_workout_status"] == "not_linked"
    assert payload["planned_vs_actual"] is None
    assert payload["feedback"] == []
    assert payload["feedback_status"] == "not_recorded"
    # No streams means route evidence is not the limiting factor and must not
    # be reported as if it were.
    assert "decoupling_activity_route_evidence_unavailable" not in payload["eligibility"]["reasons"]


# ---------------------------------------------------------------------------
# Fitness-trends stream evidence
# ---------------------------------------------------------------------------

TREND_START = date(2026, 1, 1)
TREND_END = date(2026, 2, 28)


async def _seed_trend_activities(
    repository: SQLiteRepository,
    *,
    pace_by_date: dict[date, float],
    with_streams: bool,
) -> None:
    activities = [
        _activity(
            external_id=f"trend-{day.isoformat()}",
            start_time=datetime(day.year, day.month, day.day, 8, 0, tzinfo=UTC),
            duration=1800,
            distance=6000.0,
            elevation_gain=50.0,
            average_speed=1000.0 / pace,
        )
        for day, pace in pace_by_date.items()
    ]
    streams = (
        {
            activity.external_id: _steady_streams(
                datetime(
                    activity.start_time.year,
                    activity.start_time.month,
                    activity.start_time.day,
                    8,
                    0,
                    tzinfo=UTC,
                ),
                pace=pace,
            )
            for activity, pace in zip(activities, pace_by_date.values(), strict=True)
        }
        if with_streams
        else None
    )
    await _seed_page(repository, activities, streams)


@pytest.mark.asyncio
async def test_fitness_trends_use_bounded_stream_evidence_for_sufficient_cohort(
    migrated_db: SQLiteRepository,
) -> None:
    earlier = {
        date(2026, 1, 5): 330.0,
        date(2026, 1, 10): 330.0,
        date(2026, 1, 15): 330.0,
    }
    later = {
        date(2026, 2, 5): 320.0,
        date(2026, 2, 10): 320.0,
        date(2026, 2, 15): 320.0,
    }
    await _seed_trend_activities(migrated_db, pace_by_date={**earlier, **later}, with_streams=True)

    payload = await _invoke(
        _make_server(migrated_db),
        "get_fitness_trends",
        start=TREND_START.isoformat(),
        end=TREND_END.isoformat(),
    )

    assert payload["sufficient_evidence"] is True
    assert payload["insufficient_reasons"] == []
    assert payload["steady_evidence_method"] == "stream_variability_gate_v1"
    assert payload["steady_evidence_attempted_read_count"] == 6
    assert payload["steady_evidence_evaluated_activity_count"] == 6
    assert payload["steady_evidence_unavailable_activity_count"] == 0
    assert payload["steady_evidence_budget_skipped_activity_count"] == 0
    assert payload["steady_evidence_out_of_scope_activity_count"] == 0
    assert payload["steady_evidence_unavailable_activity_count"] == 0
    cohort = payload["cohorts"][0]
    assert cohort["steady_intensity_evidence"] == "caller_verified_steady_intensity"
    assert cohort["earlier"]["steady_verified_sample_count"] == 3
    assert cohort["later"]["steady_verified_sample_count"] == 3
    assert cohort["earlier"]["median_hr_coverage_ratio"] == pytest.approx(1.0)
    assert cohort["direction"] == "faster"


@pytest.mark.asyncio
async def test_fitness_trends_leave_variable_or_absent_streams_insufficient(
    migrated_db: SQLiteRepository,
) -> None:
    await _seed_trend_activities(
        migrated_db,
        pace_by_date={
            date(2026, 1, 5): 330.0,
            date(2026, 1, 10): 330.0,
            date(2026, 1, 15): 330.0,
            date(2026, 2, 5): 320.0,
            date(2026, 2, 10): 320.0,
            date(2026, 2, 15): 320.0,
        },
        with_streams=False,
    )

    payload = await _invoke(
        _make_server(migrated_db),
        "get_fitness_trends",
        start=TREND_START.isoformat(),
        end=TREND_END.isoformat(),
    )

    assert payload["sufficient_evidence"] is False
    assert "cohorts_insufficient_evidence" in payload["insufficient_reasons"]
    assert payload["steady_evidence_evaluated_activity_count"] == 0
    assert payload["steady_evidence_unavailable_activity_count"] == 6
    assert payload["steady_evidence_attempted_read_count"] == 6
    assert payload["steady_evidence_budget_skipped_activity_count"] == 0
    assert payload["steady_evidence_out_of_scope_activity_count"] == 0
    assert (
        "steady_evidence_not_evaluated_for_some_activities" in payload["steady_evidence_warnings"]
    )
    cohort = payload["cohorts"][0]
    assert cohort["steady_intensity_evidence"] == "unknown"
    assert cohort["direction"] is None


# ---------------------------------------------------------------------------
# Decoupling remains unreachable from stored activity evidence
# ---------------------------------------------------------------------------


def _profile_gpx(*, grade_percent: float = 0.0, distance_m: float = 6000.0) -> str:
    """Build a straight synthetic route with a constant grade."""
    step_m = 100.0
    points: list[str] = []
    elevation = 600.0
    for index in range(int(distance_m / step_m) + 1):
        latitude = 47.0 + index * step_m / 111_320.0
        if index:
            elevation += step_m * grade_percent / 100.0
        points.append(
            f'<trkpt lat="{latitude:.6f}" lon="11.000000"><ele>{elevation:.1f}</ele></trkpt>'
        )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<gpx version="1.1" creator="pacebase-test" '
        'xmlns="http://www.topografix.com/GPX/1/1">'
        "<trk><trkseg>" + "".join(points) + "</trkseg></trk></gpx>"
    )


async def _seed_decoupling_activity(
    repository: SQLiteRepository,
    *,
    external_id: str,
    start_time: datetime = ANALYSIS_START,
) -> Activity:
    await _seed_page(
        repository,
        [
            _activity(
                external_id=external_id,
                start_time=start_time,
                duration=1800,
                distance=6000.0,
                elevation_gain=0.0,
            )
        ],
        {external_id: _steady_streams(start_time)},
    )
    stored = await repository.get_activity_by_source("intervals", external_id)
    assert stored is not None and stored.id is not None
    return stored


@pytest.mark.asyncio
async def test_decoupling_stays_unavailable_even_with_linked_flat_course(
    migrated_db: SQLiteRepository,
) -> None:
    """A caller-writable goal GPX cannot prove the recorded trace followed it."""
    today = datetime.now(tz=UTC).date()
    goal = await migrated_db.save_goal(
        Goal(
            event="Flat synthetic race",
            goal_type="race",
            target_date=today,
            distance_m=6000.0,
            ascent_m=0.0,
            status="active",
            terrain="road",
            gpx_xml=_profile_gpx(grade_percent=0.0),
        )
    )
    assert goal.id is not None
    stored = await _seed_decoupling_activity(migrated_db, external_id="race-flat")
    server = _make_server(migrated_db)
    await _invoke(server, "link_race_result", goal_id=goal.id, activity_id=stored.id)

    payload = await _invoke(server, "get_activity_analysis", activity_id=stored.id)

    assert payload["decoupling"] is None
    assert payload["eligibility"]["decoupling"] is False
    assert "decoupling_activity_route_evidence_unavailable" in payload["eligibility"]["reasons"]
    assert "decoupling_suitability_not_established" in payload["eligibility"]["reasons"]


@pytest.mark.asyncio
async def test_decoupling_is_reachable_only_with_validated_explicit_opt_in(
    migrated_db: SQLiteRepository,
) -> None:
    """A caller attestation plus the stream gate makes decoupling reachable."""
    stored = await _seed_decoupling_activity(migrated_db, external_id="opt-in-steady")

    payload = await _invoke(
        _make_server(migrated_db),
        "get_activity_analysis",
        activity_id=stored.id,
        decoupling_suitability={
            "source": "athlete_reported_flat_course+steady_long_run",
            "steady_effort": True,
            "homogeneous_terrain": True,
            "no_intervals": True,
        },
    )

    decoupling = payload["decoupling"]
    assert decoupling is not None
    assert payload["eligibility"]["decoupling"] is True
    assert decoupling["method"] == "speed_hr_efficiency_halves_v1"
    assert decoupling["suitability_source"] == ("athlete_reported_flat_course+steady_long_run")
    assert decoupling["suitability_trust"] == "caller_attested_not_verified"
    assert decoupling["decoupling_percent"] == pytest.approx(0.0)
    assert "decoupling_activity_route_evidence_unavailable" not in payload["eligibility"]["reasons"]


@pytest.mark.asyncio
async def test_decoupling_opt_in_rejects_incomplete_or_unbounded_evidence(
    migrated_db: SQLiteRepository,
) -> None:
    """Malformed attestation is a tool error, not an implicit opt-in."""
    stored = await _seed_decoupling_activity(migrated_db, external_id="opt-in-invalid")
    server = _make_server(migrated_db)

    with pytest.raises(RuntimeError, match="exactly"):
        await _invoke(
            server,
            "get_activity_analysis",
            activity_id=stored.id,
            decoupling_suitability={
                "source": "partial",
                "steady_effort": True,
                "homogeneous_terrain": True,
            },
        )
    with pytest.raises(RuntimeError, match="source must be a non-empty string"):
        await _invoke(
            server,
            "get_activity_analysis",
            activity_id=stored.id,
            decoupling_suitability={
                "source": "   ",
                "steady_effort": True,
                "homogeneous_terrain": True,
                "no_intervals": True,
            },
        )
    with pytest.raises(RuntimeError, match="boolean true"):
        await _invoke(
            server,
            "get_activity_analysis",
            activity_id=stored.id,
            decoupling_suitability={
                "source": "guessed",
                "steady_effort": True,
                "homogeneous_terrain": False,
                "no_intervals": True,
            },
        )


# ---------------------------------------------------------------------------
# Bounded stream evidence and intensity reads
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fitness_trends_bounds_failed_reads_and_shares_budget_across_windows(
    migrated_db: SQLiteRepository,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(performance_service_module, "STEADY_EVIDENCE_MAX_READS_PER_WINDOW", 2)
    earlier_dates = [date(2026, 1, day) for day in (2, 3, 4, 5, 6)]
    later_date = date(2026, 2, 20)
    activities = [
        _activity(
            external_id=f"budget-{day.isoformat()}",
            start_time=datetime(day.year, day.month, day.day, 8, 0, tzinfo=UTC),
            duration=1800,
            distance=6000.0,
            elevation_gain=50.0,
            average_speed=3.0,
        )
        for day in [*earlier_dates, later_date]
    ]
    # Only the later-window activity has streams. Earlier reads fail, which
    # must not extend the budget; a newest-only loop would starve this window.
    await _seed_page(
        migrated_db,
        activities,
        {
            f"budget-{later_date.isoformat()}": _steady_streams(
                datetime(later_date.year, later_date.month, later_date.day, 8, 0, tzinfo=UTC)
            )
        },
    )

    payload = await _invoke(
        _make_server(migrated_db),
        "get_fitness_trends",
        start=TREND_START.isoformat(),
        end=TREND_END.isoformat(),
    )

    assert payload["steady_evidence_attempted_read_count"] == 3
    assert payload["steady_evidence_evaluated_activity_count"] == 1
    assert payload["steady_evidence_unavailable_activity_count"] == 2
    assert payload["steady_evidence_budget_skipped_activity_count"] == 3
    assert payload["steady_evidence_out_of_scope_activity_count"] == 0
    assert "steady_evidence_read_budget_exhausted" in payload["steady_evidence_warnings"]
    cohort = payload["cohorts"][0]
    assert cohort["earlier"]["steady_verified_sample_count"] == 0
    assert cohort["later"]["steady_verified_sample_count"] == 1


@pytest.mark.asyncio
async def test_fitness_trends_applies_filters_before_stream_reads(
    migrated_db: SQLiteRepository,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(performance_service_module, "STEADY_EVIDENCE_MAX_READS_PER_WINDOW", 1)
    earlier_ride = datetime(2026, 1, 2, 8, 0, tzinfo=UTC)
    earlier_run = datetime(2026, 1, 3, 8, 0, tzinfo=UTC)
    later_run = datetime(2026, 2, 20, 8, 0, tzinfo=UTC)
    await _seed_page(
        migrated_db,
        [
            _activity(
                external_id="scope-ride",
                start_time=earlier_ride,
                duration=1800,
                distance=6000.0,
                activity_type="ride",
            ),
            _activity(
                external_id="scope-run-early",
                start_time=earlier_run,
                duration=1800,
                distance=6000.0,
                elevation_gain=50.0,
            ),
            _activity(
                external_id="scope-run-late",
                start_time=later_run,
                duration=1800,
                distance=6000.0,
                elevation_gain=50.0,
            ),
        ],
        {
            "scope-ride": _steady_streams(earlier_ride),
            "scope-run-early": _steady_streams(earlier_run),
            "scope-run-late": _steady_streams(later_run),
        },
    )

    payload = await _invoke(
        _make_server(migrated_db),
        "get_fitness_trends",
        start=TREND_START.isoformat(),
        end=TREND_END.isoformat(),
        category="running",
    )

    assert payload["steady_evidence_out_of_scope_activity_count"] == 1
    assert payload["steady_evidence_attempted_read_count"] == 2
    assert payload["steady_evidence_evaluated_activity_count"] == 2
    assert payload["steady_evidence_budget_skipped_activity_count"] == 0
    cohort = payload["cohorts"][0]
    assert cohort["earlier"]["steady_verified_sample_count"] == 1
    assert cohort["later"]["steady_verified_sample_count"] == 1


@pytest.mark.asyncio
async def test_intensity_distribution_bounds_stream_reads(
    migrated_db: SQLiteRepository,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(performance_service_module, "INTENSITY_MAX_STREAM_READS", 1)
    await _seed_hr_zones(migrated_db)
    first = datetime(2026, 1, 5, 8, 0, tzinfo=UTC)
    second = datetime(2026, 1, 6, 8, 0, tzinfo=UTC)
    await _seed_page(
        migrated_db,
        [
            _activity(
                external_id="intensity-budget-1", start_time=first, duration=60, distance=200
            ),
            _activity(
                external_id="intensity-budget-2", start_time=second, duration=60, distance=200
            ),
        ],
        {
            "intensity-budget-1": _constant_stream(first, value=120.0, sample_type="hr"),
            "intensity-budget-2": _constant_stream(second, value=150.0, sample_type="hr"),
        },
    )

    payload = await _invoke(
        _make_server(migrated_db),
        "get_intensity_distribution",
        start="2026-01-01",
        end="2026-01-31",
        sport="running",
        group_by="calendar_week",
    )

    assert payload["activity_count"] == 2
    assert payload["stream_read_count"] == 1
    assert payload["stream_selection_basis"] == "evenly_spaced_running_activities"
    assert payload["stream_budget_excluded_activity_count"] == 1
    assert "intensity_stream_read_budget_exhausted" in payload["missing_data"]
    group = payload["groups"][0]
    assert group["stream_budget_excluded_activity_count"] == 1
    distribution = group["distributions"][0]
    # One evenly selected activity is read; the other is kept as budget-not-read
    # with its duration visible, and coverage is suppressed for the bucket.
    assert distribution["known_seconds"] == pytest.approx(60.0)
    assert distribution["unobserved_seconds"] == pytest.approx(60.0)
    assert distribution["coverage"] is None
    assert "stream_read_budget_excluded" in distribution["missing_data"]
    assert "no_stream" not in distribution["missing_data"]
    # With two running activities and one read, the middle item is the later
    # one (150 bpm), not the oldest.
    assert [zone["seconds"] for zone in distribution["zone_times"]] == [
        pytest.approx(0.0),
        pytest.approx(60.0),
    ]


@pytest.mark.asyncio
async def test_intensity_calendar_week_buckets_clip_to_observed_bounds(
    migrated_db: SQLiteRepository,
) -> None:
    """Calendar-week groups never advertise days outside the observed range."""
    fixed_today = date(2026, 2, 11)  # Wednesday
    await _seed_hr_zones(migrated_db)
    early = datetime(2026, 2, 4, 8, 0, tzinfo=UTC)  # prior week
    current = datetime(2026, 2, 11, 8, 0, tzinfo=UTC)  # week containing today
    await _seed_page(
        migrated_db,
        [
            _activity(external_id="clip-week-early", start_time=early, duration=60, distance=200),
            _activity(
                external_id="clip-week-current", start_time=current, duration=60, distance=200
            ),
        ],
        {
            "clip-week-early": _constant_stream(early, value=120.0, sample_type="hr"),
            "clip-week-current": _constant_stream(current, value=150.0, sample_type="hr"),
        },
    )

    payload = await _invoke(
        _make_server_with_clock(migrated_db, fixed_today),
        "get_intensity_distribution",
        start="2026-02-04",
        end="2026-02-28",
        sport="running",
        group_by="calendar_week",
    )

    assert payload["observed_end"] == fixed_today.isoformat()
    groups = {group["start_date"]: group for group in payload["groups"]}
    # The first partial week is clipped to the requested start, not Monday Feb 2.
    assert groups["2026-02-04"]["end_date"] == "2026-02-08"
    # The week containing today is clipped to the observed end, not Sunday Feb 15.
    assert groups["2026-02-09"]["end_date"] == fixed_today.isoformat()
    assert all(group["end_date"] <= payload["observed_end"] for group in payload["groups"])


@pytest.mark.asyncio
async def test_intensity_calendar_month_buckets_clip_to_observed_bounds(
    migrated_db: SQLiteRepository,
) -> None:
    """Calendar-month groups never advertise days outside the observed range."""
    fixed_today = date(2026, 2, 11)
    await _seed_hr_zones(migrated_db)
    run_start = datetime(2026, 2, 5, 8, 0, tzinfo=UTC)
    await _seed_page(
        migrated_db,
        [_activity(external_id="clip-month-run", start_time=run_start, duration=60, distance=200)],
        {"clip-month-run": _constant_stream(run_start, value=120.0, sample_type="hr")},
    )

    payload = await _invoke(
        _make_server_with_clock(migrated_db, fixed_today),
        "get_intensity_distribution",
        start="2026-02-04",
        end="2026-03-31",
        sport="running",
        group_by="calendar_month",
    )

    assert len(payload["groups"]) == 1
    group = payload["groups"][0]
    assert group["start_date"] == "2026-02-04"
    assert group["end_date"] == fixed_today.isoformat()


@pytest.mark.asyncio
async def test_intensity_non_running_activities_do_not_consume_stream_budget(
    migrated_db: SQLiteRepository,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(performance_service_module, "INTENSITY_MAX_STREAM_READS", 2)
    await _seed_hr_zones(migrated_db)
    ride = datetime(2026, 1, 4, 8, 0, tzinfo=UTC)
    run_one = datetime(2026, 1, 5, 8, 0, tzinfo=UTC)
    run_two = datetime(2026, 1, 6, 8, 0, tzinfo=UTC)
    await _seed_page(
        migrated_db,
        [
            _activity(
                external_id="budget-ride",
                start_time=ride,
                duration=60,
                distance=200,
                activity_type="ride",
            ),
            _activity(external_id="budget-run-1", start_time=run_one, duration=60, distance=200),
            _activity(external_id="budget-run-2", start_time=run_two, duration=60, distance=200),
        ],
        {
            "budget-run-1": _constant_stream(run_one, value=120.0, sample_type="hr"),
            "budget-run-2": _constant_stream(run_two, value=150.0, sample_type="hr"),
        },
    )

    payload = await _invoke(
        _make_server(migrated_db),
        "get_intensity_distribution",
        start="2026-01-01",
        end="2026-01-31",
        group_by="calendar_day",
    )

    assert payload["activity_count"] == 3
    assert payload["stream_read_count"] == 2
    assert payload["stream_budget_excluded_activity_count"] == 0
    assert "intensity_stream_read_budget_exhausted" not in payload["missing_data"]
    cycling_distributions = [
        distribution
        for group in payload["groups"]
        for distribution in group["distributions"]
        if distribution["sport"] == "cycling"
    ]
    assert len(cycling_distributions) == 1
    assert "no_stream" in cycling_distributions[0]["missing_data"]
    assert cycling_distributions[0]["unobserved_seconds"] == pytest.approx(60.0)


@pytest.mark.asyncio
async def test_fitness_trends_budget_sampling_retains_unknown_population(
    migrated_db: SQLiteRepository,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(performance_service_module, "STEADY_EVIDENCE_MAX_READS_PER_WINDOW", 3)
    earlier = {
        date(2026, 1, 5): 330.0,
        date(2026, 1, 10): 330.0,
        date(2026, 1, 15): 330.0,
        date(2026, 1, 20): 330.0,
    }
    later = {
        date(2026, 2, 5): 320.0,
        date(2026, 2, 10): 320.0,
        date(2026, 2, 15): 320.0,
    }
    await _seed_trend_activities(migrated_db, pace_by_date={**earlier, **later}, with_streams=True)

    payload = await _invoke(
        _make_server_with_clock(migrated_db, date(2026, 3, 1)),
        "get_fitness_trends",
        start=TREND_START.isoformat(),
        end=TREND_END.isoformat(),
    )

    assert payload["steady_evidence_attempted_read_count"] == 6
    assert payload["steady_evidence_evaluated_activity_count"] == 6
    assert payload["steady_evidence_budget_skipped_activity_count"] == 1
    assert payload["steady_evidence_sampling_fraction"] == pytest.approx(6 / 7)
    assert "steady_evidence_sampled_subset" in payload["steady_evidence_warnings"]
    # The sampled-out row stays in the population as unknown evidence. The
    # full mixed cohort cannot claim sufficient evidence, but the separately
    # qualified verified-steady subset still can when each window keeps the
    # minimum number of evaluated steady runs.
    cohort = payload["cohorts"][0]
    assert cohort["earlier"]["sample_size"] == 4
    assert cohort["earlier"]["steady_verified_sample_count"] == 3
    assert cohort["earlier"]["steady_unknown_sample_count"] == 1
    assert cohort["later"]["sample_size"] == 3
    assert cohort["sufficient_evidence"] is False
    assert cohort["direction"] is None
    subset = cohort["verified_steady_subset"]
    assert subset["sufficient_evidence"] is True
    assert subset["direction"] == "faster"
    assert subset["earlier"]["sample_size"] == 3
    assert subset["later"]["sample_size"] == 3
    assert subset["population_earlier"]["steady_unknown_sample_count"] == 1
    assert payload["sufficient_evidence"] is False


@pytest.mark.asyncio
async def test_fitness_trends_budget_sampled_subset_is_disclosed_and_bounded(
    migrated_db: SQLiteRepository,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Budget sampling limits the steady subset without hiding the population."""
    monkeypatch.setattr(performance_service_module, "STEADY_EVIDENCE_MAX_READS_PER_WINDOW", 2)
    earlier = {date(2026, 1, day): 330.0 for day in (5, 10, 15, 20)}
    later = {date(2026, 2, day): 320.0 for day in (5, 10, 15, 20)}
    await _seed_trend_activities(migrated_db, pace_by_date={**earlier, **later}, with_streams=True)

    payload = await _invoke(
        _make_server_with_clock(migrated_db, date(2026, 3, 1)),
        "get_fitness_trends",
        start=TREND_START.isoformat(),
        end=TREND_END.isoformat(),
    )

    cohort = payload["cohorts"][0]
    subset = cohort["verified_steady_subset"]
    assert cohort["earlier"]["sample_size"] == 4
    assert cohort["earlier"]["steady_unknown_sample_count"] == 2
    assert subset["earlier"]["sample_size"] == 2
    assert subset["later"]["sample_size"] == 2
    # Two evaluated steady runs per window cannot meet the minimum sample.
    assert subset["sufficient_evidence"] is False
    assert subset["direction"] is None
    assert "insufficient_earlier_samples" in subset["insufficient_reasons"]
    assert "insufficient_later_samples" in subset["insufficient_reasons"]
    assert subset["population_earlier"]["steady_unknown_sample_count"] == 2
    assert "steady_evidence_sampled_subset" in payload["steady_evidence_warnings"]


# ---------------------------------------------------------------------------
# Athlete-local observed range for standalone reads
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_intensity_distribution_excludes_future_activity_and_reports_bounds(
    migrated_db: SQLiteRepository,
) -> None:
    fixed_today = date(2026, 2, 10)
    await _seed_page(
        migrated_db,
        [
            _activity(
                external_id="observed-run",
                start_time=datetime(2026, 2, 5, 8, 0, tzinfo=UTC),
                duration=1800,
                distance=6000.0,
            ),
            _activity(
                external_id="future-run",
                start_time=datetime(2026, 2, 20, 8, 0, tzinfo=UTC),
                duration=1800,
                distance=90_000.0,
            ),
        ],
    )

    payload = await _invoke(
        _make_server_with_clock(migrated_db, fixed_today),
        "get_intensity_distribution",
        start="2026-02-01",
        end="2026-02-28",
        group_by="none",
    )

    assert payload["start"] == "2026-02-01"
    assert payload["end"] == "2026-02-28"
    assert payload["observed_start"] == "2026-02-01"
    assert payload["observed_end"] == fixed_today.isoformat()
    assert payload["activity_count"] == 1
    assert payload["future_activity_excluded_count"] == 1
    assert "future_dated_evidence_excluded" in payload["warnings"]
    group = payload["groups"][0]
    assert group["start_date"] == "2026-02-01"
    assert group["end_date"] == fixed_today.isoformat()


@pytest.mark.asyncio
async def test_intensity_distribution_wholly_future_range_is_safe(
    migrated_db: SQLiteRepository,
) -> None:
    fixed_today = date(2026, 2, 10)
    await _seed_page(
        migrated_db,
        [
            _activity(
                external_id="still-future-run",
                start_time=datetime(2026, 3, 5, 8, 0, tzinfo=UTC),
                distance=6000.0,
            )
        ],
    )

    payload = await _invoke(
        _make_server_with_clock(migrated_db, fixed_today),
        "get_intensity_distribution",
        start="2026-03-01",
        end="2026-03-31",
    )

    assert payload["start"] == "2026-03-01"
    assert payload["end"] == "2026-03-31"
    assert payload["observed_start"] is None
    assert payload["observed_end"] is None
    assert payload["activity_count"] == 0
    assert payload["groups"] == []
    assert payload["future_activity_excluded_count"] == 1
    assert "requested_range_not_yet_observed" in payload["warnings"]
    assert "future_dated_evidence_excluded" in payload["warnings"]


@pytest.mark.asyncio
async def test_fitness_trends_clip_future_days_and_split_observed_range(
    migrated_db: SQLiteRepository,
) -> None:
    fixed_today = date(2026, 2, 14)
    earlier = {date(2026, 1, 2): 330.0, date(2026, 1, 3): 330.0, date(2026, 1, 4): 330.0}
    later = {
        date(2026, 2, 10): 320.0,
        date(2026, 2, 11): 320.0,
        date(2026, 2, 12): 320.0,
    }
    future = {date(2026, 2, 25): 250.0}
    await _seed_trend_activities(
        migrated_db,
        pace_by_date={**earlier, **later, **future},
        with_streams=True,
    )

    payload = await _invoke(
        _make_server_with_clock(migrated_db, fixed_today),
        "get_fitness_trends",
        start=TREND_START.isoformat(),
        end=TREND_END.isoformat(),
    )

    assert payload["start"] == TREND_START.isoformat()
    assert payload["end"] == TREND_END.isoformat()
    assert payload["observed_start"] == TREND_START.isoformat()
    assert payload["observed_end"] == fixed_today.isoformat()
    # The split is the midpoint of the observed interval, not the requested one.
    assert payload["comparison_split_date"] == "2026-01-23"
    assert payload["future_activity_excluded_count"] == 1
    assert "future_dated_evidence_excluded" in payload["warnings"]
    cohort = payload["cohorts"][0]
    assert cohort["earlier"]["sample_size"] == 3
    assert cohort["later"]["sample_size"] == 3
    assert cohort["direction"] == "faster"
    assert payload["steady_evidence_attempted_read_count"] == 6


@pytest.mark.asyncio
async def test_fitness_trends_wholly_future_range_is_safe(
    migrated_db: SQLiteRepository,
) -> None:
    fixed_today = date(2026, 2, 14)
    await _seed_trend_activities(
        migrated_db,
        pace_by_date={date(2026, 3, 5): 320.0},
        with_streams=True,
    )

    payload = await _invoke(
        _make_server_with_clock(migrated_db, fixed_today),
        "get_fitness_trends",
        start="2026-03-01",
        end="2026-03-31",
    )

    assert payload["observed_start"] is None
    assert payload["observed_end"] is None
    assert payload["comparison_split_date"] is None
    assert payload["cohorts"] == []
    assert payload["future_activity_excluded_count"] == 1
    assert "no_qualifying_cohorts" in payload["insufficient_reasons"]
    assert "requested_range_not_yet_observed" in payload["warnings"]


@pytest.mark.asyncio
async def test_personal_bests_exclude_future_activity_and_race_result(
    migrated_db: SQLiteRepository,
) -> None:
    fixed_today = date(2026, 5, 1)
    past_goal = await migrated_db.save_goal(
        Goal(
            event="Past 5k",
            goal_type="race",
            target_date=date(2026, 4, 15),
            distance_m=5000.0,
            official_distance_m=5000.0,
            distance_source="official",
            status="active",
            category="running",
        )
    )
    assert past_goal.id is not None
    await migrated_db.save_race_result(
        RaceResult(
            goal_id=past_goal.id,
            completion_status="finished",
            elapsed_time_s=1300,
            source="official_results",
            recorded_at=datetime(2026, 4, 16, 9, 0, tzinfo=UTC),
        )
    )
    future_goal = await migrated_db.save_goal(
        Goal(
            event="Future 5k",
            goal_type="race",
            target_date=date(2026, 6, 15),
            distance_m=5000.0,
            official_distance_m=5000.0,
            distance_source="official",
            status="active",
            category="running",
        )
    )
    assert future_goal.id is not None
    await migrated_db.save_race_result(
        RaceResult(
            goal_id=future_goal.id,
            completion_status="finished",
            elapsed_time_s=1100,
            source="official_results",
            recorded_at=datetime(2026, 5, 2, 9, 0, tzinfo=UTC),
        )
    )
    await migrated_db.save_race_result(
        RaceResult(
            goal_id=future_goal.id,
            completion_status="dnf",
            source="manual",
            recorded_at=datetime(2026, 5, 3, 9, 0, tzinfo=UTC),
        )
    )
    await _seed_page(
        migrated_db,
        [
            _activity(
                external_id="past-10k",
                start_time=datetime(2026, 4, 1, 8, 0, tzinfo=UTC),
                duration=3000,
                distance=10000.0,
                average_speed=1000.0 / 300.0,
            ),
            _activity(
                external_id="future-10k",
                start_time=datetime(2026, 6, 1, 8, 0, tzinfo=UTC),
                duration=2500,
                distance=10000.0,
                average_speed=1000.0 / 250.0,
            ),
        ],
    )

    payload = await _invoke(
        _make_server_with_clock(migrated_db, fixed_today),
        "get_personal_bests",
        start="2026-01-01",
        end="2026-12-31",
    )

    assert payload["start"] == "2026-01-01"
    assert payload["end"] == "2026-12-31"
    assert payload["observed_start"] == "2026-01-01"
    assert payload["observed_end"] == fixed_today.isoformat()
    assert payload["future_activity_excluded_count"] == 1
    # Counts result rows, not distinct goals: the future goal has two rows.
    assert payload["future_result_excluded_count"] == 2
    assert "future_dated_evidence_excluded" in payload["warnings"]
    assert [entry["external_id"] for entry in payload["benchmarks"]] == ["past-10k"]
    assert payload["benchmarks"][0]["pace_s_per_km"] == pytest.approx(300.0)
    assert [entry["goal_id"] for entry in payload["official_benchmarks"]] == [past_goal.id]


@pytest.mark.asyncio
async def test_personal_bests_include_activity_at_athlete_local_today(
    migrated_db: SQLiteRepository,
) -> None:
    fixed_today = date(2026, 5, 1)
    await _seed_page(
        migrated_db,
        [
            _activity(
                external_id="today-boundary-10k",
                start_time=datetime(2026, 5, 1, 0, 0, tzinfo=UTC),
                duration=3000,
                distance=10000.0,
                average_speed=1000.0 / 300.0,
            )
        ],
    )

    payload = await _invoke(
        _make_server_with_clock(migrated_db, fixed_today),
        "get_personal_bests",
        start="2026-01-01",
        end="2026-12-31",
    )

    assert [entry["external_id"] for entry in payload["benchmarks"]] == ["today-boundary-10k"]
    assert payload["future_activity_excluded_count"] == 0
    assert payload["warnings"] == []


@pytest.mark.asyncio
async def test_standalone_observed_windows_match_progress_report(
    migrated_db: SQLiteRepository,
) -> None:
    fixed_today = date(2026, 2, 10)
    await _seed_hr_zones(migrated_db)
    start_time = datetime(2026, 2, 3, 8, 0, tzinfo=UTC)
    await _seed_page(
        migrated_db,
        [
            _activity(
                external_id="report-window-run",
                start_time=start_time,
                duration=1800,
                distance=6000.0,
                average_speed=1000.0 / 300.0,
            )
        ],
        {"report-window-run": _steady_streams(start_time)},
    )
    # A future result must not lift the report's benchmark window.
    goal = await migrated_db.save_goal(
        Goal(
            event="Later 10k",
            goal_type="race",
            target_date=date(2026, 3, 20),
            distance_m=10000.0,
            official_distance_m=10000.0,
            distance_source="official",
            status="active",
            category="running",
        )
    )
    assert goal.id is not None
    await migrated_db.save_race_result(
        RaceResult(
            goal_id=goal.id,
            completion_status="finished",
            elapsed_time_s=2400,
            source="official_results",
            recorded_at=datetime(2026, 2, 1, 9, 0, tzinfo=UTC),
        )
    )
    server = _make_server_with_clock(migrated_db, fixed_today)
    report = await _invoke(
        server,
        "get_progress_report",
        start="2026-02-01",
        end="2026-02-28",
    )
    intensity = await _invoke(
        server,
        "get_intensity_distribution",
        start="2026-02-01",
        end=report["current"]["observed_end"],
        group_by="none",
    )
    bests = await _invoke(
        server,
        "get_personal_bests",
        start="2026-02-01",
        end=report["current"]["observed_end"],
    )

    assert report["current"]["observed_end"] == fixed_today.isoformat()
    assert intensity["observed_end"] == report["current"]["observed_end"]
    assert bests["observed_end"] == report["current"]["observed_end"]
    assert intensity["activity_count"] == report["intensity"]["payload"]["activity_count"]
    report_bests = report["benchmarks"]["payload"]["current"]["personal_bests"]
    assert bests["benchmarks"] == report_bests["benchmarks"]
    assert bests["official_benchmarks"] == report_bests["official_benchmarks"]


def test_fitness_trend_candidate_rejects_nonfinite_metrics() -> None:
    base = {
        "external_id": "nonfinite",
        "start_time": ANALYSIS_START,
        "duration": 1800,
        "distance": 6000.0,
        "elevation_gain": 50.0,
        "average_hr": 150,
        "average_speed": 3.0,
    }
    valid = replace(_activity(**base), id=1)
    valid_row = PerformanceService._activity_summary(valid)
    assert PerformanceService._is_fitness_trend_candidate(valid, valid_row, None) is True

    cases = [
        replace(valid, distance=float("inf")),
        replace(valid, distance=float("nan")),
        replace(valid, average_speed=float("inf")),
        replace(valid, average_speed=None, average_pace=float("inf")),
        replace(valid, average_hr=float("inf")),
    ]
    for activity in cases:
        row = PerformanceService._activity_summary(activity)
        assert PerformanceService._is_fitness_trend_candidate(activity, row, None) is False


@pytest.mark.asyncio
async def test_route_reason_absent_for_non_running_activity(
    migrated_db: SQLiteRepository,
) -> None:
    activity = _activity(
        external_id="ride-analysis",
        start_time=ANALYSIS_START,
        duration=1800,
        distance=20000.0,
        activity_type="ride",
    )
    await _seed_page(migrated_db, [activity])
    stored = await migrated_db.get_activity_by_source("intervals", "ride-analysis")
    assert stored is not None and stored.id is not None

    payload = await _invoke(
        _make_server(migrated_db),
        "get_activity_analysis",
        activity_id=stored.id,
    )

    reasons = payload["eligibility"]["reasons"]
    assert "unsupported_sport_for_streams" in reasons
    assert "decoupling_activity_route_evidence_unavailable" not in reasons


@pytest.mark.asyncio
async def test_fitness_trends_keep_multiple_cohorts_independently_reported(
    migrated_db: SQLiteRepository,
) -> None:
    activities: list[Activity] = []
    streams: dict[str, RunStreams] = {}
    for activity_type, earlier_pace, later_pace in (
        ("run", 330.0, 320.0),
        ("trailrun", 360.0, 360.0),
    ):
        for day in (date(2026, 1, 5), date(2026, 1, 10), date(2026, 1, 15)):
            start = datetime(day.year, day.month, day.day, 8, 0, tzinfo=UTC)
            activities.append(
                _activity(
                    external_id=f"{activity_type}-{day.isoformat()}",
                    start_time=start,
                    duration=1800,
                    distance=6000.0,
                    elevation_gain=50.0,
                    average_speed=1000.0 / earlier_pace,
                    activity_type=activity_type,
                )
            )
            streams[f"{activity_type}-{day.isoformat()}"] = _steady_streams(
                start, pace=earlier_pace
            )
        for day in (date(2026, 2, 5), date(2026, 2, 10), date(2026, 2, 15)):
            start = datetime(day.year, day.month, day.day, 8, 0, tzinfo=UTC)
            activities.append(
                _activity(
                    external_id=f"{activity_type}-{day.isoformat()}",
                    start_time=start,
                    duration=1800,
                    distance=6000.0,
                    elevation_gain=50.0,
                    average_speed=1000.0 / later_pace,
                    activity_type=activity_type,
                )
            )
            streams[f"{activity_type}-{day.isoformat()}"] = _steady_streams(start, pace=later_pace)
    await _seed_page(migrated_db, activities, streams)

    payload = await _invoke(
        _make_server(migrated_db),
        "get_fitness_trends",
        start=TREND_START.isoformat(),
        end=TREND_END.isoformat(),
    )

    assert payload["sufficient_evidence"] is True
    assert payload["steady_evidence_budget_skipped_activity_count"] == 0
    by_type = {cohort["activity_type"]: cohort for cohort in payload["cohorts"]}
    assert set(by_type) == {"run", "trailrun"}
    assert by_type["run"]["sufficient_evidence"] is True
    assert by_type["run"]["direction"] == "faster"
    assert by_type["trailrun"]["sufficient_evidence"] is True
    assert by_type["trailrun"]["direction"] == "unchanged"


@pytest.mark.asyncio
async def test_intensity_suppresses_coverage_only_in_sampled_out_buckets(
    migrated_db: SQLiteRepository,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(performance_service_module, "INTENSITY_MAX_STREAM_READS", 1)
    await _seed_hr_zones(migrated_db)
    days = [datetime(2026, 1, day, 8, 0, tzinfo=UTC) for day in (5, 6, 7)]
    await _seed_page(
        migrated_db,
        [
            _activity(
                external_id=f"bucket-{day.day}",
                start_time=day,
                duration=60,
                distance=200,
            )
            for day in days
        ],
        {f"bucket-{day.day}": _constant_stream(day, value=120.0, sample_type="hr") for day in days},
    )

    payload = await _invoke(
        _make_server(migrated_db),
        "get_intensity_distribution",
        start="2026-01-01",
        end="2026-01-31",
        sport="running",
        group_by="calendar_day",
    )

    assert payload["activity_count"] == 3
    assert payload["stream_read_count"] == 1
    assert payload["stream_budget_excluded_activity_count"] == 2
    by_day = {group["start_date"]: group for group in payload["groups"]}
    # Even selection picks the middle day; its bucket is fully sampled.
    middle = by_day["2026-01-06"]
    assert middle["stream_budget_excluded_activity_count"] == 0
    assert middle["distributions"][0]["coverage"] == pytest.approx(1.0)
    assert "stream_read_budget_excluded" not in middle["distributions"][0]["missing_data"]
    for day in ("2026-01-05", "2026-01-07"):
        group = by_day[day]
        assert group["stream_budget_excluded_activity_count"] == 1
        distribution = group["distributions"][0]
        assert distribution["coverage"] is None
        assert "stream_read_budget_excluded" in distribution["missing_data"]
        assert "no_stream" not in distribution["missing_data"]
        assert distribution["unobserved_seconds"] == pytest.approx(60.0)


# ---------------------------------------------------------------------------
# Race-result correction, retraction and retry (Phase 3 F1/F4 corrective pass)
# ---------------------------------------------------------------------------


def _running_race_goal(target_date: date) -> Goal:
    return Goal(
        event="Correction race",
        goal_type="race",
        target_date=target_date,
        distance_m=10_000.0,
        official_distance_m=10_000.0,
        distance_source="official",
        status="active",
        category="running",
        terrain="road",
    )


@pytest.mark.asyncio
async def test_correct_race_result_tool_attaches_late_activity_and_clears_values(
    migrated_db: SQLiteRepository,
) -> None:
    goal = await migrated_db.save_goal(_running_race_goal(date(2026, 11, 1)))
    assert goal.id is not None
    activity = _activity(
        external_id="late-race-import",
        start_time=datetime(2026, 11, 1, 9, 0, tzinfo=UTC),
        distance=10_050.0,
        duration=3_000,
    )
    await _seed_page(migrated_db, [activity])
    stored = await migrated_db.get_activity_by_source("intervals", "late-race-import")
    assert stored is not None and stored.id is not None
    server = _make_server(migrated_db)

    reported = await _invoke(
        server,
        "link_race_result",
        goal_id=goal.id,
        completion_status="finished",
        elapsed_time_s=3_100,
        official_result="mistaken label",
        notes="entered before sync",
    )
    corrected = await _invoke(
        server,
        "correct_race_result",
        goal_id=goal.id,
        result_id=reported["id"],
        patch={"activity_id": stored.id, "elapsed_time_s": None, "official_result": None},
        reason="official time was wrong; activity imported later",
    )

    assert corrected["id"] == reported["id"]
    assert corrected["activity_source"] == "intervals"
    assert corrected["external_activity_id"] == "late-race-import"
    assert corrected["elapsed_time_s"] is None
    assert corrected["official_result"] is None
    assert corrected["notes"] == "entered before sync"
    assert corrected["correction_reason"] == "official time was wrong; activity imported later"
    assert corrected["corrected_at"] is not None
    assert "invalidated_at" in corrected and corrected["invalidated_at"] is None


@pytest.mark.asyncio
async def test_retract_race_result_tool_excludes_benchmark_and_keeps_history(
    migrated_db: SQLiteRepository,
) -> None:
    goal = await migrated_db.save_goal(_running_race_goal(date(2026, 11, 1)))
    assert goal.id is not None
    server = _make_server(migrated_db)

    mistaken = await _invoke(
        server,
        "link_race_result",
        goal_id=goal.id,
        completion_status="finished",
        elapsed_time_s=2_400,
        source="manual",
        is_primary=True,
    )
    valid = await _invoke(
        server,
        "link_race_result",
        goal_id=goal.id,
        completion_status="finished",
        elapsed_time_s=3_000,
        source="manual",
    )

    retracted = await _invoke(
        server,
        "retract_race_result",
        goal_id=goal.id,
        result_id=mistaken["id"],
        reason="duplicate entry with the wrong time",
    )
    assert retracted["invalidated_at"] is not None
    assert retracted["invalidation_reason"] == "duplicate entry with the wrong time"
    assert retracted["is_primary"] is False

    bests = await _invoke(server, "get_personal_bests", start="2026-01-01", end="2026-12-31")
    assert [entry["elapsed_time_s"] for entry in bests["official_benchmarks"]] == [3_000]

    retrospective = await _invoke(server, "get_race_retrospective", goal_id=goal.id)
    assert retrospective["selected_result"]["id"] == valid["id"]
    assert len(retrospective["results"]) == 2
    invalidated = [row for row in retrospective["results"] if row["invalidated_at"] is not None]
    assert [row["id"] for row in invalidated] == [mistaken["id"]]
    assert any("retracted results" in limitation for limitation in retrospective["limitations"])


@pytest.mark.asyncio
async def test_link_race_result_tool_idempotency_key_replays_and_rejects_conflict(
    migrated_db: SQLiteRepository,
) -> None:
    goal = await migrated_db.save_goal(_running_race_goal(date(2026, 11, 1)))
    assert goal.id is not None
    server = _make_server(migrated_db)
    payload = {
        "goal_id": goal.id,
        "completion_status": "finished",
        "elapsed_time_s": 3_000,
        "idempotency_key": "mcp-reported-retry",
    }

    first = await _invoke(server, "link_race_result", **payload)
    second = await _invoke(server, "link_race_result", **payload)
    assert first["id"] == second["id"]
    assert len(await migrated_db.list_race_results(goal.id)) == 1

    with pytest.raises(RuntimeError, match="idempotency key"):
        await _invoke(
            server,
            "link_race_result",
            goal_id=goal.id,
            completion_status="finished",
            elapsed_time_s=3_100,
            idempotency_key="mcp-reported-retry",
        )


@pytest.mark.asyncio
async def test_correct_race_result_tool_rejects_reserved_identity_keys(
    migrated_db: SQLiteRepository,
) -> None:
    """The MCP boundary must not accept the raw activity identity pair."""
    goal = await migrated_db.save_goal(_running_race_goal(date(2026, 11, 1)))
    assert goal.id is not None
    server = _make_server(migrated_db)
    reported = await _invoke(
        server,
        "link_race_result",
        goal_id=goal.id,
        completion_status="finished",
        elapsed_time_s=3_000,
    )

    with pytest.raises(RuntimeError, match="reserved"):
        await _invoke(
            server,
            "correct_race_result",
            goal_id=goal.id,
            result_id=reported["id"],
            patch={"activity_source": "intervals", "external_activity_id": "not-imported"},
        )

    retrospective = await _invoke(server, "get_race_retrospective", goal_id=goal.id)
    assert retrospective["results"][0]["activity_source"] is None
