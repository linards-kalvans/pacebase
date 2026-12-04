"""MCP contracts for the explicit completed-plan correction workflow.

Drives the real FastMCP registration, audited plan revision path and SQLite
repository. A completed plan stays immutable for ordinary edits, but an
activity imported after completion can be linked, a mistaken link can be moved
to the correct workout, and historical workout status can be corrected through
one narrowly scoped, versioned and idempotent correction call.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio

from pacebase.adapters.mcp.server import create_server  # type: ignore[import-untyped]
from pacebase.adapters.sqlite.database import (  # type: ignore[import-untyped]
    open_database,
    run_migrations,
)
from pacebase.adapters.sqlite.repositories import SQLiteRepository  # type: ignore[import-untyped]
from pacebase.application.planning_service import PlanningService  # type: ignore[import-untyped]
from pacebase.application.query_service import QueryService  # type: ignore[import-untyped]

UTC = ZoneInfo("UTC")


class _NoGpxParser:
    def parse(self, raw_xml: str) -> object:
        raise AssertionError("GPX parsing is not used by correction tests")


@dataclass(frozen=True)
class _Harness:
    server: Any
    repository: SQLiteRepository


@pytest_asyncio.fixture
async def harness(db_path) -> AsyncIterator[_Harness]:
    async with open_database(db_path) as db:
        await run_migrations(db)
        repository = SQLiteRepository(db)
        planning = PlanningService(repository=repository, gpx_parser=_NoGpxParser(), tz=UTC)
        query = QueryService(repository=repository, tz=UTC)
        yield _Harness(server=create_server(query, planning), repository=repository)


async def _function_tool(server: Any, name: str) -> Any:
    for tool in await server._inner.list_tools():
        if tool.name == name:
            return tool
    raise AssertionError(f"Tool '{name}' not registered")


async def _invoke(server: Any, name: str, **kwargs: Any) -> dict[str, Any]:
    tool = await _function_tool(server, name)
    result = await tool.run(kwargs)
    assert result.structured_content is not None
    return result.structured_content


async def _expect_error(server: Any, name: str, **kwargs: Any) -> str:
    tool = await _function_tool(server, name)
    with pytest.raises(RuntimeError) as excinfo:
        await tool.run(kwargs)
    return str(excinfo.value)


def _week_payload() -> dict[str, object]:
    return {
        "week_start": "2026-12-07",
        "targets": [{"metric": "run_distance", "unit": "m", "min": 30000, "max": 35000}],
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
                "sport": "running",
                "workout_type": "long",
                "duration_min_s": 4200,
                "duration_max_s": 4800,
            },
        ],
    }


async def _completed_plan(
    harness: _Harness,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    created = await _invoke(
        harness.server,
        "create_training_plan_v2",
        title="Completed correction plan",
        weeks=[_week_payload()],
    )
    activated = await _invoke(
        harness.server,
        "activate_training_plan",
        plan_id=created["id"],
        expected_version=created["version"],
    )
    completed = await _invoke(
        harness.server,
        "complete_training_plan",
        plan_id=created["id"],
        expected_version=activated["version"],
    )
    return created, activated, completed


async def _insert_activity(
    repository: SQLiteRepository,
    *,
    activity_id: int,
    external_id: str,
    start_time: str,
) -> None:
    await repository._db.execute(
        "INSERT INTO activities (id, source, external_id, type, start_time, "
        "duration, distance) VALUES (?, 'intervals', ?, 'Run', ?, 2700, 10000.0)",
        (activity_id, external_id, start_time),
    )
    await repository._db.commit()


@pytest.mark.asyncio
async def test_correction_tool_is_registered_with_schemas(harness: _Harness) -> None:
    names = {tool.name for tool in await harness.server.list_tools()}
    assert {
        "correct_completed_plan_workout",
        "correct_archived_plan_workout",
    } <= names
    for name in ("correct_completed_plan_workout", "correct_archived_plan_workout"):
        tool = await _function_tool(harness.server, name)
        assert tool.parameters is not None
        assert tool.output_schema is not None


@pytest.mark.asyncio
async def test_late_import_after_completion_links_with_audit_and_keeps_snapshots(
    harness: _Harness,
) -> None:
    created, _activated, completed = await _completed_plan(harness)
    plan_id = created["id"]
    workout_id = created["weeks"][0]["workouts"][1]["id"]
    assert workout_id is not None

    revisions_before = await _invoke(
        harness.server, "list_plan_revisions", plan_id=plan_id, limit=10, offset=0
    )
    pre_correction_revision = completed["current_revision"]
    pre_snapshot = await _invoke(
        harness.server, "get_plan_revision", plan_id=plan_id, revision=pre_correction_revision
    )

    # The activity is imported only after the plan was completed.
    await _insert_activity(
        harness.repository,
        activity_id=1,
        external_id="late-run-1",
        start_time="2026-12-10T06:00:00+00:00",
    )

    corrected = await _invoke(
        harness.server,
        "correct_completed_plan_workout",
        plan_id=plan_id,
        expected_version=completed["version"],
        operations=[
            {
                "op": "link_workout_activity",
                "workout_id": workout_id,
                "activity_source": "intervals",
                "external_activity_id": "late-run-1",
                "link_method": "explicit",
                "status": "completed",
            }
        ],
        reason="late activity import reconciled",
        actor="coach",
        source="correction-test",
        idempotency_key="late-import-correction",
    )
    assert corrected["plan"]["status"] == "completed"
    assert corrected["plan"]["version"] == completed["version"] + 1
    assert corrected["plan"]["current_revision"] == pre_correction_revision + 1
    assert corrected["revision"]["reason"] == "late activity import reconciled"
    workout = corrected["plan"]["weeks"][0]["workouts"][1]
    assert workout["status"] == "completed"
    assert workout["activity_source"] == "intervals"
    assert workout["external_activity_id"] == "late-run-1"
    assert workout["completion_method"] == "linked_activity"
    assert corrected["diff"]["summary"]["workout"]["activity_link"] == 1

    # Replaying the same idempotency key returns the original revision.
    replay = await _invoke(
        harness.server,
        "correct_completed_plan_workout",
        plan_id=plan_id,
        expected_version=completed["version"],
        operations=[
            {
                "op": "link_workout_activity",
                "workout_id": workout_id,
                "activity_source": "intervals",
                "external_activity_id": "late-run-1",
                "link_method": "explicit",
                "status": "completed",
            }
        ],
        reason="late activity import reconciled",
        actor="coach",
        source="correction-test",
        idempotency_key="late-import-correction",
    )
    assert replay["idempotent_replay"] is True
    assert replay["revision"]["revision"] == corrected["revision"]["revision"]
    assert replay["plan"]["version"] == corrected["plan"]["version"]

    # Earlier snapshots are immutable and the revision list grew by one.
    revisions_after = await _invoke(
        harness.server, "list_plan_revisions", plan_id=plan_id, limit=10, offset=0
    )
    assert len(revisions_after["revisions"]) == len(revisions_before["revisions"]) + 1
    post_snapshot = await _invoke(
        harness.server, "get_plan_revision", plan_id=plan_id, revision=pre_correction_revision
    )
    assert post_snapshot == pre_snapshot


@pytest.mark.asyncio
async def test_mistaken_link_is_freed_and_moved_to_correct_workout(harness: _Harness) -> None:
    created = await _invoke(
        harness.server,
        "create_training_plan_v2",
        title="Mistaken link plan",
        weeks=[_week_payload()],
    )
    plan_id = created["id"]
    # The correct workout sits before the mistaken one in structural order, so
    # the correction must not transiently double-assign the activity.
    correct_workout_id = created["weeks"][0]["workouts"][0]["id"]
    wrong_workout_id = created["weeks"][0]["workouts"][1]["id"]
    assert wrong_workout_id is not None and correct_workout_id is not None

    await _insert_activity(
        harness.repository,
        activity_id=2,
        external_id="run-2",
        start_time="2026-12-10T06:00:00+00:00",
    )
    activated = await _invoke(
        harness.server,
        "activate_training_plan",
        plan_id=plan_id,
        expected_version=created["version"],
    )
    linked = await _invoke(
        harness.server,
        "revise_training_plan",
        plan_id=plan_id,
        expected_version=activated["version"],
        changes={
            "operations": [
                {
                    "op": "link_workout_activity",
                    "workout_id": wrong_workout_id,
                    "activity_source": "intervals",
                    "external_activity_id": "run-2",
                    "link_method": "explicit",
                    "status": "completed",
                }
            ]
        },
        reason="mistaken link",
    )
    assert linked["plan"]["weeks"][0]["workouts"][1]["external_activity_id"] == "run-2"

    completed = await _invoke(
        harness.server,
        "complete_training_plan",
        plan_id=plan_id,
        expected_version=linked["plan"]["version"],
    )
    assert completed["status"] == "completed"

    corrected = await _invoke(
        harness.server,
        "correct_completed_plan_workout",
        plan_id=plan_id,
        expected_version=completed["version"],
        operations=[
            {"op": "unlink_workout_activity", "workout_id": wrong_workout_id},
            {
                "op": "link_workout_activity",
                "workout_id": correct_workout_id,
                "activity_source": "intervals",
                "external_activity_id": "run-2",
                "link_method": "manual",
                "status": "completed",
            },
        ],
        reason="mistaken link moved to correct workout",
        idempotency_key="mistaken-link-correction",
    )
    assert corrected["plan"]["version"] == completed["version"] + 1
    workouts = corrected["plan"]["weeks"][0]["workouts"]
    assert workouts[0]["status"] == "completed"
    assert workouts[0]["external_activity_id"] == "run-2"
    assert workouts[1]["status"] == "planned"
    assert workouts[1]["external_activity_id"] is None
    summary = corrected["diff"]["summary"]["workout"]
    assert summary["activity_unlink"] == 1
    assert summary["activity_link"] == 1

    owner = await harness.repository.find_workout_for_activity("intervals", "run-2")
    assert owner is not None
    assert owner.id == correct_workout_id


@pytest.mark.asyncio
async def test_stale_version_and_conflicting_idempotency_never_mutate(harness: _Harness) -> None:
    _created, _activated, completed = await _completed_plan(harness)
    plan_id = _created["id"]
    workout_id = _created["weeks"][0]["workouts"][1]["id"]
    assert workout_id is not None
    await _insert_activity(
        harness.repository,
        activity_id=3,
        external_id="late-run-3",
        start_time="2026-12-10T06:00:00+00:00",
    )

    before = await _invoke(harness.server, "get_training_plan_v2", plan_id=plan_id)
    revisions_before = await _invoke(
        harness.server, "list_plan_revisions", plan_id=plan_id, limit=10, offset=0
    )
    stale_message = await _expect_error(
        harness.server,
        "correct_completed_plan_workout",
        plan_id=plan_id,
        expected_version=completed["version"] - 1,
        operations=[
            {
                "op": "link_workout_activity",
                "workout_id": workout_id,
                "activity_source": "intervals",
                "external_activity_id": "late-run-3",
            }
        ],
        reason="stale correction",
    )
    assert "stale" in stale_message
    after = await _invoke(harness.server, "get_training_plan_v2", plan_id=plan_id)
    revisions_after = await _invoke(
        harness.server, "list_plan_revisions", plan_id=plan_id, limit=10, offset=0
    )
    assert after["version"] == before["version"]
    assert revisions_after["revisions"] == revisions_before["revisions"]

    applied = await _invoke(
        harness.server,
        "correct_completed_plan_workout",
        plan_id=plan_id,
        expected_version=completed["version"],
        operations=[
            {
                "op": "link_workout_activity",
                "workout_id": workout_id,
                "activity_source": "intervals",
                "external_activity_id": "late-run-3",
            }
        ],
        reason="late link",
        idempotency_key="correction-key",
    )
    conflict_message = await _expect_error(
        harness.server,
        "correct_completed_plan_workout",
        plan_id=plan_id,
        expected_version=applied["plan"]["version"],
        operations=[{"op": "unlink_workout_activity", "workout_id": workout_id}],
        reason="different payload",
        idempotency_key="correction-key",
    )
    assert "different payload" in conflict_message
    unchanged = await _invoke(harness.server, "get_training_plan_v2", plan_id=plan_id)
    assert unchanged["version"] == applied["plan"]["version"]


@pytest.mark.asyncio
async def test_structural_and_out_of_scope_changes_remain_rejected(harness: _Harness) -> None:
    created, _activated, completed = await _completed_plan(harness)
    plan_id = created["id"]
    workout_id = created["weeks"][0]["workouts"][1]["id"]
    assert workout_id is not None

    for operation in (
        {"op": "replace_structure", "blocks": [], "weeks": []},
        {"op": "update_plan", "title": "Renamed after completion"},
        {"op": "reschedule_workout", "workout_id": workout_id, "scheduled_date": "2026-12-11"},
        {
            "op": "correct_completed_workout",
            "workout_id": workout_id,
            "patch": {"duration_min_s": 2500},
        },
    ):
        message = await _expect_error(
            harness.server,
            "correct_completed_plan_workout",
            plan_id=plan_id,
            expected_version=completed["version"],
            operations=[operation],
            reason="out of scope correction",
        )
        assert "not permitted in a completed-plan correction" in message

    ordinary_message = await _expect_error(
        harness.server,
        "revise_training_plan",
        plan_id=plan_id,
        expected_version=completed["version"],
        changes={"description": "post-completion edit"},
        reason="ordinary edit after completion",
    )
    assert "cannot be revised" in ordinary_message

    after = await _invoke(harness.server, "get_training_plan_v2", plan_id=plan_id)
    assert after["version"] == completed["version"]
    assert after["status"] == "completed"


@pytest.mark.asyncio
async def test_historical_workout_status_correction_stays_audited(harness: _Harness) -> None:
    created = await _invoke(
        harness.server,
        "create_training_plan_v2",
        title="Status correction plan",
        weeks=[_week_payload()],
    )
    plan_id = created["id"]
    workout_id = created["weeks"][0]["workouts"][0]["id"]
    assert workout_id is not None
    activated = await _invoke(
        harness.server,
        "activate_training_plan",
        plan_id=plan_id,
        expected_version=created["version"],
    )
    completed_workout = await _invoke(
        harness.server,
        "revise_training_plan",
        plan_id=plan_id,
        expected_version=activated["version"],
        changes={
            "operations": [
                {
                    "op": "update_workout_status",
                    "workout_id": workout_id,
                    "status": "completed",
                    "untracked": True,
                }
            ]
        },
        reason="manual completion before plan completion",
    )
    completed_plan = await _invoke(
        harness.server,
        "complete_training_plan",
        plan_id=plan_id,
        expected_version=completed_workout["plan"]["version"],
    )

    corrected = await _invoke(
        harness.server,
        "correct_completed_plan_workout",
        plan_id=plan_id,
        expected_version=completed_plan["version"],
        operations=[{"op": "update_workout_status", "workout_id": workout_id, "status": "skipped"}],
        reason="athlete confirmed the session never happened",
        actor="coach",
    )
    workout = corrected["plan"]["weeks"][0]["workouts"][0]
    assert workout["status"] == "skipped"
    assert workout["completion_method"] is None
    assert corrected["plan"]["status"] == "completed"
    assert corrected["plan"]["version"] == completed_plan["version"] + 1
    assert corrected["revision"]["reason"] == "athlete confirmed the session never happened"
    assert corrected["diff"]["summary"]["workout"]["status_change"] == 1
    status_change = [
        change
        for change in corrected["diff"]["changes"]
        if change["entity"] == "workout" and "status" in change.get("fields", [])
    ]
    assert len(status_change) == 1
    assert status_change[0]["before"]["status"] == "completed"
    assert status_change[0]["after"]["status"] == "skipped"


@pytest.mark.asyncio
async def test_correction_requires_completed_and_never_accepts_archived(
    harness: _Harness,
) -> None:
    draft = await _invoke(
        harness.server,
        "create_training_plan_v2",
        title="Draft correction plan",
        weeks=[_week_payload()],
    )
    workout_id = draft["weeks"][0]["workouts"][0]["id"]
    assert workout_id is not None
    draft_message = await _expect_error(
        harness.server,
        "correct_completed_plan_workout",
        plan_id=draft["id"],
        expected_version=draft["version"],
        operations=[{"op": "update_workout_status", "workout_id": workout_id, "status": "skipped"}],
        reason="draft correction",
    )
    assert "requires a completed plan" in draft_message

    activated = await _invoke(
        harness.server,
        "activate_training_plan",
        plan_id=draft["id"],
        expected_version=draft["version"],
    )
    archived = await _invoke(
        harness.server,
        "archive_training_plan",
        plan_id=draft["id"],
        expected_version=activated["version"],
    )
    archived_message = await _expect_error(
        harness.server,
        "correct_completed_plan_workout",
        plan_id=draft["id"],
        expected_version=archived["version"],
        operations=[{"op": "update_workout_status", "workout_id": workout_id, "status": "skipped"}],
        reason="archived correction",
    )
    assert "requires a completed plan" in archived_message
    after = await _invoke(harness.server, "get_training_plan_v2", plan_id=draft["id"])
    assert after["status"] == "archived"
    assert after["version"] == archived["version"]


async def _completed_linked_plan(
    harness: _Harness,
    *,
    title: str,
    activity_id: int,
    external_id: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Create, link an activity, and complete a plan; return plan + workout id."""
    created = await _invoke(
        harness.server,
        "create_training_plan_v2",
        title=title,
        weeks=[_week_payload()],
    )
    await _insert_activity(
        harness.repository,
        activity_id=activity_id,
        external_id=external_id,
        start_time="2026-12-10T06:00:00+00:00",
    )
    workout_id = created["weeks"][0]["workouts"][0]["id"]
    assert workout_id is not None
    activated = await _invoke(
        harness.server,
        "activate_training_plan",
        plan_id=created["id"],
        expected_version=created["version"],
    )
    await _invoke(
        harness.server,
        "revise_training_plan",
        plan_id=created["id"],
        expected_version=activated["version"],
        changes={
            "operations": [
                {
                    "op": "link_workout_activity",
                    "workout_id": workout_id,
                    "activity_source": "intervals",
                    "external_activity_id": external_id,
                    "link_method": "explicit",
                    "status": "completed",
                }
            ]
        },
        reason="initial link",
    )
    current = await _invoke(harness.server, "get_training_plan_v2", plan_id=created["id"])
    completed = await _invoke(
        harness.server,
        "complete_training_plan",
        plan_id=created["id"],
        expected_version=current["version"],
    )
    return created, completed


