"""Planning repository integration tests.

Uses the migrated SQLiteRepository and exercises the new planning tables
through the extended repository API.

Approved model:
- Goal: event (identity, e.g. 'UTMB'), target_date, distance_m, ascent_m,
  status, optional gpx_xml. Soft delete hides from standard list.
- TrainingPlan: title, optional description, weeks, goal_ids. Hard delete.
- SubjectiveFeeling: timestamp, scores 1..5, optional note. Hard delete.

Covers:
- Goal CRUD + soft delete hides from list
- TrainingPlan CRUD with nested weeks/targets
- Plan goal links
- SubjectiveFeeling CRUD
- Listing with pagination and filters
- Soft-deleted goal still referenced by historic plan link
- Hard deletion of plan cascades to weeks/targets/links (via repository reads)
- Hard deletion of feeling
- Transaction rollback on deliberately invalid foreign key during nested replacement
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, date, datetime

import pytest

from pacebase.adapters.sqlite.repositories import SQLiteRepository  # type: ignore[import-untyped]
from pacebase.domain.entities import (  # type: ignore[import-not-found]
    Goal,
    PlanTarget,
    PlanWeek,
    SubjectiveFeeling,
    TrainingPlan,
)

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
async def planning_repo(db_path) -> SQLiteRepository:
    """A migrated repository with planning tables available."""
    from pacebase.adapters.sqlite.database import open_database, run_migrations

    async with open_database(db_path) as db:
        await run_migrations(db)
        yield SQLiteRepository(db)


# ---------------------------------------------------------------------------
# Goal CRUD + soft delete hides from list
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_goal_create_and_get(planning_repo: SQLiteRepository) -> None:
    """Create goal returns id and get returns the stored record.

    event is the identity (e.g. 'UTMB'), not a sport type.
    """
    goal = Goal(
        id=None,
        event="UTMB",
        target_date=date(2027, 8, 1),
        distance_m=170000.0,
        ascent_m=10000.0,
        status="active",
        gpx_xml=None,
    )
    saved = await planning_repo.save_goal(goal)
    assert saved.id is not None
    fetched = await planning_repo.get_goal(saved.id)
    assert fetched is not None
    assert fetched.event == "UTMB"


@pytest.mark.asyncio
async def test_goal_soft_delete_hides_from_standard_list(
    planning_repo: SQLiteRepository,
) -> None:
    """Soft delete hides goal from standard list_goals but row still accessible via get."""
    goal = Goal(
        id=None,
        event="UTMB",
        target_date=date(2027, 8, 1),
        distance_m=170000.0,
        ascent_m=10000.0,
        status="active",
        gpx_xml=None,
    )
    saved = await planning_repo.save_goal(goal)
    await planning_repo.soft_delete_goal(saved.id)

    # Hidden from standard list
    listed = await planning_repo.list_goals()
    assert all(g.id != saved.id for g in listed)

    # Still accessible via direct get
    fetched = await planning_repo.get_goal(saved.id)
    assert fetched is not None
    assert fetched.deleted_at is not None


@pytest.mark.asyncio
async def test_goal_soft_delete_retains_historic_plan_link(
    planning_repo: SQLiteRepository,
) -> None:
    """Soft-deleting a goal does not remove plan_goal_links rows."""
    goal = Goal(
        id=None,
        event="UTMB",
        target_date=date(2027, 8, 1),
        distance_m=170000.0,
        ascent_m=10000.0,
        status="active",
        gpx_xml=None,
    )
    saved_goal = await planning_repo.save_goal(goal)
    plan = TrainingPlan(id=None, title="UTMB plan", weeks=[], goal_ids=[])
    saved_plan = await planning_repo.save_plan(plan)
    await planning_repo.set_plan_goal_links(saved_plan.id, [saved_goal.id])

    await planning_repo.soft_delete_goal(saved_goal.id)

    links = await planning_repo.get_plan_goal_links(saved_plan.id)
    assert saved_goal.id in links


@pytest.mark.asyncio
async def test_new_link_to_soft_deleted_goal_rejected(
    planning_repo: SQLiteRepository,
) -> None:
    """Linking a plan to a soft-deleted goal raises an error."""
    goal = Goal(
        id=None,
        event="UTMB",
        target_date=date(2027, 8, 1),
        distance_m=170000.0,
        ascent_m=10000.0,
        status="active",
        gpx_xml=None,
    )
    saved_goal = await planning_repo.save_goal(goal)
    await planning_repo.soft_delete_goal(saved_goal.id)

    plan = TrainingPlan(id=None, title="Plan", weeks=[], goal_ids=[])
    saved_plan = await planning_repo.save_plan(plan)

    with pytest.raises((ValueError, sqlite3.IntegrityError)):
        await planning_repo.set_plan_goal_links(saved_plan.id, [saved_goal.id])


# ---------------------------------------------------------------------------
# TrainingPlan CRUD + nested weeks/targets
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_plan_create_with_weeks_and_targets(planning_repo: SQLiteRepository) -> None:
    """TrainingPlan with nested weeks and targets persists and round-trips."""
    plan = TrainingPlan(
        id=None,
        title="Base",
        description="Base training block",
        weeks=[
            PlanWeek(
                week_start=date(2026, 8, 10),
                outline="Base week",
                targets=[
                    PlanTarget(
                        kind="long_run",
                        distance_m=25000.0,
                        duration_s=None,
                        ascent_m=300.0,
                        description=None,
                    ),
                    PlanTarget(
                        kind="speed",
                        distance_m=5000.0,
                        duration_s=1200,
                        ascent_m=None,
                        description=None,
                    ),
                ],
            ),
        ],
        goal_ids=[],
    )
    saved = await planning_repo.save_plan(plan)
    fetched = await planning_repo.get_plan(saved.id)
    assert fetched is not None
    assert fetched.title == "Base"
    assert fetched.description == "Base training block"
    assert len(fetched.weeks) == 1
    assert len(fetched.weeks[0].targets) == 2


@pytest.mark.asyncio
async def test_plan_hard_delete_cascades_to_weeks_targets_links(
    planning_repo: SQLiteRepository,
) -> None:
    """Hard-deleting a plan removes weeks, targets, and goal links.

    Verified via repository reads only — no private DB internals.
    """
    goal = Goal(
        id=None,
        event="Zegama",
        target_date=date(2027, 1, 1),
        distance_m=10000.0,
        ascent_m=100.0,
        status="active",
        gpx_xml=None,
    )
    saved_goal = await planning_repo.save_goal(goal)
    plan = TrainingPlan(
        id=None,
        title="Plan",
        weeks=[
            PlanWeek(
                week_start=date(2026, 8, 10),
                outline=None,
                targets=[
                    PlanTarget(
                        kind="long_run",
                        distance_m=10000.0,
                        duration_s=None,
                        ascent_m=None,
                        description=None,
                    )
                ],
            ),
        ],
        goal_ids=[saved_goal.id],
    )
    saved_plan = await planning_repo.save_plan(plan)
    await planning_repo.set_plan_goal_links(saved_plan.id, [saved_goal.id])

    await planning_repo.delete_plan(saved_plan.id)

    # Plan gone
    assert await planning_repo.get_plan(saved_plan.id) is None
    # Links gone
    assert await planning_repo.get_plan_goal_links(saved_plan.id) == []


# ---------------------------------------------------------------------------
# SubjectiveFeeling CRUD + per-day multiple
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_feeling_create_and_get(planning_repo: SQLiteRepository) -> None:
    """Feeling persists and fetches back."""
    feeling = SubjectiveFeeling(
        id=None,
        timestamp=datetime(2026, 8, 11, 20, 0, tzinfo=UTC),
        energy=3,
        sleep_quality=4,
        soreness=2,
        stress=3,
        motivation=4,
        note="good day",
    )
    saved = await planning_repo.save_feeling(feeling)
    fetched = await planning_repo.get_feeling(saved.id)
    assert fetched is not None
    assert fetched.energy == 3
    assert fetched.note == "good day"


@pytest.mark.asyncio
async def test_multiple_feelings_per_day(planning_repo: SQLiteRepository) -> None:
    """Multiple feelings on the same calendar day are allowed."""
    f1 = SubjectiveFeeling(
        id=None,
        timestamp=datetime(2026, 8, 11, 7, 0, tzinfo=UTC),
        energy=2,
        sleep_quality=3,
        soreness=4,
        stress=3,
        motivation=2,
        note=None,
    )
    f2 = SubjectiveFeeling(
        id=None,
        timestamp=datetime(2026, 8, 11, 21, 0, tzinfo=UTC),
        energy=4,
        sleep_quality=3,
        soreness=2,
        stress=2,
        motivation=5,
        note=None,
    )
    s1 = await planning_repo.save_feeling(f1)
    s2 = await planning_repo.save_feeling(f2)
    assert s1.id != s2.id


@pytest.mark.asyncio
async def test_feeling_hard_delete(planning_repo: SQLiteRepository) -> None:
    """Hard delete removes the feeling row."""
    feeling = SubjectiveFeeling(
        id=None,
        timestamp=datetime(2026, 8, 11, 20, 0, tzinfo=UTC),
        energy=3,
        sleep_quality=3,
        soreness=3,
        stress=3,
        motivation=3,
        note=None,
    )
    saved = await planning_repo.save_feeling(feeling)
    await planning_repo.delete_feeling(saved.id)
    assert await planning_repo.get_feeling(saved.id) is None


# ---------------------------------------------------------------------------
# Listing with pagination and filters
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_goals_pagination(planning_repo: SQLiteRepository) -> None:
    """list_goals supports limit/offset pagination."""
    for i in range(5):
        await planning_repo.save_goal(
            Goal(
                id=None,
                event=f"Race{i}",
                target_date=date(2027, 1, 1),
                distance_m=10000.0,
                ascent_m=100.0,
                status="active",
                gpx_xml=None,
            )
        )
    page = await planning_repo.list_goals(status="active", limit=2, offset=0)
    assert len(page) == 2
    page2 = await planning_repo.list_goals(status="active", limit=2, offset=2)
    assert len(page2) == 2


@pytest.mark.asyncio
async def test_list_feelings_time_filter(planning_repo: SQLiteRepository) -> None:
    """list_feelings supports start/end time filter."""
    await planning_repo.save_feeling(
        SubjectiveFeeling(
            id=None,
            timestamp=datetime(2026, 8, 10, 20, 0, tzinfo=UTC),
            energy=3,
            sleep_quality=3,
            soreness=3,
            stress=3,
            motivation=3,
            note=None,
        )
    )
    await planning_repo.save_feeling(
        SubjectiveFeeling(
            id=None,
            timestamp=datetime(2026, 8, 11, 20, 0, tzinfo=UTC),
            energy=4,
            sleep_quality=4,
            soreness=4,
            stress=4,
            motivation=4,
            note=None,
        )
    )
    filtered = await planning_repo.list_feelings(
        start=datetime(2026, 8, 11, 0, 0, tzinfo=UTC),
        end=datetime(2026, 8, 12, 0, 0, tzinfo=UTC),
    )
    assert len(filtered) == 1
    assert filtered[0].energy == 4


# ---------------------------------------------------------------------------
# Transaction rollback on invalid FK during nested plan replacement
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_plan_update_rollback_on_invalid_goal_fk(
    planning_repo: SQLiteRepository,
) -> None:
    """Plan update rolls back when a goal_id link references a missing goal."""
    plan = TrainingPlan(
        id=None,
        title="Original",
        weeks=[
            PlanWeek(
                week_start=date(2026, 8, 10),
                outline=None,
                targets=[
                    PlanTarget(
                        kind="long_run",
                        distance_m=10000.0,
                        duration_s=None,
                        ascent_m=None,
                        description=None,
                    )
                ],
            ),
        ],
        goal_ids=[],
    )
    saved = await planning_repo.save_plan(plan)

    # Attempt update linking to a non-existent goal id — must fail
    with pytest.raises((ValueError, sqlite3.IntegrityError)):
        await planning_repo.replace_plan(
            plan_id=saved.id,
            title="Revised",
            weeks=[
                PlanWeek(
                    week_start=date(2026, 8, 17),
                    outline=None,
                    targets=[],
                ),
            ],
            goal_ids=[999999],
        )

    # Original plan must be intact after rollback
    fetched = await planning_repo.get_plan(saved.id)
    assert fetched is not None
    assert fetched.title == "Original"
    assert len(fetched.weeks) == 1
