"""Offline tests for deterministic matching and explicit workout/activity links."""

from __future__ import annotations

import asyncio
import sqlite3
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from pacebase.adapters.sqlite.repositories import SQLiteRepository  # type: ignore[import-untyped]
from pacebase.analytics.plan_adherence import (  # type: ignore[import-untyped]
    build_plan_adherence,
)
from pacebase.application import (  # type: ignore[import-untyped]
    workout_matching_service as matching_module,
)
from pacebase.application.planning_service import PlanningService  # type: ignore[import-untyped]
from pacebase.application.workout_matching_service import (  # type: ignore[import-untyped]
    WorkoutMatchingService,
)
from pacebase.domain.entities import Activity  # type: ignore[import-untyped]
from pacebase.domain.errors import ConflictError, NotFoundError  # type: ignore[import-untyped]

UTC_ZONE = ZoneInfo("UTC")


class _NoGpxParser:
    def parse(self, raw_xml: str) -> object:
        raise AssertionError("GPX parsing is not used by link tests")


@pytest.fixture
def planning(migrated_db: SQLiteRepository) -> PlanningService:
    return PlanningService(
        repository=migrated_db,
        gpx_parser=_NoGpxParser(),
        tz=UTC_ZONE,
    )


@pytest.fixture
def matching(migrated_db: SQLiteRepository, planning: PlanningService) -> WorkoutMatchingService:
    return WorkoutMatchingService(
        repository=migrated_db,
        planning_service=planning,
        tz=UTC_ZONE,
    )


