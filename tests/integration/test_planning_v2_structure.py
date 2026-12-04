"""Application + SQLite integration tests for the v2 plan structure.

Covers stable ids, structured weekly objectives and workouts, optimistic
concurrency, single-active-primary activation, archive lifecycle, planned
workout range reads and legacy mutation protection.
"""

from __future__ import annotations

from datetime import date
from zoneinfo import ZoneInfo

import pytest

from pacebase.adapters.sqlite.repositories import SQLiteRepository  # type: ignore[import-untyped]
from pacebase.application.planning_service import PlanningService  # type: ignore[import-untyped]
from pacebase.domain.entities import PlanTarget, PlanWeek  # type: ignore[import-untyped]
from pacebase.domain.errors import ConflictError, NotFoundError  # type: ignore[import-untyped]

UTC = ZoneInfo("UTC")


class _NoGpxParser:
    def parse(self, raw_xml: str) -> object:
        raise AssertionError("GPX parsing is not used by plan tests")


@pytest.fixture
async def v2_repo(migrated_db: SQLiteRepository) -> SQLiteRepository:
    return migrated_db


@pytest.fixture
async def service(v2_repo: SQLiteRepository) -> PlanningService:
    return PlanningService(repository=v2_repo, gpx_parser=_NoGpxParser(), tz=UTC)


def _sample_plan_payload() -> dict[str, object]:
    return {
        "title": "Autumn build",
        "description": "Base and build",
        "blocks": [
            {
                "title": "Base",
                "phase": "base",
                "purpose": "aerobic endurance",
                "start_date": "2026-12-07",
                "end_date": "2026-12-20",
            }
        ],
        "weeks": [
            {
                "week_start": "2026-12-07",
                "block_index": 0,
                "purpose": "aerobic endurance",
                "targets": [
                    {"metric": "run_distance", "unit": "m", "min": 30000, "max": 35000},
                    {"metric": "run_session_count", "unit": "count", "target": 4},
                ],
                "workouts": [
                    {
                        "scheduled_date": "2026-12-08",
                        "sport": "run",
                        "workout_type": "easy",
                        "duration_min_s": 2400,
                        "duration_max_s": 3000,
                        "intensity": {"method": "rpe", "scale": "0-10", "min": 3, "max": 4},
                        "priority": "normal",
                        "flexible": True,
                        "description": "Comfortable conversational effort.",
                    },
                    {
                        "scheduled_date": "2026-12-08",
                        "sport": "strength",
                        "workout_type": "strength",
                        "duration_min_s": 1800,
                    },
                    {
                        "sport": "running",
                        "workout_type": "long",
                        "flexible": True,
                        "purpose": "flexible long run",
                    },
                ],
            }
        ],
    }


@pytest.mark.asyncio
async def test_create_v2_plan_round_trips_structure_and_stable_ids(service) -> None:
    payload = _sample_plan_payload()
    created = await service.create_training_plan_v2(**payload)

    assert created.id is not None
    assert created.status == "draft"
    assert created.version == 0
    assert created.structure_version == 2
    assert len(created.blocks) == 1
    assert created.blocks[0].id is not None
    week = created.weeks[0]
    assert week.id is not None
    assert week.block_id == created.blocks[0].id
    assert [target.metric for target in week.targets] == [
        "run_distance",
        "run_session_count",
    ]
    assert all(target.id is not None for target in week.targets)
    assert [workout.sport for workout in week.workouts] == [
        "running",
        "strength",
        "running",
    ]
    assert all(workout.id is not None for workout in week.workouts)
    # Two workouts on the same day and one undated flexible workout are allowed.
    assert week.workouts[0].scheduled_date == date(2026, 12, 8)
    assert week.workouts[1].scheduled_date == date(2026, 12, 8)
    assert week.workouts[2].scheduled_date is None
    assert week.workouts[2].flexible is True

    fetched = await service.get_training_plan_v2(created.id)
    assert [b.id for b in fetched.blocks] == [created.blocks[0].id]
    assert [w.id for w in fetched.weeks] == [week.id]
    assert [w.id for w in fetched.weeks[0].workouts] == [workout.id for workout in week.workouts]


