"""Deterministic concurrency and rollback coverage for the shared connection.

The CLI and MCP server share one ``SQLiteRepository``/connection across
application services. These tests exercise overlapping writes and a failing
multi-statement write so a regression cannot reintroduce interleaved
transactions or partial commits.
"""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import UTC, date, datetime, timedelta

import pytest

from pacebase.adapters.sqlite.repositories import SQLiteRepository  # type: ignore[import-untyped]
from pacebase.domain.entities import (  # type: ignore[import-untyped]
    Goal,
    PlanTarget,
    PlanWeek,
    SubjectiveFeeling,
    TrainingConstraint,
    TrainingPlan,
)

NOW = datetime(2026, 8, 11, 12, 0, tzinfo=UTC)


@pytest.mark.asyncio
async def test_concurrent_cross_service_writes_serialize(
    migrated_db: SQLiteRepository,
) -> None:
    """Mixed repository writes on one connection all commit without collision."""
    repo = migrated_db

    async def write_goal(index: int) -> int:
        saved = await repo.save_goal(Goal(event=f"goal-{index}", target_date=date(2027, 1, 1)))
        assert saved.id is not None
        return saved.id

    async def write_feeling(index: int) -> int:
        saved = await repo.save_feeling(
            SubjectiveFeeling(
                timestamp=NOW + timedelta(minutes=index),
                energy=(index % 5) + 1,
            )
        )
        assert saved.id is not None
        return saved.id

    async def write_constraint(index: int) -> int:
        saved = await repo.save_training_constraint(
            TrainingConstraint(
                constraint_type="travel",
                scope=f"trip-{index}",
                start_date=date(2026, 9, 1),
                end_date=date(2026, 9, 3),
            )
        )
        assert saved.id is not None
        return saved.id

    async def write_sync_run() -> int:
        run = await repo.start_sync_run()
        await repo.finish_sync_run(run.id, "succeeded")
        return run.id

    goal_ids, feeling_ids, constraint_ids, run_ids = await asyncio.gather(
        asyncio.gather(*(write_goal(i) for i in range(5))),
        asyncio.gather(*(write_feeling(i) for i in range(5))),
        asyncio.gather(*(write_constraint(i) for i in range(5))),
        asyncio.gather(*(write_sync_run() for _ in range(5))),
    )

    assert len(set(goal_ids)) == 5
    assert len(set(feeling_ids)) == 5
    assert len(set(constraint_ids)) == 5
    assert len(await repo.list_goals()) == 5
    assert len({feeling.id for feeling in await repo.list_feelings()}) == 5
    assert len(await repo.list_training_constraints(as_of=date(2026, 9, 2))) == 5
    for run_id in run_ids:
        run = await repo.get_sync_run(run_id)
        assert run is not None
        assert run.status == "succeeded"