async def _create_plan(planning: PlanningService) -> Any:
    return await planning.create_training_plan_v2(
        title="Link plan",
        weeks=[
            {
                "week_start": "2026-12-07",
                "targets": [{"metric": "run_distance", "unit": "m", "min": 30000, "max": 35000}],
                "workouts": [
                    {
                        "scheduled_date": "2026-12-08",
                        "sport": "running",
                        "workout_type": "easy",
                        "duration_min_s": 2400,
                        "duration_max_s": 3000,
                        "distance_min_m": 9000,
                        "distance_max_m": 11000,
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
    )


async def _seed_activities(repository: SQLiteRepository) -> None:
    await repository._db.execute(
        "INSERT INTO activities (id, source, external_id, type, start_time, "
        "duration, distance, elevation_gain, perceived_effort) VALUES "
        "(1, 'intervals', 'run-1', 'Run', '2026-12-08T06:00:00+00:00', "
        "2700, 10000.0, 80.0, 6), "
        "(2, 'intervals', 'ride-1', 'Ride', '2026-12-08T06:00:00+00:00', "
        "2700, 30000.0, 100.0, 5), "
        "(3, 'intervals', 'run-2', 'Run', '2026-12-09T06:00:00+00:00', "
        "2500, 9500.0, 70.0, 5)"
    )
    await repository._db.commit()


@pytest.mark.asyncio
async def test_candidates_are_deterministic_evidence_without_probabilities(
    migrated_db: SQLiteRepository,
    planning: PlanningService,
    matching: WorkoutMatchingService,
) -> None:
    plan = await _create_plan(planning)
    await _seed_activities(migrated_db)
    running_id = plan.weeks[0].workouts[0].id
    assert running_id is not None

    result = await matching.find_workout_activity_matches(
        start=date(2026, 12, 7),
        end=date(2026, 12, 13),
    )

    assert result.truncated is False
    assert result.start == date(2026, 12, 7)
    top = result.candidates[0]
    assert top.workout.id == running_id
    assert top.activity.external_id == "run-1"
    evidence = top.evidence
    assert evidence.same_local_day is True
    assert evidence.category_match is True
    assert evidence.duration_within_target is True
    assert evidence.distance_within_target is True
    assert evidence.available_for_link is True
    assert "same_local_date" in evidence.evidence
    assert "duration_within_planned_range" in evidence.evidence
    assert "distance_within_planned_range" in evidence.evidence
    # Objective evidence only: no fabricated probability or numeric score.
    payload = repr(
        [
            (candidate.workout.id, candidate.activity.external_id, candidate.evidence)
            for candidate in result.candidates
        ]
    )
    assert "probability" not in payload.lower()
    assert "score" not in payload.lower()
    ride = next(
        candidate
        for candidate in result.candidates
        if candidate.activity.external_id == "ride-1" and candidate.workout.id == running_id
    )
    assert ride.evidence.category_match is False
    assert "category_mismatch" in ride.evidence.evidence


@pytest.mark.asyncio
async def test_explicit_link_completes_and_survives_reimport(
    migrated_db: SQLiteRepository,
    planning: PlanningService,
    matching: WorkoutMatchingService,
) -> None:
    plan = await _create_plan(planning)
    await _seed_activities(migrated_db)
    running_id = plan.weeks[0].workouts[0].id
    assert running_id is not None

    linked = await matching.link_workout_activity(
        running_id,
        activity_source="intervals",
        external_activity_id="run-1",
        expected_version=0,
        reason="athlete confirmed",
        idempotency_key="link-1",
    )
    workbook = linked.workout
    assert linked.plan.version == 1
    assert workbook.status == "completed"
    assert workbook.activity_source == "intervals"
    assert workbook.external_activity_id == "run-1"
    assert workbook.link_method == "explicit"
    assert workbook.linked_at is not None
    assert workbook.completion_method == "linked_activity"
    assert linked.revision.reason == "athlete confirmed"
    assert linked.revision.diff["summary"]["workout"]["activity_link"] == 1

    # Idempotent retry returns the original revision; a conflicting payload is
    # rejected.
    replay = await matching.link_workout_activity(
        running_id,
        activity_source="intervals",
        external_activity_id="run-1",
        expected_version=0,
        reason="athlete confirmed",
        idempotency_key="link-1",
    )
    assert replay.idempotent_replay is True
    with pytest.raises(ConflictError, match="different payload"):
        await matching.link_workout_activity(
            running_id,
            activity_source="intervals",
            external_activity_id="run-1",
            expected_version=0,
            reason="different",
            idempotency_key="link-1",
        )

    # Reimport the same stable identity with corrected metrics.
    await migrated_db.persist_page(
        raw_payloads=[],
        activities=[
            Activity(
                source="intervals",
                external_id="run-1",
                activity_type="Run",
                start_time=datetime(2026, 12, 8, 6, 0, tzinfo=UTC),
                duration=2800,
                distance=10200.0,
            )
        ],
        wellness=[],
        streams={},
        cursor=None,
    )
    stored = await migrated_db.get_planned_workout(running_id)
    assert stored is not None
    assert stored.activity_source == "intervals"
    assert stored.external_activity_id == "run-1"
    assert stored.completion_method == "linked_activity"
    activity = await migrated_db.get_activity_by_source("intervals", "run-1")
    assert activity is not None and activity.duration == 2800

    # An unrelated revision preserves the link and does not re-validate it
    # against mutable provider state.
    updated = await planning.revise_training_plan(
        plan.id,
        expected_version=1,
        changes={"title": "Link plan renamed"},
        reason="rename",
    )
    workout = updated.plan.weeks[0].workouts[0]
    assert workout.external_activity_id == "run-1"


@pytest.mark.asyncio
async def test_duplicate_activity_links_are_rejected_and_visible_in_candidates(
    migrated_db: SQLiteRepository,
    planning: PlanningService,
    matching: WorkoutMatchingService,
) -> None:
    plan = await _create_plan(planning)
    await _seed_activities(migrated_db)
    first, second = plan.weeks[0].workouts
    assert first.id is not None and second.id is not None

    await matching.link_workout_activity(
        first.id,
        activity_source="intervals",
        external_activity_id="run-2",
        expected_version=0,
    )
    with pytest.raises(ConflictError, match="already linked to workout"):
        await matching.link_workout_activity(
            second.id,
            activity_source="intervals",
            external_activity_id="run-2",
            expected_version=1,
        )
    stored = await migrated_db.get_planned_workout(second.id)
    assert stored is not None and stored.status == "planned"
    assert stored.external_activity_id is None

    candidates = await matching.find_workout_activity_matches(
        start=date(2026, 12, 7),
        end=date(2026, 12, 13),
    )
    pair = next(
        candidate
        for candidate in candidates.candidates
        if candidate.workout.id == second.id and candidate.activity.external_id == "run-2"
    )
    assert pair.evidence.available_for_link is False
    assert pair.evidence.activity_linked_workout_id == first.id
    assert "activity_linked_elsewhere" in pair.evidence.evidence


@pytest.mark.asyncio
async def test_unlink_is_audited_and_frees_the_activity(
    migrated_db: SQLiteRepository,
    planning: PlanningService,
    matching: WorkoutMatchingService,
) -> None:
    plan = await _create_plan(planning)
    await _seed_activities(migrated_db)
    first, second = plan.weeks[0].workouts
    assert first.id is not None and second.id is not None

    await matching.link_workout_activity(
        first.id,
        activity_source="intervals",
        external_activity_id="run-1",
        expected_version=0,
    )
    unlinked = await matching.unlink_workout_activity(
        first.id,
        expected_version=1,
        reason="wrong session",
    )
    assert unlinked.workout.status == "planned"
    assert unlinked.workout.activity_source is None
    assert unlinked.workout.external_activity_id is None
    assert unlinked.workout.completion_method is None
    assert unlinked.revision.diff["summary"]["workout"]["activity_unlink"] == 1

    relinked = await matching.link_workout_activity(
        second.id,
        activity_source="intervals",
        external_activity_id="run-1",
        expected_version=2,
        link_method="manual",
    )
    assert relinked.workout.id == second.id
    assert relinked.workout.external_activity_id == "run-1"


@pytest.mark.asyncio
async def test_manual_untracked_completion_and_status_guards(
    migrated_db: SQLiteRepository,
    planning: PlanningService,
    matching: WorkoutMatchingService,
) -> None:
    plan = await _create_plan(planning)
    first, second = plan.weeks[0].workouts
    assert first.id is not None and second.id is not None
    await _seed_activities(migrated_db)
    untracked = await matching.update_workout_status(
        second.id,
        status="completed",
        expected_version=0,
        untracked=True,
        reason="gym session, no watch",
    )
    assert untracked.workout.status == "completed"
    assert untracked.workout.completion_method == "manual_untracked"
    assert untracked.workout.external_activity_id is None

    with pytest.raises(ValueError, match="requires untracked=True"):
        await matching.update_workout_status(
            first.id,
            status="completed",
            expected_version=1,
        )
    await matching.link_workout_activity(
        first.id,
        activity_source="intervals",
        external_activity_id="run-1",
        expected_version=1,
    )
    with pytest.raises(ValueError, match="unlink it"):
        await matching.update_workout_status(
            first.id,
            status="skipped",
            expected_version=2,
        )


@pytest.mark.asyncio
async def test_link_requires_stable_activity_and_fresh_version(
    migrated_db: SQLiteRepository,
    planning: PlanningService,
    matching: WorkoutMatchingService,
) -> None:
    plan = await _create_plan(planning)
    await _seed_activities(migrated_db)
    first = plan.weeks[0].workouts[0]
    assert first.id is not None

    with pytest.raises(NotFoundError, match="activity intervals:missing not found"):
        await matching.link_workout_activity(
            first.id,
            activity_source="intervals",
            external_activity_id="missing",
            expected_version=0,
        )
    await matching.link_workout_activity(
        first.id,
        activity_source="intervals",
        external_activity_id="run-1",
        expected_version=0,
    )
    with pytest.raises(ConflictError, match="stale"):
        await matching.update_workout_status(
            first.id,
            status="modified",
            expected_version=0,
        )
    stored = await migrated_db.get_planned_workout(first.id)
    assert stored is not None and stored.status == "completed"


@pytest.mark.asyncio
async def test_matching_uses_athlete_local_day_buckets(
    migrated_db: SQLiteRepository,
    planning: PlanningService,
) -> None:
    plan = await _create_plan(planning)
    running_id = plan.weeks[0].workouts[0].id
    assert running_id is not None

    # 12:30 UTC is already the next local day in Auckland (UTC+13 in December).
    await migrated_db._db.execute(
        "INSERT INTO activities (source, external_id, type, start_time, "
        "duration, distance) VALUES (?, ?, ?, ?, ?, ?)",
        (
            "intervals",
            "local-midnight-run",
            "Run",
            "2026-12-07T12:30:00+00:00",
            2700,
            10000.0,
        ),
    )
    await migrated_db._db.commit()

    auckland = ZoneInfo("Pacific/Auckland")
    local_matching = WorkoutMatchingService(
        repository=migrated_db,
        planning_service=planning,
        tz=auckland,
    )
    result = await local_matching.find_workout_activity_matches(
        start=date(2026, 12, 7),
        end=date(2026, 12, 13),
    )

    candidate = next(
        item
        for item in result.candidates
        if item.activity.external_id == "local-midnight-run" and item.workout.id == running_id
    )
    assert candidate.evidence.activity_local_date == date(2026, 12, 8)
    assert candidate.evidence.same_local_day is True
    assert candidate.evidence.local_date_delta_days == 0


@pytest.mark.asyncio
async def test_candidate_matching_is_bounded_by_workout_day_buckets(
    migrated_db: SQLiteRepository,
    planning: PlanningService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan = await planning.create_training_plan_v2(
        title="Bounded matching",
        weeks=[
            {
                "week_start": "2026-06-29",
                "workouts": [
                    {
                        "scheduled_date": "2026-07-01",
                        "sport": "running",
                        "workout_type": "easy",
                        "duration_min_s": 2400,
                    }
                ],
            }
        ],
    )
    workout_id = plan.weeks[0].workouts[0].id
    assert workout_id is not None

    per_day = 20
    rows: list[tuple[str, str, str, str, int, float]] = []
    start_day = date(2026, 1, 1)
    for offset in range(366):
        day = start_day + timedelta(days=offset)
        for index in range(per_day):
            rows.append(
                (
                    "intervals",
                    f"bulk-{day.isoformat()}-{index}",
                    "Run",
                    f"{day.isoformat()}T06:00:00+00:00",
                    2400,
                    10000.0,
                )
            )
    await migrated_db._db.executemany(
        "INSERT INTO activities (source, external_id, type, start_time, "
        "duration, distance) VALUES (?, ?, ?, ?, ?, ?)",
        rows,
    )
    await migrated_db._db.commit()

    calls: list[tuple[int | None, str]] = []
    real_evaluate = matching_module.evaluate_activity_match

    def counting_evaluate(workout: Any, activity: Activity, **kwargs: Any) -> Any:
        calls.append((workout.id, activity.external_id))
        return real_evaluate(workout, activity, **kwargs)

    spans: list[tuple[datetime, datetime, int, int]] = []
    real_list_range = migrated_db.list_range_bounded

    async def counting_list_range(start: datetime, end: datetime, *, limit: int) -> Any:
        page, truncated = await real_list_range(start, end, limit=limit)
        spans.append((start, end, limit, len(page)))
        return page, truncated

    monkeypatch.setattr(matching_module, "evaluate_activity_match", counting_evaluate)
    monkeypatch.setattr(migrated_db, "list_range_bounded", counting_list_range)

    matching = WorkoutMatchingService(
        repository=migrated_db,
        planning_service=planning,
        tz=UTC_ZONE,
    )
    result = await matching.find_workout_activity_matches(
        start=date(2026, 6, 29),
        end=date(2026, 7, 5),
        limit=10,
    )

    # The requested window is a week, but the workout's three-day evidence
    # window must be the only days evaluated even though 7,320 activities exist.
    evaluated_days = {
        datetime.fromisoformat(external_id.split("-", 1)[1].rsplit("-", 1)[0]).date()
        for _workout_id, external_id in calls
    }
    assert evaluated_days == {
        date(2026, 6, 30),
        date(2026, 7, 1),
        date(2026, 7, 2),
    }
    assert len(calls) == 3 * per_day
    assert len(spans) == 1
    assert (spans[0][1] - spans[0][0]) < timedelta(days=4)
    assert result.truncated is True
    assert len(result.candidates) == 10


@pytest.mark.asyncio
async def test_suggested_link_does_not_complete_or_change_state(
    migrated_db: SQLiteRepository,
    planning: PlanningService,
    matching: WorkoutMatchingService,
) -> None:
    plan = await _create_plan(planning)
    await _seed_activities(migrated_db)
    running_id = plan.weeks[0].workouts[0].id
    assert running_id is not None

    with pytest.raises(ValueError, match="status='planned'"):
        await matching.link_workout_activity(
            running_id,
            activity_source="intervals",
            external_activity_id="run-1",
            expected_version=0,
            link_method="suggested",
            reason="ambiguous candidate",
        )

    suggested = await matching.link_workout_activity(
        running_id,
        activity_source="intervals",
        external_activity_id="run-1",
        expected_version=0,
        link_method="suggested",
        status="planned",
        reason="ambiguous candidate",
    )
    assert suggested.workout.status == "planned"
    assert suggested.workout.completion_method is None
    assert suggested.workout.link_method == "suggested"
    assert suggested.workout.external_activity_id == "run-1"

    activity = await migrated_db.get_activity_by_source("intervals", "run-1")
    assert activity is not None
    payload = build_plan_adherence(
        plan=suggested.plan,
        original_plan=None,
        activities=[activity],
        start=date(2026, 12, 7),
        end=date(2026, 12, 13),
        as_of=date(2026, 12, 20),
        tz=UTC_ZONE,
        current_basis="live_plan",
        current_revision=suggested.plan.current_revision,
        original_revision=None,
    )
    entry = next(workout for workout in payload["workouts"] if workout["id"] == running_id)
    assert entry["classification"] != "completed"
    assert entry["recording_state"] == "recorded"


@pytest.mark.asyncio
async def test_linked_modified_workout_is_protected_from_destructive_revisions(
    migrated_db: SQLiteRepository,
    planning: PlanningService,
    matching: WorkoutMatchingService,
) -> None:
    plan = await _create_plan(planning)
    await _seed_activities(migrated_db)
    first = plan.weeks[0].workouts[0]
    assert first.id is not None and plan.weeks[0].id is not None

    await matching.link_workout_activity(
        first.id,
        activity_source="intervals",
        external_activity_id="run-1",
        expected_version=0,
        status="modified",
    )

    for changes in (
        {"operations": [{"op": "delete_workout", "workout_id": first.id}]},
        {"operations": [{"op": "delete_week", "week_id": plan.weeks[0].id}]},
    ):
        with pytest.raises(ValueError, match="activity-linked workout"):
            await planning.revise_training_plan(
                plan.id,
                expected_version=1,
                changes=changes,
                reason="destructive revision",
            )

    unchanged = await planning.get_training_plan_v2(plan.id)
    assert unchanged.version == 1
    assert unchanged.weeks[0].workouts[0].external_activity_id == "run-1"

    unlinked = await matching.unlink_workout_activity(
        first.id,
        expected_version=1,
        reason="explicit unlink",
    )
    assert unlinked.workout.status == "planned"
    assert unlinked.workout.external_activity_id is None


@pytest.mark.asyncio
async def test_activity_link_is_globally_unique_across_plans(
    migrated_db: SQLiteRepository,
    planning: PlanningService,
    matching: WorkoutMatchingService,
) -> None:
    first_plan = await _create_plan(planning)
    second_plan = await planning.create_training_plan_v2(
        title="Later plan",
        weeks=[
            {
                "week_start": "2027-01-04",
                "workouts": [
                    {
                        "scheduled_date": "2027-01-05",
                        "sport": "running",
                        "workout_type": "easy",
                    }
                ],
            }
        ],
    )
    await _seed_activities(migrated_db)
    first_id = first_plan.weeks[0].workouts[0].id
    second_id = second_plan.weeks[0].workouts[0].id
    assert first_id is not None and second_id is not None

    await matching.link_workout_activity(
        first_id,
        activity_source="intervals",
        external_activity_id="run-1",
        expected_version=0,
    )
    with pytest.raises(ConflictError, match="already linked"):
        await matching.link_workout_activity(
            second_id,
            activity_source="intervals",
            external_activity_id="run-1",
            expected_version=0,
        )

    stored = await migrated_db.get_planned_workout(first_id)
    assert stored is not None
    assert stored.external_activity_id == "run-1"
    assert stored.status == "completed"


@pytest.mark.asyncio
async def test_repository_rejects_duplicate_link_without_raw_integrity_error(
    migrated_db: SQLiteRepository,
    planning: PlanningService,
    matching: WorkoutMatchingService,
) -> None:
    linked_plan = await _create_plan(planning)
    other_plan = await planning.create_training_plan_v2(
        title="Bypass attempt",
        weeks=[
            {
                "week_start": "2027-01-04",
                "workouts": [
                    {
                        "scheduled_date": "2027-01-05",
                        "sport": "running",
                        "workout_type": "easy",
                    }
                ],
            }
        ],
    )
    await _seed_activities(migrated_db)
    linked_id = linked_plan.weeks[0].workouts[0].id
    other_id = other_plan.weeks[0].workouts[0].id
    assert linked_id is not None and other_id is not None

    await matching.link_workout_activity(
        linked_id,
        activity_source="intervals",
        external_activity_id="run-1",
        expected_version=0,
    )

    # Simulate a caller bypassing service validation and applying a revision
    # whose stored plan already contains the same global link.
    current = await planning.get_training_plan_v2(other_plan.id)
    week = replace(
        current.weeks[0],
        workouts=[
            replace(
                current.weeks[0].workouts[0],
                status="completed",
                activity_source="intervals",
                external_activity_id="run-1",
                link_method="explicit",
                linked_at=datetime(2027, 1, 5, 6, 0, tzinfo=UTC),
                completion_method="linked_activity",
            )
        ],
    )
    bypass_plan = replace(current, weeks=[week])

    with pytest.raises(ConflictError, match="conflicts with existing data"):
        await migrated_db.apply_plan_revision(
            bypass_plan,
            expected_version=0,
            reason="bypass",
            actor=None,
            source=None,
            idempotency_key=None,
            request_fingerprint="bypass",
            changes=[],
        )
    assert migrated_db._db.in_transaction is False

    untouched = await migrated_db.get_planned_workout(other_id)
    assert untouched is not None
    assert untouched.external_activity_id is None
    assert untouched.status == "planned"


@pytest.mark.asyncio
async def test_create_plan_rejects_supplied_activity_link_fields(
    planning: PlanningService,
) -> None:
    base_workout = {
        "scheduled_date": "2026-12-08",
        "sport": "running",
        "workout_type": "easy",
    }
    supplied_fields = {
        "activity_source": "intervals",
        "external_activity_id": "run-1",
        "link_method": "explicit",
        "linked_at": "2026-12-08T06:00:00+00:00",
        "completion_method": "linked_activity",
    }
    for field, value in supplied_fields.items():
        workout = {**base_workout, field: value}
        with pytest.raises(ValueError, match="link_workout_activity"):
            await planning.create_training_plan_v2(
                title="Illegal link seed",
                weeks=[
                    {
                        "week_start": "2026-12-07",
                        "workouts": [workout],
                    }
                ],
            )

    # Even a complete, well-formed duplicate link payload is rejected before
    # existence or uniqueness checks can be bypassed.
    with pytest.raises(ValueError, match="link_workout_activity"):
        await planning.create_training_plan_v2(
            title="Illegal duplicate link seed",
            weeks=[
                {
                    "week_start": "2026-12-07",
                    "workouts": [
                        {
                            **base_workout,
                            "activity_source": "intervals",
                            "external_activity_id": "run-1",
                            "link_method": "explicit",
                            "linked_at": "2026-12-08T06:00:00+00:00",
                            "completion_method": "linked_activity",
                        },
                        {
                            **base_workout,
                            "scheduled_date": "2026-12-09",
                            "activity_source": "intervals",
                            "external_activity_id": "run-1",
                            "link_method": "explicit",
                            "linked_at": "2026-12-08T06:00:00+00:00",
                            "completion_method": "linked_activity",
                        },
                    ],
                }
            ],
        )


@pytest.mark.asyncio
async def test_dense_single_day_matching_bounds_rows_link_queries_and_topk(
    migrated_db: SQLiteRepository,
    planning: PlanningService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan = await planning.create_training_plan_v2(
        title="Dense day",
        weeks=[
            {
                "week_start": "2026-06-29",
                "workouts": [
                    {
                        "scheduled_date": "2026-07-01",
                        "sport": "running",
                        "workout_type": "easy",
                    }
                    for _ in range(50)
                ],
            }
        ],
    )
    assert len(plan.weeks[0].workouts) == 50

    rows = [
        (
            "intervals",
            f"dense-{index:05d}",
            "Run",
            "2026-07-01T06:00:00+00:00",
            2400,
            10000.0,
        )
        for index in range(10_000)
    ]
    await migrated_db._db.executemany(
        "INSERT INTO activities (source, external_id, type, start_time, "
        "duration, distance) VALUES (?, ?, ?, ?, ?, ?)",
        rows,
    )
    await migrated_db._db.commit()

    read_calls: list[tuple[datetime, datetime, int, int]] = []
    real_bounded = migrated_db.list_range_bounded

    async def counting_bounded(start: datetime, end: datetime, *, limit: int) -> Any:
        page, truncated = await real_bounded(start, end, limit=limit)
        read_calls.append((start, end, limit, len(page)))
        return page, truncated

    lookup_calls: list[int] = []
    real_lookup = migrated_db.find_workouts_for_activities

    async def counting_lookup(identities: Any) -> Any:
        batch = list(identities)
        lookup_calls.append(len(batch))
        return await real_lookup(batch)

    monkeypatch.setattr(migrated_db, "list_range_bounded", counting_bounded)
    monkeypatch.setattr(migrated_db, "find_workouts_for_activities", counting_lookup)

    matching = WorkoutMatchingService(
        repository=migrated_db,
        planning_service=planning,
        tz=UTC_ZONE,
    )
    first = await matching.find_workout_activity_matches(
        start=date(2026, 6, 29),
        end=date(2026, 7, 5),
        limit=25,
    )
    second = await matching.find_workout_activity_matches(
        start=date(2026, 6, 29),
        end=date(2026, 7, 5),
        limit=25,
    )

    assert len(read_calls) == 2  # one bounded read per call, not per workout
    assert all(item[3] <= matching_module._MAX_ACTIVITY_ROWS for item in read_calls)
    expected_lookup_calls = (
        matching_module._MAX_ACTIVITY_ROWS + matching_module._LINK_LOOKUP_BATCH - 1
    ) // matching_module._LINK_LOOKUP_BATCH
    assert len(lookup_calls) == expected_lookup_calls * 2
    assert all(size <= matching_module._LINK_LOOKUP_BATCH for size in lookup_calls)
    assert sum(lookup_calls[:expected_lookup_calls]) == read_calls[0][3]

    assert first.activity_truncated is True
    assert "activity_candidate_rows_truncated" in first.warnings
    assert first.truncated is True
    assert "candidate_limit_truncated" in first.warnings
    assert len(first.candidates) == 25
    assert [(item.workout.id, item.activity.external_id) for item in first.candidates] == [
        (item.workout.id, item.activity.external_id) for item in second.candidates
    ]


@pytest.mark.asyncio
async def test_concurrent_cross_plan_links_never_leak_raw_errors(
    migrated_db: SQLiteRepository,
    planning: PlanningService,
    matching: WorkoutMatchingService,
) -> None:
    first_plan = await _create_plan(planning)
    second_plan = await planning.create_training_plan_v2(
        title="Concurrent plan",
        weeks=[
            {
                "week_start": "2027-01-04",
                "workouts": [
                    {
                        "scheduled_date": "2027-01-05",
                        "sport": "running",
                        "workout_type": "easy",
                    }
                ],
            }
        ],
    )
    await _seed_activities(migrated_db)
    first_id = first_plan.weeks[0].workouts[0].id
    second_id = second_plan.weeks[0].workouts[0].id
    assert first_id is not None and second_id is not None

    outcomes = await asyncio.gather(
        matching.link_workout_activity(
            first_id,
            activity_source="intervals",
            external_activity_id="run-1",
            expected_version=0,
            idempotency_key="concurrent-first",
        ),
        matching.link_workout_activity(
            second_id,
            activity_source="intervals",
            external_activity_id="run-1",
            expected_version=0,
            idempotency_key="concurrent-second",
        ),
        return_exceptions=True,
    )

    successes = [item for item in outcomes if not isinstance(item, BaseException)]
    failures = [item for item in outcomes if isinstance(item, BaseException)]
    assert len(successes) == 1
    assert len(failures) == 1
    assert isinstance(failures[0], (ConflictError, ValueError))
    assert not isinstance(failures[0], sqlite3.IntegrityError)


async def _seed_workouts_for_input_cap(
    repository: SQLiteRepository, *, count: int, include_omitted: bool = True
) -> None:
    """Seed ``count`` dated workouts and optionally one late workout past them."""
    db = repository._db
    await db.execute(
        "INSERT INTO plans (id, title, description, created_at, updated_at) "
        "VALUES (90, 'Cap plan', NULL, '2026-01-01T00:00:00+00:00', "
        "'2026-01-01T00:00:00+00:00')"
    )
    scheduled_dates = [
        date(2026, 1, 1) + timedelta(days=(index - 1) % 334) for index in range(1, count + 1)
    ]
    omitted_date = date(2026, 12, 31)
    all_dates = (
        sorted({*scheduled_dates, omitted_date})
        if include_omitted
        else sorted(set(scheduled_dates))
    )
    week_ids = {day: 1000 + offset for offset, day in enumerate(all_dates)}
    await db.executemany(
        "INSERT INTO plan_weeks (id, plan_id, week_start, outline, position) "
        "VALUES (?, 90, ?, NULL, ?)",
        [
            (week_id, day.isoformat(), offset)
            for offset, (day, week_id) in enumerate(week_ids.items())
        ],
    )
    rows = [
        (
            index,
            week_ids[scheduled_date],
            scheduled_date.isoformat(),
            "running",
            "easy",
            0,
            "planned",
            index,
            "2026-01-01T00:00:00+00:00",
            "2026-01-01T00:00:00+00:00",
        )
        for index, scheduled_date in enumerate(scheduled_dates, start=1)
    ]
    if include_omitted:
        # The extra row sorts after every other scheduled date, so a capped
        # page omits the very workout that an activity on that date would match.
        rows.append(
            (
                count + 1,
                week_ids[omitted_date],
                omitted_date.isoformat(),
                "running",
                "easy",
                0,
                "planned",
                count + 1,
                "2026-01-01T00:00:00+00:00",
                "2026-01-01T00:00:00+00:00",
            )
        )
    await db.executemany(
        "INSERT INTO planned_workouts (id, week_id, scheduled_date, sport, "
        "workout_type, flexible, status, position, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        rows,
    )
    if include_omitted:
        await db.execute(
            "INSERT INTO activities (id, source, external_id, type, start_time, "
            "duration, distance) VALUES "
            "(1, 'intervals', 'omitted-run', 'Run', '2026-12-31T06:00:00+00:00', "
            "2700, 10000.0)"
        )
    await db.commit()


@pytest.mark.asyncio
async def test_workout_input_cap_is_explicit_and_preserves_other_flags(
    migrated_db: SQLiteRepository,
    matching: WorkoutMatchingService,
) -> None:
    omitted_id = matching_module._MAX_WORKOUTS + 1
    await _seed_workouts_for_input_cap(migrated_db, count=matching_module._MAX_WORKOUTS)

    result = await matching.find_workout_activity_matches(
        start=date(2026, 1, 1),
        end=date(2026, 12, 31),
        limit=10,
    )

    assert result.workout_input_truncated is True
    assert "workout_input_truncated" in result.warnings
    # Candidate and activity caps are independent of the workout input cap.
    assert result.truncated is False
    assert result.activity_truncated is False
    assert "candidate_limit_truncated" not in result.warnings
    assert "activity_candidate_rows_truncated" not in result.warnings
    assert all(candidate.workout.id != omitted_id for candidate in result.candidates)
    assert result.candidates == []


@pytest.mark.asyncio
async def test_exact_workout_cap_is_not_reported_as_truncated(
    migrated_db: SQLiteRepository,
    matching: WorkoutMatchingService,
) -> None:
    await _seed_workouts_for_input_cap(
        migrated_db,
        count=matching_module._MAX_WORKOUTS,
        include_omitted=False,
    )

    result = await matching.find_workout_activity_matches(
        start=date(2026, 1, 1),
        end=date(2026, 12, 31),
        limit=10,
    )

    assert result.workout_input_truncated is False
    assert "workout_input_truncated" not in result.warnings
