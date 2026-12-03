"""Application + SQLite tests for auditable plan revisions (Phase 2B §3.1).

Covers the dry-run/apply split, immutable snapshots and diffs, optimistic
concurrency, idempotency, completed-workout protection, audit routing for the
v2 update surface and rollback when a revision write fails.
"""

from __future__ import annotations

from datetime import date
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from pacebase.adapters.sqlite import repositories as repo_module  # type: ignore[import-untyped]
from pacebase.adapters.sqlite.repositories import SQLiteRepository  # type: ignore[import-untyped]
from pacebase.application.planning_service import PlanningService  # type: ignore[import-untyped]
from pacebase.domain.entities import PlanTarget, PlanWeek  # type: ignore[import-untyped]
from pacebase.domain.errors import ConflictError, NotFoundError  # type: ignore[import-untyped]

UTC = ZoneInfo("UTC")


class _NoGpxParser:
    def parse(self, raw_xml: str) -> object:
        raise AssertionError("GPX parsing is not used by plan tests")


@pytest.fixture
def service(migrated_db: SQLiteRepository) -> PlanningService:
    return PlanningService(repository=migrated_db, gpx_parser=_NoGpxParser(), tz=UTC)


def _payload() -> dict[str, object]:
    return {
        "title": "Autumn build",
        "description": "Base",
        "weeks": [
            {
                "week_start": "2026-12-07",
                "targets": [{"metric": "run_distance", "unit": "m", "min": 30000, "max": 35000}],
                "workouts": [
                    {
                        "scheduled_date": "2026-12-08",
                        "sport": "running",
                        "workout_type": "easy",
                        "duration_min_s": 2400,
                    },
                    {
                        "scheduled_date": "2026-12-10",
                        "sport": "strength",
                        "workout_type": "strength",
                        "duration_min_s": 1800,
                    },
                ],
            }
        ],
    }


def _workout_payload(workout: Any) -> dict[str, object]:
    intensity = None
    if workout.intensity_method is not None:
        intensity = {
            "method": workout.intensity_method,
            "scale": workout.intensity_scale,
            "unit": workout.intensity_unit,
            "min": workout.intensity_min,
            "max": workout.intensity_max,
        }
    return {
        "id": workout.id,
        "scheduled_date": (workout.scheduled_date.isoformat() if workout.scheduled_date else None),
        "sport": workout.sport,
        "workout_type": workout.workout_type,
        "purpose": workout.purpose,
        "description": workout.description,
        "priority": workout.priority,
        "flexible": workout.flexible,
        "status": workout.status,
        "distance_min_m": workout.distance_min_m,
        "distance_max_m": workout.distance_max_m,
        "duration_min_s": workout.duration_min_s,
        "duration_max_s": workout.duration_max_s,
        "ascent_min_m": workout.ascent_min_m,
        "ascent_max_m": workout.ascent_max_m,
        "intensity": intensity,
    }


def _week_payload(week: Any) -> dict[str, object]:
    return {
        "id": week.id,
        "week_start": week.week_start.isoformat(),
        "block_id": week.block_id,
        "purpose": week.purpose,
        "outline": week.outline,
        "recovery_week": week.recovery_week,
        "targets": [
            {
                "id": target.id,
                "kind": target.kind,
                "distance_m": target.distance_m,
                "duration_s": target.duration_s,
                "ascent_m": target.ascent_m,
                "description": target.description,
                "metric": target.metric,
                "unit": target.unit,
                "min": target.min_value,
                "max": target.max_value,
                "target": target.target_value,
            }
            for target in week.targets
        ],
        "workouts": [_workout_payload(workout) for workout in week.workouts],
    }


def _reschedule(workout_id: int, day: str) -> dict[str, object]:
    return {
        "operations": [
            {
                "op": "reschedule_workout",
                "workout_id": workout_id,
                "scheduled_date": day,
            }
        ]
    }


@pytest.mark.asyncio
async def test_validate_revision_is_dry_run_and_never_writes(
    service: PlanningService, migrated_db: SQLiteRepository
) -> None:
    created = await service.create_training_plan_v2(**_payload())
    workout_id = created.weeks[0].workouts[0].id
    assert workout_id is not None

    validation = await service.validate_plan_revision(
        created.id,
        expected_version=0,
        changes=_reschedule(workout_id, "2026-12-09"),
    )

    assert validation.valid is True
    assert validation.errors == []
    assert validation.current_version == 0
    assert validation.diff["base_version"] == 0
    assert validation.diff["version"] == 0
    reschedules = [
        change
        for change in validation.diff["changes"]
        if change["entity"] == "workout" and change["action"] == "reschedule"
    ]
    assert len(reschedules) == 1
    assert reschedules[0]["before"] == {"scheduled_date": "2026-12-08"}
    assert reschedules[0]["after"] == {"scheduled_date": "2026-12-09"}

    unchanged = await service.get_training_plan_v2(created.id)
    assert unchanged.version == 0
    assert unchanged.current_revision == 1
    assert unchanged.weeks[0].workouts[0].scheduled_date == date(2026, 12, 8)
    creation = await service.list_plan_revisions(created.id)
    assert [revision.revision for revision in creation] == [1]
    assert creation[0].reason == "plan created"
    assert creation[0].diff["summary"]["plan"]["create"] == 1


