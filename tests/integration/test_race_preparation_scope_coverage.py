"""Offline integration coverage for race-preparation scope and source coverage.

Exercises the real SQLite repository and FastMCP adapter with synthetic rows.
Covers running applicability, non-running and unknown categories, clean source
interval full/partial/unknown states, known rest versus an unknown week, missing
metrics, and retrospective evidence after later imports. No live data.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from pacebase.adapters.gpx.parser import SafeGpxParser  # type: ignore[import-untyped]
from pacebase.adapters.mcp.server import create_server  # type: ignore[import-untyped]
from pacebase.adapters.sqlite.repositories import SQLiteRepository  # type: ignore[import-untyped]
from pacebase.application.performance_service import (  # type: ignore[import-untyped]
    PerformanceService,
)
from pacebase.application.query_service import QueryService  # type: ignore[import-untyped]
from pacebase.domain.entities import Activity, Goal  # type: ignore[import-untyped]

UTC_ZONE = ZoneInfo("UTC")
TODAY = date(2026, 8, 15)
RACE = date(2026, 9, 12)  # 28 days after TODAY


def _activity(
    external_id: str,
    *,
    offset: int,
    distance: float | None = 10_000.0,
    ascent: float | None = 100.0,
    activity_type: str = "run",
    base: date = TODAY,
) -> Activity:
    day = base + timedelta(days=offset)
    return Activity(
        source="intervals",
        external_id=external_id,
        activity_type=activity_type,
        start_time=datetime(day.year, day.month, day.day, 8, 0, tzinfo=UTC),
        duration=3600,
        distance=distance,
        elevation_gain=ascent,
    )


def _goal(
    *,
    target_date: date,
    distance_m: float | None = 50_000.0,
    ascent_m: float | None = 0.0,
    terrain: str | None = "road",
    category: str | None = "running",
    event: str = "Synthetic race",
) -> Goal:
    return Goal(
        event=event,
        goal_type="race",
        target_date=target_date,
        distance_m=distance_m,
        ascent_m=ascent_m,
        status="active",
        priority="A",
        terrain=terrain,
        category=category,
    )


async def _seed_page(
    repository: SQLiteRepository,
    activities: Sequence[Activity],
) -> None:
    await repository.persist_page(
        raw_payloads=[],
        activities=list(activities),
        wellness=[],
        streams={},
        cursor=None,
    )


async def _cover(
    repository: SQLiteRepository,
    start: date,
    end: date,
    *,
    completed_at: datetime | None = None,
) -> None:
    """Record one clean completed request with an explicit, deterministic end.

    Coverage now derives from the completion instant, so a fixture that covered
    ``end`` must complete *after* ``end``. The default completes at noon the
    next day; same-day partial cases pass a completion earlier on ``end``.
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


def _server(repository: SQLiteRepository, *, today: date = TODAY) -> Any:
    query = QueryService(repository=repository, tz=UTC_ZONE)
    performance = PerformanceService(
        repository=repository,
        gpx_parser=SafeGpxParser(),
        tz=UTC_ZONE,
    )
    performance._today = lambda: today  # type: ignore[method-assign]
    performance._now = lambda: datetime(  # type: ignore[method-assign]
        today.year, today.month, today.day, 12, 0, tzinfo=UTC
    )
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


@pytest.mark.asyncio
async def test_running_road_and_trail_goals_receive_preparation_labels(
    migrated_db: SQLiteRepository,
) -> None:
    await _seed_page(
        migrated_db,
        [
            _activity("road-run", offset=-5, distance=30_000.0, ascent=100.0),
            _activity(
                "trail-run", offset=-6, distance=30_000.0, ascent=800.0, activity_type="trailrun"
            ),
        ],
    )
    await _cover(migrated_db, TODAY - timedelta(days=179), TODAY)
    road = await migrated_db.save_goal(_goal(target_date=RACE, terrain="road", ascent_m=0.0))
    trail = await migrated_db.save_goal(
        _goal(target_date=RACE, terrain="trail", ascent_m=1_000.0, event="Trail race")
    )
    assert road.id is not None and trail.id is not None
    server = _server(migrated_db)

    road_payload = await _invoke(server, "get_race_preparation_evidence", goal_id=road.id)
    trail_payload = await _invoke(server, "get_race_preparation_evidence", goal_id=trail.id)

    assert road_payload["category_applicability"] == "applicable"
    assert road_payload["distance_exposure"]["assessment"] in {"supported", "partial"}
    assert road_payload["terrain_specificity"]["comparable_session_count"] == 1
    assert trail_payload["category_applicability"] == "applicable"
    assert trail_payload["terrain_specificity"]["comparable_session_count"] == 1
    assert trail_payload["terrain_specificity"]["assessment"] in {"supported", "partial"}


