"""Offline FastMCP contracts for deterministic matching and explicit links."""

from __future__ import annotations

from datetime import UTC, date, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from pacebase.adapters.mcp.server import create_server  # type: ignore[import-untyped]
from pacebase.adapters.sqlite.repositories import SQLiteRepository  # type: ignore[import-untyped]
from pacebase.application import (  # type: ignore[import-untyped]
    workout_matching_service as matching_module,
)
from pacebase.application.activity_feedback_service import (  # type: ignore[import-untyped]
    ActivityFeedbackService,
)
from pacebase.application.planning_service import PlanningService  # type: ignore[import-untyped]
from pacebase.application.query_service import QueryService  # type: ignore[import-untyped]
from pacebase.application.workout_matching_service import (  # type: ignore[import-untyped]
    WorkoutMatchingService,
)

UTC_ZONE = ZoneInfo("UTC")


class _NoGpxParser:
    def parse(self, raw_xml: str) -> object:
        raise AssertionError("GPX parsing is not used by matching tests")


def _make_server(repository: SQLiteRepository) -> tuple[Any, PlanningService]:
    query_service = QueryService(repository=repository, tz=UTC)
    planning = PlanningService(
        repository=repository,
        gpx_parser=_NoGpxParser(),
        tz=UTC_ZONE,
    )
    feedback = ActivityFeedbackService(repository=repository)
    matching = WorkoutMatchingService(
        repository=repository,
        planning_service=planning,
        tz=UTC_ZONE,
    )
    return create_server(query_service, planning, feedback, matching), planning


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


async def _seed(planning: PlanningService, repository: SQLiteRepository) -> Any:
    plan = await planning.create_training_plan_v2(
        title="MCP link plan",
        weeks=[
            {
                "week_start": "2026-12-07",
                "workouts": [
                    {
                        "scheduled_date": "2026-12-08",
                        "sport": "running",
                        "workout_type": "easy",
                        "duration_min_s": 2400,
                        "duration_max_s": 3000,
                    },
                    {
                        "scheduled_date": "2026-12-10",
                        "sport": "strength",
                        "workout_type": "strength",
                    },
                ],
            }
        ],
    )
    await repository._db.execute(
        "INSERT INTO activities (id, source, external_id, type, start_time, "
        "duration, distance) VALUES "
        "(1, 'intervals', 'run-1', 'Run', '2026-12-08T06:00:00+00:00', "
        "2700, 10000.0)"
    )
    await repository._db.commit()
    return plan


@pytest.mark.asyncio
async def test_matching_tools_are_registered(migrated_db: SQLiteRepository) -> None:
    server, _ = _make_server(migrated_db)
    names = {tool.name for tool in await server.list_tools()}
    assert {
        "find_workout_activity_matches",
        "link_workout_activity",
        "unlink_workout_activity",
        "update_workout_status",
    } <= names


@pytest.mark.asyncio
async def test_find_match_link_unlink_roundtrip_over_mcp(
    migrated_db: SQLiteRepository,
) -> None:
    server, planning = _make_server(migrated_db)
    plan = await _seed(planning, migrated_db)
    workout_id = plan.weeks[0].workouts[0].id
    assert workout_id is not None

    found = await _invoke(
        server,
        "find_workout_activity_matches",
        start="2026-12-07",
        end="2026-12-13",
        limit=10,
    )
    assert found["schema_version"] == "1.0"
    assert found["truncated"] is False
    assert found["workout_input_truncated"] is False
    candidate = found["candidates"][0]
    assert candidate["workout"]["id"] == workout_id
    assert candidate["activity"]["external_activity_id"] == "run-1"
    assert candidate["evidence"]["same_local_day"] is True
    assert candidate["evidence"]["category_match"] is True
    assert candidate["evidence"]["available_for_link"] is True
    assert "probability" not in str(found).lower()
    assert "score" not in str(found).lower()

    linked = await _invoke(
        server,
        "link_workout_activity",
        workout_id=workout_id,
        activity_source="intervals",
        external_activity_id="run-1",
        expected_version=0,
        reason="confirmed by athlete",
    )
    assert linked["schema_version"] == "1.0"
    assert linked["plan_version"] == 1
    assert linked["workout"]["status"] == "completed"
    assert linked["workout"]["activity_source"] == "intervals"
    assert linked["workout"]["external_activity_id"] == "run-1"
    assert linked["workout"]["completion_method"] == "linked_activity"
    assert linked["revision"]["revision"] == 2
    assert linked["diff"]["summary"]["workout"]["activity_link"] == 1

    unlinked = await _invoke(
        server,
        "unlink_workout_activity",
        workout_id=workout_id,
        expected_version=1,
        reason="wrong activity",
    )
    assert unlinked["workout"]["status"] == "planned"
    assert unlinked["workout"]["external_activity_id"] is None
    assert unlinked["revision"]["revision"] == 3


