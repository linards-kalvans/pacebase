"""Deterministic cross-connection coverage for planning mutation atomicity.

Each test opens two independent ``SQLiteRepository`` instances on the same
temporary database file, mirroring two MCP/CLI processes. They exercise the
read-modify-write window directly: both services read before either write
happens, so a non-atomic full-row write loses one field or clears a concurrent
archive/delete.

Goal and feeling/feedback patches re-read the latest row and merge inside one
transaction. Versioned profile/constraint writes reject the stale writer with
``ConflictError`` instead of silently dropping its change.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime
from typing import Any

import pytest
import pytest_asyncio

from pacebase.adapters.gpx.parser import SafeGpxParser  # type: ignore[import-untyped]
from pacebase.adapters.sqlite.database import (  # type: ignore[import-untyped]
    open_database,
    run_migrations,
)
from pacebase.adapters.sqlite.repositories import SQLiteRepository  # type: ignore[import-untyped]
from pacebase.application.activity_feedback_service import (  # type: ignore[import-untyped]
    ActivityFeedbackService,
)
from pacebase.application.planning_service import PlanningService  # type: ignore[import-not-found]
from pacebase.domain.entities import GpxRoute  # type: ignore[import-untyped]
from pacebase.domain.errors import ConflictError, NotFoundError  # type: ignore[import-untyped]

# A fixed timeout so a broken test fails loudly instead of hanging the suite.
_TIMEOUT_S = 5.0


@pytest_asyncio.fixture
async def two_repos(db_path) -> AsyncIterator[tuple[SQLiteRepository, SQLiteRepository]]:
    """Two repositories with separate connections to one migrated database."""
    async with open_database(db_path) as first_db:
        await run_migrations(first_db)
        async with open_database(db_path) as second_db:
            yield SQLiteRepository(first_db), SQLiteRepository(second_db)


def _service(repository: SQLiteRepository, *, clock: Any = None) -> PlanningService:
    return PlanningService(repository=repository, gpx_parser=SafeGpxParser(), tz=UTC, clock=clock)


def _feedback_service(repository: SQLiteRepository) -> ActivityFeedbackService:
    return ActivityFeedbackService(repository=repository)


async def _create_race_goal(service: PlanningService) -> int:
    goal = await service.create_goal(
        event="Concurrent race",
        target_date=date(2027, 5, 15),
        distance_m=None,
        ascent_m=None,
        status="active",
        gpx_xml=None,
        goal_type="race",
        notes="original",
    )
    assert goal.id is not None
    return goal.id


async def _create_constraint(service: PlanningService) -> int:
    constraint = await service.create_training_constraint(
        constraint_type="travel",
        start_date=date(2026, 9, 1),
        end_date=date(2026, 9, 3),
        scope="conference",
        notes="original",
    )
    assert constraint.id is not None
    return constraint.id


async def _create_feeling(service: PlanningService) -> int:
    feeling = await service.record_subjective_feeling(energy=3, soreness=2, note="original")
    assert feeling.id is not None
    return feeling.id


async def _create_feedback(service: ActivityFeedbackService) -> int:
    view = await service.record_activity_feedback(
        activity_source="intervals",
        external_activity_id="act-concurrent",
        session_rpe=5,
        notes="original",
    )
    assert view.feedback.id is not None
    return view.feedback.id


# ---------------------------------------------------------------------------
# Goals
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_concurrent_disjoint_goal_patches_keep_both_updates(
    two_repos: tuple[SQLiteRepository, SQLiteRepository],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two connections patching different goal fields must not lose an update."""
    repo_a, repo_b = two_repos
    service_a = _service(repo_a)
    service_b = _service(repo_b)
    goal_id = await _create_race_goal(service_a)

    both_read = asyncio.Event()
    read_count = 0
    original_get_goal = SQLiteRepository.get_goal

    async def paused_get_goal(self: SQLiteRepository, target_goal_id: int) -> object:
        nonlocal read_count
        result = await original_get_goal(self, target_goal_id)
        if target_goal_id == goal_id:
            read_count += 1
            if read_count == 2:
                both_read.set()
            await asyncio.wait_for(both_read.wait(), timeout=_TIMEOUT_S)
        return result

    monkeypatch.setattr(SQLiteRepository, "get_goal", paused_get_goal)

    await asyncio.gather(
        service_a.update_goal_typed(goal_id, patch={"notes": "patched by A"}),
        service_b.update_goal_typed(goal_id, patch={"priority": "A"}),
    )

    final = await repo_a.get_goal(goal_id)
    assert final is not None
    assert final.notes == "patched by A"
    assert final.priority == "A"


