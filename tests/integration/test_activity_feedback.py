"""Offline activity feedback records, idempotency and link stability.

Uses a throwaway migrated SQLite database and the real repository and
application service. No provider credentials, network calls or real athlete
data are involved.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from pacebase.adapters.sqlite.repositories import SQLiteRepository  # type: ignore[import-untyped]
from pacebase.application.activity_feedback_service import (  # type: ignore[import-untyped]
    ActivityFeedbackService,
)
from pacebase.domain.activity_feedback import ActivityFeedback  # type: ignore[import-untyped]
from pacebase.domain.entities import Activity  # type: ignore[import-untyped]
from pacebase.domain.errors import ConflictError, NotFoundError  # type: ignore[import-untyped]


def _service(repo: SQLiteRepository) -> ActivityFeedbackService:
    return ActivityFeedbackService(repository=repo)


async def _seed_planned_workout(repo: SQLiteRepository, *, workout_id: int = 71) -> None:
    db = repo._db
    await db.execute(
        "INSERT OR IGNORE INTO plans (id, title, description, created_at, updated_at) "
        "VALUES (21, 'Feedback base', NULL, '2026-08-01T11:00:00+00:00', "
        "'2026-08-02T11:00:00+00:00')"
    )
    await db.execute(
        "INSERT OR IGNORE INTO plan_weeks (id, plan_id, week_start, outline, position) "
        "VALUES (31, 21, '2026-08-10', 'Base week', 0)"
    )
    await db.execute(
        "INSERT INTO planned_workouts (id, week_id, scheduled_date, sport, "
        "workout_type, purpose, description, priority, flexible, status, "
        "position, created_at, updated_at) "
        "VALUES (?, 31, '2026-08-11', 'running', 'easy', 'aerobic', 'easy run', "
        "'normal', 0, 'planned', 0, '2026-08-01T12:00:00+00:00', "
        "'2026-08-02T12:00:00+00:00')",
        (workout_id,),
    )
    await db.commit()


def _activity(*, perceived_effort: int | None) -> Activity:
    return Activity(
        source="intervals",
        external_id="act-1",
        activity_type="Running",
        start_time=datetime(2026, 8, 11, 6, 0, tzinfo=UTC),
        duration=3600,
        distance=10000.0,
        perceived_effort=perceived_effort,
    )


async def _persist_activity(repo: SQLiteRepository, *, perceived_effort: int | None) -> None:
    await repo.persist_page(
        raw_payloads=[],
        activities=[_activity(perceived_effort=perceived_effort)],
        wellness=[],
        streams={},
        cursor=None,
    )


@pytest.mark.asyncio
async def test_records_rpe_only_and_notes_only(migrated_db: SQLiteRepository) -> None:
    service = _service(migrated_db)
    rpe = await service.record_activity_feedback(
        activity_source="intervals", external_activity_id="act-1", session_rpe=0
    )
    notes = await service.record_activity_feedback(
        activity_source="intervals", external_activity_id="act-2", notes="legs heavy"
    )
    assert rpe.feedback.session_rpe == 0
    assert rpe.feedback.notes is None
    assert notes.feedback.session_rpe is None
    assert notes.feedback.notes == "legs heavy"
    ten = await service.record_activity_feedback(
        activity_source="intervals", external_activity_id="act-3", session_rpe=10
    )
    assert ten.feedback.session_rpe == 10


@pytest.mark.asyncio
async def test_requires_one_meaningful_observation(migrated_db: SQLiteRepository) -> None:
    service = _service(migrated_db)
    with pytest.raises(ValueError, match="RPE, difficulty, enjoyment"):
        await service.record_activity_feedback(
            activity_source="intervals", external_activity_id="act-1"
        )
    with pytest.raises(ValueError, match="RPE, difficulty, enjoyment"):
        await service.record_activity_feedback(
            activity_source="intervals", external_activity_id="act-1", notes="   "
        )


@pytest.mark.asyncio
async def test_rpe_bounds_and_type_are_enforced(migrated_db: SQLiteRepository) -> None:
    service = _service(migrated_db)
    for bad in (-1, 11):
        with pytest.raises(ValueError, match="session_rpe must be in 0..10"):
            await service.record_activity_feedback(
                activity_source="intervals", external_activity_id="act-1", session_rpe=bad
            )
    for bad in (True, 5.5, "6"):
        with pytest.raises(TypeError, match="session_rpe"):
            await service.record_activity_feedback(
                activity_source="intervals",
                external_activity_id="act-1",
                session_rpe=bad,  # type: ignore[arg-type]
            )


@pytest.mark.asyncio
async def test_identity_and_untracked_rules(migrated_db: SQLiteRepository) -> None:
    await _seed_planned_workout(migrated_db)
    service = _service(migrated_db)
    with pytest.raises(ValueError, match="provided together"):
        await service.record_activity_feedback(activity_source="intervals", notes="identity half")
    with pytest.raises(ValueError, match="requires activity_source"):
        await service.record_activity_feedback(notes="no anchor")
    with pytest.raises(ValueError, match="requires a planned_workout_id"):
        await service.record_activity_feedback(untracked=True, notes="untracked")
    with pytest.raises(ValueError, match="must not carry"):
        await service.record_activity_feedback(
            activity_source="intervals",
            external_activity_id="act-1",
            planned_workout_id=71,
            untracked=True,
            notes="contradiction",
        )
    untracked = await service.record_activity_feedback(
        untracked=True, planned_workout_id=71, notes="gym session, no watch"
    )
    assert untracked.feedback.is_untracked
    assert untracked.recorded_activity_found is False
    assert untracked.planned_workout_found is True
    assert untracked.provider_perceived_effort is None


@pytest.mark.asyncio
async def test_provider_exertion_is_preserved_separately(
    migrated_db: SQLiteRepository,
) -> None:
    await _persist_activity(migrated_db, perceived_effort=8)
    service = _service(migrated_db)
    view = await service.record_activity_feedback(
        activity_source="intervals", external_activity_id="act-1", session_rpe=5
    )
    assert view.feedback.session_rpe == 5
    assert view.provider_perceived_effort == 8
    assert view.recorded_activity_found is True

    stored = await migrated_db.get_activity_by_source("intervals", "act-1")
    assert stored is not None
    assert stored.perceived_effort == 8

    updated = await service.update_activity_feedback(view.feedback.id, patch={"session_rpe": 9})
    assert updated.provider_perceived_effort == 8
    assert updated.feedback.session_rpe == 9
    stored = await migrated_db.get_activity_by_source("intervals", "act-1")
    assert stored is not None and stored.perceived_effort == 8


@pytest.mark.asyncio
async def test_duplicate_record_and_conflicting_reuse(migrated_db: SQLiteRepository) -> None:
    service = _service(migrated_db)
    first = await service.record_activity_feedback(
        activity_source="intervals",
        external_activity_id="act-1",
        session_rpe=6,
        idempotency_key="key-1",
    )
    replay = await service.record_activity_feedback(
        activity_source="intervals",
        external_activity_id="act-1",
        session_rpe=6,
        idempotency_key="key-1",
    )
    assert replay.feedback.id == first.feedback.id
    assert replay.feedback.created_at == first.feedback.created_at

    with pytest.raises(ConflictError, match="different request"):
        await service.record_activity_feedback(
            activity_source="intervals",
            external_activity_id="act-1",
            session_rpe=7,
            idempotency_key="key-1",
        )
    with pytest.raises(ConflictError, match="already exists for this activity"):
        await service.record_activity_feedback(
            activity_source="intervals",
            external_activity_id="act-1",
            session_rpe=7,
            idempotency_key="key-2",
        )


@pytest.mark.asyncio
async def test_failed_record_does_not_poison_idempotency_key(
    migrated_db: SQLiteRepository,
) -> None:
    service = _service(migrated_db)
    with pytest.raises(NotFoundError, match="planned workout 71 not found"):
        await service.record_activity_feedback(
            untracked=True,
            planned_workout_id=71,
            notes="retry me",
            idempotency_key="key-retry",
        )
    await _seed_planned_workout(migrated_db)
    created = await service.record_activity_feedback(
        untracked=True,
        planned_workout_id=71,
        notes="retry me",
        idempotency_key="key-retry",
    )
    assert created.feedback.id is not None
    assert created.planned_workout_found is True


@pytest.mark.asyncio
async def test_stable_identity_across_reimport_and_missing_links(
    migrated_db: SQLiteRepository,
) -> None:
    service = _service(migrated_db)
    before = await service.record_activity_feedback(
        activity_source="intervals", external_activity_id="act-1", session_rpe=4
    )
    assert before.recorded_activity_found is False
    assert before.provider_perceived_effort is None

    await _persist_activity(migrated_db, perceived_effort=7)
    after_import = await service.get_activity_feedback(before.feedback.id)
    assert after_import.feedback.id == before.feedback.id
    assert after_import.feedback.session_rpe == 4
    assert after_import.recorded_activity_found is True
    assert after_import.provider_perceived_effort == 7

    await _persist_activity(migrated_db, perceived_effort=9)
    reimported = await service.get_activity_feedback(before.feedback.id)
    assert reimported.recorded_activity_found is True
    assert reimported.provider_perceived_effort == 9
    assert reimported.feedback.session_rpe == 4


@pytest.mark.asyncio
async def test_deleted_planned_workout_keeps_feedback(
    migrated_db: SQLiteRepository,
) -> None:
    await _seed_planned_workout(migrated_db)
    service = _service(migrated_db)
    view = await service.record_activity_feedback(
        activity_source="intervals",
        external_activity_id="act-1",
        planned_workout_id=71,
        notes="linked",
    )
    assert view.planned_workout_found is True

    await migrated_db._db.execute("DELETE FROM plans WHERE id = 21")
    await migrated_db._db.commit()

    stored = await service.get_activity_feedback(view.feedback.id)
    assert stored.feedback.planned_workout_id == 71
    assert stored.planned_workout_found is False
    assert stored.feedback.notes == "linked"


@pytest.mark.asyncio
async def test_update_patch_clear_and_validation(migrated_db: SQLiteRepository) -> None:
    await _seed_planned_workout(migrated_db)
    service = _service(migrated_db)
    created = await service.record_activity_feedback(
        activity_source="intervals",
        external_activity_id="act-1",
        session_rpe=6,
        notes="steady",
    )
    cleared = await service.update_activity_feedback(
        created.feedback.id, patch={"session_rpe": None}
    )
    assert cleared.feedback.session_rpe is None
    assert cleared.feedback.notes == "steady"

    with pytest.raises(ValueError, match="RPE, difficulty, enjoyment"):
        await service.update_activity_feedback(created.feedback.id, patch={"notes": None})
    with pytest.raises(ValueError, match="unsupported activity feedback fields"):
        await service.update_activity_feedback(
            created.feedback.id, patch={"external_activity_id": "other"}
        )
    with pytest.raises(NotFoundError, match="planned workout 999 not found"):
        await service.update_activity_feedback(
            created.feedback.id, patch={"planned_workout_id": 999}
        )
    linked = await service.update_activity_feedback(
        created.feedback.id, patch={"planned_workout_id": 71}
    )
    assert linked.planned_workout_found is True
    unlinked = await service.update_activity_feedback(
        created.feedback.id, patch={"planned_workout_id": None}
    )
    assert unlinked.feedback.planned_workout_id is None


@pytest.mark.asyncio
async def test_list_filters_and_pagination(migrated_db: SQLiteRepository) -> None:
    await _seed_planned_workout(migrated_db)
    service = _service(migrated_db)
    first = await service.record_activity_feedback(
        activity_source="intervals", external_activity_id="act-1", notes="one"
    )
    await service.record_activity_feedback(
        activity_source="intervals",
        external_activity_id="act-2",
        planned_workout_id=71,
        notes="two",
    )
    everything = await service.list_activity_feedback(limit=10, offset=0)
    assert len(everything) == 2
    by_workout = await service.list_activity_feedback(planned_workout_id=71)
    assert [item.feedback.notes for item in by_workout] == ["two"]
    by_identity = await service.list_activity_feedback(
        activity_source="intervals", external_activity_id="act-1"
    )
    assert [item.feedback.id for item in by_identity] == [first.feedback.id]
    page = await service.list_activity_feedback(limit=1, offset=1)
    assert len(page) == 1
    with pytest.raises(ValueError, match="limit"):
        await service.list_activity_feedback(limit=0)
    with pytest.raises(ValueError, match="offset"):
        await service.list_activity_feedback(offset=-1)
    with pytest.raises(NotFoundError):
        await service.get_activity_feedback(999)


@pytest.mark.asyncio
async def test_correction_survives_deleted_linked_workout(
    migrated_db: SQLiteRepository,
) -> None:
    await _seed_planned_workout(migrated_db, workout_id=71)
    service = _service(migrated_db)
    created = await service.record_activity_feedback(
        activity_source="intervals",
        external_activity_id="act-1",
        planned_workout_id=71,
        notes="linked",
    )
    await migrated_db._db.execute("DELETE FROM plans WHERE id = 21")
    await migrated_db._db.commit()

    corrected = await service.update_activity_feedback(
        created.feedback.id, patch={"session_rpe": 5, "notes": "linked, late note"}
    )
    assert corrected.feedback.planned_workout_id == 71
    assert corrected.planned_workout_found is False
    assert corrected.feedback.session_rpe == 5
    assert corrected.feedback.notes == "linked, late note"

    with pytest.raises(NotFoundError, match="planned workout 999 not found"):
        await service.update_activity_feedback(
            created.feedback.id, patch={"planned_workout_id": 999}
        )


@pytest.mark.asyncio
async def test_link_update_rejects_duplicate_untracked_target(
    migrated_db: SQLiteRepository,
) -> None:
    await _seed_planned_workout(migrated_db, workout_id=71)
    await _seed_planned_workout(migrated_db, workout_id=72)
    service = _service(migrated_db)
    first = await service.record_activity_feedback(
        untracked=True, planned_workout_id=71, notes="gym A"
    )
    second = await service.record_activity_feedback(
        untracked=True, planned_workout_id=72, notes="gym B"
    )
    with pytest.raises(ConflictError, match="already exists for this untracked"):
        await service.update_activity_feedback(second.feedback.id, patch={"planned_workout_id": 71})
    stored_first = await service.get_activity_feedback(first.feedback.id)
    stored_second = await service.get_activity_feedback(second.feedback.id)
    assert stored_first.feedback.planned_workout_id == 71
    assert stored_second.feedback.planned_workout_id == 72


@pytest.mark.asyncio
async def test_integrity_failures_translate_to_conflict(
    migrated_db: SQLiteRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _seed_planned_workout(migrated_db, workout_id=71)
    await _seed_planned_workout(migrated_db, workout_id=72)
    service = _service(migrated_db)
    await service.record_activity_feedback(untracked=True, planned_workout_id=71, notes="gym A")
    second = await service.record_activity_feedback(
        untracked=True, planned_workout_id=72, notes="gym B"
    )

    async def _skip_duplicate_check(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(migrated_db, "_reject_duplicate_feedback", _skip_duplicate_check)
    with pytest.raises(ConflictError, match="conflicts with existing data"):
        await service.update_activity_feedback(second.feedback.id, patch={"planned_workout_id": 71})
    stored = await service.get_activity_feedback(second.feedback.id)
    assert stored.feedback.planned_workout_id == 72


@pytest.mark.asyncio
async def test_activity_identity_is_immutable_at_persistence_boundary(
    migrated_db: SQLiteRepository,
) -> None:
    service = _service(migrated_db)
    created = await service.record_activity_feedback(
        activity_source="intervals", external_activity_id="act-1", session_rpe=4
    )
    forged = ActivityFeedback(
        id=created.feedback.id,
        activity_source="intervals",
        external_activity_id="act-2",
        session_rpe=9,
        created_at=created.feedback.created_at,
        updated_at=created.feedback.updated_at,
    )
    with pytest.raises(ValueError, match="identity and untracked mode are immutable"):
        await migrated_db.save_activity_feedback(forged)
    stored = await service.get_activity_feedback(created.feedback.id)
    assert stored.feedback.external_activity_id == "act-1"
    assert stored.feedback.session_rpe == 4


@pytest.mark.asyncio
async def test_optional_difficulty_enjoyment_and_discomfort(
    migrated_db: SQLiteRepository,
) -> None:
    service = _service(migrated_db)
    difficulty_only = await service.record_activity_feedback(
        activity_source="intervals",
        external_activity_id="act-1",
        perceived_difficulty=4,
    )
    assert difficulty_only.feedback.perceived_difficulty == 4
    assert difficulty_only.feedback.session_rpe is None

    combined = await service.record_activity_feedback(
        activity_source="intervals",
        external_activity_id="act-2",
        enjoyment=5,
        discomfort_notes="left knee tight",
    )
    assert combined.feedback.enjoyment == 5
    assert combined.feedback.discomfort_notes == "left knee tight"

    for field, bad in (
        ("perceived_difficulty", 0),
        ("perceived_difficulty", 6),
        ("enjoyment", 0),
        ("enjoyment", 6),
    ):
        with pytest.raises(ValueError, match=f"{field} must be in 1..5"):
            await service.record_activity_feedback(
                activity_source="intervals",
                external_activity_id="act-3",
                **{field: bad},
            )
    for field, bad in (
        ("perceived_difficulty", True),
        ("enjoyment", 3.5),
    ):
        with pytest.raises(TypeError, match=field):
            await service.record_activity_feedback(
                activity_source="intervals",
                external_activity_id="act-3",
                **{field: bad},
            )

    cleared = await service.update_activity_feedback(
        combined.feedback.id, patch={"discomfort_notes": None}
    )
    assert cleared.feedback.discomfort_notes is None
    assert cleared.feedback.enjoyment == 5
    with pytest.raises(ValueError, match="RPE, difficulty, enjoyment"):
        await service.update_activity_feedback(combined.feedback.id, patch={"enjoyment": None})


@pytest.mark.asyncio
async def test_identity_fields_are_not_patchable(migrated_db: SQLiteRepository) -> None:
    service = _service(migrated_db)
    created = await service.record_activity_feedback(
        activity_source="intervals", external_activity_id="act-1", notes="stable"
    )
    for key in ("activity_source", "external_activity_id", "is_untracked"):
        with pytest.raises(ValueError, match="unsupported activity feedback fields"):
            await service.update_activity_feedback(created.feedback.id, patch={key: "other"})
    stored = await service.get_activity_feedback(created.feedback.id)
    assert stored.feedback.activity_source == "intervals"
    assert stored.feedback.external_activity_id == "act-1"