@pytest.mark.asyncio
async def test_apply_revision_is_atomic_audited_and_stable(
    service: PlanningService,
) -> None:
    created = await service.create_training_plan_v2(**_payload())
    week_id = created.weeks[0].id
    workout_id = created.weeks[0].workouts[0].id
    target_id = created.weeks[0].targets[0].id
    assert week_id is not None and workout_id is not None and target_id is not None

    result = await service.revise_training_plan(
        created.id,
        expected_version=0,
        changes=_reschedule(workout_id, "2026-12-09"),
        reason="Move easy run after travel",
        actor="coach:hermes",
        source="mcp",
        idempotency_key="rev-1",
    )

    assert result.plan.version == 1
    assert result.plan.current_revision == 2
    assert result.plan.audited is True
    assert result.plan.weeks[0].id == week_id
    assert result.plan.weeks[0].workouts[0].id == workout_id
    assert result.plan.weeks[0].targets[0].id == target_id
    assert result.plan.weeks[0].workouts[0].scheduled_date == date(2026, 12, 9)
    assert result.revision.revision == 2
    assert result.revision.base_version == 0
    assert result.revision.version == 1
    assert result.revision.reason == "Move easy run after travel"
    assert result.revision.actor == "coach:hermes"
    assert result.revision.source == "mcp"
    assert result.revision.created_at is not None
    assert result.revision.snapshot is not None
    assert result.revision.diff["summary"]["workout"]["reschedule"] == 1
    assert result.idempotent_replay is False

    assert result.plan.updated_at == result.revision.created_at

    fetched = await service.get_plan_revision(created.id, 2)
    assert fetched.revision == 2
    assert fetched.snapshot == result.revision.snapshot

    listed = await service.list_plan_revisions(created.id)
    assert [revision.revision for revision in listed] == [2, 1]
    assert listed[0].snapshot is None
    assert listed[0].diff["summary"]["workout"]["reschedule"] == 1

    with pytest.raises(NotFoundError):
        await service.get_plan_revision(created.id, 3)


@pytest.mark.asyncio
async def test_idempotent_retry_returns_original_and_conflicting_reuse_is_rejected(
    service: PlanningService,
) -> None:
    created = await service.create_training_plan_v2(**_payload())
    workout_id = created.weeks[0].workouts[0].id
    assert workout_id is not None

    first = await service.revise_training_plan(
        created.id,
        expected_version=0,
        changes=_reschedule(workout_id, "2026-12-09"),
        reason="Move run",
        actor="coach",
        idempotency_key="same-key",
    )
    second = await service.revise_training_plan(
        created.id,
        expected_version=0,
        changes=_reschedule(workout_id, "2026-12-09"),
        reason="Move run",
        actor="coach",
        idempotency_key="same-key",
    )

    assert second.idempotent_replay is True
    assert second.revision.revision == first.revision.revision == 2
    assert second.plan.version == first.plan.version == 1
    assert second.plan.weeks[0].workouts[0].scheduled_date == date(2026, 12, 9)
    assert len(await service.list_plan_revisions(created.id)) == 2

    with pytest.raises(ConflictError):
        await service.revise_training_plan(
            created.id,
            expected_version=0,
            changes=_reschedule(workout_id, "2026-12-11"),
            reason="Different payload",
            actor="coach",
            idempotency_key="same-key",
        )

    unchanged = await service.get_training_plan_v2(created.id)
    assert unchanged.version == 1
    assert unchanged.weeks[0].workouts[0].scheduled_date == date(2026, 12, 9)
    assert len(await service.list_plan_revisions(created.id)) == 2


@pytest.mark.asyncio
async def test_stale_version_is_rejected_without_mutation(
    service: PlanningService,
) -> None:
    created = await service.create_training_plan_v2(**_payload())
    workout_id = created.weeks[0].workouts[0].id
    assert workout_id is not None
    await service.revise_training_plan(
        created.id,
        expected_version=0,
        changes=_reschedule(workout_id, "2026-12-09"),
        reason="First revision",
    )

    validation = await service.validate_plan_revision(
        created.id,
        expected_version=0,
        changes=_reschedule(workout_id, "2026-12-11"),
    )
    assert validation.valid is False
    assert any("stale_expected_version" in error for error in validation.errors)

    with pytest.raises(ConflictError):
        await service.revise_training_plan(
            created.id,
            expected_version=0,
            changes=_reschedule(workout_id, "2026-12-11"),
            reason="Stale write",
        )

    unchanged = await service.get_training_plan_v2(created.id)
    assert unchanged.version == 1
    assert unchanged.weeks[0].workouts[0].scheduled_date == date(2026, 12, 9)
    assert len(await service.list_plan_revisions(created.id)) == 2


@pytest.mark.asyncio
async def test_invalid_revision_has_no_side_effects(
    service: PlanningService,
) -> None:
    created = await service.create_training_plan_v2(**_payload())

    validation = await service.validate_plan_revision(
        created.id,
        expected_version=0,
        changes={
            "operations": [
                {
                    "op": "reschedule_workout",
                    "workout_id": 999999,
                    "scheduled_date": "2026-12-09",
                }
            ]
        },
    )
    assert validation.valid is False
    assert validation.diff == {}
    assert any("not found" in error for error in validation.errors)

    with pytest.raises(ValueError):
        await service.revise_training_plan(
            created.id,
            expected_version=0,
            changes={
                "operations": [
                    {
                        "op": "reschedule_workout",
                        "workout_id": 999999,
                        "scheduled_date": "2026-12-09",
                    }
                ]
            },
            reason="Invalid target",
        )

    unchanged = await service.get_training_plan_v2(created.id)
    assert unchanged.version == 0
    creation = await service.list_plan_revisions(created.id)
    assert [revision.revision for revision in creation] == [1]
    assert creation[0].reason == "plan created"