@pytest.mark.asyncio
async def test_non_running_and_unknown_categories_withhold_running_labels(
    migrated_db: SQLiteRepository,
) -> None:
    await _seed_page(
        migrated_db,
        [_activity("strong-run", offset=-5, distance=45_000.0, ascent=1_500.0)],
    )
    await _cover(migrated_db, TODAY - timedelta(days=179), TODAY)
    cycling = await migrated_db.save_goal(
        _goal(target_date=RACE, terrain="road", category="cycling", event="Cycling race")
    )
    swimming = await migrated_db.save_goal(
        _goal(target_date=RACE, terrain=None, category="swimming", event="Swim race")
    )
    unknown = await migrated_db.save_goal(
        _goal(target_date=RACE, terrain="road", category=None, event="Uncategorized race")
    )
    assert cycling.id is not None and swimming.id is not None and unknown.id is not None
    server = _server(migrated_db)

    cycling_payload = await _invoke(server, "get_race_preparation_evidence", goal_id=cycling.id)
    swimming_payload = await _invoke(server, "get_race_preparation_evidence", goal_id=swimming.id)
    unknown_payload = await _invoke(server, "get_race_preparation_evidence", goal_id=unknown.id)

    for payload, applicability, missing in (
        (cycling_payload, "not_applicable", "race_category_not_running"),
        (swimming_payload, "not_applicable", "race_category_not_running"),
        (unknown_payload, "unknown", "race_category_unknown"),
    ):
        assert payload["category_applicability"] == applicability
        assert payload["primary_limiter"] is None
        assert missing in payload["missing_data"]
        for dimension in (
            "distance_exposure",
            "elevation_exposure",
            "recent_volume",
            "terrain_specificity",
            "preparation_history",
        ):
            assert payload[dimension]["assessment"] == "not_applicable"
    # Measured values remain retrievable without a running claim.
    assert cycling_payload["distance_exposure"]["longest_distance_m"] == 45_000.0


@pytest.mark.asyncio
async def test_non_running_retrospective_keeps_goal_course_and_result(
    migrated_db: SQLiteRepository,
) -> None:
    race_date = TODAY - timedelta(days=2)
    await _seed_page(
        migrated_db,
        [
            _activity("prep-run", offset=-12, distance=20_000.0),
            _activity(
                "cycling-race",
                offset=-2,
                distance=50_000.0,
                ascent=400.0,
                activity_type="ride",
            ),
        ],
    )
    await _cover(migrated_db, TODAY - timedelta(days=190), TODAY)
    goal = await migrated_db.save_goal(
        _goal(
            target_date=race_date,
            terrain="road",
            category="cycling",
            event="Past cycling race",
        )
    )
    assert goal.id is not None
    race_activity = await migrated_db.get_activity_by_source("intervals", "cycling-race")
    assert race_activity is not None and race_activity.id is not None
    server = _server(migrated_db)
    await _invoke(
        server,
        "link_race_result",
        goal_id=goal.id,
        activity_id=race_activity.id,
        completion_status="finished",
    )

    payload = await _invoke(server, "get_race_retrospective", goal_id=goal.id)

    assert payload["expected_distance_m"] == 50_000.0
    assert len(payload["results"]) == 1
    assert payload["selected_result"] is not None
    assert "course" in payload
    preparation = payload["preparation"]
    assert preparation["category_applicability"] == "not_applicable"
    assert preparation["primary_limiter"] is None
    assert preparation["distance_exposure"]["assessment"] == "not_applicable"
    assert any("not applicable to a non-running" in item for item in preparation["limitations"])
    assert any(
        "reconstructed" in item and "later imports" in item for item in payload["limitations"]
    )