@pytest.mark.asyncio
async def test_patch_after_soft_delete_is_rejected(
    two_repos: tuple[SQLiteRepository, SQLiteRepository],
) -> None:
    """A patch must never clear the ``deleted_at`` of an already deleted goal."""
    repo_a, _repo_b = two_repos
    service = _service(repo_a)
    goal_id = await _create_race_goal(service)
    await service.delete_goal(goal_id)

    with pytest.raises(NotFoundError):
        await service.update_goal_typed(goal_id, patch={"notes": "resurrected"})

    stored = await repo_a.get_goal(goal_id)
    assert stored is not None
    assert stored.deleted_at is not None
    assert stored.notes == "original"


@pytest.mark.asyncio
async def test_goal_patch_racing_soft_delete_does_not_resurrect(
    two_repos: tuple[SQLiteRepository, SQLiteRepository],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A patch that read before a concurrent delete must fail, not undo it."""
    repo_a, repo_b = two_repos
    service_a = _service(repo_a)
    service_b = _service(repo_b)
    goal_id = await _create_race_goal(service_a)

    read_done = asyncio.Event()
    allow_patch = asyncio.Event()
    original_get_goal = SQLiteRepository.get_goal

    async def paused_get_goal(self: SQLiteRepository, target_goal_id: int) -> object:
        result = await original_get_goal(self, target_goal_id)
        if self is repo_a and target_goal_id == goal_id:
            read_done.set()
            await asyncio.wait_for(allow_patch.wait(), timeout=_TIMEOUT_S)
        return result

    monkeypatch.setattr(SQLiteRepository, "get_goal", paused_get_goal)

    patch_task = asyncio.create_task(
        service_a.update_goal_typed(goal_id, patch={"notes": "racing patch"})
    )
    await asyncio.wait_for(read_done.wait(), timeout=_TIMEOUT_S)

    await service_b.delete_goal(goal_id)
    allow_patch.set()

    with pytest.raises(NotFoundError):
        await patch_task

    stored = await repo_a.get_goal(goal_id)
    assert stored is not None
    assert stored.deleted_at is not None
    assert stored.notes == "original"


@pytest.mark.asyncio
async def test_legacy_goal_patch_after_soft_delete_is_rejected(
    two_repos: tuple[SQLiteRepository, SQLiteRepository],
) -> None:
    """The legacy race patch path shares the same deletion guard."""
    repo_a, _repo_b = two_repos
    service = _service(repo_a)
    goal_id = await _create_race_goal(service)
    await service.delete_goal(goal_id)

    with pytest.raises(NotFoundError):
        await service.update_goal(goal_id, status="completed")

    stored = await repo_a.get_goal(goal_id)
    assert stored is not None
    assert stored.deleted_at is not None
    assert stored.status == "active"


@pytest.mark.asyncio
async def test_goal_gpx_parse_runs_before_write_transaction(
    two_repos: tuple[SQLiteRepository, SQLiteRepository],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """GPX parsing must not hold the shared write transaction."""
    repo_a, _repo_b = two_repos
    base_service = _service(repo_a)
    goal_id = await _create_race_goal(base_service)

    transaction_open = {"value": False}
    original_begin = SQLiteRepository._begin_write
    original_commit = repo_a._db.commit
    original_rollback = repo_a._db.rollback

    async def tracking_begin(self: SQLiteRepository) -> None:
        await original_begin(self)
        transaction_open["value"] = True

    async def tracking_commit() -> None:
        transaction_open["value"] = False
        await original_commit()

    async def tracking_rollback() -> None:
        transaction_open["value"] = False
        await original_rollback()

    monkeypatch.setattr(SQLiteRepository, "_begin_write", tracking_begin)
    monkeypatch.setattr(repo_a._db, "commit", tracking_commit)
    monkeypatch.setattr(repo_a._db, "rollback", tracking_rollback)

    observations: list[bool] = []

    class _TrackingParser:
        def parse(self, raw_xml: str) -> GpxRoute:
            observations.append(transaction_open["value"])
            return GpxRoute(raw_xml=raw_xml, distance_m=1234.0, ascent_m=12.0)

    service = PlanningService(repository=repo_a, gpx_parser=_TrackingParser(), tz=UTC)
    updated = await service.update_goal(goal_id, gpx_xml="<gpx>route</gpx>")

    assert observations == [False]
    assert updated.distance_m == 1234.0
    assert transaction_open["value"] is False


@pytest.mark.asyncio
async def test_goal_patch_uses_injected_clock_timestamp(
    two_repos: tuple[SQLiteRepository, SQLiteRepository],
) -> None:
    """The repository must store the application clock, not a wall clock."""
    repo_a, _repo_b = two_repos
    fixed_now = datetime(2030, 1, 2, 3, 4, 5, tzinfo=UTC)

    class _FixedClock:
        def now(self, tz: Any = None) -> datetime:
            return fixed_now

    service = _service(repo_a, clock=_FixedClock())
    goal_id = await _create_race_goal(service)

    updated = await service.update_goal_typed(goal_id, patch={"notes": "clocked"})

    assert updated.updated_at == fixed_now
    stored = await repo_a.get_goal(goal_id)
    assert stored is not None
    assert stored.updated_at == fixed_now


# ---------------------------------------------------------------------------
# Feelings
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_concurrent_disjoint_feeling_patches_keep_both_updates(
    two_repos: tuple[SQLiteRepository, SQLiteRepository],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Concurrent feeling patches merge on the latest row."""
    repo_a, repo_b = two_repos
    service_a = _service(repo_a)
    service_b = _service(repo_b)
    feeling_id = await _create_feeling(service_a)

    both_read = asyncio.Event()
    read_count = 0
    original_get_feeling = SQLiteRepository.get_feeling

    async def paused_get_feeling(self: SQLiteRepository, target_id: int) -> object:
        nonlocal read_count
        result = await original_get_feeling(self, target_id)
        if target_id == feeling_id:
            read_count += 1
            if read_count == 2:
                both_read.set()
            await asyncio.wait_for(both_read.wait(), timeout=_TIMEOUT_S)
        return result

    monkeypatch.setattr(SQLiteRepository, "get_feeling", paused_get_feeling)

    await asyncio.gather(
        service_a.update_subjective_feeling_patch(feeling_id, patch={"energy": 2}),
        service_b.update_subjective_feeling_patch(feeling_id, patch={"soreness": 5}),
    )

    stored = await repo_a.get_feeling(feeling_id)
    assert stored is not None
    assert stored.energy == 2
    assert stored.soreness == 5


@pytest.mark.asyncio
async def test_feeling_patch_racing_hard_delete_is_rejected(
    two_repos: tuple[SQLiteRepository, SQLiteRepository],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stale feeling patch must not report success after a hard delete."""
    repo_a, repo_b = two_repos
    service_a = _service(repo_a)
    feeling_id = await _create_feeling(service_a)

    read_done = asyncio.Event()
    allow_patch = asyncio.Event()
    original_get_feeling = SQLiteRepository.get_feeling

    async def paused_get_feeling(self: SQLiteRepository, target_id: int) -> object:
        result = await original_get_feeling(self, target_id)
        if self is repo_a and target_id == feeling_id:
            read_done.set()
            await asyncio.wait_for(allow_patch.wait(), timeout=_TIMEOUT_S)
        return result

    monkeypatch.setattr(SQLiteRepository, "get_feeling", paused_get_feeling)

    patch_task = asyncio.create_task(
        service_a.update_subjective_feeling_patch(feeling_id, patch={"energy": 1})
    )
    await asyncio.wait_for(read_done.wait(), timeout=_TIMEOUT_S)

    await repo_b.delete_feeling(feeling_id)
    allow_patch.set()

    with pytest.raises(NotFoundError):
        await patch_task
    assert await repo_a.get_feeling(feeling_id) is None


# ---------------------------------------------------------------------------
# Profile and constraints (versioned -> explicit conflict)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_concurrent_profile_patches_conflict_instead_of_losing_updates(
    two_repos: tuple[SQLiteRepository, SQLiteRepository],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stale profile writer is rejected rather than silently overwritten."""
    repo_a, repo_b = two_repos
    service_a = _service(repo_a)
    service_b = _service(repo_b)

    both_read = asyncio.Event()
    read_count = 0
    original_get_profile = SQLiteRepository.get_athlete_profile

    async def paused_get_profile(self: SQLiteRepository) -> object:
        nonlocal read_count
        result = await original_get_profile(self)
        read_count += 1
        if read_count == 2:
            both_read.set()
        await asyncio.wait_for(both_read.wait(), timeout=_TIMEOUT_S)
        return result

    monkeypatch.setattr(SQLiteRepository, "get_athlete_profile", paused_get_profile)

    results = await asyncio.gather(
        service_a.update_athlete_profile(patch={"primary_sport": "running"}),
        service_b.update_athlete_profile(patch={"strength_equipment": ["barbell"]}),
        return_exceptions=True,
    )

    conflicts = [item for item in results if isinstance(item, ConflictError)]
    assert len(conflicts) == 1

    stored = await repo_a.get_athlete_profile()
    assert stored is not None
    applied = (
        stored.primary_sport == "running",
        stored.strength_equipment == ["barbell"],
    )
    assert sum(applied) == 1


@pytest.mark.asyncio
async def test_patch_after_archive_is_rejected_without_mutation(
    two_repos: tuple[SQLiteRepository, SQLiteRepository],
) -> None:
    """An archived constraint must not be patched."""
    repo_a, _repo_b = two_repos
    service = _service(repo_a)
    constraint_id = await _create_constraint(service)
    await service.archive_training_constraint(constraint_id)

    with pytest.raises(ValueError):
        await service.update_training_constraint(constraint_id, patch={"notes": "mutated"})

    stored = await repo_a.get_training_constraint(constraint_id)
    assert stored is not None
    assert stored.archived_at is not None
    assert stored.notes == "original"


@pytest.mark.asyncio
async def test_constraint_patch_racing_archive_is_rejected(
    two_repos: tuple[SQLiteRepository, SQLiteRepository],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A patch that read before a concurrent archive must fail, not mutate it."""
    repo_a, repo_b = two_repos
    service_a = _service(repo_a)
    service_b = _service(repo_b)
    constraint_id = await _create_constraint(service_a)

    read_done = asyncio.Event()
    allow_patch = asyncio.Event()
    original_get = SQLiteRepository.get_training_constraint

    async def paused_get(self: SQLiteRepository, target_id: int) -> object:
        result = await original_get(self, target_id)
        if self is repo_a and target_id == constraint_id:
            read_done.set()
            await asyncio.wait_for(allow_patch.wait(), timeout=_TIMEOUT_S)
        return result

    monkeypatch.setattr(SQLiteRepository, "get_training_constraint", paused_get)

    patch_task = asyncio.create_task(
        service_a.update_training_constraint(constraint_id, patch={"notes": "patched"})
    )
    await asyncio.wait_for(read_done.wait(), timeout=_TIMEOUT_S)

    await service_b.archive_training_constraint(constraint_id)
    allow_patch.set()

    with pytest.raises((ConflictError, ValueError)):
        await patch_task

    stored = await repo_a.get_training_constraint(constraint_id)
    assert stored is not None
    assert stored.archived_at is not None
    assert stored.notes == "original"


@pytest.mark.asyncio
async def test_concurrent_constraint_patches_conflict_instead_of_losing_updates(
    two_repos: tuple[SQLiteRepository, SQLiteRepository],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stale constraint writer is rejected rather than silently overwritten."""
    repo_a, repo_b = two_repos
    service_a = _service(repo_a)
    service_b = _service(repo_b)
    constraint_id = await _create_constraint(service_a)

    both_read = asyncio.Event()
    read_count = 0
    original_get = SQLiteRepository.get_training_constraint

    async def paused_get(self: SQLiteRepository, target_id: int) -> object:
        nonlocal read_count
        result = await original_get(self, target_id)
        if target_id == constraint_id:
            read_count += 1
            if read_count == 2:
                both_read.set()
            await asyncio.wait_for(both_read.wait(), timeout=_TIMEOUT_S)
        return result

    monkeypatch.setattr(SQLiteRepository, "get_training_constraint", paused_get)

    results = await asyncio.gather(
        service_a.update_training_constraint(constraint_id, patch={"notes": "patched"}),
        service_b.update_training_constraint(constraint_id, patch={"scope": "race-week"}),
        return_exceptions=True,
    )

    conflicts = [item for item in results if isinstance(item, ConflictError)]
    assert len(conflicts) == 1

    stored = await repo_a.get_training_constraint(constraint_id)
    assert stored is not None
    applied = (stored.notes == "patched", stored.scope == "race-week")
    assert sum(applied) == 1


# ---------------------------------------------------------------------------
# Activity feedback
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_concurrent_disjoint_feedback_patches_keep_both_updates(
    two_repos: tuple[SQLiteRepository, SQLiteRepository],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Concurrent feedback corrections merge on the latest row."""
    repo_a, repo_b = two_repos
    service_a = _feedback_service(repo_a)
    service_b = _feedback_service(repo_b)
    feedback_id = await _create_feedback(service_a)

    both_read = asyncio.Event()
    read_count = 0
    original_get = SQLiteRepository.get_activity_feedback

    async def paused_get(self: SQLiteRepository, target_id: int) -> object:
        nonlocal read_count
        result = await original_get(self, target_id)
        if target_id == feedback_id:
            read_count += 1
            if read_count == 2:
                both_read.set()
            await asyncio.wait_for(both_read.wait(), timeout=_TIMEOUT_S)
        return result

    monkeypatch.setattr(SQLiteRepository, "get_activity_feedback", paused_get)

    await asyncio.gather(
        service_a.update_activity_feedback(feedback_id, patch={"notes": "patched"}),
        service_b.update_activity_feedback(feedback_id, patch={"enjoyment": 4}),
    )

    stored = await repo_a.get_activity_feedback(feedback_id)
    assert stored is not None
    assert stored.feedback.notes == "patched"
    assert stored.feedback.enjoyment == 4