@pytest.mark.asyncio
async def test_update_preserves_stable_ids_and_rejects_stale_versions(service) -> None:
    payload = _sample_plan_payload()
    created = await service.create_training_plan_v2(**payload)
    week = created.weeks[0]
    kept_workout = week.workouts[0]

    updated = await service.update_training_plan_v2(
        created.id,
        expected_version=0,
        patch={
            "blocks": [
                {
                    "id": created.blocks[0].id,
                    "title": "Base",
                    "phase": "base",
                    "purpose": "aerobic endurance",
                    "start_date": "2026-12-07",
                    "end_date": "2026-12-20",
                }
            ],
            "weeks": [
                {
                    "id": week.id,
                    "week_start": "2026-12-07",
                    "block_id": created.blocks[0].id,
                    "purpose": "updated purpose",
                    "targets": [
                        {
                            "id": week.targets[0].id,
                            "metric": "run_distance",
                            "unit": "m",
                            "min": 31000,
                        },
                        {
                            "id": week.targets[1].id,
                            "metric": "run_session_count",
                            "unit": "count",
                            "target": 4,
                        },
                    ],
                    "workouts": [
                        {
                            "id": kept_workout.id,
                            "scheduled_date": "2026-12-09",
                            "sport": "running",
                            "workout_type": "easy",
                            "flexible": True,
                        },
                        {
                            "id": week.workouts[1].id,
                            "scheduled_date": "2026-12-08",
                            "sport": "strength",
                            "workout_type": "strength",
                        },
                        {
                            "id": week.workouts[2].id,
                            "sport": "running",
                            "workout_type": "long",
                            "flexible": True,
                        },
                        {
                            "scheduled_date": "2026-12-10",
                            "sport": "cycling",
                            "workout_type": "cross_training",
                        },
                    ],
                }
            ],
        },
    )

    assert updated.version == 1
    assert updated.weeks[0].id == week.id
    assert updated.blocks[0].id == created.blocks[0].id
    assert updated.weeks[0].purpose == "updated purpose"
    assert updated.weeks[0].workouts[0].id == kept_workout.id
    assert updated.weeks[0].workouts[0].scheduled_date == date(2026, 12, 9)
    assert updated.weeks[0].workouts[3].id is not None
    assert updated.weeks[0].workouts[3].id not in {workout.id for workout in week.workouts}
    # Stable ids survived and the new workout was appended.
    assert len(updated.weeks[0].workouts) == 4

    with pytest.raises(ConflictError):
        await service.update_training_plan_v2(
            created.id, expected_version=0, patch={"title": "stale"}
        )
    still_current = await service.get_training_plan_v2(created.id)
    assert still_current.title == "Autumn build"


@pytest.mark.asyncio
async def test_structural_replacement_requires_complete_payload(service) -> None:
    created = await service.create_training_plan_v2(**_sample_plan_payload())
    week = created.weeks[0]

    # Structural replacement must include both blocks and weeks.
    with pytest.raises(ValueError, match="supplied together"):
        await service.update_training_plan_v2(
            created.id,
            expected_version=0,
            patch={"weeks": [{"id": week.id, "week_start": "2026-12-07"}]},
        )

    # A complete top-level payload that omits an existing nested id is rejected
    # instead of silently deleting the target/workout.
    with pytest.raises(ValueError, match="target id"):
        await service.update_training_plan_v2(
            created.id,
            expected_version=0,
            patch={
                "blocks": [
                    {
                        "id": created.blocks[0].id,
                        "title": "Base",
                        "start_date": "2026-12-07",
                        "end_date": "2026-12-20",
                    }
                ],
                "weeks": [
                    {
                        "id": week.id,
                        "week_start": "2026-12-07",
                        "block_id": created.blocks[0].id,
                        "targets": [
                            {
                                "id": week.targets[0].id,
                                "metric": "run_distance",
                                "unit": "m",
                                "min": 30000,
                            }
                        ],
                        "workouts": [
                            {
                                "id": workout.id,
                                "sport": workout.sport,
                                "workout_type": workout.workout_type,
                                "flexible": True,
                            }
                            for workout in week.workouts
                        ],
                    }
                ],
            },
        )