def _link_operation(workout_id: int, external_id: str) -> dict[str, object]:
    return {
        "op": "link_workout_activity",
        "workout_id": workout_id,
        "activity_source": "intervals",
        "external_activity_id": external_id,
        "link_method": "explicit",
        "status": "completed",
    }


@pytest.mark.asyncio
async def test_idempotent_replay_survives_archiving(harness: _Harness) -> None:
    created, _activated, completed = await _completed_plan(harness)
    plan_id = created["id"]
    workout_id = created["weeks"][0]["workouts"][1]["id"]
    assert workout_id is not None

    correction = await _invoke(
        harness.server,
        "correct_completed_plan_workout",
        plan_id=plan_id,
        expected_version=completed["version"],
        operations=[
            {
                "op": "update_workout_status",
                "workout_id": workout_id,
                "status": "skipped",
            }
        ],
        reason="historical status correction",
        idempotency_key="replay-after-archive",
    )
    archived = await _invoke(
        harness.server,
        "archive_training_plan",
        plan_id=plan_id,
        expected_version=correction["plan"]["version"],
    )
    assert archived["status"] == "archived"
    revisions_before = await _invoke(
        harness.server, "list_plan_revisions", plan_id=plan_id, limit=10, offset=0
    )

    replay = await _invoke(
        harness.server,
        "correct_completed_plan_workout",
        plan_id=plan_id,
        expected_version=completed["version"],
        operations=[
            {
                "op": "update_workout_status",
                "workout_id": workout_id,
                "status": "skipped",
            }
        ],
        reason="historical status correction",
        idempotency_key="replay-after-archive",
    )
    assert replay["idempotent_replay"] is True
    assert replay["revision"]["revision"] == correction["revision"]["revision"]
    assert replay["plan"]["status"] == "completed"
    assert replay["plan"]["version"] == correction["plan"]["version"]
    revisions_after = await _invoke(
        harness.server, "list_plan_revisions", plan_id=plan_id, limit=10, offset=0
    )
    assert revisions_after["revisions"] == revisions_before["revisions"]
    stored = await _invoke(harness.server, "get_training_plan_v2", plan_id=plan_id)
    assert stored["status"] == "archived"
    assert stored["version"] == archived["version"]