@pytest.mark.asyncio
async def test_unknown_category_retrospective_retains_retrieval_without_labels(
    migrated_db: SQLiteRepository,
) -> None:
    race_date = TODAY - timedelta(days=2)
    await _seed_page(
        migrated_db,
        [
            _activity("unknown-prep", offset=-12, distance=20_000.0),
            _activity("unknown-race-day", offset=-2, distance=50_000.0, ascent=500.0),
        ],
    )
    await _cover(migrated_db, TODAY - timedelta(days=190), TODAY)
    goal = await migrated_db.save_goal(
        _goal(
            target_date=race_date,
            terrain="road",
            category=None,
            event="Uncategorized past race",
        )
    )
    assert goal.id is not None
    race_activity = await migrated_db.get_activity_by_source("intervals", "unknown-race-day")
    assert race_activity is not None and race_activity.id is not None
    server = _server(migrated_db)
    await _invoke(
        server,
        "link_race_result",
        goal_id=goal.id,
        activity_id=race_activity.id,
        completion_status="finished",
    )

    payload = await _invoke(server, "get_race_retrospective", goal_id=goal.id)

    assert payload["expected_distance_m"] == 50_000.0
    assert len(payload["results"]) == 1
    assert payload["selected_result"] is not None
    assert "course" in payload
    preparation = payload["preparation"]
    assert preparation["category_applicability"] == "unknown"
    assert preparation["primary_limiter"] is None
    assert "race_category_unknown" in preparation["missing_data"]
    for dimension in (
        "distance_exposure",
        "elevation_exposure",
        "recent_volume",
        "terrain_specificity",
        "preparation_history",
    ):
        assert preparation[dimension]["assessment"] == "not_applicable"
    assert any("category is unknown" in item for item in preparation["limitations"])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("coverage_mode", "expected_source", "expected_volume", "expected_limiter"),
    [
        ("full", "complete", "not_supported", "distance_exposure"),
        ("partial", "partial", "insufficient_evidence", None),
        ("unknown", "unknown", "insufficient_evidence", None),
    ],
)
async def test_clean_coverage_state_changes_negative_conclusions(
    migrated_db: SQLiteRepository,
    coverage_mode: str,
    expected_source: str,
    expected_volume: str,
    expected_limiter: str | None,
) -> None:
    if coverage_mode == "full":
        await _cover(migrated_db, TODAY - timedelta(days=179), TODAY)
    elif coverage_mode == "partial":
        await _cover(migrated_db, TODAY - timedelta(days=6), TODAY)
    await _seed_page(
        migrated_db,
        [_activity("tiny-run", offset=-3, distance=1_000.0, ascent=10.0)],
    )
    goal = await migrated_db.save_goal(_goal(target_date=RACE))
    assert goal.id is not None

    payload = await _invoke(_server(migrated_db), "get_race_preparation_evidence", goal_id=goal.id)

    volumes = {window["window_days"]: window["status"] for window in payload["source_coverage"]}
    assert volumes == dict.fromkeys((28, 90, 180), expected_source)
    assert payload["recent_volume"]["assessment"] == expected_volume
    assert payload["recent_volume"]["coverage"]["metric_coverage_ratio"] == pytest.approx(1.0)
    assert payload["primary_limiter"] == expected_limiter
    if expected_source != "complete":
        assert "incomplete_coverage_suppressed_assessment" in payload["missing_data"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("coverage_mode", "expected_total", "expected_assessment", "expected_limiter"),
    [
        ("full", 0.0, "not_supported", "recent_volume"),
        ("unknown", None, "insufficient_evidence", None),
    ],
)
async def test_known_rest_week_differs_from_unknown_week(
    migrated_db: SQLiteRepository,
    coverage_mode: str,
    expected_total: float | None,
    expected_assessment: str,
    expected_limiter: str | None,
) -> None:
    if coverage_mode == "full":
        await _cover(migrated_db, TODAY - timedelta(days=179), TODAY)
    goal = await migrated_db.save_goal(_goal(target_date=RACE))
    assert goal.id is not None

    payload = await _invoke(_server(migrated_db), "get_race_preparation_evidence", goal_id=goal.id)

    assert payload["recent_volume"]["window_total_distance_m"] == expected_total
    assert payload["recent_volume"]["active_week_count"] == 0
    assert payload["recent_volume"]["assessment"] == expected_assessment
    assert payload["primary_limiter"] == expected_limiter


@pytest.mark.asyncio
async def test_missing_distance_suppresses_negative_with_complete_coverage(
    migrated_db: SQLiteRepository,
) -> None:
    await _cover(migrated_db, TODAY - timedelta(days=179), TODAY)
    await _seed_page(
        migrated_db,
        [
            _activity("measured-run", offset=-2, distance=1_000.0),
            _activity("unmeasured-run", offset=-1, distance=None),
        ],
    )
    goal = await migrated_db.save_goal(_goal(target_date=RACE, ascent_m=2_000.0))
    assert goal.id is not None

    payload = await _invoke(_server(migrated_db), "get_race_preparation_evidence", goal_id=goal.id)

    assert payload["source_coverage"][1]["status"] == "complete"
    assert payload["distance_exposure"]["coverage"]["metric_coverage_ratio"] == pytest.approx(0.5)
    assert payload["distance_exposure"]["longest_distance_m"] == 1_000.0
    assert payload["distance_exposure"]["assessment"] == "insufficient_evidence"
    assert "incomplete_coverage_suppressed_assessment" in payload["missing_data"]