@pytest.mark.asyncio
async def test_completed_and_archived_plans_cannot_be_edited(service, v2_repo) -> None:
    completed = await service.create_training_plan_v2(title="Completed plan")
    completed = await service.activate_training_plan(
        completed.id, expected_version=completed.version
    )
    completed = await v2_repo.set_plan_status(
        completed.id, "completed", expected_version=completed.version
    )
    with pytest.raises(ValueError, match="completed or archived"):
        await service.update_training_plan_v2(
            completed.id, expected_version=completed.version, patch={"title": "Nope"}
        )

    archived = await service.create_training_plan_v2(title="Archived plan")
    archived = await service.archive_training_plan(archived.id, expected_version=archived.version)
    with pytest.raises(ValueError, match="completed or archived"):
        await service.update_training_plan_v2(
            archived.id, expected_version=archived.version, patch={"title": "Nope"}
        )


@pytest.mark.asyncio
async def test_duplicate_goal_ids_are_rejected(service) -> None:
    with pytest.raises(ValueError, match="duplicates"):
        await service.create_training_plan_v2(
            title="Duplicate goals",
            goal_ids=[7, 7],
        )


@pytest.mark.asyncio
async def test_legacy_update_and_delete_honor_expected_version(service) -> None:
    legacy = await service.create_training_plan(title="Legacy", weeks=[], goal_ids=[])
    assert legacy.version == 0

    revised = await service.update_training_plan(
        plan_id=legacy.id,
        title="Legacy revised",
        weeks=[],
        goal_ids=[],
        expected_version=0,
    )
    assert revised.version == 1

    with pytest.raises(ConflictError):
        await service.update_training_plan(
            plan_id=legacy.id,
            title="Stale",
            weeks=[],
            goal_ids=[],
            expected_version=0,
        )
    with pytest.raises(ConflictError):
        await service.delete_training_plan(legacy.id, expected_version=0)

    await service.delete_training_plan(legacy.id, expected_version=1)
    with pytest.raises(NotFoundError):
        await service.get_training_plan(legacy.id)


@pytest.mark.asyncio
async def test_legacy_plan_transition_honors_expected_version(service) -> None:
    legacy = await service.create_training_plan(title="Legacy", weeks=[], goal_ids=[])
    activated = await service.activate_training_plan(legacy.id, expected_version=legacy.version)
    assert activated.status == "active"
    with pytest.raises(ConflictError):
        await service.archive_training_plan(legacy.id, expected_version=legacy.version)


@pytest.mark.asyncio
async def test_active_plan_as_of_rejects_historical_misrepresentation(service) -> None:
    created = await service.create_training_plan_v2(title="Active")
    await service.activate_training_plan(created.id, expected_version=0)

    with pytest.raises(ValueError, match="historical as_of"):
        await service.get_active_training_plan(as_of=date(2020, 1, 1))


@pytest.mark.asyncio
async def test_single_active_plan_and_archive(service) -> None:
    first = await service.create_training_plan_v2(title="First")
    second = await service.create_training_plan_v2(title="Second")

    active = await service.activate_training_plan(first.id, expected_version=0)
    assert active.status == "active"
    assert (await service.get_active_training_plan()).id == first.id

    with pytest.raises(ConflictError):
        await service.activate_training_plan(second.id, expected_version=0)

    replaced = await service.activate_training_plan(
        second.id, expected_version=0, replace_active=True
    )
    assert replaced.status == "active"
    reloaded_first = await service.get_training_plan_v2(first.id)
    assert reloaded_first.status == "archived"
    assert (await service.get_active_training_plan()).id == second.id

    archived = await service.archive_training_plan(second.id, expected_version=replaced.version)
    assert archived.status == "archived"
    assert await service.get_active_training_plan() is None


@pytest.mark.asyncio
async def test_planned_workout_range_includes_flexible_week_items(service) -> None:
    payload = _sample_plan_payload()
    created = await service.create_training_plan_v2(**payload)

    in_range = await service.get_planned_workouts(start=date(2026, 12, 7), end=date(2026, 12, 13))
    assert len(in_range) == 3
    flexible = [workout for workout in in_range if workout.scheduled_date is None]
    assert len(flexible) == 1
    assert flexible[0].week_start == date(2026, 12, 7)
    assert flexible[0].plan_id == created.id

    outside = await service.get_planned_workouts(start=date(2026, 12, 14), end=date(2026, 12, 20))
    assert outside == []

    # Status filter is stored and queryable even before 2B transition tools.
    completed = await service.get_planned_workouts(
        start=date(2026, 12, 7),
        end=date(2026, 12, 13),
        status="completed",
    )
    assert completed == []


