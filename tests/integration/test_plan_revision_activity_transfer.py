"""Ordinary revisions that transfer one recorded activity between workouts.

F7 follow-up review (2026-12-04): shared revision validation accepts an
activity link being reassigned from one workout to another, but ordinary
persistence rewrites workouts in structural order without clearing the old
owner first. Moving an activity from a structurally later workout to an
earlier one therefore passes validation and then violates the partial unique
activity-link index during application.

These tests drive the real FastMCP registration, ``PlanningService`` revision
path and SQLite repository against an isolated temporary database. They pin
both transfer directions, stale-version and external-owner rejection, audit
snapshot immutability, and transactional rollback on a persistence conflict.
Completed-plan correction behaviour stays covered in
``test_mcp_completed_plan_correction_contract.py``.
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
        raise AssertionError("GPX parsing is not used by transfer tests")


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


async def _insert_activity(
    repository: SQLiteRepository,
    *,
    activity_id: int,
    external_id: str,
) -> None:
    await repository._db.execute(
        "INSERT INTO activities (id, source, external_id, type, start_time, "
        "duration, distance) VALUES (?, 'intervals', ?, 'Run', ?, 2700, 10000.0)",
        (activity_id, external_id, "2026-12-10T06:00:00+00:00"),
    )
    await repository._db.commit()


async def _active_plan(harness: _Harness, *, title: str) -> dict[str, Any]:
    created = await _invoke(
        harness.server,
        "create_training_plan_v2",
        title=title,
        weeks=[_week_payload()],
    )
    return await _invoke(
        harness.server,
        "activate_training_plan",
        plan_id=created["id"],
        expected_version=created["version"],
    )


async def _link(
    harness: _Harness,
    *,
    plan_id: int,
    expected_version: int,
    workout_id: int,
    external_id: str,
    reason: str,
) -> dict[str, Any]:
    return await _invoke(
        harness.server,
        "revise_training_plan",
        plan_id=plan_id,
        expected_version=expected_version,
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
        reason=reason,
    )


def _transfer_changes(
    *,
    source_workout_id: int,
    target_workout_id: int,
    external_id: str,
) -> dict[str, object]:
    """Unlink the old owner and link the target in one ordinary revision."""
    return {
        "operations": [
            {"op": "unlink_workout_activity", "workout_id": source_workout_id},
            {
                "op": "link_workout_activity",
                "workout_id": target_workout_id,
                "activity_source": "intervals",
                "external_activity_id": external_id,
                "link_method": "explicit",
                "status": "completed",
            },
        ]
    }


def _workout(plan: dict[str, Any], index: int) -> dict[str, Any]:
    return plan["weeks"][0]["workouts"][index]


_WORKOUT_INPUT_KEYS = frozenset(
    {
        "id",
        "scheduled_date",
        "sport",
        "workout_type",
        "purpose",
        "description",
        "priority",
        "flexible",
        "status",
        "activity_source",
        "external_activity_id",
        "link_method",
        "linked_at",
        "completion_method",
        "distance_min_m",
        "distance_max_m",
        "duration_min_s",
        "duration_max_s",
        "ascent_min_m",
        "ascent_max_m",
        "intensity",
    }
)


def _workout_input(workout: dict[str, Any]) -> dict[str, Any]:
    return {key: workout[key] for key in _WORKOUT_INPUT_KEYS if key in workout}


def _structure_weeks(plan: dict[str, Any]) -> list[dict[str, Any]]:
    """Rebuild a ``replace_structure`` payload from a serialized plan.

    MCP workout rows carry read-only extras (``week_id``, timestamps), so the
    payload keeps only keys accepted by the revision input surface.
    """
    return [
        {
            "id": week["id"],
            "week_start": week["week_start"],
            "block_id": week.get("block_id"),
            "purpose": week.get("purpose"),
            "outline": week.get("outline"),
            "recovery_week": week.get("recovery_week"),
            "targets": week.get("targets", []),
            "workouts": [_workout_input(workout) for workout in week["workouts"]],
        }
        for week in plan["weeks"]
    ]


@pytest.mark.asyncio
async def test_ordinary_revision_moves_activity_from_later_to_earlier_workout(
    harness: _Harness,
) -> None:
    """Validation accepts the transfer; applying the identical revision must agree."""
    created = await _active_plan(harness, title="Later-to-earlier transfer")
    plan_id = created["id"]
    earlier_id = _workout(created, 0)["id"]
    later_id = _workout(created, 1)["id"]
    assert earlier_id is not None and later_id is not None
    assert earlier_id < later_id

    await _insert_activity(harness.repository, activity_id=21, external_id="transfer-later")
    linked = await _link(
        harness,
        plan_id=plan_id,
        expected_version=created["version"],
        workout_id=later_id,
        external_id="transfer-later",
        reason="initial explicit link on later workout",
    )
    assert _workout(linked["plan"], 1)["external_activity_id"] == "transfer-later"

    before = await _invoke(harness.server, "get_training_plan_v2", plan_id=plan_id)
    pre_revision = before["current_revision"]
    pre_snapshot = await _invoke(
        harness.server, "get_plan_revision", plan_id=plan_id, revision=pre_revision
    )
    changes = _transfer_changes(
        source_workout_id=later_id,
        target_workout_id=earlier_id,
        external_id="transfer-later",
    )

    validation = await _invoke(
        harness.server,
        "validate_plan_revision",
        plan_id=plan_id,
        expected_version=before["version"],
        changes=changes,
    )
    assert validation["valid"] is True, validation["errors"]
    assert validation["proposed_version"] == before["version"] + 1

    applied = await _invoke(
        harness.server,
        "revise_training_plan",
        plan_id=plan_id,
        expected_version=before["version"],
        changes=changes,
        reason="move activity to the correct earlier workout",
        actor="coach",
        source="transfer-test",
    )
    assert applied["plan"]["version"] == before["version"] + 1
    assert applied["revision"]["revision"] == pre_revision + 1
    assert applied["revision"]["reason"] == "move activity to the correct earlier workout"
    assert _workout(applied["plan"], 0)["external_activity_id"] == "transfer-later"
    assert _workout(applied["plan"], 0)["status"] == "completed"
    assert _workout(applied["plan"], 1)["external_activity_id"] is None
    assert _workout(applied["plan"], 1)["status"] == "planned"
    summary = applied["diff"]["summary"]["workout"]
    assert summary["activity_link"] == 1
    assert summary["activity_unlink"] == 1

    owner = await harness.repository.find_workout_for_activity("intervals", "transfer-later")
    assert owner is not None
    assert owner.id == earlier_id

    # The earlier revision snapshot stays byte-for-byte immutable.
    after_snapshot = await _invoke(
        harness.server, "get_plan_revision", plan_id=plan_id, revision=pre_revision
    )
    assert after_snapshot == pre_snapshot


@pytest.mark.asyncio
async def test_ordinary_revision_moves_activity_from_earlier_to_later_workout(
    harness: _Harness,
) -> None:
    """The reverse structural direction must keep working unchanged."""
    created = await _active_plan(harness, title="Earlier-to-later transfer")
    plan_id = created["id"]
    earlier_id = _workout(created, 0)["id"]
    later_id = _workout(created, 1)["id"]
    assert earlier_id is not None and later_id is not None
    assert earlier_id < later_id

    await _insert_activity(harness.repository, activity_id=22, external_id="transfer-earlier")
    linked = await _link(
        harness,
        plan_id=plan_id,
        expected_version=created["version"],
        workout_id=earlier_id,
        external_id="transfer-earlier",
        reason="initial explicit link on earlier workout",
    )
    assert _workout(linked["plan"], 0)["external_activity_id"] == "transfer-earlier"

    before = await _invoke(harness.server, "get_training_plan_v2", plan_id=plan_id)
    pre_revision = before["current_revision"]
    pre_snapshot = await _invoke(
        harness.server, "get_plan_revision", plan_id=plan_id, revision=pre_revision
    )
    changes = _transfer_changes(
        source_workout_id=earlier_id,
        target_workout_id=later_id,
        external_id="transfer-earlier",
    )

    validation = await _invoke(
        harness.server,
        "validate_plan_revision",
        plan_id=plan_id,
        expected_version=before["version"],
        changes=changes,
    )
    assert validation["valid"] is True, validation["errors"]

    applied = await _invoke(
        harness.server,
        "revise_training_plan",
        plan_id=plan_id,
        expected_version=before["version"],
        changes=changes,
        reason="move activity to the correct later workout",
    )
    assert applied["plan"]["version"] == before["version"] + 1
    assert _workout(applied["plan"], 0)["external_activity_id"] is None
    assert _workout(applied["plan"], 1)["external_activity_id"] == "transfer-earlier"
    assert _workout(applied["plan"], 1)["status"] == "completed"
    summary = applied["diff"]["summary"]["workout"]
    assert summary["activity_link"] == 1
    assert summary["activity_unlink"] == 1

    owner = await harness.repository.find_workout_for_activity("intervals", "transfer-earlier")
    assert owner is not None
    assert owner.id == later_id

    after_snapshot = await _invoke(
        harness.server, "get_plan_revision", plan_id=plan_id, revision=pre_revision
    )
    assert after_snapshot == pre_snapshot


@pytest.mark.asyncio
async def test_stale_expected_version_transfer_is_rejected_without_mutation(
    harness: _Harness,
) -> None:
    created = await _active_plan(harness, title="Stale transfer")
    plan_id = created["id"]
    earlier_id = _workout(created, 0)["id"]
    later_id = _workout(created, 1)["id"]
    assert earlier_id is not None and later_id is not None

    await _insert_activity(harness.repository, activity_id=23, external_id="transfer-stale")
    linked = await _link(
        harness,
        plan_id=plan_id,
        expected_version=created["version"],
        workout_id=later_id,
        external_id="transfer-stale",
        reason="initial link before stale transfer",
    )
    before = await _invoke(harness.server, "get_training_plan_v2", plan_id=plan_id)
    revisions_before = await _invoke(
        harness.server, "list_plan_revisions", plan_id=plan_id, limit=10, offset=0
    )
    changes = _transfer_changes(
        source_workout_id=later_id,
        target_workout_id=earlier_id,
        external_id="transfer-stale",
    )
    stale_version = linked["plan"]["version"] - 1

    validation = await _invoke(
        harness.server,
        "validate_plan_revision",
        plan_id=plan_id,
        expected_version=stale_version,
        changes=changes,
    )
    assert validation["valid"] is False
    assert any("stale_expected_version" in error for error in validation["errors"])

    message = await _expect_error(
        harness.server,
        "revise_training_plan",
        plan_id=plan_id,
        expected_version=stale_version,
        changes=changes,
        reason="stale transfer must not write",
    )
    assert "stale" in message

    after = await _invoke(harness.server, "get_training_plan_v2", plan_id=plan_id)
    revisions_after = await _invoke(
        harness.server, "list_plan_revisions", plan_id=plan_id, limit=10, offset=0
    )
    assert after["version"] == before["version"]
    assert _workout(after, 0)["external_activity_id"] is None
    assert _workout(after, 1)["external_activity_id"] == "transfer-stale"
    assert revisions_after["revisions"] == revisions_before["revisions"]
    owner = await harness.repository.find_workout_for_activity("intervals", "transfer-stale")
    assert owner is not None
    assert owner.id == later_id


@pytest.mark.asyncio
async def test_transfer_to_activity_owned_by_another_plan_is_rejected_without_mutation(
    harness: _Harness,
) -> None:
    """A conflicting owner in another plan is an external-owner conflict."""
    external = await _invoke(
        harness.server,
        "create_training_plan_v2",
        title="External owner plan",
        weeks=[_week_payload()],
    )
    external_workout_id = _workout(external, 0)["id"]
    assert external_workout_id is not None
    await _insert_activity(harness.repository, activity_id=24, external_id="transfer-external")
    external_linked = await _link(
        harness,
        plan_id=external["id"],
        expected_version=external["version"],
        workout_id=external_workout_id,
        external_id="transfer-external",
        reason="external plan owns the activity",
    )
    external_version = external_linked["plan"]["version"]

    created = await _active_plan(harness, title="Conflict transfer")
    plan_id = created["id"]
    target_id = _workout(created, 0)["id"]
    assert target_id is not None
    before = await _invoke(harness.server, "get_training_plan_v2", plan_id=plan_id)
    revisions_before = await _invoke(
        harness.server, "list_plan_revisions", plan_id=plan_id, limit=10, offset=0
    )
    changes = {
        "operations": [
            {
                "op": "link_workout_activity",
                "workout_id": target_id,
                "activity_source": "intervals",
                "external_activity_id": "transfer-external",
                "link_method": "explicit",
                "status": "completed",
            }
        ]
    }

    validation = await _invoke(
        harness.server,
        "validate_plan_revision",
        plan_id=plan_id,
        expected_version=before["version"],
        changes=changes,
    )
    assert validation["valid"] is False
    assert any("already linked to workout id=" in error for error in validation["errors"])

    message = await _expect_error(
        harness.server,
        "revise_training_plan",
        plan_id=plan_id,
        expected_version=before["version"],
        changes=changes,
        reason="activity is owned by another plan",
    )
    assert "already linked to workout id=" in message

    after = await _invoke(harness.server, "get_training_plan_v2", plan_id=plan_id)
    revisions_after = await _invoke(
        harness.server, "list_plan_revisions", plan_id=plan_id, limit=10, offset=0
    )
    assert after["version"] == before["version"]
    assert _workout(after, 0)["external_activity_id"] is None
    assert revisions_after["revisions"] == revisions_before["revisions"]
    external_after = await _invoke(harness.server, "get_training_plan_v2", plan_id=external["id"])
    assert external_after["version"] == external_version
    assert _workout(external_after, 0)["external_activity_id"] == "transfer-external"
    owner = await harness.repository.find_workout_for_activity("intervals", "transfer-external")
    assert owner is not None
    assert owner.id == external_workout_id


@pytest.mark.asyncio
async def test_failed_transfer_persistence_rolls_back_without_partial_mutation(
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A persistence-level conflict must undo links cleared before the failure.

    The revision genuinely unlinks one activity and links a second one owned by
    another plan. Shared validation is made to miss that external owner once,
    mirroring a stale read between validation and application. Persistence
    clears the moved source link before the structural rewrite; the real
    partial unique index then rejects the conflicting target link. The
    transaction must restore the cleared source link and leave the plan
    version, revision log, idempotency key and external owner untouched.
    """
    external = await _invoke(
        harness.server,
        "create_training_plan_v2",
        title="Rollback owner plan",
        weeks=[_week_payload()],
    )
    external_source_workout_id = _workout(external, 0)["id"]
    external_other_workout_id = _workout(external, 1)["id"]
    assert external_source_workout_id is not None and external_other_workout_id is not None
    await _insert_activity(harness.repository, activity_id=25, external_id="transfer-rollback")
    await _insert_activity(harness.repository, activity_id=26, external_id="transfer-unrelated")
    external_linked = await _link(
        harness,
        plan_id=external["id"],
        expected_version=external["version"],
        workout_id=external_other_workout_id,
        external_id="transfer-unrelated",
        reason="unrelated existing link must survive the rollback",
    )
    external_linked = await _link(
        harness,
        plan_id=external["id"],
        expected_version=external_linked["plan"]["version"],
        workout_id=external_source_workout_id,
        external_id="transfer-rollback",
        reason="external plan owns the activity before the stale read",
    )
    external_version = external_linked["plan"]["version"]

    created = await _active_plan(harness, title="Rollback transfer")
    plan_id = created["id"]
    source_id = _workout(created, 0)["id"]
    target_id = _workout(created, 1)["id"]
    assert source_id is not None and target_id is not None
    await _insert_activity(harness.repository, activity_id=27, external_id="transfer-moved")
    await _link(
        harness,
        plan_id=plan_id,
        expected_version=created["version"],
        workout_id=source_id,
        external_id="transfer-moved",
        reason="source workout holds the activity before the transfer",
    )
    before = await _invoke(harness.server, "get_training_plan_v2", plan_id=plan_id)
    pre_revision = before["current_revision"]
    pre_snapshot = await _invoke(
        harness.server, "get_plan_revision", plan_id=plan_id, revision=pre_revision
    )
    revisions_before = await _invoke(
        harness.server, "list_plan_revisions", plan_id=plan_id, limit=10, offset=0
    )

    original_find = harness.repository.find_workout_for_activity
    calls = 0

    async def hide_conflict_once(source: str, external_id: str) -> Any:
        nonlocal calls
        calls += 1
        if calls == 1:
            return None
        return await original_find(source, external_id)

    monkeypatch.setattr(harness.repository, "find_workout_for_activity", hide_conflict_once)

    message = await _expect_error(
        harness.server,
        "revise_training_plan",
        plan_id=plan_id,
        expected_version=before["version"],
        changes={
            "operations": [
                {"op": "unlink_workout_activity", "workout_id": source_id},
                {
                    "op": "link_workout_activity",
                    "workout_id": target_id,
                    "activity_source": "intervals",
                    "external_activity_id": "transfer-rollback",
                    "link_method": "explicit",
                    "status": "completed",
                },
            ]
        },
        reason="stale read then persistence conflict",
        idempotency_key="rollback-transfer",
    )
    assert "conflicts with existing data" in message
    assert calls == 1

    # The cleared source link, plan version, revision log and idempotency row
    # are all restored or never written.
    after = await _invoke(harness.server, "get_training_plan_v2", plan_id=plan_id)
    revisions_after = await _invoke(
        harness.server, "list_plan_revisions", plan_id=plan_id, limit=10, offset=0
    )
    assert after["version"] == before["version"]
    assert after["current_revision"] == before["current_revision"]
    assert _workout(after, 0)["external_activity_id"] == "transfer-moved"
    assert _workout(after, 0)["status"] == "completed"
    assert _workout(after, 1)["external_activity_id"] is None
    assert _workout(after, 1)["status"] == "planned"
    assert revisions_after["revisions"] == revisions_before["revisions"]
    after_snapshot = await _invoke(
        harness.server, "get_plan_revision", plan_id=plan_id, revision=pre_revision
    )
    assert after_snapshot == pre_snapshot
    assert await harness.repository.get_plan_revision(plan_id, pre_revision + 1) is None
    assert (
        await harness.repository.get_plan_revision_by_idempotency_key(plan_id, "rollback-transfer")
        is None
    )

    # The external owner and its unrelated link are untouched.
    external_after = await _invoke(harness.server, "get_training_plan_v2", plan_id=external["id"])
    assert external_after["version"] == external_version
    assert _workout(external_after, 0)["external_activity_id"] == "transfer-rollback"
    assert _workout(external_after, 1)["external_activity_id"] == "transfer-unrelated"
    owner = await harness.repository.find_workout_for_activity("intervals", "transfer-rollback")
    assert owner is not None
    assert owner.id == external_source_workout_id
    moved_owner = await harness.repository.find_workout_for_activity("intervals", "transfer-moved")
    assert moved_owner is not None
    assert moved_owner.id == source_id