@pytest.mark.asyncio
async def test_same_day_clean_sync_cannot_prove_assessment_day_complete(
    migrated_db: SQLiteRepository,
) -> None:
    """A clean fetch completing today leaves today unobserved for negatives.

    The whole day is not yet elapsed, so a later activity could reverse a
    ``not_supported`` label. All source windows must therefore report partial
    coverage (the completion day excluded) and withhold the negative volume
    conclusion.
    """
    assessment = TODAY
    await _cover(
        migrated_db,
        assessment - timedelta(days=179),
        assessment,
        completed_at=datetime(2026, 8, 15, 8, 0, tzinfo=UTC),
    )
    await _seed_page(
        migrated_db,
        [_activity("today-tiny-run", offset=-1, distance=1_000.0, ascent=10.0, base=assessment)],
    )
    goal = await migrated_db.save_goal(_goal(target_date=RACE, event="Same-day assessment race"))
    assert goal.id is not None

    payload = await _invoke(
        _server(migrated_db, today=assessment),
        "get_race_preparation_evidence",
        goal_id=goal.id,
    )

    volumes = {window["window_days"]: window["status"] for window in payload["source_coverage"]}
    assert volumes == dict.fromkeys((28, 90, 180), "partial")
    assert payload["recent_volume"]["assessment"] == "insufficient_evidence"
    assert "incomplete_coverage_suppressed_assessment" in payload["missing_data"]
    assert payload["primary_limiter"] is None


@pytest.mark.asyncio
async def test_historical_clean_sync_retains_complete_day_conclusion(
    migrated_db: SQLiteRepository,
) -> None:
    """A later clean sync fully covers a past assessment day.

    Historical days completed before the sync finished stay complete, so a
    genuinely negative conclusion for that day is retained rather than
    suppressed.
    """
    assessment = TODAY - timedelta(days=10)
    await _cover(migrated_db, assessment - timedelta(days=179), assessment)
    await _seed_page(
        migrated_db,
        [
            _activity(
                "historical-tiny-run", offset=-3, distance=1_000.0, ascent=10.0, base=assessment
            )
        ],
    )
    goal = await migrated_db.save_goal(
        _goal(target_date=assessment + timedelta(days=28), event="Historical assessment race")
    )
    assert goal.id is not None

    payload = await _invoke(
        _server(migrated_db, today=assessment),
        "get_race_preparation_evidence",
        goal_id=goal.id,
    )

    volumes = {window["window_days"]: window["status"] for window in payload["source_coverage"]}
    assert volumes == dict.fromkeys((28, 90, 180), "complete")
    assert payload["recent_volume"]["assessment"] == "not_supported"
    assert "incomplete_coverage_suppressed_assessment" not in payload["missing_data"]
    assert payload["primary_limiter"] == "distance_exposure"


@pytest.mark.asyncio
async def test_retrospective_later_imports_are_disclosed_as_current_reconstruction(
    migrated_db: SQLiteRepository,
) -> None:
    race_date = TODAY - timedelta(days=10)
    await _seed_page(migrated_db, [_activity("first-run", offset=-20, distance=5_000.0)])
    await _cover(migrated_db, TODAY - timedelta(days=190), TODAY)
    goal = await migrated_db.save_goal(_goal(target_date=race_date, event="Past road race"))
    assert goal.id is not None
    race_activity = _activity(
        "race-day",
        offset=-10,
        distance=50_000.0,
        ascent=500.0,
        activity_type="run",
    )
    await _seed_page(migrated_db, [race_activity])
    stored = await migrated_db.get_activity_by_source("intervals", "race-day")
    assert stored is not None and stored.id is not None
    server = _server(migrated_db)
    await _invoke(
        server,
        "link_race_result",
        goal_id=goal.id,
        activity_id=stored.id,
        completion_status="finished",
    )

    first = await _invoke(server, "get_race_retrospective", goal_id=goal.id)
    assert first["preparation"]["recent_volume"]["window_total_distance_m"] == 5_000.0
    assert first["preparation"]["source_coverage_basis"] == "current_reconstruction"

    await _seed_page(migrated_db, [_activity("later-run", offset=-15, distance=20_000.0)])
    second = await _invoke(server, "get_race_retrospective", goal_id=goal.id)

    assert second["preparation"]["recent_volume"]["window_total_distance_m"] == 25_000.0
    assert len(second["results"]) == 1
    assert second["selected_result"] is not None
    assert any(
        "reconstruction" in item and "later imports" in item
        for item in second["preparation"]["limitations"]
    )
