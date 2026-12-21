"""Offline FastMCP contracts for the additive session-load v2 projection."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, date, datetime
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from pacebase.adapters.mcp.server import create_server  # type: ignore[import-untyped]
from pacebase.adapters.sqlite.repositories import SQLiteRepository  # type: ignore[import-untyped]
from pacebase.application.planning_service import PlanningService  # type: ignore[import-untyped]
from pacebase.application.query_service import QueryService  # type: ignore[import-untyped]
from pacebase.application.session_load_service import (  # type: ignore[import-untyped]
    SessionLoadService,
)

SCENARIO = date(2026, 12, 10)
WEEK_START = date(2026, 12, 7)
UTC_ZONE = ZoneInfo("UTC")


class _NoGpxParser:
    def parse(self, raw_xml: str) -> object:
        raise AssertionError("GPX parsing is not used by session-load tests")


class _FixedClock:
    def __init__(self, day: date) -> None:
        self._now = datetime.combine(day, datetime.min.time(), tzinfo=UTC)

    def now(self, tz: ZoneInfo | None = None) -> datetime:
        return self._now.astimezone(tz) if tz is not None else self._now


def _make_server(
    repository: SQLiteRepository, *, today: date = SCENARIO
) -> tuple[Any, PlanningService]:
    query = QueryService(repository=repository, tz=UTC_ZONE)
    planning = PlanningService(
        repository=repository,
        gpx_parser=_NoGpxParser(),
        tz=UTC_ZONE,
        clock=_FixedClock(today),
    )
    service = SessionLoadService(
        planning_service=planning,
        query_service=query,
        tz=UTC_ZONE,
    )
    server = create_server(
        query,
        planning_service=planning,
        session_load_service=service,
    )
    return server, planning


async def _tool(server: Any, name: str) -> Any:
    for tool in await server._inner.list_tools():
        if tool.name == name:
            return tool
    raise AssertionError(f"tool {name!r} not registered")


async def _invoke(server: Any, name: str, **kwargs: Any) -> dict[str, Any]:
    tool = await _tool(server, name)
    result = await tool.run(kwargs)
    assert result.structured_content is not None
    return result.structured_content


async def _insert_activities(repository: SQLiteRepository, rows: Sequence[tuple[Any, ...]]) -> None:
    for row in rows:
        await repository._db.execute(
            "INSERT INTO activities (id, source, external_id, type, start_time, "
            "duration, distance, elevation_gain, garmin_training_load) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            row,
        )
    await repository._db.commit()


async def _create_active_plan(planning: PlanningService) -> tuple[int, int, int]:
    plan = await planning.create_training_plan_v2(
        title="Session load projection",
        weeks=[
            {
                "week_start": WEEK_START.isoformat(),
                "workouts": [
                    {
                        "scheduled_date": SCENARIO.isoformat(),
                        "sport": "running",
                        "workout_type": "easy",
                        "purpose": "tempo",
                        "distance_min_m": 8000,
                        "distance_max_m": 8000,
                        "duration_min_s": 2400,
                        "duration_max_s": 2400,
                        "ascent_min_m": 80,
                        "ascent_max_m": 80,
                        "intensity": {
                            "method": "pace_zone",
                            "scale": "zone",
                            "unit": "zone",
                            "min": 3,
                            "max": 4,
                        },
                    },
                    {
                        "scheduled_date": "2026-12-12",
                        "sport": "running",
                        "workout_type": "long",
                        "distance_min_m": 5000,
                        "distance_max_m": 7000,
                    },
                    {
                        "flexible": True,
                        "sport": "running",
                        "workout_type": "easy",
                        "duration_min_s": 1800,
                        "duration_max_s": 1800,
                    },
                ],
            }
        ],
    )
    assert plan.id is not None
    activated = await planning.activate_training_plan(plan.id, expected_version=0)
    assert activated.status == "active"
    planned = activated.weeks[0].workouts[0]
    remaining_long = activated.weeks[0].workouts[1]
    remaining_flexible = activated.weeks[0].workouts[2]
    assert planned.id is not None
    assert remaining_long.id is not None
    assert remaining_flexible.id is not None
    return plan.id, planned.id, remaining_long.id


@pytest.mark.asyncio
async def test_session_load_v2_registered_and_legacy_tool_preserved(
    migrated_db: SQLiteRepository,
) -> None:
    server, _planning = _make_server(migrated_db)
    names = {tool.name for tool in await server.list_tools()}
    assert "assess_session_load" in names
    assert "assess_session_load_v2" in names
    tool = await _tool(server, "assess_session_load_v2")
    assert tool.parameters is not None
    assert tool.output_schema is not None


@pytest.mark.asyncio
async def test_completed_linked_workout_is_not_counted_twice(
    migrated_db: SQLiteRepository,
) -> None:
    server, planning = _make_server(migrated_db)
    _plan_id, workout_id, _remaining_long_id = await _create_active_plan(planning)
    await _insert_activities(
        migrated_db,
        [
            (
                1,
                "intervals",
                "run-earlier",
                "Run",
                "2026-12-08T06:00:00+00:00",
                1800,
                5000.0,
                50.0,
                40.0,
            ),
            (
                2,
                "intervals",
                "run-completed",
                "Run",
                "2026-12-10T06:00:00+00:00",
                2400,
                8000.0,
                80.0,
                60.0,
            ),
        ],
    )
    await migrated_db._db.execute(
        "UPDATE planned_workouts SET status = 'completed', "
        "activity_source = 'intervals', external_activity_id = 'run-completed', "
        "link_method = 'explicit', linked_at = '2026-12-10T07:00:00+00:00', "
        "completion_method = 'linked_activity' "
        "WHERE id = ?",
        (workout_id,),
    )
    await migrated_db._db.commit()

    payload = await _invoke(
        server,
        "assess_session_load_v2",
        scenario_date=SCENARIO.isoformat(),
        planned_workout_id=workout_id,
    )

    assert payload["schema_version"] == "3.0"
    assert payload["method"] == "session_load_v2_week_projection"
    assert payload["scenario_date"] == SCENARIO.isoformat()
    assert payload["week"] == {
        "start": WEEK_START.isoformat(),
        "end": "2026-12-13",
        "through": SCENARIO.isoformat(),
        "is_complete": False,
    }
    assert payload["activity_type"] == "running"
    assert payload["purpose"] == "tempo"
    assert payload["intensity"] == {
        "method": "pace_zone",
        "scale": "zone",
        "unit": "zone",
        "min": 3.0,
        "max": 4.0,
    }
    assert payload["planned_workout"]["planned_workout_id"] == workout_id

    actual = payload["actual_week"]
    assert actual["session_count"] == 2
    assert actual["distance_m"] == 13000.0
    assert actual["duration_s"] == 4200
    assert actual["elevation_gain_m"] == 130.0
    assert actual["garmin_training_load"] == 100.0
    assert actual["garmin_training_load_sample_count"] == 2

    proposed = payload["proposed_session"]
    assert proposed["counted"] is False
    assert proposed["exclusion_reason"] == "completed_linked_workout_already_in_actual_week"
    assert proposed["distance_m"] == 8000.0
    assert proposed["garmin_training_load"] is None
    assert "completed_linked_workout_excluded" in payload["evidence"]

    combined = payload["actual_plus_proposed"]
    assert combined["session_count"] == 2
    assert combined["distance_m"] == 13000.0
    assert combined["garmin_training_load"] == 100.0

    remaining = payload["remaining_planned"]
    assert remaining["available"] is True
    assert remaining["session_count"] == 1
    assert remaining["distance_m"] == 6000.0
    assert remaining["missing"]["distance_m"] == 0
    assert remaining["garmin_training_load"] is None
    assert remaining["garmin_training_load_reason"] == "no_training_load_model_for_planned_sessions"
    assert remaining["planned_target_method"] == "min_max_midpoint"
    assert payload["ambiguities"] == [
        {
            "planned_workout_id": payload["ambiguities"][0]["planned_workout_id"],
            "scheduled_date": None,
            "category": "running",
            "flexible": True,
            "reason": "flexible_same_category_as_proposed",
            "resolution": "excluded_from_remaining_projection",
        }
    ]

    projected = payload["projected_week_total"]
    assert projected["includes_remaining_planned"] is True
    assert projected["session_count"] == 3
    assert projected["distance_m"] == 19000.0
    assert projected["garmin_training_load"] is None
    assert projected["garmin_training_load_reason"] == "no_training_load_model_for_projected_total"


@pytest.mark.asyncio
async def test_explicit_proposed_session_reports_unknown_load_and_missing_plan(
    migrated_db: SQLiteRepository,
) -> None:
    server, _planning = _make_server(migrated_db)
    await _insert_activities(
        migrated_db,
        [
            (
                1,
                "intervals",
                "run-earlier",
                "Run",
                "2026-12-08T06:00:00+00:00",
                1800,
                4000.0,
                40.0,
                30.0,
            )
        ],
    )

    payload = await _invoke(
        server,
        "assess_session_load_v2",
        activity_type="Run",
        distance_m=10000.0,
        duration_s=3600,
        elevation_gain_m=100.0,
        scenario_date=SCENARIO.isoformat(),
        intensity={
            "method": "rpe",
            "scale": "0-10",
            "unit": "rpe",
            "min": 5,
            "max": 6,
        },
        purpose="tempo",
    )

    assert payload["actual_week"]["distance_m"] == 4000.0
    proposed = payload["proposed_session"]
    assert proposed["counted"] is True
    assert proposed["distance_m"] == 10000.0
    assert proposed["metric_sources"] == {
        "distance_m": "explicit",
        "duration_s": "explicit",
        "elevation_gain_m": "explicit",
    }
    assert proposed["garmin_training_load"] is None
    assert proposed["garmin_training_load_reason"] == "no_training_load_model_for_proposed_session"

    combined = payload["actual_plus_proposed"]
    assert combined["session_count"] == 2
    assert combined["distance_m"] == 14000.0
    assert combined["garmin_training_load"] is None
    assert combined["garmin_training_load_reason"] == "no_training_load_model_for_proposed_session"

    remaining = payload["remaining_planned"]
    assert remaining["included"] is True
    assert remaining["available"] is False
    assert remaining["reason"] == "no_active_plan"
    assert "no_active_plan" in payload["warnings"]

    projected = payload["projected_week_total"]
    assert projected["includes_remaining_planned"] is False
    assert projected["remaining_planned_status"] == "no_active_plan"
    assert projected["distance_m"] == 14000.0

    rendered = str(payload)
    assert "injury_score" not in rendered
    assert "risk_score" not in rendered
    assert "load_ratio" not in rendered


@pytest.mark.asyncio
async def test_remaining_planned_projection_can_be_disabled(
    migrated_db: SQLiteRepository,
) -> None:
    server, planning = _make_server(migrated_db)
    await _create_active_plan(planning)

    payload = await _invoke(
        server,
        "assess_session_load_v2",
        activity_type="run",
        distance_m=5000.0,
        scenario_date=SCENARIO.isoformat(),
        include_remaining_planned=False,
    )

    remaining = payload["remaining_planned"]
    assert remaining["included"] is False
    assert remaining["available"] is False
    assert remaining["reason"] == "not_requested"
    assert remaining["workouts"] == []

    projected = payload["projected_week_total"]
    assert projected["includes_remaining_planned"] is False
    assert projected["remaining_planned_status"] == "not_requested"
    assert projected["distance_m"] == payload["actual_plus_proposed"]["distance_m"]


async def _create_active_plan_with(
    planning: PlanningService,
    workouts: list[dict[str, Any]],
    *,
    title: str = "Custom session load plan",
) -> list[int]:
    plan = await planning.create_training_plan_v2(
        title=title,
        weeks=[{"week_start": WEEK_START.isoformat(), "workouts": workouts}],
    )
    assert plan.id is not None
    activated = await planning.activate_training_plan(plan.id, expected_version=0)
    assert activated.status == "active"
    return [workout.id for workout in activated.weeks[0].workouts if workout.id is not None]


@pytest.mark.asyncio
async def test_same_day_unlinked_planned_row_is_ambiguous_not_projected(
    migrated_db: SQLiteRepository,
) -> None:
    server, planning = _make_server(migrated_db)
    await _create_active_plan_with(
        planning,
        [
            {
                "scheduled_date": SCENARIO.isoformat(),
                "sport": "running",
                "workout_type": "easy",
                "distance_min_m": 6000,
                "distance_max_m": 6000,
            }
        ],
    )

    payload = await _invoke(
        server,
        "assess_session_load_v2",
        activity_type="run",
        distance_m=5000.0,
        scenario_date=SCENARIO.isoformat(),
    )

    assert payload["remaining_planned"]["available"] is True
    assert payload["remaining_planned"]["session_count"] == 0
    assert payload["remaining_planned"]["workouts"] == []
    assert payload["ambiguities"] == [
        {
            "planned_workout_id": payload["ambiguities"][0]["planned_workout_id"],
            "scheduled_date": SCENARIO.isoformat(),
            "category": "running",
            "reason": "same_day_same_category_as_proposed",
            "resolution": "excluded_from_remaining_projection",
        }
    ]
    assert "ambiguous_projection_rows_excluded" in payload["warnings"]


@pytest.mark.asyncio
async def test_unlinked_recorded_activity_same_day_excludes_planned_row(
    migrated_db: SQLiteRepository,
) -> None:
    server, planning = _make_server(migrated_db)
    await _create_active_plan_with(
        planning,
        [
            {
                "scheduled_date": SCENARIO.isoformat(),
                "sport": "running",
                "workout_type": "easy",
                "distance_min_m": 7000,
                "distance_max_m": 7000,
            }
        ],
    )
    await _insert_activities(
        migrated_db,
        [
            (
                1,
                "intervals",
                "run-same-day",
                "Run",
                "2026-12-10T06:00:00+00:00",
                1800,
                6000.0,
                40.0,
                50.0,
            )
        ],
    )

    payload = await _invoke(
        server,
        "assess_session_load_v2",
        activity_type="Ride",
        distance_m=20000.0,
        scenario_date=SCENARIO.isoformat(),
    )

    assert payload["actual_week"]["by_category"]["running"]["distance_m"] == 6000.0
    assert payload["remaining_planned"]["session_count"] == 0
    assert payload["ambiguities"][0]["reason"] == ("same_day_same_category_as_recorded_activity")
    assert payload["actual_plus_proposed"]["by_category"]["cycling"]["distance_m"] == 20000.0
    assert "ambiguous_projection_rows_excluded" in payload["warnings"]


@pytest.mark.asyncio
async def test_comparables_use_normalized_activity_category(
    migrated_db: SQLiteRepository,
) -> None:
    server, _planning = _make_server(migrated_db)
    await _insert_activities(
        migrated_db,
        [
            (
                1,
                "intervals",
                "run-road",
                "Run",
                "2026-12-09T06:00:00+00:00",
                1800,
                5000.0,
                30.0,
                40.0,
            ),
            (
                2,
                "intervals",
                "run-trail",
                "TrailRun",
                "2026-12-08T06:00:00+00:00",
                3600,
                9000.0,
                400.0,
                70.0,
            ),
            (
                3,
                "intervals",
                "ride-1",
                "Ride",
                "2026-12-07T06:00:00+00:00",
                3600,
                30000.0,
                200.0,
                60.0,
            ),
        ],
    )

    payload = await _invoke(
        server,
        "assess_session_load_v2",
        activity_type="run",
        distance_m=5000.0,
        scenario_date=SCENARIO.isoformat(),
    )

    comparables = payload["comparable_activities"]
    assert [item["activity_type"] for item in comparables] == ["Run", "TrailRun"]
    assert {item["category"] for item in comparables} == {"running"}


@pytest.mark.asyncio
async def test_mixed_sport_categories_and_coverage_are_reported(
    migrated_db: SQLiteRepository,
) -> None:
    server, _planning = _make_server(migrated_db)
    await _insert_activities(
        migrated_db,
        [
            (
                1,
                "intervals",
                "run-1",
                "Run",
                "2026-12-08T06:00:00+00:00",
                1800,
                5000.0,
                30.0,
                40.0,
            ),
            (
                2,
                "intervals",
                "ride-1",
                "Ride",
                "2026-12-09T06:00:00+00:00",
                3600,
                20000.0,
                100.0,
                55.0,
            ),
        ],
    )

    payload = await _invoke(
        server,
        "assess_session_load_v2",
        activity_type="run",
        distance_m=3000.0,
        scenario_date=SCENARIO.isoformat(),
    )

    actual = payload["actual_week"]
    assert actual["by_category"]["running"]["distance_m"] == 5000.0
    assert actual["by_category"]["cycling"]["distance_m"] == 20000.0
    assert actual["coverage"]["status"] != "complete"
    assert "actual_week_coverage_incomplete" in payload["warnings"]
    combined = payload["actual_plus_proposed"]["by_category"]
    assert combined["running"]["distance_m"] == 8000.0
    assert combined["cycling"]["distance_m"] == 20000.0
    assert payload["actual_plus_proposed"]["proposed_category_metrics"]["distance_m"] == 8000.0


@pytest.mark.asyncio
async def test_uncovered_empty_actual_week_stays_unknown(
    migrated_db: SQLiteRepository,
) -> None:
    server, _planning = _make_server(migrated_db)

    payload = await _invoke(
        server,
        "assess_session_load_v2",
        activity_type="run",
        distance_m=5000.0,
        scenario_date=SCENARIO.isoformat(),
    )

    actual = payload["actual_week"]
    assert actual["session_count"] == 0
    assert actual["distance_m"] is None
    assert actual["values_unknown_due_to_coverage"] is True
    assert "actual_week" in payload["missing_data"]


@pytest.mark.asyncio
async def test_historical_scenario_does_not_use_current_plan(
    migrated_db: SQLiteRepository,
) -> None:
    server, planning = _make_server(migrated_db)
    await _create_active_plan_with(
        planning,
        [
            {
                "scheduled_date": "2026-12-09",
                "sport": "running",
                "workout_type": "easy",
                "distance_min_m": 6000,
                "distance_max_m": 6000,
            }
        ],
    )

    payload = await _invoke(
        server,
        "assess_session_load_v2",
        activity_type="run",
        distance_m=5000.0,
        scenario_date="2026-12-08",
    )

    assert "historical_plan_state_unavailable" in payload["limitations"]
    remaining = payload["remaining_planned"]
    assert remaining["available"] is False
    assert remaining["reason"] == "historical_plan_state_unavailable"


@pytest.mark.asyncio
async def test_future_completion_is_not_treated_as_completed(
    migrated_db: SQLiteRepository,
) -> None:
    server, planning = _make_server(migrated_db)
    workout_ids = await _create_active_plan_with(
        planning,
        [
            {
                "scheduled_date": "2026-12-11",
                "sport": "running",
                "workout_type": "easy",
                "distance_min_m": 6000,
                "distance_max_m": 6000,
            }
        ],
    )
    await migrated_db._db.execute(
        "UPDATE planned_workouts SET status = 'completed' WHERE id = ?",
        (workout_ids[0],),
    )
    await migrated_db._db.commit()

    payload = await _invoke(
        server,
        "assess_session_load_v2",
        scenario_date=SCENARIO.isoformat(),
        planned_workout_id=workout_ids[0],
    )

    proposed = payload["proposed_session"]
    assert proposed["counted"] is False
    assert proposed["exclusion_reason"] == "completion_after_scenario_date"
    assert "future_completion_not_valid_at_scenario" in payload["warnings"]


@pytest.mark.asyncio
async def test_rest_proposal_is_not_counted(
    migrated_db: SQLiteRepository,
) -> None:
    server, planning = _make_server(migrated_db)
    workout_ids = await _create_active_plan_with(
        planning,
        [
            {
                "scheduled_date": SCENARIO.isoformat(),
                "sport": "other",
                "workout_type": "rest",
            }
        ],
    )

    payload = await _invoke(
        server,
        "assess_session_load_v2",
        scenario_date=SCENARIO.isoformat(),
        planned_workout_id=workout_ids[0],
    )

    proposed = payload["proposed_session"]
    assert proposed["counted"] is False
    assert proposed["exclusion_reason"] == "rest_workout"
    assert "rest_session_not_projected" in payload["evidence"]


@pytest.mark.asyncio
async def test_manual_untracked_completion_warns_without_metrics(
    migrated_db: SQLiteRepository,
) -> None:
    server, planning = _make_server(migrated_db)
    workout_ids = await _create_active_plan_with(
        planning,
        [
            {
                "scheduled_date": SCENARIO.isoformat(),
                "sport": "running",
                "workout_type": "easy",
                "distance_min_m": 6000,
                "distance_max_m": 6000,
            }
        ],
    )
    await migrated_db._db.execute(
        "UPDATE planned_workouts SET status = 'completed', "
        "completion_method = 'manual_untracked' WHERE id = ?",
        (workout_ids[0],),
    )
    await migrated_db._db.commit()

    payload = await _invoke(
        server,
        "assess_session_load_v2",
        scenario_date=SCENARIO.isoformat(),
        planned_workout_id=workout_ids[0],
    )

    proposed = payload["proposed_session"]
    assert proposed["counted"] is False
    assert proposed["exclusion_reason"] == ("manual_untracked_completion_without_recorded_metrics")
    assert "manual_untracked_completion_not_recorded" in payload["warnings"]
    assert proposed["distance_m"] == 6000.0
    assert payload["actual_plus_proposed"]["session_count"] == 0


@pytest.mark.asyncio
async def test_intensity_requirements_are_enforced(
    migrated_db: SQLiteRepository,
) -> None:
    server, _planning = _make_server(migrated_db)

    with pytest.raises(RuntimeError, match="intensity target requires min"):
        await _invoke(
            server,
            "assess_session_load_v2",
            activity_type="run",
            distance_m=5000.0,
            scenario_date=SCENARIO.isoformat(),
            intensity={"method": "rpe", "scale": "0-10"},
        )

    with pytest.raises(RuntimeError, match="numeric range"):
        await _invoke(
            server,
            "assess_session_load_v2",
            activity_type="run",
            distance_m=5000.0,
            scenario_date=SCENARIO.isoformat(),
            intensity={"method": "rpe", "scale": "rpe", "min": 5, "max": 6},
        )

    with pytest.raises(RuntimeError, match="zone intensity requires"):
        await _invoke(
            server,
            "assess_session_load_v2",
            activity_type="run",
            distance_m=5000.0,
            scenario_date=SCENARIO.isoformat(),
            intensity={"method": "pace_zone", "min": 2, "max": 3},
        )

    payload = await _invoke(
        server,
        "assess_session_load_v2",
        activity_type="run",
        distance_m=5000.0,
        scenario_date=SCENARIO.isoformat(),
        intensity={"method": "pace_zone", "unit": "zone", "min": 2, "max": 3},
    )
    assert payload["intensity"] == {
        "method": "pace_zone",
        "scale": None,
        "unit": "zone",
        "min": 2.0,
        "max": 3.0,
    }


@pytest.mark.asyncio
async def test_flexible_same_category_as_proposal_is_ambiguous(
    migrated_db: SQLiteRepository,
) -> None:
    server, planning = _make_server(migrated_db)
    await _create_active_plan_with(
        planning,
        [
            {
                "flexible": True,
                "sport": "running",
                "workout_type": "easy",
                "duration_min_s": 1800,
                "duration_max_s": 1800,
            }
        ],
    )

    payload = await _invoke(
        server,
        "assess_session_load_v2",
        activity_type="run",
        distance_m=5000.0,
        scenario_date=SCENARIO.isoformat(),
    )

    assert payload["remaining_planned"]["available"] is True
    assert payload["remaining_planned"]["session_count"] == 0
    assert payload["remaining_planned"]["workouts"] == []
    assert payload["ambiguities"] == [
        {
            "planned_workout_id": payload["ambiguities"][0]["planned_workout_id"],
            "scheduled_date": None,
            "category": "running",
            "flexible": True,
            "reason": "flexible_same_category_as_proposed",
            "resolution": "excluded_from_remaining_projection",
        }
    ]
    assert "ambiguous_projection_rows_excluded" in payload["warnings"]


@pytest.mark.asyncio
async def test_flexible_same_category_as_recorded_activity_is_ambiguous(
    migrated_db: SQLiteRepository,
) -> None:
    server, planning = _make_server(migrated_db)
    await _create_active_plan_with(
        planning,
        [
            {
                "flexible": True,
                "sport": "running",
                "workout_type": "easy",
                "duration_min_s": 1800,
                "duration_max_s": 1800,
            }
        ],
    )
    await _insert_activities(
        migrated_db,
        [
            (
                1,
                "intervals",
                "run-week",
                "Run",
                "2026-12-08T06:00:00+00:00",
                1800,
                5000.0,
                40.0,
                45.0,
            )
        ],
    )

    payload = await _invoke(
        server,
        "assess_session_load_v2",
        activity_type="Ride",
        distance_m=20000.0,
        scenario_date=SCENARIO.isoformat(),
    )

    assert payload["remaining_planned"]["available"] is True
    assert payload["remaining_planned"]["session_count"] == 0
    assert payload["ambiguities"] == [
        {
            "planned_workout_id": payload["ambiguities"][0]["planned_workout_id"],
            "scheduled_date": None,
            "category": "running",
            "flexible": True,
            "reason": "flexible_same_category_as_recorded_activity",
            "resolution": "excluded_from_remaining_projection",
        }
    ]
    assert payload["actual_week"]["by_category"]["running"]["distance_m"] == 5000.0
    assert payload["actual_plus_proposed"]["proposed_category_metrics"]["distance_m"] == 20000.0
    assert "ambiguous_projection_rows_excluded" in payload["warnings"]
