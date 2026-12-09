"""Atomic race-result mutation, correction, retraction and retry coverage.

Two independent ``SQLiteRepository`` connections mirror two MCP/CLI processes.
The tests force both services to observe the same pre-write state, then prove
that the transactional merge keeps disjoint fields, preserves or clears primary
status deterministically, rejects a concurrently deleted or retyped goal, and
supports narrow correction/retraction without inventing history or deleting
source activities. No production database is read or written.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta, timezone

import pytest
import pytest_asyncio

from pacebase.adapters.gpx.parser import SafeGpxParser  # type: ignore[import-untyped]
from pacebase.adapters.sqlite.database import (  # type: ignore[import-untyped]
    open_database,
    run_migrations,
)
from pacebase.adapters.sqlite.repositories import SQLiteRepository  # type: ignore[import-untyped]
from pacebase.application.performance_service import (  # type: ignore[import-untyped]
    PerformanceService,
)
from pacebase.domain.entities import Activity, Goal  # type: ignore[import-untyped]
from pacebase.domain.errors import (  # type: ignore[import-untyped]
    ConflictError,
    NotFoundError,
)

_TIMEOUT_S = 5.0
_RACE_DAY = date(2026, 11, 1)


@pytest_asyncio.fixture
async def two_repos(db_path) -> AsyncIterator[tuple[SQLiteRepository, SQLiteRepository]]:
    """Two repositories with separate connections to one migrated database."""
    async with open_database(db_path) as first_db:
        await run_migrations(first_db)
        async with open_database(db_path) as second_db:
            yield SQLiteRepository(first_db), SQLiteRepository(second_db)


def _service(repository: SQLiteRepository) -> PerformanceService:
    return PerformanceService(repository=repository, gpx_parser=SafeGpxParser(), tz=UTC)


async def _create_goal(repo: SQLiteRepository, *, race_day: date = _RACE_DAY) -> int:
    goal = await repo.save_goal(
        Goal(
            event="Concurrent race",
            goal_type="race",
            target_date=race_day,
            distance_m=10_000.0,
            status="active",
            category="running",
            terrain="road",
        )
    )
    assert goal.id is not None
    return goal.id


async def _create_activity(repo: SQLiteRepository, external_id: str) -> int:
    await repo.persist_page(
        raw_payloads=[],
        activities=[
            Activity(
                source="intervals",
                external_id=external_id,
                activity_type="run",
                start_time=datetime(
                    _RACE_DAY.year, _RACE_DAY.month, _RACE_DAY.day, 9, 0, tzinfo=UTC
                ),
                distance=10_050.0,
                duration=3_000,
            )
        ],
        wellness=[],
        streams={},
        cursor=None,
    )
    stored = await repo.get_activity_by_source("intervals", external_id)
    assert stored is not None and stored.id is not None
    return stored.id


async def _pause_goal_reads(
    monkeypatch: pytest.MonkeyPatch,
    repo_a: SQLiteRepository,
    repo_b: SQLiteRepository,
) -> tuple[asyncio.Event, asyncio.Event, asyncio.Event, asyncio.Event]:
    """Pause each repository's pre-write goal read until its release event fires.

    Both services therefore hold the same pre-transaction snapshot while the
    authoritative merge still has to re-read the goal under the write lock.
    """
    read_a = asyncio.Event()
    read_b = asyncio.Event()
    allow_a = asyncio.Event()
    allow_b = asyncio.Event()
    original = SQLiteRepository.get_goal

    async def paused(self: SQLiteRepository, goal_id: int) -> object:
        row = await original(self, goal_id)
        if self is repo_a:
            read_a.set()
            await allow_a.wait()
        elif self is repo_b:
            read_b.set()
            await allow_b.wait()
        return row

    monkeypatch.setattr(SQLiteRepository, "get_goal", paused)
    return read_a, read_b, allow_a, allow_b


# ---------------------------------------------------------------------------
# F1 — atomic merge across connections
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_disjoint_result_patches_across_connections_keep_both_updates(
    two_repos: tuple[SQLiteRepository, SQLiteRepository],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two connections patching different fields must not lose either patch."""
    repo_a, repo_b = two_repos
    goal_id = await _create_goal(repo_a)
    first = await _service(repo_a).link_race_result(
        goal_id=goal_id, completion_status="finished", elapsed_time_s=3_000
    )
    assert first.id is not None

    read_a, read_b, allow_a, allow_b = await _pause_goal_reads(monkeypatch, repo_a, repo_b)
    task_a = asyncio.create_task(
        _service(repo_a).link_race_result(goal_id=goal_id, result_id=first.id, notes="patched by A")
    )
    await asyncio.wait_for(read_a.wait(), timeout=_TIMEOUT_S)
    task_b = asyncio.create_task(
        _service(repo_b).link_race_result(goal_id=goal_id, result_id=first.id, elapsed_time_s=3_100)
    )
    await asyncio.wait_for(read_b.wait(), timeout=_TIMEOUT_S)
    allow_a.set()
    await task_a
    allow_b.set()
    await task_b

    final = (await repo_b.list_race_results(goal_id))[0]
    assert final.notes == "patched by A"
    assert final.elapsed_time_s == 3_100