@pytest.mark.asyncio
async def test_cross_plan_link_is_blocked_until_mistaken_link_is_freed(
    harness: _Harness,
) -> None:
    first, first_completed = await _completed_linked_plan(
        harness,
        title="First linked plan",
        activity_id=11,
        external_id="run-11",
    )
    second = await _invoke(
        harness.server,
        "create_training_plan_v2",
        title="Second plan",
        weeks=[_week_payload()],
    )
    second_workout = second["weeks"][0]["workouts"][0]["id"]
    assert second_workout is not None
    second_active = await _invoke(
        harness.server,
        "activate_training_plan",
        plan_id=second["id"],
        expected_version=second["version"],
    )
    second_completed = await _invoke(
        harness.server,
        "complete_training_plan",
        plan_id=second["id"],
        expected_version=second_active["version"],
    )

    blocked = await _expect_error(
        harness.server,
        "correct_completed_plan_workout",
        plan_id=second["id"],
        expected_version=second_completed["version"],
        operations=[_link_operation(second_workout, "run-11")],
        reason="link activity held by another plan",
    )
    assert "already linked to workout id=" in blocked
    unchanged = await _invoke(harness.server, "get_training_plan_v2", plan_id=second["id"])
    assert unchanged["version"] == second_completed["version"]

    first_workout = first["weeks"][0]["workouts"][0]["id"]
    assert first_workout is not None
    freed = await _invoke(
        harness.server,
        "correct_completed_plan_workout",
        plan_id=first["id"],
        expected_version=first_completed["version"],
        operations=[{"op": "unlink_workout_activity", "workout_id": first_workout}],
        reason="free activity for correct plan",
    )
    assert freed["plan"]["weeks"][0]["workouts"][0]["external_activity_id"] is None

    linked = await _invoke(
        harness.server,
        "correct_completed_plan_workout",
        plan_id=second["id"],
        expected_version=second_completed["version"],
        operations=[_link_operation(second_workout, "run-11")],
        reason="correct plan now owns activity",
    )
    assert linked["plan"]["weeks"][0]["workouts"][0]["external_activity_id"] == "run-11"
    owner = await harness.repository.find_workout_for_activity("intervals", "run-11")
    assert owner is not None and owner.id == second_workout


