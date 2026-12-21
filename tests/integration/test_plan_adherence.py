"""Application + SQLite tests for deterministic plan adherence (Phase 2B §3.4)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

import pytest

import pacebase.application.plan_adherence_service as plan_adherence_module
from pacebase.adapters.sqlite.repositories import SQLiteRepository  # type: ignore[import-untyped]
from pacebase.application.plan_adherence_service import (  # type: ignore[import-untyped]
    PlanAdherenceService,
)
from pacebase.application.planning_service import PlanningService  # type: ignore[import-untyped]
from pacebase.application.query_service import QueryService  # type: ignore[import-untyped]
from pacebase.application.workout_matching_service import (  # type: ignore[import-untyped]
    WorkoutMatchingService,
)
from pacebase.domain.entities import PlanTarget, PlanWeek

UTC = ZoneInfo("UTC")
AS_OF = date(2026, 12, 10)
# Fixture syncs use virtual dates that may lie after the real wall clock. Pin a
# completion after AS_OF so requested ranges are coherently fully observed.
_COHERENT_COMPLETION = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)


class _NoGpxParser:
    def parse(self, raw_xml: str) -> object:
        raise AssertionError("GPX parsing is not used by adherence tests")


def _services(
    repository: SQLiteRepository,
) -> tuple[PlanningService, WorkoutMatchingService, PlanAdherenceService]:
    planning = PlanningService(
        repository=repository,
        gpx_parser=_NoGpxParser(),
        tz=UTC,
    )
    matching = WorkoutMatchingService(
        repository=repository,
        planning_service=planning,
        tz=UTC,
    )
    adherence = PlanAdherenceService(
        planning_service=planning,
        query_service=QueryService(repository=repository, tz=UTC),
        tz=UTC,
    )
    return planning, matching, adherence


def _plan_payload() -> dict[str, Any]:
    return {
        "title": "Adherence build",
        "weeks": [
            {
                "week_start": "2026-12-07",
                "targets": [{"metric": "run_distance", "unit": "m", "min": 30000, "max": 35000}],
                "workouts": [
                    {
                        "scheduled_date": "2026-12-07",
                        "sport": "running",
                        "workout_type": "easy",
                        "distance_min_m": 8000,
                        "distance_max_m": 10000,
                        "duration_min_s": 2400,
                        "duration_max_s": 3000,
                    },
                    {
                        "scheduled_date": "2026-12-08",
                        "sport": "running",
                        "workout_type": "intervals",
                        "distance_min_m": 6000,
                        "distance_max_m": 8000,
                        "duration_min_s": 1800,
                        "duration_max_s": 2400,
                    },
                    {
                        "scheduled_date": "2026-12-09",
                        "sport": "strength",
                        "workout_type": "strength",
                    },
                    {
                        "scheduled_date": "2026-12-10",
                        "sport": "running",
                        "workout_type": "long",
                        "distance_min_m": 18000,
                        "distance_max_m": 20000,
                        "duration_min_s": 6000,
                        "duration_max_s": 7200,
                        "ascent_min_m": 250,
                        "ascent_max_m": 350,
                    },
                    {
                        "scheduled_date": "2026-12-11",
                        "sport": "running",
                        "workout_type": "easy",
                        "distance_min_m": 8000,
                        "distance_max_m": 10000,
                        "duration_min_s": 2400,
                        "duration_max_s": 3000,
                    },
                    {
                        "scheduled_date": "2026-12-09",
                        "sport": "running",
                        "workout_type": "hills",
                        "distance_min_m": 4000,
                        "distance_max_m": 6000,
                        "duration_min_s": 1800,
                        "duration_max_s": 2400,
                    },
                    {
                        "scheduled_date": "2026-12-13",
                        "sport": "running",
                        "workout_type": "rest",
                    },
                    {
                        "scheduled_date": "2026-12-09",
                        "sport": "running",
                        "workout_type": "easy",
                        "distance_min_m": 4000,
                        "distance_max_m": 5000,
                        "duration_min_s": 1800,
                        "duration_max_s": 2400,
                    },
                ],
            }
        ],
    }


async def _insert_activities(repository: SQLiteRepository) -> None:
    rows: Sequence[tuple[Any, ...]] = (
        (1, "intervals", "run-1", "Run", "2026-12-07T06:00:00+00:00", 2600, 9000.0, 80.0),
        (2, "intervals", "run-2", "Run", "2026-12-09T06:00:00+00:00", 2200, 7000.0, 120.0),
        (3, "intervals", "run-3", "Run", "2026-12-10T06:00:00+00:00", 7000, 20000.0, 300.0),
        (4, "intervals", "ride-1", "Ride", "2026-12-08T18:00:00+00:00", 3600, 30000.0, 200.0),
    )
    for row in rows:
        await repository._db.execute(
            "INSERT INTO activities (id, source, external_id, type, start_time, "
            "duration, distance, elevation_gain) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            row,
        )
    await repository._db.commit()


async def _seed(
    planning: PlanningService, matching: WorkoutMatchingService, repository: SQLiteRepository
) -> int:
    plan = await planning.create_training_plan_v2(**_plan_payload())
    assert plan.id is not None
    workout_ids = [workout.id for week in plan.weeks for workout in week.workouts]
    assert all(workout_id is not None for workout_id in workout_ids)
    target_id = plan.weeks[0].targets[0].id
    assert target_id is not None
    await _insert_activities(repository)

    await planning.revise_training_plan(
        plan.id,
        expected_version=0,
        changes={
            "operations": [
                {
                    "op": "reschedule_workout",
                    "workout_id": workout_ids[1],
                    "scheduled_date": "2026-12-09",
                },
                {
                    "op": "update_workout",
                    "workout_id": workout_ids[1],
                    "patch": {"duration_min_s": 2100, "duration_max_s": 2400},
                },
                {
                    "op": "update_target",
                    "target_id": target_id,
                    "patch": {"min": 28000, "max": 32000},
                },
            ]
        },
        reason="Athlete moved midweek and adjusted volume",
    )
    version = (await planning.get_training_plan_v2(plan.id)).version
    await matching.link_workout_activity(
        workout_ids[0],
        activity_source="intervals",
        external_activity_id="run-1",
        expected_version=version,
        reason="same-day easy run",
    )
    version = (await planning.get_training_plan_v2(plan.id)).version
    await matching.link_workout_activity(
        workout_ids[1],
        activity_source="intervals",
        external_activity_id="run-2",
        expected_version=version,
        reason="moved interval session",
        status="modified",
    )
    version = (await planning.get_training_plan_v2(plan.id)).version
    await matching.link_workout_activity(
        workout_ids[3],
        activity_source="intervals",
        external_activity_id="run-3",
        expected_version=version,
        reason="long run",
    )
    version = (await planning.get_training_plan_v2(plan.id)).version
    await matching.update_workout_status(
        workout_ids[2],
        status="completed",
        expected_version=version,
        untracked=True,
        reason="gym without a watch",
    )
    version = (await planning.get_training_plan_v2(plan.id)).version
    await matching.update_workout_status(
        workout_ids[5],
        status="skipped",
        expected_version=version,
        reason="deliberate rest instead",
    )
    return plan.id


@pytest.mark.asyncio
async def test_adherence_separates_actual_original_current_and_untracked(
    migrated_db: SQLiteRepository,
) -> None:
    planning, matching, adherence = _services(migrated_db)
    plan_id = await _seed(planning, matching, migrated_db)

    result = await adherence.get_plan_adherence(
        plan_id,
        start=date(2026, 12, 7),
        end=date(2026, 12, 13),
        as_of=AS_OF,
    )
    payload = result.payload

    assert payload["comparison"] == {
        "current_basis": "live_plan",
        "current_revision": 7,
        "current_snapshot_available": True,
        "original_basis": "revision",
        "original_revision": 1,
        "planned_target_method": "min_max_midpoint",
    }
    assert payload["units"] == {
        "distance_m": "m",
        "duration_s": "s",
        "ascent_m": "m",
        "session_count": "count",
    }

    # Recorded activities are counted once, including the unplanned ride.
    assert payload["totals"]["actual"] == {
        "distance_m": 66000.0,
        "duration_s": 15400.0,
        "ascent_m": 700.0,
        "session_count": 4,
    }
    running = payload["by_category"]["running"]
    assert running["actual"] == {
        "distance_m": 36000.0,
        "duration_s": 11800.0,
        "ascent_m": 500.0,
        "session_count": 3,
    }
    strength = payload["by_category"]["strength"]
    assert strength["actual"]["session_count"] == 0
    assert strength["actual"]["distance_m"] is None
    assert strength["coverage"]["untracked_completed"] == 1

    # Planned-to-date uses the revised current plan; original duration differs.
    assert running["planned_to_date"]["distance_m"] == 44500.0
    assert running["planned_to_date"]["duration_s"] == 15750.0
    assert running["planned_to_date"]["session_count"] == 5
    assert running["original_planned_to_date"]["distance_m"] == 44500.0
    assert running["original_planned_to_date"]["duration_s"] == 15600.0

    # Today's long run is completed; the future easy run is pending, not missed.
    assert running["pending"]["distance_m"] == 9000.0
    assert running["pending"]["duration_s"] == 2700.0
    assert running["pending"]["session_count"] == 1

    coverage = payload["coverage"]
    assert coverage["completed"] == 3
    assert coverage["modified"] == 1
    assert coverage["skipped"] == 1
    assert coverage["pending"] == 1
    assert coverage["unknown"] == 1
    assert coverage["rest"] == 1
    assert coverage["cancelled"] == 0
    assert coverage["recorded_completed"] == 2
    assert coverage["untracked_completed"] == 1
    assert coverage["recorded_modified"] == 1
    assert coverage["recorded_activities_total"] == 4
    assert coverage["recorded_activities_linked"] == 3
    assert coverage["recorded_activities_unmatched"] == 1

    unmatched = payload["unmatched_activities"]
    assert [item["external_activity_id"] for item in unmatched] == ["ride-1"]
    assert unmatched[0]["linked_workout_id"] is None

    by_status = {entry["classification"]: entry for entry in payload["workouts"]}
    assert by_status["unknown"]["recording_state"] == "none"
    assert by_status["skipped"]["evidence"] == ["explicit_skipped_status"]
    assert by_status["pending"]["recording_state"] == "none"
    untracked = [
        entry
        for entry in payload["workouts"]
        if entry["workout_type"] == "strength" and entry["classification"] == "completed"
    ]
    assert untracked[0]["recording_state"] == "untracked"
    assert "manual_untracked_completion" in untracked[0]["evidence"]

    changes = payload["changes"]
    assert changes["workouts_rescheduled"] == [
        {"workout_id": 2, "before": "2026-12-08", "after": "2026-12-09"}
    ]
    assert any(
        item["workout_id"] == 2
        and item["changes"]["duration_min_s"] == {"before": 1800, "after": 2100}
        for item in changes["workout_targets_changed"]
    )
    weekly = changes["weekly_targets_changed"]
    assert weekly[0]["week_start"] == "2026-12-07"
    assert weekly[0]["changed"][0]["changes"]["max"] == {
        "before": 35000,
        "after": 32000,
    }

    week = payload["weeks"][0]
    assert week["week_start"] == "2026-12-07"
    assert week["state"] == "ongoing"
    assert week["actual"]["distance_m"] == 66000.0
    assert week["pending"]["session_count"] == 1
    assert week["targets"][0]["max"] == 32000
    assert week["original_targets"][0]["max"] == 35000

    rendered = str(payload).lower()
    for forbidden in ("missed", "failure", "diagnosis", "prescribe", "injury"):
        assert forbidden not in rendered


@pytest.mark.asyncio
async def test_revision_argument_selects_current_baseline(
    migrated_db: SQLiteRepository,
) -> None:
    planning, matching, adherence = _services(migrated_db)
    plan_id = await _seed(planning, matching, migrated_db)

    result = await adherence.get_plan_adherence(
        plan_id,
        start=date(2026, 12, 7),
        end=date(2026, 12, 13),
        revision=1,
        as_of=AS_OF,
    )
    payload = result.payload

    assert payload["comparison"]["current_basis"] == "revision"
    assert payload["comparison"]["current_revision"] == 1
    assert payload["comparison"]["original_revision"] == 1
    coverage = payload["coverage"]
    assert coverage["completed"] == 0
    assert coverage["modified"] == 0
    assert coverage["unknown"] == 5
    assert coverage["pending"] == 2
    assert coverage["rest"] == 1
    # Revisions are not reconstructed: the original baseline is revision 1.
    assert payload["changes"]["workouts_rescheduled"] == []


@pytest.mark.asyncio
async def test_legacy_plan_reports_original_revision_unavailable(
    migrated_db: SQLiteRepository,
) -> None:
    planning, _matching, adherence = _services(migrated_db)
    legacy = await planning.create_training_plan(
        title="Legacy adherence",
        weeks=[
            PlanWeek(
                week_start=date(2026, 12, 7),
                targets=[PlanTarget(kind="long_run", distance_m=20000)],
            )
        ],
        goal_ids=[],
    )
    assert legacy.id is not None

    result = await adherence.get_plan_adherence(
        legacy.id,
        start=date(2026, 12, 7),
        end=date(2026, 12, 13),
        as_of=AS_OF,
    )
    payload = result.payload

    assert payload["comparison"] == {
        "current_basis": "live_plan",
        "current_revision": 0,
        "current_snapshot_available": False,
        "original_basis": "unavailable",
        "original_revision": None,
        "planned_target_method": "min_max_midpoint",
    }
    assert "original_plan_revision_unavailable" in payload["warnings"]
    assert "current_plan_snapshot_unavailable" in payload["warnings"]
    assert payload["provider_coverage"]["status"] == "uncovered"
    assert "provider_coverage_unknown" in payload["warnings"]
    assert payload["coverage"]["workouts_total"] == 0
    assert payload["totals"]["original_planned_to_date"] == {
        "distance_m": None,
        "duration_s": None,
        "ascent_m": None,
        "session_count": 0,
    }
    # A target-only week is still reported, but no diff is invented without a
    # stored original revision.
    assert len(payload["weeks"]) == 1
    week = payload["weeks"][0]
    assert week["targets"][0]["distance_m"] == 20000
    assert week["original_targets"] == []
    assert week["target_changes"] == {"added": [], "removed": [], "changed": []}
    assert payload["changes"]["weekly_targets_changed"] == []


@pytest.mark.asyncio
async def test_target_only_weeks_are_reported_without_workout_metrics(
    migrated_db: SQLiteRepository,
) -> None:
    planning, _matching, adherence = _services(migrated_db)
    plan = await planning.create_training_plan_v2(
        title="Targets only",
        weeks=[
            {
                "week_start": "2026-12-07",
                "targets": [{"metric": "run_distance", "unit": "m", "min": 30000, "max": 32000}],
            },
            {
                "week_start": "2026-12-14",
                "targets": [{"metric": "run_distance", "unit": "m", "target": 15000}],
            },
        ],
    )
    assert plan.id is not None
    await migrated_db._db.execute(
        "INSERT INTO activities (id, source, external_id, type, start_time, "
        "duration, distance, elevation_gain) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            501,
            "intervals",
            "target-actual-run",
            "Run",
            "2026-12-08T06:00:00+00:00",
            1800,
            10000.0,
            50.0,
        ),
    )
    await migrated_db._db.commit()

    result = await adherence.get_plan_adherence(
        plan.id,
        start=date(2026, 12, 7),
        end=date(2026, 12, 20),
        as_of=AS_OF,
    )
    payload = result.payload

    weeks = payload["weeks"]
    assert [week["week_start"] for week in weeks] == ["2026-12-07", "2026-12-14"]
    assert weeks[0]["targets"][0]["max"] == 32000
    assert weeks[1]["targets"][0]["target"] == 15000
    assert weeks[1]["state"] == "future"
    assert weeks[0]["planned_to_date"]["session_count"] == 0
    assert weeks[1]["planned_to_date"]["session_count"] == 0
    weekly = weeks[0]["weekly_targets"]
    assert weekly["available"] is True
    assert weekly["coverage"]["status"] == "uncovered"
    assert weekly["targets"][0]["target_value"] == 31000.0
    assert weekly["targets"][0]["recorded_actual_value"] == 10000.0
    assert weekly["targets"][0]["observed_actual_value"] == 10000.0
    assert weekly["targets"][0]["actual_value"] is None
    assert weekly["targets"][0]["remaining_value"] is None
    assert weekly["recorded_actual"]["distance_m"] == 10000.0
    assert weekly["exact_actual_available"] is False
    assert weekly["actual"] is None
    assert weekly["pending_workouts"]["session_count"] == 0
    assert "remaining" not in weekly
    future = weeks[1]["weekly_targets"]
    assert future["coverage"]["status"] == "unknown"
    assert future["targets"][0]["target_value"] == 15000.0
    assert future["targets"][0]["recorded_actual_value"] is None
    assert future["targets"][0]["observed_actual_value"] is None
    assert future["targets"][0]["actual_value"] is None
    assert future["targets"][0]["remaining_value"] is None
    assert payload["totals"]["planned_to_date"]["distance_m"] is None
    assert payload["totals"]["planned_to_date"]["session_count"] == 0
    assert payload["by_category"]["running"]["actual"]["distance_m"] == 10000.0
    assert payload["by_category"]["running"]["planned_to_date"]["distance_m"] is None

    complete = await migrated_db.start_dataset_attempt(
        dataset="activities",
        request_kind="scheduled",
        requested_start=date(2026, 12, 7),
        requested_end=AS_OF,
    )
    await migrated_db.finish_dataset_attempt(
        complete.id or 0, "clean", completed_at=_COHERENT_COMPLETION
    )

    completed_response = await adherence.get_plan_adherence(
        plan.id,
        start=date(2026, 12, 7),
        end=date(2026, 12, 20),
        as_of=AS_OF,
    )
    completed_week = completed_response.payload["weeks"][0]["weekly_targets"]
    assert completed_week["coverage"]["status"] == "complete"
    assert completed_week["coverage"]["is_complete"] is True
    assert completed_week["coverage"]["end"] == AS_OF.isoformat()
    assert completed_week["targets"][0]["recorded_actual_value"] == 10000.0
    assert completed_week["targets"][0]["observed_actual_value"] == 10000.0
    assert completed_week["targets"][0]["actual_value"] == 10000.0
    assert completed_week["targets"][0]["remaining_value"] == 21000.0
    assert completed_week["exact_actual_available"] is True
    assert completed_week["actual"]["distance_m"] == 10000.0


@pytest.mark.asyncio
async def test_clipped_midweek_request_keeps_weekly_target_actual_unknown(
    migrated_db: SQLiteRepository,
) -> None:
    planning, _matching, adherence = _services(migrated_db)
    plan = await planning.create_training_plan_v2(
        title="Clipped request",
        weeks=[
            {
                "week_start": "2026-12-07",
                "targets": [{"metric": "run_distance", "unit": "m", "min": 30000, "max": 32000}],
            }
        ],
    )
    assert plan.id is not None
    await migrated_db._db.execute(
        "INSERT INTO activities (id, source, external_id, type, start_time, "
        "duration, distance, elevation_gain) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            701,
            "intervals",
            "midweek-run",
            "Run",
            "2026-12-09T06:00:00+00:00",
            1800,
            10000.0,
            50.0,
        ),
    )
    await migrated_db._db.commit()
    coverage = await migrated_db.start_dataset_attempt(
        dataset="activities",
        request_kind="scheduled",
        requested_start=date(2026, 12, 7),
        requested_end=AS_OF,
    )
    await migrated_db.finish_dataset_attempt(
        coverage.id or 0, "clean", completed_at=_COHERENT_COMPLETION
    )

    response = await adherence.get_plan_adherence(
        plan.id,
        start=date(2026, 12, 9),
        end=date(2026, 12, 13),
        as_of=AS_OF,
    )
    weekly = response.payload["weeks"][0]["weekly_targets"]

    assert weekly["coverage"]["status"] == "partial"
    assert weekly["coverage"]["is_partial"] is True
    assert weekly["coverage"]["is_complete"] is False
    target = weekly["targets"][0]
    assert target["target_value"] == 31000.0
    assert target["recorded_actual_value"] == 10000.0
    assert target["observed_actual_value"] == 10000.0
    assert target["actual_value"] is None
    assert target["remaining_value"] is None
    assert weekly["recorded_actual"]["distance_m"] == 10000.0
    assert weekly["exact_actual_available"] is False
    assert weekly["actual"] is None

    end_clipped = await adherence.get_plan_adherence(
        plan.id,
        start=date(2026, 12, 7),
        end=date(2026, 12, 9),
        as_of=AS_OF,
    )
    end_clipped_weekly = end_clipped.payload["weeks"][0]["weekly_targets"]
    assert end_clipped_weekly["coverage"]["status"] == "partial"
    assert end_clipped_weekly["targets"][0]["actual_value"] is None
    assert end_clipped_weekly["targets"][0]["remaining_value"] is None


async def _date_fixture_revisions(repository: SQLiteRepository, plan_id: int) -> None:
    """Place fixture revisions on the assessment day regardless of the test clock."""
    await repository._db.execute(
        "UPDATE plan_revisions SET created_at = ? WHERE plan_id = ?",
        (datetime(2026, 12, 10, 12, tzinfo=UTC).isoformat(), plan_id),
    )
    await repository._db.commit()


@pytest.mark.asyncio
async def test_proven_manual_completions_keep_exact_weekly_actual(
    migrated_db: SQLiteRepository,
) -> None:
    planning, matching, adherence = _services(migrated_db)
    plan = await planning.create_training_plan_v2(
        title="Proven manual completions",
        weeks=[
            {
                "week_start": "2026-12-07",
                "targets": [{"metric": "strength_session_count", "unit": "count", "target": 3}],
                "workouts": [
                    {
                        "scheduled_date": "2026-12-08",
                        "sport": "strength",
                        "workout_type": "strength",
                    },
                    {
                        "scheduled_date": "2026-12-09",
                        "sport": "strength",
                        "workout_type": "strength",
                    },
                ],
            }
        ],
    )
    assert plan.id is not None
    for workout, status in zip(plan.weeks[0].workouts, ("completed", "modified")):
        assert workout.id is not None
        version = (await planning.get_training_plan_v2(plan.id)).version
        await matching.update_workout_status(
            workout.id,
            status=status,
            expected_version=version,
            untracked=True,
            reason="manual completion before as_of",
        )
    await _date_fixture_revisions(migrated_db, plan.id)
    coverage = await migrated_db.start_dataset_attempt(
        dataset="activities",
        request_kind="scheduled",
        requested_start=date(2026, 12, 7),
        requested_end=AS_OF,
    )
    await migrated_db.finish_dataset_attempt(
        coverage.id or 0, "clean", completed_at=_COHERENT_COMPLETION
    )

    response = await adherence.get_plan_adherence(
        plan.id,
        start=date(2026, 12, 7),
        end=date(2026, 12, 13),
        as_of=AS_OF,
    )
    payload = response.payload
    weekly = payload["weeks"][0]["weekly_targets"]
    target = weekly["targets"][0]

    assert "manual_untracked_completion_as_of_unknown" not in payload["warnings"]
    assert "manual_untracked_as_of_differs_from_current" not in payload["warnings"]
    assert weekly["manual_untracked_uncertain"] is False
    assert weekly["exact_actual_available"] is True
    assert target["recorded_actual_value"] == 0
    assert target["manual_untracked_value"] == 2
    assert target["observed_actual_value"] == 2
    assert target["actual_value"] == 2
    assert target["remaining_value"] == 1


@pytest.mark.asyncio
async def test_weekly_strength_frequency_filters_manual_untracked_completions(
    migrated_db: SQLiteRepository,
) -> None:
    planning, matching, adherence = _services(migrated_db)
    plan = await planning.create_training_plan_v2(
        title="Strength frequency",
        weeks=[
            {
                "week_start": "2026-12-07",
                "targets": [{"metric": "strength_session_count", "unit": "count", "target": 3}],
                "workouts": [
                    {
                        "scheduled_date": "2026-12-08",
                        "sport": "strength",
                        "workout_type": "strength",
                    },
                    {
                        "scheduled_date": "2026-12-09",
                        "sport": "strength",
                        "workout_type": "strength",
                    },
                    {
                        "scheduled_date": "2026-12-10",
                        "sport": "strength",
                        "workout_type": "strength",
                    },
                    {
                        "scheduled_date": "2026-12-12",
                        "sport": "strength",
                        "workout_type": "strength",
                    },
                    {
                        "scheduled_date": "2026-12-09",
                        "sport": "running",
                        "workout_type": "rest",
                    },
                ],
            }
        ],
    )
    assert plan.id is not None
    recorded_id, completed_id, modified_id, future_id, rest_id = [
        workout.id for workout in plan.weeks[0].workouts
    ]
    assert all(
        workout_id is not None
        for workout_id in (recorded_id, completed_id, modified_id, future_id, rest_id)
    )
    await migrated_db._db.execute(
        "INSERT INTO activities (id, source, external_id, type, start_time, "
        "duration, distance, elevation_gain) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            601,
            "intervals",
            "strength-recorded",
            "WeightTraining",
            "2026-12-08T06:00:00+00:00",
            3600,
            None,
            None,
        ),
    )
    await migrated_db._db.commit()
    await matching.link_workout_activity(
        recorded_id,
        activity_source="intervals",
        external_activity_id="strength-recorded",
        expected_version=0,
        reason="recorded strength session",
    )
    for workout_id, status in (
        (completed_id, "completed"),
        (modified_id, "modified"),
        (rest_id, "completed"),
        (future_id, "completed"),
    ):
        version = (await planning.get_training_plan_v2(plan.id)).version
        await matching.update_workout_status(
            workout_id,
            status=status,
            expected_version=version,
            untracked=True,
            reason="manual completion",
        )
    await _date_fixture_revisions(migrated_db, plan.id)
    latest = await planning.get_training_plan_v2(plan.id)
    await migrated_db._db.execute(
        "UPDATE plan_revisions SET created_at = ? WHERE plan_id = ? AND revision = ?",
        ("2026-12-20T12:00:00+00:00", plan.id, latest.current_revision),
    )
    await migrated_db._db.commit()
    coverage = await migrated_db.start_dataset_attempt(
        dataset="activities",
        request_kind="scheduled",
        requested_start=date(2026, 12, 7),
        requested_end=AS_OF,
    )
    await migrated_db.finish_dataset_attempt(
        coverage.id or 0, "clean", completed_at=_COHERENT_COMPLETION
    )

    response = await adherence.get_plan_adherence(
        plan.id,
        start=date(2026, 12, 7),
        end=date(2026, 12, 13),
        as_of=AS_OF,
    )
    weekly = response.payload["weeks"][0]["weekly_targets"]

    assert weekly["coverage"]["status"] == "complete"
    target = weekly["targets"][0]
    assert target["target_value"] == 3
    assert target["recorded_actual_value"] == 1
    assert target["manual_untracked_value"] == 2
    assert target["observed_actual_value"] == 3
    assert target["actual_value"] is None
    assert target["remaining_value"] is None
    # Recorded activity metrics stay recorded-actual only; manual completions
    # add frequency once, and future/rest completions are excluded. One manual
    # completion is not proven as of this date, so exact values stay unknown.
    assert weekly["recorded_actual"]["session_count"] == 1
    assert weekly["manual_untracked_uncertain"] is True
    assert weekly["exact_actual_available"] is False
    assert weekly["actual"] is None
    assert weekly["pending_workouts"]["session_count"] == 0


@pytest.mark.asyncio
async def test_future_activities_are_excluded_from_metrics_and_coverage(
    migrated_db: SQLiteRepository,
) -> None:
    planning, _matching, adherence = _services(migrated_db)
    plan = await planning.create_training_plan_v2(title="Future filter", weeks=[])
    assert plan.id is not None
    rows: Sequence[tuple[Any, ...]] = (
        (
            101,
            "intervals",
            "past-run",
            "Run",
            "2026-12-08T06:00:00+00:00",
            1800,
            5000.0,
            50.0,
        ),
        (
            102,
            "intervals",
            "future-ride",
            "Ride",
            "2026-12-12T06:00:00+00:00",
            3600,
            20000.0,
            100.0,
        ),
    )
    for row in rows:
        await migrated_db._db.execute(
            "INSERT INTO activities (id, source, external_id, type, start_time, "
            "duration, distance, elevation_gain) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            row,
        )
    await migrated_db._db.commit()

    result = await adherence.get_plan_adherence(
        plan.id,
        start=date(2026, 12, 7),
        end=date(2026, 12, 13),
        as_of=AS_OF,
    )
    payload = result.payload

    assert payload["totals"]["actual"] == {
        "distance_m": 5000.0,
        "duration_s": 1800.0,
        "ascent_m": 50.0,
        "session_count": 1,
    }
    coverage = payload["coverage"]
    assert coverage["recorded_activities_total"] == 1
    assert coverage["recorded_activities_unmatched"] == 1
    assert [item["external_activity_id"] for item in payload["unmatched_activities"]] == [
        "past-run"
    ]
    assert payload["recorded_activity_types"] == {"running": {"Run": 1}}
    assert len(payload["weeks"]) == 1
    assert payload["weeks"][0]["actual"]["session_count"] == 1


@pytest.mark.asyncio
async def test_today_unresolved_workout_is_pending_in_metrics(
    migrated_db: SQLiteRepository,
) -> None:
    planning, _matching, adherence = _services(migrated_db)
    plan = await planning.create_training_plan_v2(
        title="Pending consistency",
        weeks=[
            {
                "week_start": "2026-12-07",
                "workouts": [
                    {
                        "scheduled_date": "2026-12-10",
                        "sport": "running",
                        "workout_type": "easy",
                        "distance_min_m": 8000,
                        "distance_max_m": 10000,
                    },
                    {
                        "scheduled_date": "2026-12-11",
                        "sport": "running",
                        "workout_type": "easy",
                        "distance_min_m": 6000,
                        "distance_max_m": 8000,
                    },
                ],
            }
        ],
    )
    assert plan.id is not None

    result = await adherence.get_plan_adherence(
        plan.id,
        start=date(2026, 12, 7),
        end=date(2026, 12, 13),
        as_of=AS_OF,
    )
    payload = result.payload

    by_date = {entry["scheduled_date"]: entry for entry in payload["workouts"]}
    assert by_date["2026-12-10"]["classification"] == "pending"
    assert by_date["2026-12-11"]["classification"] == "pending"
    assert by_date["2026-12-10"]["due"] is True
    assert payload["coverage"]["pending"] == 2
    assert payload["coverage"]["unknown"] == 0
    assert payload["totals"]["pending"] == {
        "distance_m": 16000.0,
        "duration_s": None,
        "ascent_m": None,
        "session_count": 2,
    }
    assert payload["totals"]["planned_to_date"]["session_count"] == 1
    assert payload["weeks"][0]["pending"]["session_count"] == 2


@pytest.mark.asyncio
async def test_cross_week_flexible_move_is_reported_as_rescheduled(
    migrated_db: SQLiteRepository,
) -> None:
    planning, _matching, adherence = _services(migrated_db)
    plan = await planning.create_training_plan_v2(
        title="Week move",
        weeks=[
            {
                "week_start": "2026-12-07",
                "workouts": [
                    {
                        "sport": "running",
                        "workout_type": "easy",
                        "flexible": True,
                        "distance_min_m": 8000,
                        "distance_max_m": 10000,
                    }
                ],
            },
            {"week_start": "2026-12-14"},
        ],
    )
    assert plan.id is not None
    workout_id = plan.weeks[0].workouts[0].id
    second_week_id = plan.weeks[1].id
    assert workout_id is not None and second_week_id is not None

    await planning.revise_training_plan(
        plan.id,
        expected_version=0,
        changes={
            "operations": [
                {
                    "op": "reschedule_workout",
                    "workout_id": workout_id,
                    "week_id": second_week_id,
                }
            ]
        },
        reason="Move flexible session to the next week",
    )

    result = await adherence.get_plan_adherence(
        plan.id,
        start=date(2026, 12, 7),
        end=date(2026, 12, 20),
        as_of=AS_OF,
    )
    payload = result.payload

    assert payload["changes"]["workouts_rescheduled"] == [
        {
            "workout_id": workout_id,
            "week_start_before": "2026-12-07",
            "week_start_after": "2026-12-14",
        }
    ]
    moved = next(entry for entry in payload["workouts"] if entry["id"] == workout_id)
    assert moved["week_start"] == "2026-12-14"
    assert moved["revision_changed_fields"] == ["week_id"]


@pytest.mark.asyncio
async def test_linked_activity_outside_window_is_not_reported_unmatched(
    migrated_db: SQLiteRepository,
) -> None:
    planning, matching, adherence = _services(migrated_db)
    plan = await planning.create_training_plan_v2(
        title="Linked outside window",
        weeks=[
            {
                "week_start": "2026-12-14",
                "workouts": [
                    {
                        "scheduled_date": "2026-12-15",
                        "sport": "running",
                        "workout_type": "easy",
                    }
                ],
            }
        ],
    )
    assert plan.id is not None
    workout_id = plan.weeks[0].workouts[0].id
    assert workout_id is not None
    await migrated_db._db.execute(
        "INSERT INTO activities (id, source, external_id, type, start_time, "
        "duration, distance, elevation_gain) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            201,
            "intervals",
            "run-outside",
            "Run",
            "2026-12-08T06:00:00+00:00",
            1800,
            5000.0,
            50.0,
        ),
    )
    await migrated_db._db.commit()

    await matching.link_workout_activity(
        workout_id,
        activity_source="intervals",
        external_activity_id="run-outside",
        expected_version=0,
        reason="link to a workout outside the reported window",
    )

    result = await adherence.get_plan_adherence(
        plan.id,
        start=date(2026, 12, 7),
        end=date(2026, 12, 13),
        as_of=AS_OF,
    )
    payload = result.payload

    coverage = payload["coverage"]
    assert coverage["recorded_activities_total"] == 1
    assert coverage["recorded_activities_linked"] == 0
    assert coverage["recorded_activities_linked_outside_window"] == 1
    assert coverage["recorded_activities_unmatched"] == 0
    assert coverage["recorded_activities_total"] == (
        coverage["recorded_activities_linked"]
        + coverage["recorded_activities_linked_outside_window"]
        + coverage["recorded_activities_unmatched"]
    )
    assert payload["unmatched_activities"] == []


@pytest.mark.asyncio
async def test_linked_activity_missing_is_recorded_not_found_locally(
    migrated_db: SQLiteRepository,
) -> None:
    planning, matching, adherence = _services(migrated_db)
    plan = await planning.create_training_plan_v2(
        title="Linked missing",
        weeks=[
            {
                "week_start": "2026-12-07",
                "workouts": [
                    {
                        "scheduled_date": "2026-12-08",
                        "sport": "running",
                        "workout_type": "easy",
                    }
                ],
            }
        ],
    )
    assert plan.id is not None
    workout_id = plan.weeks[0].workouts[0].id
    assert workout_id is not None
    await migrated_db._db.execute(
        "INSERT INTO activities (id, source, external_id, type, start_time, "
        "duration, distance, elevation_gain) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            301,
            "intervals",
            "run-gone",
            "Run",
            "2026-12-08T06:00:00+00:00",
            1800,
            5000.0,
            50.0,
        ),
    )
    await migrated_db._db.commit()
    await matching.link_workout_activity(
        workout_id,
        activity_source="intervals",
        external_activity_id="run-gone",
        expected_version=0,
        reason="temporary link",
    )
    await migrated_db._db.execute(
        "DELETE FROM activities WHERE source = ? AND external_id = ?",
        ("intervals", "run-gone"),
    )
    await migrated_db._db.commit()

    result = await adherence.get_plan_adherence(
        plan.id,
        start=date(2026, 12, 7),
        end=date(2026, 12, 13),
        as_of=AS_OF,
    )
    payload = result.payload

    coverage = payload["coverage"]
    assert coverage["completed"] == 1
    assert coverage["unknown"] == 0
    assert coverage["recorded_completed"] == 0
    assert coverage["recorded_not_in_window"] == 0
    assert coverage["recorded_not_found_locally"] == 1
    assert coverage["recorded_activities_total"] == 0
    assert "linked_activity_not_found_locally" in payload["warnings"]
    workout = next(entry for entry in payload["workouts"] if entry["id"] == workout_id)
    assert workout["recording_state"] == "recorded_not_found_locally"
    assert workout["recorded_activity_found"] is False
    assert workout["actual"] is None


@pytest.mark.asyncio
async def test_linked_activity_stored_outside_window_is_distinguished_from_missing(
    migrated_db: SQLiteRepository,
) -> None:
    planning, matching, adherence = _services(migrated_db)
    plan = await planning.create_training_plan_v2(
        title="Linked activity outside period",
        weeks=[
            {
                "week_start": "2026-12-07",
                "workouts": [
                    {
                        "scheduled_date": "2026-12-10",
                        "sport": "running",
                        "workout_type": "easy",
                    }
                ],
            }
        ],
    )
    assert plan.id is not None
    workout_id = plan.weeks[0].workouts[0].id
    assert workout_id is not None
    await migrated_db._db.execute(
        "INSERT INTO activities (id, source, external_id, type, start_time, "
        "duration, distance, elevation_gain) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            401,
            "intervals",
            "run-later",
            "Run",
            "2026-12-14T06:00:00+00:00",
            1800,
            5000.0,
            50.0,
        ),
    )
    await migrated_db._db.commit()
    await matching.link_workout_activity(
        workout_id,
        activity_source="intervals",
        external_activity_id="run-later",
        expected_version=0,
        reason="stored activity falls outside the adherence period",
    )

    result = await adherence.get_plan_adherence(
        plan.id,
        start=date(2026, 12, 7),
        end=date(2026, 12, 13),
        as_of=AS_OF,
    )
    payload = result.payload

    coverage = payload["coverage"]
    assert coverage["recorded_not_in_window"] == 1
    assert coverage["recorded_not_found_locally"] == 0
    assert coverage["recorded_activities_total"] == 0
    assert "linked_activity_outside_window" in payload["warnings"]
    assert "linked_activity_not_found_locally" not in payload["warnings"]
    workout = next(entry for entry in payload["workouts"] if entry["id"] == workout_id)
    assert workout["recording_state"] == "recorded_not_in_window"
    assert workout["recorded_activity_found"] is True
    assert workout["actual"] is None


@pytest.mark.asyncio
async def test_manual_untracked_completion_requires_audit_timestamp_before_as_of(
    migrated_db: SQLiteRepository,
) -> None:
    planning, matching, adherence = _services(migrated_db)
    plan = await planning.create_training_plan_v2(
        title="Later-written completions",
        weeks=[
            {
                "week_start": "2026-12-07",
                "targets": [{"metric": "strength_session_count", "unit": "count", "target": 2}],
                "workouts": [
                    {
                        "scheduled_date": "2026-12-08",
                        "sport": "strength",
                        "workout_type": "strength",
                    },
                    {
                        "sport": "strength",
                        "workout_type": "strength",
                        "flexible": True,
                    },
                ],
            }
        ],
    )
    assert plan.id is not None
    for workout in plan.weeks[0].workouts:
        assert workout.id is not None
        version = (await planning.get_training_plan_v2(plan.id)).version
        await matching.update_workout_status(
            workout.id,
            status="completed",
            expected_version=version,
            untracked=True,
            reason="backfilled completion",
        )
    # Both completions were written after the requested as-of date.
    await migrated_db._db.execute(
        "UPDATE plan_revisions SET created_at = ? WHERE plan_id = ? AND revision > 1",
        ("2026-12-20T12:00:00+00:00", plan.id),
    )
    await migrated_db._db.commit()
    coverage = await migrated_db.start_dataset_attempt(
        dataset="activities",
        request_kind="scheduled",
        requested_start=date(2026, 12, 7),
        requested_end=AS_OF,
    )
    await migrated_db.finish_dataset_attempt(
        coverage.id or 0, "clean", completed_at=_COHERENT_COMPLETION
    )

    response = await adherence.get_plan_adherence(
        plan.id,
        start=date(2026, 12, 7),
        end=date(2026, 12, 13),
        as_of=AS_OF,
    )
    payload = response.payload
    weekly = payload["weeks"][0]["weekly_targets"]
    target = weekly["targets"][0]

    assert weekly["coverage"]["status"] == "complete"
    assert weekly["manual_untracked_uncertain"] is True
    assert weekly["exact_actual_available"] is False
    assert target["recorded_actual_value"] == 0
    assert target["manual_untracked_value"] == 0
    assert target["observed_actual_value"] == 0
    assert target["actual_value"] is None
    assert target["remaining_value"] is None
    assert "manual_untracked_completion_as_of_unknown" in payload["warnings"]


@pytest.mark.asyncio
async def test_manual_completion_present_as_of_then_corrected_later_warns(
    migrated_db: SQLiteRepository,
) -> None:
    planning, matching, adherence = _services(migrated_db)
    plan = await planning.create_training_plan_v2(
        title="Corrected completion",
        weeks=[
            {
                "week_start": "2026-12-07",
                "targets": [{"metric": "strength_session_count", "unit": "count", "target": 1}],
                "workouts": [
                    {
                        "scheduled_date": "2026-12-08",
                        "sport": "strength",
                        "workout_type": "strength",
                    }
                ],
            }
        ],
    )
    assert plan.id is not None
    workout_id = plan.weeks[0].workouts[0].id
    assert workout_id is not None
    await matching.update_workout_status(
        workout_id,
        status="completed",
        expected_version=0,
        untracked=True,
        reason="completed before as_of",
    )
    version = (await planning.get_training_plan_v2(plan.id)).version
    await matching.update_workout_status(
        workout_id,
        status="planned",
        expected_version=version,
        reason="correction after as_of",
    )
    await _date_fixture_revisions(migrated_db, plan.id)
    corrected = await planning.get_training_plan_v2(plan.id)
    await migrated_db._db.execute(
        "UPDATE plan_revisions SET created_at = ? WHERE plan_id = ? AND revision = ?",
        ("2026-12-20T12:00:00+00:00", plan.id, corrected.current_revision),
    )
    await migrated_db._db.commit()
    coverage = await migrated_db.start_dataset_attempt(
        dataset="activities",
        request_kind="scheduled",
        requested_start=date(2026, 12, 7),
        requested_end=AS_OF,
    )
    await migrated_db.finish_dataset_attempt(
        coverage.id or 0, "clean", completed_at=_COHERENT_COMPLETION
    )

    response = await adherence.get_plan_adherence(
        plan.id,
        start=date(2026, 12, 7),
        end=date(2026, 12, 13),
        as_of=AS_OF,
    )
    payload = response.payload
    weekly = payload["weeks"][0]["weekly_targets"]
    target = weekly["targets"][0]

    assert "manual_untracked_as_of_differs_from_current" in payload["warnings"]
    assert "manual_untracked_completion_as_of_unknown" not in payload["warnings"]
    assert weekly["manual_untracked_uncertain"] is True
    assert weekly["exact_actual_available"] is False
    assert target["observed_actual_value"] == 0
    assert target["actual_value"] is None
    assert target["remaining_value"] is None


@pytest.mark.asyncio
async def test_legacy_manual_completion_without_audit_history_is_unknown(
    migrated_db: SQLiteRepository,
) -> None:
    planning, matching, adherence = _services(migrated_db)
    plan = await planning.create_training_plan_v2(
        title="Legacy unknown completion",
        weeks=[
            {
                "week_start": "2026-12-07",
                "targets": [{"metric": "strength_session_count", "unit": "count", "target": 1}],
                "workouts": [
                    {
                        "scheduled_date": "2026-12-08",
                        "sport": "strength",
                        "workout_type": "strength",
                    }
                ],
            }
        ],
    )
    assert plan.id is not None
    workout_id = plan.weeks[0].workouts[0].id
    assert workout_id is not None
    await matching.update_workout_status(
        workout_id,
        status="completed",
        expected_version=0,
        untracked=True,
        reason="legacy completion",
    )
    await migrated_db._db.execute("DELETE FROM plan_revisions WHERE plan_id = ?", (plan.id,))
    await migrated_db._db.execute("UPDATE plans SET current_revision = 0 WHERE id = ?", (plan.id,))
    await migrated_db._db.commit()
    coverage = await migrated_db.start_dataset_attempt(
        dataset="activities",
        request_kind="scheduled",
        requested_start=date(2026, 12, 7),
        requested_end=AS_OF,
    )
    await migrated_db.finish_dataset_attempt(
        coverage.id or 0, "clean", completed_at=_COHERENT_COMPLETION
    )

    response = await adherence.get_plan_adherence(
        plan.id,
        start=date(2026, 12, 7),
        end=date(2026, 12, 13),
        as_of=AS_OF,
    )
    payload = response.payload
    weekly = payload["weeks"][0]["weekly_targets"]
    target = weekly["targets"][0]

    assert "manual_untracked_completion_as_of_unknown" in payload["warnings"]
    assert "manual_untracked_as_of_differs_from_current" not in payload["warnings"]
    assert weekly["manual_untracked_uncertain"] is True
    assert weekly["exact_actual_available"] is False
    assert target["observed_actual_value"] == 0
    assert target["actual_value"] is None
    assert target["remaining_value"] is None


@pytest.mark.asyncio
async def test_provider_coverage_is_reported_with_partial_and_complete_warnings(
    migrated_db: SQLiteRepository,
) -> None:
    planning, _matching, adherence = _services(migrated_db)
    plan = await planning.create_training_plan_v2(title="Coverage", weeks=[])
    assert plan.id is not None
    window = (date(2026, 12, 7), date(2026, 12, 13))

    partial = await migrated_db.start_dataset_attempt(
        dataset="activities",
        request_kind="scheduled",
        requested_start=date(2026, 12, 7),
        requested_end=date(2026, 12, 9),
    )
    await migrated_db.finish_dataset_attempt(
        partial.id or 0, "clean", completed_at=_COHERENT_COMPLETION
    )

    response = await adherence.get_plan_adherence(
        plan.id,
        start=window[0],
        end=window[1],
        as_of=AS_OF,
    )
    payload = response.payload
    assert payload["provider_coverage"] == {
        "dataset": "activities",
        "start": "2026-12-07",
        "end": "2026-12-10",
        "as_of": "2026-12-10",
        "status": "partial",
        "covered_days": 3,
        "total_days": 4,
        "is_partial": True,
        "is_complete": False,
    }
    assert "provider_coverage_partial" in payload["warnings"]
    assert "provider_coverage_unknown" not in payload["warnings"]

    complete = await migrated_db.start_dataset_attempt(
        dataset="activities",
        request_kind="scheduled",
        requested_start=date(2026, 12, 10),
        requested_end=date(2026, 12, 13),
    )
    await migrated_db.finish_dataset_attempt(
        complete.id or 0, "clean", completed_at=_COHERENT_COMPLETION
    )

    response = await adherence.get_plan_adherence(
        plan.id,
        start=window[0],
        end=window[1],
        as_of=AS_OF,
    )
    payload = response.payload
    assert payload["provider_coverage"]["status"] == "complete"
    assert payload["provider_coverage"]["end"] == "2026-12-10"
    assert payload["provider_coverage"]["covered_days"] == 4
    assert payload["provider_coverage"]["total_days"] == 4
    assert payload["provider_coverage"]["is_partial"] is False
    assert payload["provider_coverage"]["is_complete"] is True
    assert "provider_coverage_partial" not in payload["warnings"]
    assert "provider_coverage_unknown" not in payload["warnings"]


@pytest.mark.asyncio
async def test_live_adherence_prefers_immutable_revision_snapshot(
    migrated_db: SQLiteRepository,
) -> None:
    planning, _matching, adherence = _services(migrated_db)
    plan = await planning.create_training_plan_v2(
        title="Snapshot consistency",
        weeks=[
            {
                "week_start": "2026-12-07",
                "workouts": [
                    {
                        "scheduled_date": "2026-12-08",
                        "sport": "running",
                        "workout_type": "easy",
                        "distance_min_m": 8000,
                        "distance_max_m": 10000,
                    }
                ],
            }
        ],
    )
    assert plan.id is not None
    workout_id = plan.weeks[0].workouts[0].id
    assert workout_id is not None

    # Simulate mutable live-row drift that is not part of the stored revision.
    await migrated_db._db.execute(
        "UPDATE planned_workouts SET distance_min_m = ?, distance_max_m = ? WHERE id = ?",
        (99000, 100000, workout_id),
    )
    await migrated_db._db.commit()

    result = await adherence.get_plan_adherence(
        plan.id,
        start=date(2026, 12, 7),
        end=date(2026, 12, 13),
        as_of=AS_OF,
    )
    payload = result.payload

    assert payload["comparison"]["current_basis"] == "live_plan"
    assert payload["comparison"]["current_revision"] == 1
    workout = next(entry for entry in payload["workouts"] if entry["id"] == workout_id)
    assert workout["planned"]["distance_min_m"] == 8000
    assert workout["planned"]["distance_max_m"] == 10000
    assert payload["totals"]["planned_to_date"]["distance_m"] == 9000.0


@pytest.mark.asyncio
async def test_adherence_window_is_bounded(
    migrated_db: SQLiteRepository,
) -> None:
    planning, _matching, adherence = _services(migrated_db)
    created = await planning.create_training_plan_v2(title="Bounded", weeks=[])

    with pytest.raises(ValueError, match="at most 366 days"):
        await adherence.get_plan_adherence(
            created.id,
            start=date(2025, 1, 1),
            end=date(2026, 12, 31),
            as_of=AS_OF,
        )

    with pytest.raises(ValueError, match="positive integer"):
        await adherence.get_plan_adherence(
            created.id,
            start=date(2026, 12, 7),
            end=date(2026, 12, 13),
            revision=0,
            as_of=AS_OF,
        )


@pytest.mark.asyncio
async def test_timezone_override_applies_to_fetched_activities(
    migrated_db: SQLiteRepository,
) -> None:
    planning = PlanningService(
        repository=migrated_db,
        gpx_parser=_NoGpxParser(),
        tz=UTC,
    )
    plan = await planning.create_training_plan_v2(
        title="Timezone boundary",
        weeks=[
            {
                "week_start": "2026-12-07",
                "workouts": [
                    {
                        "scheduled_date": "2026-12-07",
                        "sport": "running",
                        "workout_type": "easy",
                    }
                ],
            }
        ],
    )
    assert plan.id is not None
    # 2026-12-06T23:30Z is 2026-12-07 00:30 in Europe/Berlin. A UTC-bounded
    # query would drop it even though the adherence read is Berlin-local.
    await migrated_db._db.execute(
        "INSERT INTO activities (id, source, external_id, type, start_time, "
        "duration, distance, elevation_gain) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            99,
            "intervals",
            "tz-boundary-run",
            "Run",
            "2026-12-06T23:30:00+00:00",
            1800,
            5000.0,
            10.0,
        ),
    )
    await migrated_db._db.commit()
    adherence = PlanAdherenceService(
        planning_service=planning,
        query_service=QueryService(repository=migrated_db, tz=UTC),
        tz=ZoneInfo("Europe/Berlin"),
    )

    result = await adherence.get_plan_adherence(
        plan.id,
        start=date(2026, 12, 7),
        end=date(2026, 12, 13),
        as_of=date(2026, 12, 10),
    )

    assert result.payload["totals"]["actual"]["distance_m"] == 5000.0


@pytest.mark.asyncio
async def test_explicit_revision_caps_manual_completion_state(
    migrated_db: SQLiteRepository,
) -> None:
    planning, matching, adherence = _services(migrated_db)
    plan = await planning.create_training_plan_v2(
        title="Revision-capped manual state",
        weeks=[
            {
                "week_start": "2026-12-07",
                "targets": [{"metric": "strength_session_count", "unit": "count", "target": 1}],
                "workouts": [
                    {
                        "scheduled_date": "2026-12-08",
                        "sport": "strength",
                        "workout_type": "strength",
                    }
                ],
            }
        ],
    )
    assert plan.id is not None
    workout_id = plan.weeks[0].workouts[0].id
    assert workout_id is not None
    await matching.update_workout_status(
        workout_id,
        status="completed",
        expected_version=0,
        untracked=True,
        reason="pre-race completion",
    )
    version = (await planning.get_training_plan_v2(plan.id)).version
    await matching.update_workout_status(
        workout_id,
        status="planned",
        expected_version=version,
        reason="race-day correction",
    )
    # Revision 2 is pre-race; revision 3 is created on race day and must not be
    # borrowed to reconstruct manual completion state at revision 2.
    await migrated_db._db.execute(
        "UPDATE plan_revisions SET created_at = ? WHERE plan_id = ? AND revision = 2",
        ("2026-12-08T12:00:00+00:00", plan.id),
    )
    await migrated_db._db.execute(
        "UPDATE plan_revisions SET created_at = ? WHERE plan_id = ? AND revision = 3",
        ("2026-12-10T12:00:00+00:00", plan.id),
    )
    await migrated_db._db.commit()

    result = await adherence.get_plan_adherence(
        plan.id,
        start=date(2026, 12, 7),
        end=date(2026, 12, 13),
        revision=2,
        as_of=AS_OF,
    )
    payload = result.payload

    assert "manual_untracked_as_of_differs_from_current" not in payload["warnings"]
    assert payload["weeks"][0]["weekly_targets"]["manual_untracked_uncertain"] is False


@pytest.mark.asyncio
async def test_timezone_override_defines_default_as_of(
    migrated_db: SQLiteRepository,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    planning = PlanningService(
        repository=migrated_db,
        gpx_parser=_NoGpxParser(),
        tz=UTC,
    )
    plan = await planning.create_training_plan_v2(
        title="Override clock",
        weeks=[{"week_start": "2026-12-07"}],
    )
    adherence = PlanAdherenceService(
        planning_service=planning,
        query_service=QueryService(repository=migrated_db, tz=UTC),
        tz=None,
    )

    class _FixedDateTime:
        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            instant = datetime(2026, 12, 10, 23, 30, tzinfo=UTC)
            return instant if tz is None else instant.astimezone(tz)

    monkeypatch.setattr(plan_adherence_module, "datetime", _FixedDateTime)

    result = await adherence.get_plan_adherence(
        plan.id,
        start=date(2026, 12, 7),
        end=date(2026, 12, 13),
        tz=ZoneInfo("Europe/Berlin"),
    )

    # 2026-12-10T23:30Z is already 2026-12-11 in Berlin.
    assert result.payload["window"]["as_of"] == "2026-12-11"


@pytest.mark.asyncio
async def test_default_constructor_tz_does_not_override_query_reader(
    migrated_db: SQLiteRepository,
) -> None:
    planning = PlanningService(
        repository=migrated_db,
        gpx_parser=_NoGpxParser(),
        tz=UTC,
    )
    plan = await planning.create_training_plan_v2(
        title="Reader timezone",
        weeks=[{"week_start": "2026-12-07"}],
    )

    class _RecordingQuery:
        def __init__(self) -> None:
            self.inner = QueryService(repository=migrated_db, tz=ZoneInfo("Europe/Berlin"))
            self.seen: list[Any] = []

        async def period_activities(
            self, *, start: date, end: date, tz: Any = None
        ) -> Sequence[Any]:
            self.seen.append(tz)
            return await self.inner.period_activities(start=start, end=end, tz=tz)

        async def period_training_summary(self, *, start: date, end: date, tz: Any = None) -> Any:
            self.seen.append(tz)
            return await self.inner.period_training_summary(start=start, end=end, tz=tz)

        async def get_activity_by_source(self, source: str, external_id: str) -> Any:
            return await self.inner.get_activity_by_source(source, external_id)

    query = _RecordingQuery()
    adherence = PlanAdherenceService(
        planning_service=planning,
        query_service=query,
        tz=None,
    )

    await adherence.get_plan_adherence(
        plan.id,
        start=date(2026, 12, 7),
        end=date(2026, 12, 13),
        as_of=AS_OF,
    )

    # The service's UTC constructor fallback must not be forwarded as an
    # override; the query reader keeps its own Berlin boundaries.
    assert query.seen
    assert all(value is None for value in query.seen)


@pytest.mark.asyncio
async def test_period_training_summary_timezone_override_includes_boundary_activity(
    migrated_db: SQLiteRepository,
) -> None:
    await migrated_db._db.execute(
        "INSERT INTO activities (id, source, external_id, type, start_time, "
        "duration, distance, elevation_gain) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            98,
            "intervals",
            "summary-tz-boundary",
            "Run",
            "2026-12-06T23:30:00+00:00",
            1800,
            5000.0,
            10.0,
        ),
    )
    await migrated_db._db.commit()
    query = QueryService(repository=migrated_db, tz=UTC)

    baseline = await query.period_training_summary(
        start=date(2026, 12, 7),
        end=date(2026, 12, 7),
    )
    overridden = await query.period_training_summary(
        start=date(2026, 12, 7),
        end=date(2026, 12, 7),
        tz=ZoneInfo("Europe/Berlin"),
    )

    assert baseline.summary is not None
    assert baseline.summary.by_category["running"].activity_count == 0
    assert overridden.summary is not None
    assert overridden.summary.by_category["running"].distance_m == 5000.0