@pytest.mark.asyncio
async def test_structural_edit_cannot_hide_behind_later_unlink_correction(
    harness: _Harness,
) -> None:
    """An explicit correction must not launder an earlier structural edit.

    The linked workout is protected. ``replace_structure`` changes its duration
    silently, then ``unlink_workout_activity`` explicitly targets the same
    workout. Validation previously compared only the final state against the
    correction's recorded state, so the structural edit passed. Every
    protected-state change must come from an operation targeting that workout.
    """
    created = await _active_plan(harness, title="Laundered structural edit")
    plan_id = created["id"]
    workout_id = _workout(created, 0)["id"]
    assert workout_id is not None

    await _insert_activity(harness.repository, activity_id=28, external_id="laundered-link")
    linked = await _link(
        harness,
        plan_id=plan_id,
        expected_version=created["version"],
        workout_id=workout_id,
        external_id="laundered-link",
        reason="activity-linked workout is protected",
    )
    before = await _invoke(harness.server, "get_training_plan_v2", plan_id=plan_id)
    revisions_before = await _invoke(
        harness.server, "list_plan_revisions", plan_id=plan_id, limit=10, offset=0
    )

    weeks = _structure_weeks(before)
    weeks[0]["workouts"][0]["duration_min_s"] = 2800
    changes = {
        "operations": [
            {"op": "replace_structure", "blocks": [], "weeks": weeks},
            {"op": "unlink_workout_activity", "workout_id": workout_id},
        ]
    }

    validation = await _invoke(
        harness.server,
        "validate_plan_revision",
        plan_id=plan_id,
        expected_version=before["version"],
        changes=changes,
    )
    assert validation["valid"] is False
    assert any(
        f"workout id={workout_id}" in error
        and "only be changed by its explicit correction operation" in error
        for error in validation["errors"]
    ), validation["errors"]
    message = await _expect_error(
        harness.server,
        "revise_training_plan",
        plan_id=plan_id,
        expected_version=before["version"],
        changes=changes,
        reason="structural edit hidden behind an explicit unlink",
    )
    assert "only be changed by its explicit correction operation" in message

    after = await _invoke(harness.server, "get_training_plan_v2", plan_id=plan_id)
    revisions_after = await _invoke(
        harness.server, "list_plan_revisions", plan_id=plan_id, limit=10, offset=0
    )
    assert after["version"] == before["version"]
    assert _workout(after, 0)["external_activity_id"] == "laundered-link"
    assert _workout(after, 0)["duration_min_s"] == 2400
    assert revisions_after["revisions"] == revisions_before["revisions"]
    assert linked["plan"]["version"] == before["version"]