@pytest.mark.asyncio
async def test_legacy_plan_remains_readable_without_inferred_state(service) -> None:
    legacy = await service.create_training_plan(
        title="Legacy plan",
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
                    )
                ],
            )
        ],
        goal_ids=[],
    )

    fetched = await service.get_training_plan_v2(legacy.id)
    assert fetched.status is None
    assert fetched.version == 0
    assert fetched.structure_version == 1
    assert fetched.blocks == []
    assert fetched.weeks[0].workouts == []
    assert [target.kind for target in fetched.weeks[0].targets] == ["long_run"]
    assert await service.get_active_training_plan() is None


@pytest.mark.asyncio
async def test_legacy_mutation_cannot_destroy_v2_plan(service) -> None:
    created = await service.create_training_plan_v2(**_sample_plan_payload())

    with pytest.raises(ValueError, match="v2 structure"):
        await service.update_training_plan(
            plan_id=created.id,
            title="Overwrite",
            weeks=[
                PlanWeek(
                    week_start=date(2026, 8, 10),
                    outline=None,
                    targets=[],
                )
            ],
            goal_ids=[],
        )
    with pytest.raises(ValueError, match="archive"):
        await service.delete_training_plan(created.id)

    unchanged = await service.get_training_plan_v2(created.id)
    assert unchanged.title == "Autumn build"
    assert len(unchanged.weeks[0].workouts) == 3


@pytest.mark.asyncio
async def test_v2_validation_rejects_bad_units_intensity_dates_and_limits(service) -> None:
    with pytest.raises(ValueError):
        await service.create_training_plan_v2(
            title="Bad unit",
            weeks=[
                {
                    "week_start": "2026-12-07",
                    "targets": [{"metric": "run_distance", "unit": "count", "min": 1}],
                }
            ],
        )

    with pytest.raises(ValueError, match="RPE"):
        await service.create_training_plan_v2(
            title="Bad intensity",
            weeks=[
                {
                    "week_start": "2026-12-07",
                    "workouts": [
                        {
                            "sport": "running",
                            "workout_type": "easy",
                            "flexible": True,
                            "intensity": {"method": "rpe", "min": 3},
                        }
                    ],
                }
            ],
        )

    with pytest.raises(ValueError, match="within its week"):
        await service.create_training_plan_v2(
            title="Bad date",
            weeks=[
                {
                    "week_start": "2026-12-07",
                    "workouts": [
                        {
                            "scheduled_date": "2026-12-20",
                            "sport": "running",
                            "workout_type": "easy",
                        }
                    ],
                }
            ],
        )

    with pytest.raises(ValueError, match="at most"):
        await service.get_planned_workouts(
            start=date(2026, 1, 1),
            end=date(2027, 12, 31),
        )


@pytest.mark.asyncio
async def test_planned_workout_range_orders_position_ties_by_id(service, v2_repo) -> None:
    """Equal sort keys resolve by ``w.id`` for a stable F4 cap boundary."""
    created = await service.create_training_plan_v2(**_sample_plan_payload())
    dated = [
        workout
        for workout in created.weeks[0].workouts
        if workout.scheduled_date == date(2026, 12, 8)
    ]
    assert len(dated) == 2
    expected_ids = sorted(workout.id for workout in dated)

    await v2_repo._db.execute(
        "UPDATE planned_workouts SET position = 7 WHERE id IN (?, ?)",
        (expected_ids[0], expected_ids[1]),
    )
    await v2_repo._db.commit()

    first = await v2_repo.list_planned_workouts(start=date(2026, 12, 7), end=date(2026, 12, 13))
    second = await v2_repo.list_planned_workouts(start=date(2026, 12, 7), end=date(2026, 12, 13))

    tied_ids = [workout.id for workout in first if workout.scheduled_date == date(2026, 12, 8)]
    assert tied_ids == expected_ids
    assert [workout.id for workout in second] == [workout.id for workout in first]