@pytest.mark.asyncio
async def test_concurrent_first_links_keep_complementary_fields(
    two_repos: tuple[SQLiteRepository, SQLiteRepository],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two simultaneous first links to one activity produce one row with both fields."""
    repo_a, repo_b = two_repos
    goal_id = await _create_goal(repo_a)
    activity_id = await _create_activity(repo_a, "race-recording")

    read_a, read_b, allow_a, allow_b = await _pause_goal_reads(monkeypatch, repo_a, repo_b)
    task_a = asyncio.create_task(
        _service(repo_a).link_race_result(
            goal_id=goal_id,
            activity_id=activity_id,
            completion_status="finished",
            notes="A-notes",
        )
    )
    await asyncio.wait_for(read_a.wait(), timeout=_TIMEOUT_S)
    task_b = asyncio.create_task(
        _service(repo_b).link_race_result(
            goal_id=goal_id,
            activity_id=activity_id,
            completion_status="finished",
            elapsed_time_s=3_000,
        )
    )
    await asyncio.wait_for(read_b.wait(), timeout=_TIMEOUT_S)
    allow_a.set()
    await task_a
    allow_b.set()
    await task_b

    results = await repo_b.list_race_results(goal_id)
    assert len(results) == 1
    assert results[0].notes == "A-notes"
    assert results[0].elapsed_time_s == 3_000


@pytest.mark.asyncio
async def test_primary_change_racing_unrelated_patch_is_preserved(
    two_repos: tuple[SQLiteRepository, SQLiteRepository],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stale unrelated patch must not clear a concurrently set primary flag."""
    repo_a, repo_b = two_repos
    goal_id = await _create_goal(repo_a)
    first = await _service(repo_a).link_race_result(
        goal_id=goal_id, completion_status="finished", elapsed_time_s=3_000
    )
    assert first.id is not None

    read_a, read_b, allow_a, allow_b = await _pause_goal_reads(monkeypatch, repo_a, repo_b)
    task_a = asyncio.create_task(
        _service(repo_a).link_race_result(goal_id=goal_id, result_id=first.id, is_primary=True)
    )
    await asyncio.wait_for(read_a.wait(), timeout=_TIMEOUT_S)
    task_b = asyncio.create_task(
        _service(repo_b).link_race_result(
            goal_id=goal_id, result_id=first.id, notes="unrelated patch"
        )
    )
    await asyncio.wait_for(read_b.wait(), timeout=_TIMEOUT_S)
    allow_a.set()
    await task_a
    allow_b.set()
    await task_b

    final = (await repo_b.list_race_results(goal_id))[0]
    assert final.is_primary is True
    assert final.notes == "unrelated patch"


@pytest.mark.asyncio
async def test_creation_racing_goal_soft_delete_is_rejected(
    two_repos: tuple[SQLiteRepository, SQLiteRepository],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A creation that read before a concurrent delete must fail, not link."""
    repo_a, repo_b = two_repos
    goal_id = await _create_goal(repo_a)

    read_done = asyncio.Event()
    allow = asyncio.Event()
    original_get_goal = SQLiteRepository.get_goal

    async def paused(self: SQLiteRepository, target_goal_id: int) -> object:
        row = await original_get_goal(self, target_goal_id)
        if self is repo_a and target_goal_id == goal_id:
            read_done.set()
            await allow.wait()
        return row

    monkeypatch.setattr(SQLiteRepository, "get_goal", paused)

    task = asyncio.create_task(
        _service(repo_a).link_race_result(
            goal_id=goal_id, completion_status="finished", elapsed_time_s=3_000
        )
    )
    await asyncio.wait_for(read_done.wait(), timeout=_TIMEOUT_S)
    await repo_b.soft_delete_goal(goal_id)
    allow.set()

    with pytest.raises(NotFoundError):
        await task
    assert await repo_b.list_race_results(goal_id) == []


@pytest.mark.asyncio
async def test_creation_racing_goal_type_change_is_rejected(
    two_repos: tuple[SQLiteRepository, SQLiteRepository],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A goal retyped away from race before commit must not receive a result."""
    repo_a, repo_b = two_repos
    goal_id = await _create_goal(repo_a)

    read_done = asyncio.Event()
    allow = asyncio.Event()
    original_get_goal = SQLiteRepository.get_goal

    async def paused(self: SQLiteRepository, target_goal_id: int) -> object:
        row = await original_get_goal(self, target_goal_id)
        if self is repo_a and target_goal_id == goal_id:
            read_done.set()
            await allow.wait()
        return row

    monkeypatch.setattr(SQLiteRepository, "get_goal", paused)

    task = asyncio.create_task(
        _service(repo_a).link_race_result(
            goal_id=goal_id, completion_status="finished", elapsed_time_s=3_000
        )
    )
    await asyncio.wait_for(read_done.wait(), timeout=_TIMEOUT_S)
    await repo_b.update_goal_atomic(goal_id, lambda goal: replace(goal, goal_type="performance"))
    allow.set()

    with pytest.raises(ValueError, match="not a race goal"):
        await task
    assert await repo_b.list_race_results(goal_id) == []


# ---------------------------------------------------------------------------
# F1 — reported-only retry safety
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reported_only_retry_same_key_returns_the_original_result(
    migrated_db: SQLiteRepository,
) -> None:
    goal_id = await _create_goal(migrated_db)
    service = _service(migrated_db)
    payload = {
        "goal_id": goal_id,
        "completion_status": "finished",
        "elapsed_time_s": 3_000,
        "official_result": "chip 50:00",
        "idempotency_key": "reported-retry-1",
    }
    first = await service.link_race_result(**payload)
    second = await service.link_race_result(**payload)

    assert first.id == second.id
    assert len(await migrated_db.list_race_results(goal_id)) == 1


@pytest.mark.asyncio
async def test_reported_only_retry_conflicting_key_is_rejected(
    migrated_db: SQLiteRepository,
) -> None:
    goal_id = await _create_goal(migrated_db)
    service = _service(migrated_db)
    await service.link_race_result(
        goal_id=goal_id,
        completion_status="finished",
        elapsed_time_s=3_000,
        idempotency_key="reported-retry-2",
    )

    with pytest.raises(ConflictError, match="idempotency key"):
        await service.link_race_result(
            goal_id=goal_id,
            completion_status="finished",
            elapsed_time_s=3_100,
            idempotency_key="reported-retry-2",
        )
    assert len(await migrated_db.list_race_results(goal_id)) == 1


@pytest.mark.asyncio
async def test_idempotency_key_is_rejected_with_an_activity_reference(
    migrated_db: SQLiteRepository,
) -> None:
    goal_id = await _create_goal(migrated_db)
    activity_id = await _create_activity(migrated_db, "race-recording")

    with pytest.raises(ValueError, match="reported-only"):
        await _service(migrated_db).link_race_result(
            goal_id=goal_id,
            activity_id=activity_id,
            completion_status="finished",
            idempotency_key="not-a-reported-result",
        )


# ---------------------------------------------------------------------------
# F4 — narrow correction, attach/replace/unlink, retraction
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_late_activity_can_be_attached_to_a_reported_result(
    migrated_db: SQLiteRepository,
) -> None:
    goal_id = await _create_goal(migrated_db)
    service = _service(migrated_db)
    reported = await service.link_race_result(
        goal_id=goal_id,
        completion_status="finished",
        elapsed_time_s=3_000,
        notes="entered before sync",
    )
    assert reported.id is not None
    activity_id = await _create_activity(migrated_db, "late-import")

    updated = await service.correct_race_result(
        goal_id=goal_id,
        result_id=reported.id,
        patch={"activity_id": activity_id},
        reason="activity imported after the result was reported",
    )

    assert updated.id == reported.id
    assert updated.activity_source == "intervals"
    assert updated.external_activity_id == "late-import"
    assert updated.notes == "entered before sync"
    assert updated.correction_reason == "activity imported after the result was reported"
    assert updated.corrected_at is not None


@pytest.mark.asyncio
async def test_wrong_activity_link_can_be_replaced_without_deleting_activities(
    migrated_db: SQLiteRepository,
) -> None:
    goal_id = await _create_goal(migrated_db)
    first_activity = await _create_activity(migrated_db, "wrong-link")
    second_activity = await _create_activity(migrated_db, "correct-link")
    service = _service(migrated_db)
    linked = await service.link_race_result(
        goal_id=goal_id,
        activity_id=first_activity,
        completion_status="finished",
    )
    assert linked.id is not None

    corrected = await service.correct_race_result(
        goal_id=goal_id,
        result_id=linked.id,
        patch={"activity_id": second_activity},
        reason="linked the wrong recording",
    )

    assert corrected.external_activity_id == "correct-link"
    assert await migrated_db.get_activity_by_id(first_activity) is not None
    assert await migrated_db.get_activity_by_id(second_activity) is not None


@pytest.mark.asyncio
async def test_unlink_requires_a_remaining_reported_outcome(
    migrated_db: SQLiteRepository,
) -> None:
    goal_id = await _create_goal(migrated_db)
    activity_id = await _create_activity(migrated_db, "only-evidence")
    service = _service(migrated_db)
    linked = await service.link_race_result(goal_id=goal_id, activity_id=activity_id)
    assert linked.id is not None

    with pytest.raises(ValueError, match="requires an activity reference"):
        await service.correct_race_result(
            goal_id=goal_id, result_id=linked.id, patch={"activity_id": None}
        )

    # An explicit reported outcome keeps the result valid after unlinking.
    kept = await service.correct_race_result(
        goal_id=goal_id,
        result_id=linked.id,
        patch={"activity_id": None, "completion_status": "dnf", "notes": "stopped at 30k"},
    )
    assert kept.activity_source is None
    assert kept.completion_status == "dnf"


@pytest.mark.asyncio
async def test_explicit_null_clears_mistaken_elapsed_time_label_and_notes(
    migrated_db: SQLiteRepository,
) -> None:
    goal_id = await _create_goal(migrated_db)
    service = _service(migrated_db)
    reported = await service.link_race_result(
        goal_id=goal_id,
        completion_status="finished",
        elapsed_time_s=3_000,
        official_result="mistaken chip time",
        notes="mistaken notes",
    )
    assert reported.id is not None

    cleared = await service.correct_race_result(
        goal_id=goal_id,
        result_id=reported.id,
        patch={"elapsed_time_s": None, "official_result": None, "notes": None},
        reason="entered the wrong row",
    )

    assert cleared.elapsed_time_s is None
    assert cleared.official_result is None
    assert cleared.notes is None
    assert cleared.completion_status == "finished"
    # Omission still preserves everything not named in the patch.
    assert cleared.source == reported.source
    assert cleared.recorded_at == reported.recorded_at


@pytest.mark.asyncio
async def test_retraction_requires_reason_and_retains_the_row(
    migrated_db: SQLiteRepository,
) -> None:
    goal_id = await _create_goal(migrated_db)
    service = _service(migrated_db)
    reported = await service.link_race_result(
        goal_id=goal_id, completion_status="finished", elapsed_time_s=3_000, is_primary=True
    )
    assert reported.id is not None

    with pytest.raises(ValueError, match="reason"):
        await service.retract_race_result(goal_id=goal_id, result_id=reported.id, reason="   ")

    retracted = await service.retract_race_result(
        goal_id=goal_id, result_id=reported.id, reason="duplicate entry"
    )
    assert retracted.invalidated_at is not None
    assert retracted.invalidation_reason == "duplicate entry"
    assert retracted.is_primary is False

    stored = await migrated_db.list_race_results(goal_id)
    assert stored == []
    audited = await migrated_db.list_race_results(goal_id, include_invalidated=True)
    assert len(audited) == 1
    assert audited[0].id == reported.id


@pytest.mark.asyncio
async def test_retraction_is_idempotent_and_keeps_the_original_reason(
    migrated_db: SQLiteRepository,
) -> None:
    goal_id = await _create_goal(migrated_db)
    service = _service(migrated_db)
    reported = await service.link_race_result(
        goal_id=goal_id, completion_status="finished", elapsed_time_s=3_000
    )
    assert reported.id is not None
    first = await service.retract_race_result(
        goal_id=goal_id, result_id=reported.id, reason="first reason"
    )
    again = await service.retract_race_result(
        goal_id=goal_id, result_id=reported.id, reason="second reason"
    )
    assert again.invalidation_reason == "first reason"
    assert again.invalidated_at == first.invalidated_at
    assert again.updated_at == first.updated_at


@pytest.mark.asyncio
async def test_retracted_result_cannot_be_corrected(
    migrated_db: SQLiteRepository,
) -> None:
    goal_id = await _create_goal(migrated_db)
    service = _service(migrated_db)
    reported = await service.link_race_result(
        goal_id=goal_id, completion_status="finished", elapsed_time_s=3_000
    )
    assert reported.id is not None
    await service.retract_race_result(goal_id=goal_id, result_id=reported.id, reason="duplicate")

    with pytest.raises(NotFoundError):
        await service.correct_race_result(
            goal_id=goal_id, result_id=reported.id, patch={"notes": "late fix"}
        )


@pytest.mark.asyncio
async def test_linking_a_retracted_result_id_is_rejected(
    migrated_db: SQLiteRepository,
) -> None:
    """The link path must re-check retraction under the lock, not resurrect a tombstone."""
    goal_id = await _create_goal(migrated_db)
    service = _service(migrated_db)
    reported = await service.link_race_result(
        goal_id=goal_id, completion_status="finished", elapsed_time_s=3_000
    )
    assert reported.id is not None
    await service.retract_race_result(goal_id=goal_id, result_id=reported.id, reason="duplicate")

    with pytest.raises(NotFoundError):
        await service.link_race_result(
            goal_id=goal_id, result_id=reported.id, notes="stale correction"
        )

    stored = await migrated_db.list_race_results(goal_id, include_invalidated=True)
    assert [row.id for row in stored] == [reported.id]
    assert stored[0].invalidated_at is not None
    assert stored[0].notes is None


@pytest.mark.asyncio
async def test_correction_can_attach_identity_freed_by_a_tombstone(
    migrated_db: SQLiteRepository,
) -> None:
    """A corrected live result may claim an identity held only by a retracted row."""
    goal_id = await _create_goal(migrated_db)
    activity_id = await _create_activity(migrated_db, "freed-identity")
    service = _service(migrated_db)
    mistaken = await service.link_race_result(
        goal_id=goal_id, activity_id=activity_id, completion_status="finished"
    )
    assert mistaken.id is not None
    await service.retract_race_result(
        goal_id=goal_id, result_id=mistaken.id, reason="linked the wrong event"
    )
    reported = await service.link_race_result(
        goal_id=goal_id, completion_status="finished", elapsed_time_s=3_000
    )
    assert reported.id is not None and reported.activity_source is None

    corrected = await service.correct_race_result(
        goal_id=goal_id,
        result_id=reported.id,
        patch={"activity_id": activity_id},
        reason="late official activity import",
    )

    assert corrected.id == reported.id
    assert corrected.activity_source == "intervals"
    assert corrected.external_activity_id == "freed-identity"

    active = await migrated_db.list_race_results(goal_id)
    assert [row.id for row in active] == [reported.id]
    audited = await migrated_db.list_race_results(goal_id, include_invalidated=True)
    assert [row.id for row in audited] == [mistaken.id, reported.id]
    assert audited[0].invalidated_at is not None
    assert audited[0].invalidation_reason == "linked the wrong event"


@pytest.mark.asyncio
async def test_concurrent_retraction_preserves_a_committed_correction(
    two_repos: tuple[SQLiteRepository, SQLiteRepository],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A retraction must retract the latest corrected row, not a stale snapshot."""
    repo_a, repo_b = two_repos
    goal_id = await _create_goal(repo_a)
    created = await _service(repo_a).link_race_result(
        goal_id=goal_id, completion_status="finished", elapsed_time_s=3_000
    )
    assert created.id is not None

    read_a, read_b, allow_a, allow_b = await _pause_goal_reads(monkeypatch, repo_a, repo_b)
    correction = asyncio.create_task(
        _service(repo_a).correct_race_result(
            goal_id=goal_id,
            result_id=created.id,
            patch={"notes": "corrected before retraction"},
            reason="official split fixed",
        )
    )
    await asyncio.wait_for(read_a.wait(), timeout=_TIMEOUT_S)
    retraction = asyncio.create_task(
        _service(repo_b).retract_race_result(
            goal_id=goal_id, result_id=created.id, reason="duplicate entry"
        )
    )
    await asyncio.wait_for(read_b.wait(), timeout=_TIMEOUT_S)

    allow_a.set()
    await correction
    allow_b.set()
    retracted = await retraction

    assert retracted.notes == "corrected before retraction"
    assert retracted.correction_reason == "official split fixed"
    assert retracted.invalidated_at is not None
    assert retracted.invalidation_reason == "duplicate entry"
    assert await repo_b.list_race_results(goal_id) == []
    audited = await repo_b.list_race_results(goal_id, include_invalidated=True)
    assert [row.id for row in audited] == [created.id]
    assert audited[0].invalidated_at == retracted.invalidated_at


@pytest.mark.asyncio
async def test_corrected_at_never_goes_backwards_under_contention(
    two_repos: tuple[SQLiteRepository, SQLiteRepository],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A delayed correction must stamp a time at least as new as the row it merges."""
    import pacebase.application.performance_service as performance_module

    repo_a, repo_b = two_repos
    goal_id = await _create_goal(repo_a)
    created = await _service(repo_a).link_race_result(
        goal_id=goal_id, completion_status="finished", elapsed_time_s=3_000
    )
    assert created.id is not None

    early = datetime(2026, 11, 2, 9, 0, tzinfo=UTC)
    committed = datetime(2026, 11, 2, 9, 5, tzinfo=UTC)
    delayed = datetime(2026, 11, 2, 9, 10, tzinfo=UTC)
    clock = [early]

    class _Clock(datetime):
        @classmethod
        def now(cls, tz: object = None) -> datetime:  # type: ignore[override]
            return clock[-1] if tz is None else clock[-1].astimezone(tz)

    monkeypatch.setattr(performance_module, "datetime", _Clock)

    entered_a = asyncio.Event()
    allow_a = asyncio.Event()
    original_apply = SQLiteRepository.apply_race_result_patch

    async def paused_apply(self: SQLiteRepository, **kwargs: object) -> object:
        if self is repo_a:
            entered_a.set()
            await allow_a.wait()
        return await original_apply(self, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(SQLiteRepository, "apply_race_result_patch", paused_apply)

    delayed_correction = asyncio.create_task(
        _service(repo_a).correct_race_result(
            goal_id=goal_id, result_id=created.id, patch={"notes": "delayed correction"}
        )
    )
    await asyncio.wait_for(entered_a.wait(), timeout=_TIMEOUT_S)

    clock[0] = committed
    committed_correction = await _service(repo_b).correct_race_result(
        goal_id=goal_id, result_id=created.id, patch={"elapsed_time_s": 3_050}
    )
    assert committed_correction.corrected_at == committed
    assert committed_correction.corrected_at > early

    clock[0] = delayed
    allow_a.set()
    late_correction = await delayed_correction

    assert late_correction.corrected_at is not None
    assert late_correction.corrected_at >= committed_correction.corrected_at
    final = (await repo_b.list_race_results(goal_id))[0]
    assert final.corrected_at == late_correction.corrected_at


@pytest.mark.asyncio
async def test_retraction_excludes_result_from_selection_and_benchmarks(
    migrated_db: SQLiteRepository,
) -> None:
    goal_id = await _create_goal(migrated_db)
    service = _service(migrated_db)
    # Pin the clock after the synthetic race day so the benchmark filters do not
    # depend on when the suite runs.
    fixed_now = datetime(2026, 12, 31, 12, 0, tzinfo=UTC)
    service._now = lambda: fixed_now  # type: ignore[method-assign]
    mistaken = await service.link_race_result(
        goal_id=goal_id,
        completion_status="finished",
        elapsed_time_s=2_400,
        source="manual",
        is_primary=True,
    )
    valid = await service.link_race_result(
        goal_id=goal_id,
        completion_status="finished",
        elapsed_time_s=3_000,
        source="manual",
    )
    assert mistaken.id is not None and valid.id is not None

    before = await service.personal_bests(start=date(2026, 1, 1), end=date(2026, 12, 31))
    assert [entry.elapsed_time_s for entry in before.official_benchmarks] == [2_400]

    await service.retract_race_result(
        goal_id=goal_id, result_id=mistaken.id, reason="wrong time entered"
    )

    after = await service.personal_bests(start=date(2026, 1, 1), end=date(2026, 12, 31))
    assert [entry.elapsed_time_s for entry in after.official_benchmarks] == [3_000]

    retrospective = await service.race_retrospective(goal_id=goal_id)
    assert retrospective.selected_result is not None
    assert retrospective.selected_result.id == valid.id
    assert len(retrospective.results) == 2
    retracted_rows = [row for row in retrospective.results if row.invalidated_at is not None]
    assert [row.id for row in retracted_rows] == [mistaken.id]
    assert retracted_rows[0].invalidation_reason == "wrong time entered"


@pytest.mark.asyncio
async def test_retracted_result_activity_is_no_longer_excluded_from_preparation(
    migrated_db: SQLiteRepository,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Preparation exclusion is derived from valid results only."""
    goal_id = await _create_goal(migrated_db)
    activity_id = await _create_activity(migrated_db, "mislinked-recording")
    service = _service(migrated_db)
    mislinked = await service.link_race_result(
        goal_id=goal_id, activity_id=activity_id, completion_status="finished"
    )
    assert mislinked.id is not None

    captured: list[set[tuple[str, str]]] = []
    original = PerformanceService._race_preparation_for_goal

    async def capture(
        self: PerformanceService,
        goal: Goal,
        *,
        assessment_date: date,
        excluded_identities: set[tuple[str, str]] | None = None,
    ) -> object:
        captured.append(set(excluded_identities or ()))
        return await original(
            self,
            goal,
            assessment_date=assessment_date,
            excluded_identities=excluded_identities,
        )

    monkeypatch.setattr(PerformanceService, "_race_preparation_for_goal", capture)

    await service.race_retrospective(goal_id=goal_id)
    assert ("intervals", "mislinked-recording") in captured[-1]

    await service.retract_race_result(goal_id=goal_id, result_id=mislinked.id, reason="wrong event")
    await service.race_retrospective(goal_id=goal_id)
    assert ("intervals", "mislinked-recording") not in captured[-1]


@pytest.mark.asyncio
async def test_primary_selection_is_deterministic_after_retraction(
    migrated_db: SQLiteRepository,
) -> None:
    goal_id = await _create_goal(migrated_db)
    service = _service(migrated_db)
    first = await service.link_race_result(
        goal_id=goal_id, completion_status="finished", elapsed_time_s=3_000, is_primary=True
    )
    second = await service.link_race_result(
        goal_id=goal_id, completion_status="finished", elapsed_time_s=3_100
    )
    assert first.id is not None and second.id is not None

    selected, reason = PerformanceService._select_race_result(
        await migrated_db.list_race_results(goal_id)
    )
    assert selected is not None and selected.id == first.id
    assert reason is None

    await service.retract_race_result(
        goal_id=goal_id, result_id=first.id, reason="superseded recording"
    )
    selected, reason = PerformanceService._select_race_result(
        await migrated_db.list_race_results(goal_id)
    )
    assert selected is not None and selected.id == second.id
    assert reason is None


@pytest.mark.asyncio
async def test_multiple_valid_results_without_primary_remain_ambiguous(
    migrated_db: SQLiteRepository,
) -> None:
    goal_id = await _create_goal(migrated_db)
    service = _service(migrated_db)
    await service.link_race_result(
        goal_id=goal_id, completion_status="finished", elapsed_time_s=3_000
    )
    await service.link_race_result(
        goal_id=goal_id, completion_status="finished", elapsed_time_s=3_100
    )
    retrospective = await service.race_retrospective(goal_id=goal_id)
    assert retrospective.selected_result is None
    assert retrospective.selected_result_reason == "multiple_results_without_primary"


@pytest.mark.asyncio
async def test_full_row_save_primitive_also_rejects_a_deleted_goal(
    migrated_db: SQLiteRepository,
) -> None:
    """Compatibility seeding path revalidates the live race goal."""
    goal_id = await _create_goal(migrated_db)
    await migrated_db.soft_delete_goal(goal_id)

    with pytest.raises(NotFoundError):
        await migrated_db.save_race_result(_reported_result(goal_id))


# ---------------------------------------------------------------------------
# Corrective pass — retracted identity, locked validation, reserved keys,
# replay semantics and no-op mutation safety
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_retracted_identity_can_be_relinked_without_overwriting_tombstone(
    migrated_db: SQLiteRepository,
) -> None:
    """A corrected re-link must not collide with its own retracted identity."""
    goal_id = await _create_goal(migrated_db)
    activity_id = await _create_activity(migrated_db, "retracted-recording")
    service = _service(migrated_db)
    mistaken = await service.link_race_result(
        goal_id=goal_id, activity_id=activity_id, completion_status="finished"
    )
    assert mistaken.id is not None
    await service.retract_race_result(
        goal_id=goal_id, result_id=mistaken.id, reason="linked wrong race"
    )

    corrected = await service.link_race_result(
        goal_id=goal_id,
        activity_id=activity_id,
        completion_status="finished",
        elapsed_time_s=3_000,
    )

    assert corrected.id != mistaken.id
    assert corrected.elapsed_time_s == 3_000
    active = await migrated_db.list_race_results(goal_id)
    assert [row.id for row in active] == [corrected.id]
    audited = await migrated_db.list_race_results(goal_id, include_invalidated=True)
    assert [row.id for row in audited] == [mistaken.id, corrected.id]
    assert audited[0].invalidated_at is not None
    assert audited[0].invalidation_reason == "linked wrong race"


@pytest.mark.asyncio
async def test_identity_link_validates_against_the_locked_row(
    two_repos: tuple[SQLiteRepository, SQLiteRepository],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A concurrent identity change wins over the pre-transaction snapshot."""
    repo_a, repo_b = two_repos
    goal_id = await _create_goal(repo_a)
    original_activity = await _create_activity(repo_a, "original-recording")
    replacement_activity = await _create_activity(repo_a, "replacement-recording")
    linked = await _service(repo_a).link_race_result(
        goal_id=goal_id, activity_id=original_activity, completion_status="finished"
    )
    assert linked.id is not None

    read_done = asyncio.Event()
    allow = asyncio.Event()
    original_get_goal = SQLiteRepository.get_goal

    async def paused(self: SQLiteRepository, target_goal_id: int) -> object:
        row = await original_get_goal(self, target_goal_id)
        if self is repo_a and target_goal_id == goal_id:
            read_done.set()
            await allow.wait()
        return row

    monkeypatch.setattr(SQLiteRepository, "get_goal", paused)

    task = asyncio.create_task(
        _service(repo_a).link_race_result(
            goal_id=goal_id,
            result_id=linked.id,
            activity_id=original_activity,
            notes="stale identity assertion",
        )
    )
    await asyncio.wait_for(read_done.wait(), timeout=_TIMEOUT_S)
    await _service(repo_b).correct_race_result(
        goal_id=goal_id,
        result_id=linked.id,
        patch={"activity_id": replacement_activity},
        reason="recording was corrected concurrently",
    )
    allow.set()

    with pytest.raises(ValueError, match="different activity identity"):
        await task
    final = (await repo_b.list_race_results(goal_id))[0]
    assert final.external_activity_id == "replacement-recording"
    assert final.notes is None


@pytest.mark.asyncio
async def test_correction_rejects_reserved_activity_identity_keys(
    migrated_db: SQLiteRepository,
) -> None:
    """The raw identity pair must not bypass activity existence validation."""
    goal_id = await _create_goal(migrated_db)
    service = _service(migrated_db)
    reported = await service.link_race_result(
        goal_id=goal_id, completion_status="finished", elapsed_time_s=3_000
    )
    assert reported.id is not None

    with pytest.raises(ValueError, match="reserved"):
        await service.correct_race_result(
            goal_id=goal_id,
            result_id=reported.id,
            patch={
                "activity_source": "intervals",
                "external_activity_id": "never-imported",
            },
        )
    with pytest.raises(ValueError, match="reserved"):
        await service.correct_race_result(
            goal_id=goal_id,
            result_id=reported.id,
            patch={"activity_source": "intervals"},
        )
    stored = (await migrated_db.list_race_results(goal_id))[0]
    assert stored.activity_source is None


@pytest.mark.asyncio
async def test_replay_after_correction_returns_the_current_row(
    migrated_db: SQLiteRepository,
) -> None:
    """A retry identifies the created row, so later corrections remain visible."""
    goal_id = await _create_goal(migrated_db)
    service = _service(migrated_db)
    payload = {
        "goal_id": goal_id,
        "completion_status": "finished",
        "elapsed_time_s": 3_000,
        "notes": "initial note",
        "idempotency_key": "replay-after-correction",
    }
    created = await service.link_race_result(**payload)
    assert created.id is not None
    await service.correct_race_result(
        goal_id=goal_id,
        result_id=created.id,
        patch={"notes": "corrected note"},
        reason="typo",
    )

    replay = await service.link_race_result(**payload)

    assert replay.id == created.id
    assert replay.notes == "corrected note"
    assert replay.correction_reason == "typo"
    assert len(await migrated_db.list_race_results(goal_id, include_invalidated=True)) == 1


@pytest.mark.asyncio
async def test_replay_after_retraction_returns_the_retracted_row(
    migrated_db: SQLiteRepository,
) -> None:
    """Replay must not resurrect a retracted row or insert a duplicate."""
    goal_id = await _create_goal(migrated_db)
    service = _service(migrated_db)
    payload = {
        "goal_id": goal_id,
        "completion_status": "finished",
        "elapsed_time_s": 3_000,
        "idempotency_key": "replay-after-retraction",
    }
    created = await service.link_race_result(**payload)
    assert created.id is not None
    await service.retract_race_result(
        goal_id=goal_id, result_id=created.id, reason="duplicate entry"
    )

    replay = await service.link_race_result(**payload)

    assert replay.id == created.id
    assert replay.invalidated_at is not None
    assert replay.invalidation_reason == "duplicate entry"
    assert await migrated_db.list_race_results(goal_id) == []
    assert len(await migrated_db.list_race_results(goal_id, include_invalidated=True)) == 1


@pytest.mark.asyncio
async def test_retry_fingerprint_canonicalizes_equivalent_timestamps(
    migrated_db: SQLiteRepository,
) -> None:
    """The same instant in a different offset is the same request, not a conflict."""
    goal_id = await _create_goal(migrated_db)
    service = _service(migrated_db)
    utc_instant = datetime(2026, 11, 1, 9, 0, tzinfo=UTC)
    first = await service.link_race_result(
        goal_id=goal_id,
        completion_status="finished",
        elapsed_time_s=3_000,
        recorded_at=utc_instant.astimezone(timezone(timedelta(hours=2))),
        idempotency_key="canonical-instant",
    )
    second = await service.link_race_result(
        goal_id=goal_id,
        completion_status="finished",
        elapsed_time_s=3_000,
        recorded_at=utc_instant,
        idempotency_key="canonical-instant",
    )

    assert second.id == first.id
    assert len(await migrated_db.list_race_results(goal_id)) == 1


@pytest.mark.asyncio
async def test_concurrent_same_key_creation_produces_one_row(
    two_repos: tuple[SQLiteRepository, SQLiteRepository],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two connections retrying one key at the same time still create one row."""
    repo_a, repo_b = two_repos
    goal_id = await _create_goal(repo_a)

    read_a, read_b, allow_a, allow_b = await _pause_goal_reads(monkeypatch, repo_a, repo_b)
    payload = {
        "goal_id": goal_id,
        "completion_status": "finished",
        "elapsed_time_s": 3_000,
        "idempotency_key": "concurrent-retry",
    }
    task_a = asyncio.create_task(_service(repo_a).link_race_result(**payload))
    await asyncio.wait_for(read_a.wait(), timeout=_TIMEOUT_S)
    task_b = asyncio.create_task(_service(repo_b).link_race_result(**payload))
    await asyncio.wait_for(read_b.wait(), timeout=_TIMEOUT_S)
    allow_a.set()
    first = await task_a
    allow_b.set()
    second = await task_b

    assert first.id == second.id
    assert len(await repo_b.list_race_results(goal_id)) == 1


@pytest.mark.asyncio
async def test_identical_relink_does_not_rewrite_correction_audit(
    migrated_db: SQLiteRepository,
) -> None:
    """Re-submitting the stored values is a no-op, not a new correction."""
    goal_id = await _create_goal(migrated_db)
    service = _service(migrated_db)
    created = await service.link_race_result(
        goal_id=goal_id,
        completion_status="finished",
        elapsed_time_s=3_000,
        notes="stored note",
    )
    assert created.id is not None
    assert created.corrected_at is None

    relinked = await service.link_race_result(
        goal_id=goal_id,
        result_id=created.id,
        completion_status="finished",
        elapsed_time_s=3_000,
        notes="stored note",
        source=created.source,
        recorded_at=created.recorded_at,
        is_primary=False,
    )

    assert relinked.corrected_at is None
    assert relinked.correction_reason is None
    assert relinked.updated_at == created.updated_at


@pytest.mark.asyncio
async def test_full_row_save_primitive_cannot_resurrect_a_retracted_result(
    migrated_db: SQLiteRepository,
) -> None:
    """A stale full-row write must not clear an existing retraction."""
    goal_id = await _create_goal(migrated_db)
    service = _service(migrated_db)
    created = await service.link_race_result(
        goal_id=goal_id, completion_status="finished", elapsed_time_s=3_000
    )
    assert created.id is not None
    retracted = await service.retract_race_result(
        goal_id=goal_id, result_id=created.id, reason="duplicate entry"
    )
    stale = replace(retracted, invalidated_at=None, invalidation_reason=None)

    with pytest.raises(ConflictError, match="retracted"):
        await migrated_db.save_race_result(stale)

    stored = (await migrated_db.list_race_results(goal_id, include_invalidated=True))[0]
    assert stored.invalidated_at == retracted.invalidated_at
    assert stored.invalidation_reason == "duplicate entry"


def _reported_result(goal_id: int):
    from pacebase.domain.entities import RaceResult

    return RaceResult(
        goal_id=goal_id,
        completion_status="finished",
        elapsed_time_s=3_000,
        source="manual",
        recorded_at=datetime(2026, 11, 2, 9, 0, tzinfo=UTC),
    )
