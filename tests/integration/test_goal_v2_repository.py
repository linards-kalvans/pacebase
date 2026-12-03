"""Typed goal CRUD through the real SQLite repository.

The v5 columns live on the existing ``goals`` table, so identifiers,
GPX/route JSON and plan links are exercised through the normal repository
surface rather than a second goal store.
"""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest

from pacebase.adapters.sqlite.repositories import SQLiteRepository  # type: ignore[import-untyped]
from pacebase.domain.entities import (  # type: ignore[import-not-found]
    Goal,
    GpxRoute,
    PlanWeek,
    TrainingPlan,
)


@pytest.fixture
async def goal_repo(db_path) -> SQLiteRepository:
    from pacebase.adapters.sqlite.database import open_database, run_migrations

    async with open_database(db_path) as db:
        await run_migrations(db)
        yield SQLiteRepository(db)


async def test_typed_non_race_goal_round_trips_without_target_date(
    goal_repo: SQLiteRepository,
) -> None:
    goal = Goal(
        event="Weekly volume",
        goal_type="volume",
        status="draft",
        priority="B",
        effective_start=date(2026, 8, 1),
        notes="Build back gradually",
        category="running",
        terrain="trail",
        metric="run_distance",
        unit="m",
        period="calendar_week",
        target_min=35000.0,
        target_max=45000.0,
        created_at=datetime(2026, 8, 1, tzinfo=UTC),
        updated_at=datetime(2026, 8, 1, tzinfo=UTC),
    )

    saved = await goal_repo.save_goal(goal)
    fetched = await goal_repo.get_goal(saved.id)

    assert fetched is not None
    assert fetched.target_date is None
    assert fetched.goal_type == "volume"
    assert fetched.status == "draft"
    assert fetched.priority == "B"
    assert fetched.effective_start == date(2026, 8, 1)
    assert fetched.notes == "Build back gradually"
    assert fetched.category == "running"
    assert fetched.terrain == "trail"
    assert fetched.metric == "run_distance"
    assert fetched.unit == "m"
    assert fetched.period == "calendar_week"
    assert fetched.target_min == 35000.0
    assert fetched.target_max == 45000.0


async def test_typed_goal_update_preserves_identity_and_plan_links(
    goal_repo: SQLiteRepository,
) -> None:
    saved = await goal_repo.save_goal(
        Goal(
            event="Strength consistency",
            goal_type="consistency",
            priority="C",
            effective_start=date(2026, 8, 1),
            category="strength",
            metric="strength_session_count",
            unit="count",
            period="calendar_week",
            target_min=3.0,
            created_at=datetime(2026, 8, 1, tzinfo=UTC),
            updated_at=datetime(2026, 8, 1, tzinfo=UTC),
        )
    )
    plan = await goal_repo.save_plan(
        TrainingPlan(
            title="Strength block",
            weeks=[PlanWeek(week_start=date(2026, 8, 10))],
            goal_ids=[],
        )
    )
    await goal_repo.set_plan_goal_links(plan.id, [saved.id])

    updated = Goal(
        **{
            **vars(saved),
            "notes": "Three short sessions",
            "target_min": 3.0,
            "target_max": 4.0,
            "updated_at": datetime(2026, 8, 2, tzinfo=UTC),
        }
    )
    saved_again = await goal_repo.save_goal(updated)

    assert saved_again.id == saved.id
    assert saved_again.notes == "Three short sessions"
    assert saved_again.target_max == 4.0
    assert await goal_repo.get_plan_goal_links(plan.id) == [saved.id]


async def test_typed_goal_list_filters_by_goal_type(goal_repo: SQLiteRepository) -> None:
    await goal_repo.save_goal(
        Goal(
            event="Weekly volume",
            goal_type="volume",
            effective_start=date(2026, 8, 1),
            metric="run_distance",
            unit="m",
            period="calendar_week",
            target_min=35000.0,
            created_at=datetime(2026, 8, 1, tzinfo=UTC),
            updated_at=datetime(2026, 8, 1, tzinfo=UTC),
        )
    )
    await goal_repo.save_goal(
        Goal(
            event="Spring race",
            goal_type="race",
            target_date=date(2027, 5, 15),
            created_at=datetime(2026, 8, 1, tzinfo=UTC),
            updated_at=datetime(2026, 8, 1, tzinfo=UTC),
        )
    )

    volume = await goal_repo.list_goals(goal_type="volume")
    races = await goal_repo.list_goals(goal_type="race")

    assert [goal.event for goal in volume] == ["Weekly volume"]
    assert [goal.event for goal in races] == ["Spring race"]


async def test_typed_goal_gpx_and_route_survive_migration_shape(
    goal_repo: SQLiteRepository,
) -> None:
    route = GpxRoute(
        raw_xml="<gpx>typed</gpx>",
        distance_m=12000.0,
        ascent_m=350.0,
        route_geojson={"type": "LineString", "coordinates": [[11.0, 47.0, 600.0]]},
    )
    saved = await goal_repo.save_goal(
        Goal(
            event="Typed race",
            goal_type="race",
            target_date=date(2027, 5, 15),
            distance_m=12000.0,
            ascent_m=350.0,
            gpx_xml="<gpx>typed</gpx>",
            route=route,
            created_at=datetime(2026, 8, 1, tzinfo=UTC),
            updated_at=datetime(2026, 8, 1, tzinfo=UTC),
        )
    )
    fetched = await goal_repo.get_goal(saved.id)

    assert fetched is not None
    assert fetched.gpx_xml == "<gpx>typed</gpx>"
    assert fetched.route is not None
    assert fetched.route.distance_m == 12000.0
    assert fetched.route.route_geojson == route.route_geojson


async def test_legacy_performance_row_with_blank_fields_and_no_distance_loads(
    goal_repo: SQLiteRepository,
) -> None:
    cursor = await goal_repo._db.execute(
        "INSERT INTO goals (event, target_date, distance_m, ascent_m, status, "
        "created_at, updated_at, goal_type, notes, terrain, completion_objective, event_url) "
        "VALUES ('Legacy benchmark', '2027-05-15', NULL, NULL, 'active', "
        "'2026-08-01T10:00:00+00:00', '2026-08-01T10:00:00+00:00', 'performance', "
        "'', '', '', '')"
    )
    await goal_repo._db.commit()
    assert cursor.lastrowid is not None

    fetched = await goal_repo.get_goal(cursor.lastrowid)

    assert fetched is not None
    assert fetched.goal_type == "performance"
    assert fetched.distance_m is None
    assert fetched.notes == ""
    assert fetched.terrain == ""