@pytest.mark.asyncio
async def test_completed_workout_cannot_be_silently_rescheduled_or_erased(
    service: PlanningService,
) -> None:
    created = await service.create_training_plan_v2(**_payload())
    workout_id = created.weeks[0].workouts[0].id
    assert workout_id is not None

    completed = await service.revise_training_plan(
        created.id,
        expected_version=0,
        changes={
            "operations": [
                {
                    "op": "update_workout",
                    "workout_id": workout_id,
                    "patch": {"status": "completed"},
                }
            ]
        },
        reason="Mark session completed",
    )
    assert completed.plan.version == 1
    assert completed.plan.weeks[0].workouts[0].status == "completed"

    for changes in (
        _reschedule(workout_id, "2026-12-11"),
        {"operations": [{"op": "delete_workout", "workout_id": workout_id}]},
    ):
        validation = await service.validate_plan_revision(
            created.id, expected_version=1, changes=changes
        )
        assert validation.valid is False
        assert any("completed workout" in error for error in validation.errors)
        with pytest.raises(ValueError):
            await service.revise_training_plan(
                created.id,
                expected_version=1,
                changes=changes,
                reason="Silent change",
            )

    # A direct v2 structural replacement is also audited and cannot erase it.
    current = await service.get_training_plan_v2(created.id)
    week = _week_payload(current.weeks[0])
    keep_first = dict(week["workouts"][0])
    keep_first["scheduled_date"] = "2026-12-11"
    week["workouts"] = [keep_first, week["workouts"][1]]
    with pytest.raises(ValueError, match="completed workout"):
        await service.update_training_plan_v2(
            created.id,
            expected_version=1,
            patch={"blocks": [], "weeks": [week]},
        )

    still_completed = await service.get_training_plan_v2(created.id)
    assert still_completed.version == 1
    assert still_completed.weeks[0].workouts[0].scheduled_date == date(2026, 12, 8)

    corrected = await service.revise_training_plan(
        created.id,
        expected_version=1,
        changes={
            "operations": [
                {
                    "op": "correct_completed_workout",
                    "workout_id": workout_id,
                    "patch": {"description": "Factual correction after review"},
                }
            ]
        },
        reason="Correct completed workout record",
        actor="coach",
    )
    assert corrected.plan.version == 2
    assert corrected.revision.revision == 3


@pytest.mark.asyncio
async def test_v2_update_routes_through_audit_and_legacy_crud_stays_legacy(
    service: PlanningService, migrated_db: SQLiteRepository
) -> None:
    legacy = await service.create_training_plan(
        title="Legacy",
        weeks=[
            PlanWeek(
                week_start=date(2026, 12, 7),
                targets=[PlanTarget(kind="long_run", distance_m=20000)],
            )
        ],
        goal_ids=[],
    )
    assert legacy.audited is False
    revised_legacy = await service.update_training_plan(
        plan_id=legacy.id,
        title="Legacy revised",
        weeks=[
            PlanWeek(
                week_start=date(2026, 12, 7),
                targets=[PlanTarget(kind="long_run", distance_m=22000)],
            )
        ],
        goal_ids=[],
        expected_version=0,
    )
    assert revised_legacy.title == "Legacy revised"
    assert revised_legacy.version == 1
    assert await service.list_plan_revisions(legacy.id) == []

    created = await service.create_training_plan_v2(**_payload())
    workout_id = created.weeks[0].workouts[0].id
    assert workout_id is not None
    await service.revise_training_plan(
        created.id,
        expected_version=0,
        changes=_reschedule(workout_id, "2026-12-09"),
        reason="Audited change",
    )
    updated = await service.update_training_plan_v2(
        created.id, expected_version=1, patch={"title": "Autumn build revised"}
    )
    assert updated.version == 2
    assert updated.title == "Autumn build revised"
    revisions = await service.list_plan_revisions(created.id)
    assert [revision.revision for revision in revisions] == [3, 2, 1]

    # The repository-level v2 write is blocked once a plan is audited.
    replacement = await service.get_training_plan_v2(created.id)
    with pytest.raises(ValueError, match="audited"):
        await migrated_db.update_plan_v2(replacement, expected_version=2)

    # Legacy full replacement cannot bypass an audited plan either.
    with pytest.raises(ValueError, match="v2 structure"):
        await service.update_training_plan(
            plan_id=created.id,
            title="Overwrite",
            weeks=[],
            goal_ids=[],
        )