@pytest.mark.asyncio
async def test_archived_plan_allows_only_audited_unlink(harness: _Harness) -> None:
    first, first_completed = await _completed_linked_plan(
        harness,
        title="Archived linked plan",
        activity_id=12,
        external_id="run-12",
    )
    first_workout = first["weeks"][0]["workouts"][0]["id"]
    assert first_workout is not None
    archived = await _invoke(
        harness.server,
        "archive_training_plan",
        plan_id=first["id"],
        expected_version=first_completed["version"],
    )
    assert archived["status"] == "archived"

    second = await _invoke(
        harness.server,
        "create_training_plan_v2",
        title="Plan waiting for activity",
        weeks=[_week_payload()],
    )
    second_workout = second["weeks"][0]["workouts"][0]["id"]
    assert second_workout is not None
    second_active = await _invoke(
        harness.server,
        "activate_training_plan",
        plan_id=second["id"],
        expected_version=second["version"],
    )
    second_completed = await _invoke(
        harness.server,
        "complete_training_plan",
        plan_id=second["id"],
        expected_version=second_active["version"],
    )

    blocked = await _expect_error(
        harness.server,
        "correct_completed_plan_workout",
        plan_id=second["id"],
        expected_version=second_completed["version"],
        operations=[_link_operation(second_workout, "run-12")],
        reason="activity still held by archived plan",
    )
    assert "already linked to workout id=" in blocked

    # The archived plan cannot perform a completed-plan status correction.
    status_blocked = await _expect_error(
        harness.server,
        "correct_completed_plan_workout",
        plan_id=first["id"],
        expected_version=archived["version"],
        operations=[
            {"op": "update_workout_status", "workout_id": first_workout, "status": "skipped"}
        ],
        reason="status edit on archived plan",
    )
    assert "requires a completed plan" in status_blocked

    # The archived-plan tool only accepts an unlink, which frees the identity.
    freed = await _invoke(
        harness.server,
        "correct_archived_plan_workout",
        plan_id=first["id"],
        workout_id=first_workout,
        expected_version=archived["version"],
        reason="free mistaken archived link",
        idempotency_key="archived-unlink",
    )
    assert freed["plan"]["status"] == "archived"
    assert freed["plan"]["version"] == archived["version"] + 1
    freed_workout = freed["plan"]["weeks"][0]["workouts"][0]
    assert freed_workout["external_activity_id"] is None
    assert freed_workout["status"] == "planned"
    assert freed["diff"]["summary"]["workout"]["activity_unlink"] == 1

    replay = await _invoke(
        harness.server,
        "correct_archived_plan_workout",
        plan_id=first["id"],
        workout_id=first_workout,
        expected_version=archived["version"],
        reason="free mistaken archived link",
        idempotency_key="archived-unlink",
    )
    assert replay["idempotent_replay"] is True
    assert replay["revision"]["revision"] == freed["revision"]["revision"]

    wrong_status = await _expect_error(
        harness.server,
        "correct_archived_plan_workout",
        plan_id=second["id"],
        workout_id=second_workout,
        expected_version=second_completed["version"],
        reason="completed plan is not archived",
    )
    assert "requires an archived plan" in wrong_status

    linked = await _invoke(
        harness.server,
        "correct_completed_plan_workout",
        plan_id=second["id"],
        expected_version=second_completed["version"],
        operations=[_link_operation(second_workout, "run-12")],
        reason="archived link freed",
    )
    assert linked["plan"]["weeks"][0]["workouts"][0]["external_activity_id"] == "run-12"
    owner = await harness.repository.find_workout_for_activity("intervals", "run-12")
    assert owner is not None and owner.id == second_workout