@pytest.mark.asyncio
async def test_completed_plan_keeps_read_matching_but_blocks_late_mutations(
    migrated_db: SQLiteRepository,
) -> None:
    server, planning = _make_server(migrated_db)
    plan = await _seed(planning, migrated_db)
    workout_id = plan.weeks[0].workouts[0].id
    assert workout_id is not None

    activated = await _invoke(
        server,
        "activate_training_plan",
        plan_id=plan.id,
        expected_version=plan.version,
    )
    completed_workout = await _invoke(
        server,
        "update_workout_status",
        workout_id=workout_id,
        status="completed",
        expected_version=activated["version"],
        untracked=True,
        reason="manual completion before plan completion",
    )
    assert completed_workout["workout"]["status"] == "completed"

    completed_plan = await _invoke(
        server,
        "complete_training_plan",
        plan_id=plan.id,
        expected_version=completed_workout["plan_version"],
    )
    assert completed_plan["status"] == "completed"

    found = await _invoke(
        server,
        "find_workout_activity_matches",
        start="2026-12-07",
        end="2026-12-13",
        limit=10,
    )
    assert found["candidates"][0]["workout"]["id"] == workout_id

    link_tool = await _tool(server, "link_workout_activity")
    with pytest.raises(RuntimeError, match="completed or archived plans cannot be revised"):
        await link_tool.run(
            {
                "workout_id": workout_id,
                "activity_source": "intervals",
                "external_activity_id": "run-1",
                "expected_version": completed_plan["version"],
                "reason": "late link after completion",
            }
        )

    correction_tool = await _tool(server, "revise_training_plan")
    with pytest.raises(RuntimeError, match="completed or archived plans cannot be revised"):
        await correction_tool.run(
            {
                "plan_id": plan.id,
                "expected_version": completed_plan["version"],
                "changes": {
                    "operations": [
                        {
                            "op": "correct_completed_workout",
                            "workout_id": workout_id,
                            "patch": {"duration_min_s": 2500},
                        }
                    ]
                },
                "reason": "late correction after completion",
            }
        )

    stored = await migrated_db.get_planned_workout(workout_id)
    assert stored is not None
    assert stored.status == "completed"
    assert stored.activity_source is None
    plan_after = await planning.get_training_plan_v2(plan.id)
    assert plan_after.status == "completed"
    assert plan_after.version == completed_plan["version"]


@pytest.mark.asyncio
async def test_manual_untracked_completion_over_mcp(
    migrated_db: SQLiteRepository,
) -> None:
    server, planning = _make_server(migrated_db)
    plan = await _seed(planning, migrated_db)
    running_id = plan.weeks[0].workouts[0].id
    strength_id = plan.weeks[0].workouts[1].id
    assert running_id is not None and strength_id is not None

    completed = await _invoke(
        server,
        "update_workout_status",
        workout_id=strength_id,
        status="completed",
        expected_version=0,
        untracked=True,
        reason="gym, no watch",
    )
    assert completed["workout"]["status"] == "completed"
    assert completed["workout"]["completion_method"] == "manual_untracked"
    assert completed["workout"]["external_activity_id"] is None

    tool = await _tool(server, "update_workout_status")
    with pytest.raises(RuntimeError, match="requires untracked=True"):
        await tool.run(
            {
                "workout_id": running_id,
                "status": "completed",
                "expected_version": 1,
            }
        )


async def _seed_workouts_past_input_cap(repository: SQLiteRepository) -> int:
    """Seed a capped page plus one later workout and a matching activity."""
    count = matching_module._MAX_WORKOUTS
    db = repository._db
    await db.execute(
        "INSERT INTO plans (id, title, description, created_at, updated_at) "
        "VALUES (90, 'MCP cap plan', NULL, '2026-01-01T00:00:00+00:00', "
        "'2026-01-01T00:00:00+00:00')"
    )
    scheduled_dates = [
        date(2026, 1, 1) + timedelta(days=(index - 1) % 334) for index in range(1, count + 1)
    ]
    omitted_date = date(2026, 12, 31)
    all_dates = sorted({*scheduled_dates, omitted_date})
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
    omitted_id = count + 1
    rows.append(
        (
            omitted_id,
            week_ids[omitted_date],
            omitted_date.isoformat(),
            "running",
            "easy",
            0,
            "planned",
            omitted_id,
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
    await db.execute(
        "INSERT INTO activities (id, source, external_id, type, start_time, "
        "duration, distance) VALUES "
        "(1, 'intervals', 'omitted-run', 'Run', '2026-12-31T06:00:00+00:00', "
        "2700, 10000.0)"
    )
    await db.commit()
    return omitted_id


@pytest.mark.asyncio
async def test_workout_input_truncation_is_reported_over_mcp(
    migrated_db: SQLiteRepository,
) -> None:
    server, _ = _make_server(migrated_db)
    omitted_id = await _seed_workouts_past_input_cap(migrated_db)

    found = await _invoke(
        server,
        "find_workout_activity_matches",
        start="2026-01-01",
        end="2026-12-31",
        limit=10,
    )

    # The candidate and activity flags stay independent of the input cap.
    assert found["schema_version"] == "1.0"
    assert found["truncated"] is False
    assert found["activity_truncated"] is False
    assert found["workout_input_truncated"] is True
    assert "workout_input_truncated" in found["warnings"]
    assert all(candidate["workout"]["id"] != omitted_id for candidate in found["candidates"])
    assert found["candidates"] == []