@pytest.mark.asyncio
async def test_failed_revision_write_rolls_back_version_and_log(
    service: PlanningService,
    migrated_db: SQLiteRepository,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created = await service.create_training_plan_v2(**_payload())
    workout_id = created.weeks[0].workouts[0].id
    assert workout_id is not None

    def explode(*args: object, **kwargs: object) -> dict[str, object]:
        raise RuntimeError("simulated diff failure")

    monkeypatch.setattr(repo_module, "plan_diff", explode)
    with pytest.raises(RuntimeError, match="simulated diff failure"):
        await service.revise_training_plan(
            created.id,
            expected_version=0,
            changes=_reschedule(workout_id, "2026-12-09"),
            reason="Will roll back",
        )

    rolled_back = await service.get_training_plan_v2(created.id)
    assert rolled_back.version == 0
    assert rolled_back.current_revision == 1
    assert rolled_back.weeks[0].workouts[0].scheduled_date == date(2026, 12, 8)
    revisions = await service.list_plan_revisions(created.id)
    assert [revision.revision for revision in revisions] == [1]
    assert revisions[0].reason == "plan created"


@pytest.mark.asyncio
async def test_revision_supports_insertion_cancellation_and_target_adjustment(
    service: PlanningService,
) -> None:
    created = await service.create_training_plan_v2(**_payload())
    week_id = created.weeks[0].id
    target_id = created.weeks[0].targets[0].id
    second_workout_id = created.weeks[0].workouts[1].id
    assert week_id is not None and target_id is not None and second_workout_id is not None

    result = await service.revise_training_plan(
        created.id,
        expected_version=0,
        changes={
            "operations": [
                {
                    "op": "insert_workout",
                    "week_id": week_id,
                    "position": 0,
                    "workout": {
                        "scheduled_date": "2026-12-07",
                        "sport": "running",
                        "workout_type": "recovery",
                        "duration_min_s": 1200,
                    },
                },
                {
                    "op": "update_week",
                    "week_id": week_id,
                    "patch": {"purpose": "revised aerobic week"},
                },
                {
                    "op": "update_target",
                    "target_id": target_id,
                    "patch": {"min": 31000},
                },
                {"op": "cancel_workout", "workout_id": second_workout_id},
            ]
        },
        reason="Adjust the week",
    )

    assert result.plan.version == 1
    week = result.plan.weeks[0]
    assert week.purpose == "revised aerobic week"
    assert week.targets[0].min_value == 31000
    assert len(week.workouts) == 3
    assert week.workouts[0].workout_type == "recovery"
    assert week.workouts[0].id is not None
    assert week.workouts[2].id == second_workout_id
    assert week.workouts[2].status == "cancelled"

    summary = result.revision.diff["summary"]
    assert summary["workout"]["insert"] == 1
    assert summary["workout"]["status_change"] == 1
    assert summary["week"]["update"] == 1
    assert summary["target"]["update"] == 1
    target_changes = [
        change
        for change in result.revision.diff["changes"]
        if change["entity"] == "target" and change["id"] == target_id
    ]
    assert target_changes[0]["parent_id"] == week_id

    snapshot_week = result.revision.snapshot["weeks"][0]
    snapshot_ids = [workout["id"] for workout in snapshot_week["workouts"]]
    assert snapshot_ids[0] == week.workouts[0].id
    assert len(set(snapshot_ids)) == 3


def _two_week_payload() -> dict[str, object]:
    return {
        "title": "Two week plan",
        "weeks": [
            {
                "week_start": "2026-12-07",
                "workouts": [
                    {
                        "scheduled_date": "2026-12-08",
                        "sport": "running",
                        "workout_type": "easy",
                    }
                ],
            },
            {
                "week_start": "2026-12-14",
                "workouts": [
                    {
                        "scheduled_date": "2026-12-15",
                        "sport": "running",
                        "workout_type": "long",
                    }
                ],
            },
        ],
    }


@pytest.mark.asyncio
async def test_cross_week_reschedule_keeps_stable_id_and_moves_parent(
    service: PlanningService,
) -> None:
    created = await service.create_training_plan_v2(**_two_week_payload())
    first_week, second_week = created.weeks
    moved_id = first_week.workouts[0].id
    other_id = second_week.workouts[0].id
    assert moved_id is not None and other_id is not None

    result = await service.revise_training_plan(
        created.id,
        expected_version=0,
        changes=_reschedule(moved_id, "2026-12-15"),
        reason="Move workout to the next week",
    )

    moved_week_one, moved_week_two = result.plan.weeks
    assert moved_week_one.workouts == []
    assert [workout.id for workout in moved_week_two.workouts] == [other_id, moved_id]
    moved = moved_week_two.workouts[1]
    assert moved.week_id == second_week.id
    assert moved.week_start == date(2026, 12, 14)
    assert moved.scheduled_date == date(2026, 12, 15)

    changes = [
        change
        for change in result.revision.diff["changes"]
        if change["entity"] == "workout" and change["id"] == moved_id
    ]
    assert len(changes) == 1
    assert changes[0]["action"] == "reschedule"
    assert changes[0]["before_parent_id"] == first_week.id
    assert changes[0]["after_parent_id"] == second_week.id
    assert changes[0]["parent_id"] == second_week.id

    snapshot_week_two = result.revision.snapshot["weeks"][1]
    assert [workout["id"] for workout in snapshot_week_two["workouts"]] == [
        other_id,
        moved_id,
    ]

    dated = await service.get_planned_workouts(start=date(2026, 12, 14), end=date(2026, 12, 20))
    assert {workout.id for workout in dated} == {other_id, moved_id}


@pytest.mark.asyncio
async def test_completed_workout_protection_includes_parent_week(
    service: PlanningService,
) -> None:
    created = await service.create_training_plan_v2(**_two_week_payload())
    first_week, second_week = created.weeks
    moved_id = first_week.workouts[0].id
    assert moved_id is not None

    completed = await service.revise_training_plan(
        created.id,
        expected_version=0,
        changes={
            "operations": [
                {
                    "op": "update_workout",
                    "workout_id": moved_id,
                    "patch": {"status": "completed"},
                }
            ]
        },
        reason="Complete workout",
    )
    assert completed.plan.version == 1

    weeks_payload = [_week_payload(first_week), _week_payload(second_week)]
    moved_payload = _workout_payload(completed.plan.weeks[0].workouts[0])
    moved_payload["scheduled_date"] = "2026-12-15"
    weeks_payload[0]["workouts"] = []
    weeks_payload[1]["workouts"].append(moved_payload)

    validation = await service.validate_plan_revision(
        created.id,
        expected_version=1,
        changes={"weeks": weeks_payload},
    )
    assert validation.valid is False
    assert validation.diff == {}
    assert any("moved to another week" in error for error in validation.errors)

    with pytest.raises(ValueError, match="moved to another week"):
        await service.update_training_plan_v2(
            created.id,
            expected_version=1,
            patch={"blocks": [], "weeks": weeks_payload},
        )
    unchanged = await service.get_training_plan_v2(created.id)
    assert unchanged.version == 1
    assert unchanged.weeks[0].workouts[0].id == moved_id


@pytest.mark.asyncio
async def test_creation_and_lifecycle_changes_are_immutable_revisions(
    service: PlanningService,
) -> None:
    created = await service.create_training_plan_v2(**_payload())
    assert created.audited is True
    assert created.current_revision == 1
    creation = await service.get_plan_revision(created.id, 1)
    assert creation.reason == "plan created"
    assert creation.created_at == created.updated_at
    assert creation.diff["operations"] == [{"op": "create_plan"}]
    assert creation.snapshot["weeks"][0]["workouts"][0]["id"] is not None

    active = await service.activate_training_plan(created.id, expected_version=0)
    assert active.status == "active"
    assert active.version == 1
    assert active.current_revision == 2
    activation = await service.get_plan_revision(created.id, 2)
    assert activation.created_at == active.updated_at
    assert activation.snapshot["status"] == "active"
    assert any(
        change["entity"] == "plan"
        and change["action"] == "update"
        and change["after"] == {"status": "active"}
        for change in activation.diff["changes"]
    )

    archived = await service.archive_training_plan(created.id, expected_version=1)
    assert archived.status == "archived"
    assert archived.version == 2
    assert archived.current_revision == 3
    archive = await service.get_plan_revision(created.id, 3)
    assert archive.created_at == archived.updated_at
    assert archive.snapshot["status"] == "archived"
    assert [revision.revision for revision in await service.list_plan_revisions(created.id)] == [
        3,
        2,
        1,
    ]

    legacy = await service.create_training_plan(
        title="Legacy",
        weeks=[PlanWeek(week_start=date(2026, 12, 7))],
        goal_ids=[],
    )
    assert legacy.audited is False
    assert legacy.current_revision == 0
    assert await service.list_plan_revisions(legacy.id) == []
    activated_legacy = await service.activate_training_plan(legacy.id, expected_version=0)
    assert activated_legacy.status == "active"
    assert await service.list_plan_revisions(legacy.id) == []


@pytest.mark.asyncio
async def test_idempotency_persists_warnings_and_survives_repository_race(
    service: PlanningService,
    migrated_db: SQLiteRepository,
) -> None:
    await service.update_athlete_profile(patch={"available_days": ["monday"]})
    created = await service.create_training_plan_v2(**_payload())
    workout_id = created.weeks[0].workouts[0].id
    assert workout_id is not None

    first = await service.revise_training_plan(
        created.id,
        expected_version=0,
        changes=_reschedule(workout_id, "2026-12-09"),
        reason="Move run",
        actor="coach",
        idempotency_key="warn-key",
    )
    assert first.warnings
    assert any("outside declared available_days" in warning for warning in first.warnings)
    replay = await service.revise_training_plan(
        created.id,
        expected_version=0,
        changes=_reschedule(workout_id, "2026-12-09"),
        reason="Move run",
        actor="coach",
        idempotency_key="warn-key",
    )
    assert replay.idempotent_replay is True
    assert replay.warnings == first.warnings
    assert replay.revision.warnings == first.warnings
    assert replay.plan.updated_at == first.plan.updated_at

    stored = await migrated_db.get_plan_revision_by_idempotency_key(created.id, "warn-key")
    assert stored is not None
    current = await service.get_training_plan_v2(created.id)
    raced = await migrated_db.apply_plan_revision(
        current,
        expected_version=0,
        reason=stored.reason,
        actor=stored.actor,
        source=stored.source,
        idempotency_key="warn-key",
        request_fingerprint=stored.request_fingerprint or "",
        changes=stored.diff.get("operations"),
        warnings=stored.warnings,
    )
    assert raced.idempotent_replay is True
    assert raced.warnings == first.warnings
    assert raced.revision == first.revision.revision
    assert len(await service.list_plan_revisions(created.id)) == 2


@pytest.mark.asyncio
async def test_ownership_validation_and_goal_link_guard(
    service: PlanningService,
    migrated_db: SQLiteRepository,
) -> None:
    first = await service.create_training_plan_v2(**_payload())
    second = await service.create_training_plan_v2(
        title="Other",
        blocks=[
            {
                "title": "Other block",
                "start_date": "2026-12-07",
                "end_date": "2026-12-20",
            }
        ],
        weeks=[_payload()["weeks"][0]],
    )
    other_block_id = second.blocks[0].id
    other_workout_id = second.weeks[0].workouts[0].id
    assert other_block_id is not None and other_workout_id is not None

    block_validation = await service.validate_plan_revision(
        first.id,
        expected_version=0,
        changes={
            "operations": [
                {
                    "op": "update_week",
                    "week_id": first.weeks[0].id,
                    "patch": {"block_id": other_block_id},
                }
            ]
        },
    )
    assert block_validation.valid is False
    assert block_validation.diff == {}
    assert any("does not belong" in error for error in block_validation.errors)

    workout_validation = await service.validate_plan_revision(
        first.id,
        expected_version=0,
        changes=_reschedule(other_workout_id, "2026-12-09"),
    )
    assert workout_validation.valid is False
    assert workout_validation.diff == {}
    assert any("not found" in error for error in workout_validation.errors)

    goal = await service.create_goal(
        event="Test race",
        target_date=date(2027, 1, 1),
        distance_m=10000.0,
        ascent_m=100.0,
        status="active",
        gpx_xml=None,
    )
    with_goal = await service.create_training_plan_v2(
        title="With goal", goal_ids=[goal.id], weeks=[_payload()["weeks"][0]]
    )
    assert with_goal.goal_ids == [goal.id]
    with pytest.raises(ValueError, match="audited"):
        await migrated_db.set_plan_goal_links(with_goal.id, [goal.id])

    legacy_with_goal = await service.create_training_plan(
        title="Legacy with goal",
        weeks=[],
        goal_ids=[goal.id],
    )
    assert legacy_with_goal.goal_ids == [goal.id]


def _block_payload(block: Any) -> dict[str, object]:
    return {
        "id": block.id,
        "title": block.title,
        "phase": block.phase,
        "purpose": block.purpose,
        "start_date": block.start_date.isoformat(),
        "end_date": block.end_date.isoformat(),
    }


@pytest.mark.asyncio
async def test_flexible_parent_only_move_appears_in_diff(
    service: PlanningService,
) -> None:
    created = await service.create_training_plan_v2(
        title="Flexible move",
        weeks=[
            {
                "week_start": "2026-12-07",
                "workouts": [
                    {
                        "sport": "running",
                        "workout_type": "long",
                        "flexible": True,
                    }
                ],
            },
            {"week_start": "2026-12-14"},
        ],
    )
    first_week, second_week = created.weeks
    workout_id = first_week.workouts[0].id
    assert workout_id is not None

    result = await service.revise_training_plan(
        created.id,
        expected_version=0,
        changes={
            "operations": [
                {
                    "op": "reschedule_workout",
                    "workout_id": workout_id,
                    "week_id": second_week.id,
                }
            ]
        },
        reason="Move flexible session to next week",
    )

    moved = result.plan.weeks[1].workouts[0]
    assert moved.id == workout_id
    assert moved.scheduled_date is None
    assert moved.week_id == second_week.id
    changes = [
        change
        for change in result.revision.diff["changes"]
        if change["entity"] == "workout" and change["id"] == workout_id
    ]
    assert len(changes) == 1
    assert changes[0]["action"] == "reschedule"
    assert changes[0]["fields"] == ["week_id"]
    assert changes[0]["before"] == {"week_id": first_week.id}
    assert changes[0]["after"] == {"week_id": second_week.id}
    assert changes[0]["before_parent_id"] == first_week.id
    assert changes[0]["after_parent_id"] == second_week.id


@pytest.mark.asyncio
async def test_omitted_scheduled_date_retains_original(
    service: PlanningService,
) -> None:
    created = await service.create_training_plan_v2(**_payload())
    week = created.weeks[0]
    workout = week.workouts[0]
    assert workout.id is not None and workout.scheduled_date is not None

    validation = await service.validate_plan_revision(
        created.id,
        expected_version=0,
        changes={
            "operations": [
                {
                    "op": "reschedule_workout",
                    "workout_id": workout.id,
                    "week_id": week.id,
                }
            ]
        },
    )
    assert validation.valid is True
    assert validation.proposed_plan is not None
    retained = validation.proposed_plan.weeks[0].workouts[0]
    assert retained.scheduled_date == workout.scheduled_date


@pytest.mark.asyncio
async def test_duplicate_stable_ids_rejected_before_dry_run_or_write(
    service: PlanningService,
) -> None:
    created = await service.create_training_plan_v2(
        title="Duplicate ids",
        blocks=[
            {
                "title": "Base",
                "start_date": "2026-12-07",
                "end_date": "2026-12-13",
            }
        ],
        weeks=[
            {
                **_payload()["weeks"][0],
                "block_index": 0,
            }
        ],
    )
    week = created.weeks[0]
    block = created.blocks[0]
    target = week.targets[0]
    workout = week.workouts[0]
    assert (
        week.id is not None
        and block.id is not None
        and target.id is not None
        and workout.id is not None
    )

    single_week = _week_payload(week)
    duplicate_week_payload = [
        single_week,
        {"id": week.id, "week_start": "2026-12-14"},
    ]
    duplicate_workout_week = _week_payload(week)
    duplicate_workout_week["workouts"] = [
        _workout_payload(workout),
        _workout_payload(workout),
    ]
    duplicate_target_week = _week_payload(week)
    duplicate_target_week["targets"] = [
        {
            "id": target.id,
            "metric": "run_distance",
            "unit": "m",
            "min": 30000,
        },
        {
            "id": target.id,
            "metric": "run_distance",
            "unit": "m",
            "min": 31000,
        },
    ]

    variants = [
        {"blocks": [_block_payload(block), _block_payload(block)], "weeks": [single_week]},
        {"blocks": [_block_payload(block)], "weeks": duplicate_week_payload},
        {"blocks": [_block_payload(block)], "weeks": [duplicate_target_week]},
        {"blocks": [_block_payload(block)], "weeks": [duplicate_workout_week]},
    ]
    for changes in variants:
        validation = await service.validate_plan_revision(
            created.id, expected_version=0, changes=changes
        )
        assert validation.valid is False
        assert validation.diff == {}
        assert any("duplicate" in error for error in validation.errors)
        with pytest.raises(ValueError, match="duplicate"):
            await service.revise_training_plan(
                created.id,
                expected_version=0,
                changes=changes,
                reason="Duplicate ids",
            )

    unchanged = await service.get_training_plan_v2(created.id)
    assert unchanged.version == 0
    assert [r.revision for r in await service.list_plan_revisions(created.id)] == [1]


@pytest.mark.asyncio
async def test_replace_structure_checks_all_parent_ownership(
    service: PlanningService,
) -> None:
    first = await service.create_training_plan_v2(
        title="First",
        blocks=[{"title": "First block", "start_date": "2026-12-07", "end_date": "2026-12-13"}],
        weeks=[{**_payload()["weeks"][0], "block_index": 0}],
    )
    second = await service.create_training_plan_v2(
        title="Second",
        blocks=[{"title": "Second block", "start_date": "2026-12-07", "end_date": "2026-12-13"}],
        weeks=[{**_payload()["weeks"][0], "block_index": 0}],
    )
    first_week = first.weeks[0]
    second_week = second.weeks[0]
    second_block = second.blocks[0]
    second_target = second_week.targets[0]
    second_workout = second_week.workouts[0]
    assert (
        first_week.id is not None
        and second_week.id is not None
        and second_block.id is not None
        and second_target.id is not None
        and second_workout.id is not None
    )
    base_block = _block_payload(first.blocks[0])
    base_week = _week_payload(first_week)

    foreign_week = _week_payload(second_week)
    foreign_week["block_id"] = base_block["id"]
    foreign_target = _week_payload(first_week)
    foreign_target["targets"] = [
        {
            "id": second_target.id,
            "metric": "run_distance",
            "unit": "m",
            "min": 30000,
        }
    ]
    foreign_workout = _week_payload(first_week)
    foreign_workout["workouts"] = [
        {
            "id": second_workout.id,
            "sport": "running",
            "workout_type": "easy",
            "flexible": True,
        }
    ]

    variants = [
        {"blocks": [_block_payload(second_block)], "weeks": [base_week]},
        {"blocks": [base_block], "weeks": [foreign_week]},
        {"blocks": [base_block], "weeks": [foreign_target]},
        {"blocks": [base_block], "weeks": [foreign_workout]},
    ]
    for changes in variants:
        validation = await service.validate_plan_revision(
            first.id, expected_version=0, changes=changes
        )
        assert validation.valid is False
        assert validation.diff == {}
        assert any("does not belong" in error for error in validation.errors)


@pytest.mark.asyncio
async def test_completed_correction_cannot_be_combined_with_other_mutation(
    service: PlanningService,
) -> None:
    created = await service.create_training_plan_v2(**_two_week_payload())
    first_week, _second_week = created.weeks
    workout_id = first_week.workouts[0].id
    assert workout_id is not None

    completed = await service.revise_training_plan(
        created.id,
        expected_version=0,
        changes={
            "operations": [
                {
                    "op": "update_workout",
                    "workout_id": workout_id,
                    "patch": {"status": "completed"},
                }
            ]
        },
        reason="Complete workout",
    )
    weeks_payload = [
        _week_payload(completed.plan.weeks[0]),
        _week_payload(completed.plan.weeks[1]),
    ]
    moved = dict(weeks_payload[0]["workouts"][0])
    moved["scheduled_date"] = "2026-12-15"
    weeks_payload[0]["workouts"] = []
    weeks_payload[1]["workouts"].append(moved)

    validation = await service.validate_plan_revision(
        created.id,
        expected_version=1,
        changes={
            "operations": [
                {
                    "op": "correct_completed_workout",
                    "workout_id": workout_id,
                    "patch": {"description": "Explicit correction"},
                },
                {
                    "op": "replace_structure",
                    "blocks": [],
                    "weeks": weeks_payload,
                },
            ]
        },
    )
    assert validation.valid is False
    assert validation.diff == {}
    assert any(
        "only be changed by its explicit correction operation" in error
        for error in validation.errors
    )

    unchanged = await service.get_training_plan_v2(created.id)
    assert unchanged.version == 1
    assert unchanged.weeks[0].workouts[0].id == workout_id


@pytest.mark.asyncio
async def test_operations_cannot_mix_with_sibling_keys(
    service: PlanningService,
) -> None:
    created = await service.create_training_plan_v2(**_payload())
    workout_id = created.weeks[0].workouts[0].id
    assert workout_id is not None
    changes = {
        "operations": [
            {
                "op": "reschedule_workout",
                "workout_id": workout_id,
                "scheduled_date": "2026-12-09",
            }
        ],
        "title": "Sneaky title",
    }
    validation = await service.validate_plan_revision(
        created.id, expected_version=0, changes=changes
    )
    assert validation.valid is False
    assert validation.diff == {}
    assert any("cannot mix operations" in error for error in validation.errors)
    with pytest.raises(ValueError, match="cannot mix operations"):
        await service.revise_training_plan(
            created.id,
            expected_version=0,
            changes=changes,
            reason="Mixed keys",
        )
    unchanged = await service.get_training_plan_v2(created.id)
    assert unchanged.title == "Autumn build"
    assert unchanged.version == 0


@pytest.mark.asyncio
async def test_audited_goal_link_guard_runs_inside_transaction(
    service: PlanningService,
    migrated_db: SQLiteRepository,
) -> None:
    goal = await service.create_goal(
        event="Goal",
        target_date=date(2027, 1, 1),
        distance_m=10000.0,
        ascent_m=100.0,
        status="active",
        gpx_xml=None,
    )
    plan = await service.create_training_plan_v2(
        title="Audited", goal_ids=[goal.id], weeks=[_payload()["weeks"][0]]
    )
    before_links = await migrated_db.get_plan_goal_links(plan.id)
    with pytest.raises(ValueError, match="audited"):
        await migrated_db.set_plan_goal_links(plan.id, [])
    assert migrated_db._db.in_transaction is False
    assert await migrated_db.get_plan_goal_links(plan.id) == before_links


@pytest.mark.asyncio
async def test_replace_structure_rebinds_parents_without_false_reschedules(
    service: PlanningService,
) -> None:
    created = await service.create_training_plan_v2(**_payload())
    week = created.weeks[0]

    validation = await service.validate_plan_revision(
        created.id,
        expected_version=0,
        changes={"weeks": [_week_payload(week)]},
    )
    assert validation.valid is True
    assert validation.diff["changes"] == []


@pytest.mark.asyncio
async def test_update_week_rebinds_workouts_without_false_reschedules(
    service: PlanningService,
) -> None:
    created = await service.create_training_plan_v2(**_payload())
    week = created.weeks[0]

    validation = await service.validate_plan_revision(
        created.id,
        expected_version=0,
        changes={
            "operations": [
                {
                    "op": "update_week",
                    "week_id": week.id,
                    "patch": {"purpose": "new purpose"},
                }
            ]
        },
    )
    assert validation.valid is True
    assert not any(change["entity"] == "workout" for change in validation.diff["changes"])
    assert any(
        change["entity"] == "week"
        and change["action"] == "update"
        and change["after"] == {"purpose": "new purpose"}
        for change in validation.diff["changes"]
    )


@pytest.mark.asyncio
async def test_insert_week_rebinds_workouts_as_inserts(
    service: PlanningService,
) -> None:
    created = await service.create_training_plan_v2(**_payload())

    validation = await service.validate_plan_revision(
        created.id,
        expected_version=0,
        changes={
            "operations": [
                {
                    "op": "insert_week",
                    "week": {
                        "week_start": "2026-12-14",
                        "workouts": [
                            {
                                "sport": "running",
                                "workout_type": "easy",
                                "flexible": True,
                            }
                        ],
                    },
                }
            ]
        },
    )
    assert validation.valid is True
    workout_changes = [
        change for change in validation.diff["changes"] if change["entity"] == "workout"
    ]
    assert len(workout_changes) == 1
    assert workout_changes[0]["action"] == "insert"


@pytest.mark.asyncio
async def test_replace_structure_target_must_stay_in_its_parent_week(
    service: PlanningService,
) -> None:
    created = await service.create_training_plan_v2(
        title="Target parents",
        weeks=[
            {
                "week_start": "2026-12-07",
                "targets": [{"metric": "run_distance", "unit": "m", "min": 10000}],
            },
            {
                "week_start": "2026-12-14",
                "targets": [{"metric": "run_distance", "unit": "m", "min": 20000}],
            },
        ],
    )
    weeks_payload = [_week_payload(week) for week in created.weeks]
    moved_target = weeks_payload[0]["targets"][0]
    weeks_payload[0]["targets"] = []
    weeks_payload[1]["targets"].append(moved_target)

    validation = await service.validate_plan_revision(
        created.id,
        expected_version=0,
        changes={"weeks": weeks_payload},
    )
    assert validation.valid is False
    assert validation.diff == {}
    assert any("does not belong to week" in error for error in validation.errors)

    with pytest.raises(ValueError, match="does not belong to week"):
        await service.revise_training_plan(
            created.id,
            expected_version=0,
            changes={"weeks": weeks_payload},
            reason="Move target parent",
        )
    unchanged = await service.get_training_plan_v2(created.id)
    assert unchanged.version == 0
    assert unchanged.weeks[0].targets[0].id == moved_target["id"]