@pytest.mark.asyncio
async def test_existing_link_cannot_be_overwritten_without_unlink(harness: _Harness) -> None:
    created, completed = await _completed_linked_plan(
        harness,
        title="Overwrite guard plan",
        activity_id=13,
        external_id="run-13",
    )
    plan_id = created["id"]
    workout_id = created["weeks"][0]["workouts"][0]["id"]
    assert workout_id is not None
    await _insert_activity(
        harness.repository,
        activity_id=14,
        external_id="run-14",
        start_time="2026-12-10T06:00:00+00:00",
    )
    revisions_before = await _invoke(
        harness.server, "list_plan_revisions", plan_id=plan_id, limit=10, offset=0
    )

    message = await _expect_error(
        harness.server,
        "correct_completed_plan_workout",
        plan_id=plan_id,
        expected_version=completed["version"],
        operations=[_link_operation(workout_id, "run-14")],
        reason="silent overwrite attempt",
    )
    assert "unlink it first" in message
    unchanged = await _invoke(harness.server, "get_training_plan_v2", plan_id=plan_id)
    assert unchanged["version"] == completed["version"]
    assert unchanged["weeks"][0]["workouts"][0]["external_activity_id"] == "run-13"
    revisions_after = await _invoke(
        harness.server, "list_plan_revisions", plan_id=plan_id, limit=10, offset=0
    )
    assert revisions_after["revisions"] == revisions_before["revisions"]

    corrected = await _invoke(
        harness.server,
        "correct_completed_plan_workout",
        plan_id=plan_id,
        expected_version=completed["version"],
        operations=[
            {"op": "unlink_workout_activity", "workout_id": workout_id},
            _link_operation(workout_id, "run-14"),
        ],
        reason="explicit unlink then relink",
    )
    assert corrected["plan"]["weeks"][0]["workouts"][0]["external_activity_id"] == "run-14"


@pytest.mark.asyncio
async def test_link_correction_requires_existing_activity(harness: _Harness) -> None:
    created, _activated, completed = await _completed_plan(harness)
    plan_id = created["id"]
    workout_id = created["weeks"][0]["workouts"][1]["id"]
    assert workout_id is not None
    revisions_before = await _invoke(
        harness.server, "list_plan_revisions", plan_id=plan_id, limit=10, offset=0
    )

    message = await _expect_error(
        harness.server,
        "correct_completed_plan_workout",
        plan_id=plan_id,
        expected_version=completed["version"],
        operations=[_link_operation(workout_id, "missing-run")],
        reason="missing activity correction",
    )
    assert "not found; cannot link" in message
    after = await _invoke(harness.server, "get_training_plan_v2", plan_id=plan_id)
    revisions_after = await _invoke(
        harness.server, "list_plan_revisions", plan_id=plan_id, limit=10, offset=0
    )
    assert after["version"] == completed["version"]
    assert revisions_after["revisions"] == revisions_before["revisions"]