@pytest.mark.asyncio
async def test_failed_write_rolls_back_before_concurrent_writer_commits(
    migrated_db: SQLiteRepository,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failing multi-statement write leaves no rows for another writer to commit.

    The failing ``save_plan`` is paused inside its transaction. A concurrent
    ``save_goal`` must wait for the lock instead of committing the plan's
    partial rows, and the failed plan must roll back completely.
    """
    repo = migrated_db
    started = asyncio.Event()
    release = asyncio.Event()
    original_insert_target = SQLiteRepository._insert_plan_target

    async def paused_insert_target(
        self: SQLiteRepository,
        week_id: int,
        target: PlanTarget,
        position: int,
    ) -> int:
        started.set()
        await release.wait()
        return await original_insert_target(self, week_id, target, position)

    monkeypatch.setattr(SQLiteRepository, "_insert_plan_target", paused_insert_target)

    plan = TrainingPlan(
        title="failing plan",
        weeks=[
            PlanWeek(
                week_start=date(2026, 8, 10),
                targets=[PlanTarget(kind="long_run", distance_m=1000.0)],
            )
        ],
        # Missing goal triggers the FK failure after the partial inserts.
        goal_ids=[999_999],
    )

    failing = asyncio.create_task(repo.save_plan(plan))
    await asyncio.wait_for(started.wait(), timeout=2.0)

    concurrent = asyncio.create_task(
        repo.save_goal(Goal(event="concurrent goal", target_date=date(2027, 1, 1)))
    )
    await asyncio.sleep(0.05)
    release.set()

    with pytest.raises(sqlite3.IntegrityError):
        await failing
    saved_goal = await concurrent

    assert saved_goal.id is not None
    assert await repo.list_plans() == []
    assert await repo.get_goal(saved_goal.id) is not None


@pytest.mark.asyncio
async def test_cancelled_write_rolls_back_and_next_write_succeeds(
    migrated_db: SQLiteRepository,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancelling a write mid-transaction must roll back and free the connection."""
    repo = migrated_db
    started = asyncio.Event()
    never = asyncio.Event()
    original_insert_target = SQLiteRepository._insert_plan_target

    async def paused_insert_target(
        self: SQLiteRepository,
        week_id: int,
        target: PlanTarget,
        position: int,
    ) -> int:
        started.set()
        await never.wait()
        return await original_insert_target(self, week_id, target, position)

    monkeypatch.setattr(SQLiteRepository, "_insert_plan_target", paused_insert_target)

    plan = TrainingPlan(
        title="cancelled plan",
        weeks=[
            PlanWeek(
                week_start=date(2026, 8, 10),
                targets=[PlanTarget(kind="long_run", distance_m=1000.0)],
            )
        ],
    )

    cancelled = asyncio.create_task(repo.create_plan_v2(plan))
    await asyncio.wait_for(started.wait(), timeout=2.0)
    cancelled.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancelled

    # If cancellation skipped the rollback, this BEGIN would fail because a
    # transaction is still open on the shared connection.
    saved = await repo.save_goal(Goal(event="after cancel", target_date=date(2027, 1, 1)))

    assert saved.id is not None
    assert await repo.list_plans() == []
    assert await repo.get_goal(saved.id) is not None


@pytest.mark.asyncio
async def test_cancelled_begin_rolls_back_before_next_write(
    migrated_db: SQLiteRepository,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancelling between BEGIN execution and return must not poison the connection."""
    repo = migrated_db
    begin_started = asyncio.Event()
    never = asyncio.Event()
    original_execute = repo._db.execute
    paused = False

    async def suspending_execute(sql: str, *args: object, **kwargs: object) -> object:
        nonlocal paused
        if not paused and sql.strip().upper() == "BEGIN IMMEDIATE":
            paused = True
            result = await original_execute(sql, *args, **kwargs)  # type: ignore[arg-type]
            begin_started.set()
            await never.wait()
            return result
        return await original_execute(sql, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(repo._db, "execute", suspending_execute)

    cancelled = asyncio.create_task(
        repo.save_goal(Goal(event="begin cancelled", target_date=date(2027, 1, 1)))
    )
    await asyncio.wait_for(begin_started.wait(), timeout=2.0)
    cancelled.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancelled

    monkeypatch.setattr(repo._db, "execute", original_execute)
    saved = await repo.save_goal(Goal(event="after begin cancel", target_date=date(2027, 1, 1)))

    assert saved.id is not None
    assert await repo.get_goal(saved.id) is not None


@pytest.mark.asyncio
async def test_reentrant_read_inside_write_is_bounded(
    migrated_db: SQLiteRepository,
) -> None:
    """A write that reads through a decorated method re-enters the lock, not deadlock."""
    repo = migrated_db
    plan = TrainingPlan(
        title="reentrant plan",
        weeks=[PlanWeek(week_start=date(2026, 8, 10))],
    )

    created = await asyncio.wait_for(repo.create_plan_v2(plan), timeout=2.0)

    assert created.id is not None
    assert created.title == "reentrant plan"


@pytest.mark.asyncio
async def test_read_does_not_observe_uncommitted_write(
    migrated_db: SQLiteRepository,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A concurrent read waits instead of seeing a writer's partial rows."""
    repo = migrated_db
    started = asyncio.Event()
    release = asyncio.Event()
    original_insert_target = SQLiteRepository._insert_plan_target

    async def paused_insert_target(
        self: SQLiteRepository,
        week_id: int,
        target: PlanTarget,
        position: int,
    ) -> int:
        started.set()
        await release.wait()
        return await original_insert_target(self, week_id, target, position)

    monkeypatch.setattr(SQLiteRepository, "_insert_plan_target", paused_insert_target)

    plan = TrainingPlan(
        title="uncommitted plan",
        weeks=[
            PlanWeek(
                week_start=date(2026, 8, 10),
                targets=[PlanTarget(kind="long_run", distance_m=1000.0)],
            )
        ],
        goal_ids=[999_999],
    )

    failing = asyncio.create_task(repo.save_plan(plan))
    await asyncio.wait_for(started.wait(), timeout=2.0)

    read = asyncio.create_task(repo.list_plans())
    await asyncio.sleep(0.05)
    assert not read.done(), "read observed rows from an uncommitted transaction"

    release.set()
    with pytest.raises(sqlite3.IntegrityError):
        await failing
    assert await read == []


@pytest.mark.asyncio
async def test_cancelled_waiting_writer_does_not_rollback_active_transaction(
    migrated_db: SQLiteRepository,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A writer cancelled before acquiring the lock must not touch the open transaction."""
    repo = migrated_db
    started = asyncio.Event()
    release = asyncio.Event()
    original_insert_target = SQLiteRepository._insert_plan_target

    async def paused_insert_target(
        self: SQLiteRepository,
        week_id: int,
        target: PlanTarget,
        position: int,
    ) -> int:
        started.set()
        await release.wait()
        return await original_insert_target(self, week_id, target, position)

    monkeypatch.setattr(SQLiteRepository, "_insert_plan_target", paused_insert_target)

    plan = TrainingPlan(
        title="active plan",
        weeks=[
            PlanWeek(
                week_start=date(2026, 8, 10),
                targets=[PlanTarget(kind="long_run", distance_m=1000.0)],
            )
        ],
    )

    active = asyncio.create_task(repo.save_plan(plan))
    await asyncio.wait_for(started.wait(), timeout=2.0)

    waiting = asyncio.create_task(
        repo.save_goal(Goal(event="cancelled waiting writer", target_date=date(2027, 1, 1)))
    )
    await asyncio.sleep(0.05)
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting

    release.set()
    saved_plan = await active

    assert saved_plan.id is not None
    assert await repo.get_plan(saved_plan.id) is not None
    assert await repo.list_goals() == []
