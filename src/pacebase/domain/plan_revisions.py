"""Pure helpers for immutable plan revision snapshots and diffs.

The revision contract stores a complete, immutable snapshot of the plan after
every applied change plus a compact before/after diff. Snapshots keep stable
block, week, target and workout ids so a historical revision can be compared
with later plan state without reconstructing patches.

These helpers are deliberately framework-free: adapters persist the JSON they
produce and the application service uses the same shape for dry-run responses.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date, datetime
from typing import Any

from pacebase.domain.entities import (
    PlannedWorkout,
    PlanTarget,
    PlanWeek,
    TrainingBlock,
    TrainingPlan,
)

_ENTITY_KEYS = {
    "block": ("title", "phase", "purpose", "start_date", "end_date"),
    "week": ("week_start", "block_id", "purpose", "outline", "recovery_week"),
    "target": (
        "kind",
        "distance_m",
        "duration_s",
        "ascent_m",
        "description",
        "metric",
        "unit",
        "min",
        "max",
        "target",
    ),
    "workout": (
        "week_id",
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
    ),
}


def _iso_date(value: date | None) -> str | None:
    return value.isoformat() if value is not None else None


def _iso_datetime(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _target_payload(target: PlanTarget) -> dict[str, Any]:
    return {
        "id": target.id,
        "kind": target.kind,
        "distance_m": target.distance_m,
        "duration_s": target.duration_s,
        "ascent_m": target.ascent_m,
        "description": target.description,
        "metric": target.metric,
        "unit": target.unit,
        "min": target.min_value,
        "max": target.max_value,
        "target": target.target_value,
    }


def _intensity_payload(workout: PlannedWorkout) -> dict[str, Any] | None:
    if workout.intensity_method is None:
        return None
    return {
        "method": workout.intensity_method,
        "scale": workout.intensity_scale,
        "unit": workout.intensity_unit,
        "min": workout.intensity_min,
        "max": workout.intensity_max,
    }


def _workout_payload(workout: PlannedWorkout) -> dict[str, Any]:
    return {
        "id": workout.id,
        "week_id": workout.week_id,
        "plan_id": workout.plan_id,
        "week_start": _iso_date(workout.week_start),
        "scheduled_date": _iso_date(workout.scheduled_date),
        "sport": workout.sport,
        "workout_type": workout.workout_type,
        "purpose": workout.purpose,
        "description": workout.description,
        "priority": workout.priority,
        "flexible": workout.flexible,
        "status": workout.status,
        "activity_source": workout.activity_source,
        "external_activity_id": workout.external_activity_id,
        "link_method": workout.link_method,
        "linked_at": _iso_datetime(workout.linked_at),
        "completion_method": workout.completion_method,
        "distance_min_m": workout.distance_min_m,
        "distance_max_m": workout.distance_max_m,
        "duration_min_s": workout.duration_min_s,
        "duration_max_s": workout.duration_max_s,
        "ascent_min_m": workout.ascent_min_m,
        "ascent_max_m": workout.ascent_max_m,
        "intensity": _intensity_payload(workout),
        "created_at": _iso_datetime(workout.created_at),
        "updated_at": _iso_datetime(workout.updated_at),
    }


def _week_payload(week: PlanWeek) -> dict[str, Any]:
    return {
        "id": week.id,
        "week_start": _iso_date(week.week_start),
        "block_id": week.block_id,
        "purpose": week.purpose,
        "outline": week.outline,
        "recovery_week": week.recovery_week,
        "targets": [{**_target_payload(target), "week_id": week.id} for target in week.targets],
        "workouts": [_workout_payload(workout) for workout in week.workouts],
    }


def _block_payload(block: TrainingBlock) -> dict[str, Any]:
    return {
        "id": block.id,
        "plan_id": block.plan_id,
        "title": block.title,
        "phase": block.phase,
        "purpose": block.purpose,
        "start_date": _iso_date(block.start_date),
        "end_date": _iso_date(block.end_date),
        "created_at": _iso_datetime(block.created_at),
        "updated_at": _iso_datetime(block.updated_at),
    }


def plan_snapshot(plan: TrainingPlan) -> dict[str, Any]:
    """Return a complete, JSON-safe snapshot of an immutable plan state."""
    return {
        "id": plan.id,
        "title": plan.title,
        "description": plan.description,
        "status": plan.status,
        "version": plan.version,
        "structure_version": plan.structure_version,
        "audited": plan.audited,
        "current_revision": plan.current_revision,
        "blocks": [_block_payload(block) for block in plan.blocks],
        "weeks": [_week_payload(week) for week in plan.weeks],
        "goal_ids": list(plan.goal_ids),
        "created_at": _iso_datetime(plan.created_at),
        "updated_at": _iso_datetime(plan.updated_at),
    }


def plan_from_snapshot(snapshot: Mapping[str, Any]) -> TrainingPlan:
    """Reconstruct a ``TrainingPlan`` from a stored revision snapshot."""
    plan_id = snapshot.get("id")
    blocks = [
        TrainingBlock(
            id=block.get("id"),
            plan_id=block.get("plan_id", plan_id),
            title=str(block.get("title", "")),
            phase=block.get("phase"),
            purpose=block.get("purpose"),
            start_date=date.fromisoformat(block["start_date"]),
            end_date=date.fromisoformat(block["end_date"]),
            created_at=(
                datetime.fromisoformat(block["created_at"]) if block.get("created_at") else None
            ),
            updated_at=(
                datetime.fromisoformat(block["updated_at"]) if block.get("updated_at") else None
            ),
        )
        for block in snapshot.get("blocks", [])
    ]
    weeks: list[PlanWeek] = []
    for week_payload in snapshot.get("weeks", []):
        targets = [
            PlanTarget(
                id=target.get("id"),
                kind=target.get("kind"),
                distance_m=target.get("distance_m"),
                duration_s=target.get("duration_s"),
                ascent_m=target.get("ascent_m"),
                description=target.get("description"),
                metric=target.get("metric"),
                unit=target.get("unit"),
                min_value=target.get("min"),
                max_value=target.get("max"),
                target_value=target.get("target"),
            )
            for target in week_payload.get("targets", [])
        ]
        workouts = []
        for workout in week_payload.get("workouts", []):
            intensity = workout.get("intensity") or {}
            workouts.append(
                PlannedWorkout(
                    id=workout.get("id"),
                    week_id=workout.get("week_id", week_payload.get("id")),
                    plan_id=workout.get("plan_id", plan_id),
                    week_start=(
                        date.fromisoformat(workout["week_start"])
                        if workout.get("week_start")
                        else (
                            date.fromisoformat(week_payload["week_start"])
                            if week_payload.get("week_start")
                            else None
                        )
                    ),
                    scheduled_date=(
                        date.fromisoformat(workout["scheduled_date"])
                        if workout.get("scheduled_date")
                        else None
                    ),
                    sport=str(workout.get("sport", "")),
                    workout_type=str(workout.get("workout_type", "")),
                    purpose=workout.get("purpose"),
                    description=workout.get("description"),
                    priority=str(workout.get("priority", "normal")),
                    flexible=bool(workout.get("flexible", False)),
                    status=str(workout.get("status", "planned")),
                    activity_source=workout.get("activity_source"),
                    external_activity_id=workout.get("external_activity_id"),
                    link_method=workout.get("link_method"),
                    linked_at=(
                        datetime.fromisoformat(workout["linked_at"])
                        if workout.get("linked_at")
                        else None
                    ),
                    completion_method=workout.get("completion_method"),
                    distance_min_m=workout.get("distance_min_m"),
                    distance_max_m=workout.get("distance_max_m"),
                    duration_min_s=workout.get("duration_min_s"),
                    duration_max_s=workout.get("duration_max_s"),
                    ascent_min_m=workout.get("ascent_min_m"),
                    ascent_max_m=workout.get("ascent_max_m"),
                    intensity_method=intensity.get("method"),
                    intensity_scale=intensity.get("scale"),
                    intensity_unit=intensity.get("unit"),
                    intensity_min=intensity.get("min"),
                    intensity_max=intensity.get("max"),
                    created_at=(
                        datetime.fromisoformat(workout["created_at"])
                        if workout.get("created_at")
                        else None
                    ),
                    updated_at=(
                        datetime.fromisoformat(workout["updated_at"])
                        if workout.get("updated_at")
                        else None
                    ),
                )
            )
        weeks.append(
            PlanWeek(
                id=week_payload.get("id"),
                week_start=date.fromisoformat(week_payload["week_start"]),
                block_id=week_payload.get("block_id"),
                purpose=week_payload.get("purpose"),
                outline=week_payload.get("outline"),
                recovery_week=week_payload.get("recovery_week"),
                targets=targets,
                workouts=workouts,
            )
        )
    return TrainingPlan(
        id=plan_id,
        title=str(snapshot.get("title", "")),
        description=snapshot.get("description"),
        weeks=weeks,
        goal_ids=list(snapshot.get("goal_ids", [])),
        created_at=(
            datetime.fromisoformat(snapshot["created_at"]) if snapshot.get("created_at") else None
        ),
        updated_at=(
            datetime.fromisoformat(snapshot["updated_at"]) if snapshot.get("updated_at") else None
        ),
        status=snapshot.get("status"),
        version=int(snapshot.get("version", 0)),
        structure_version=int(snapshot.get("structure_version", 1)),
        blocks=blocks,
        audited=bool(snapshot.get("audited", False)),
        current_revision=int(snapshot.get("current_revision", 0)),
    )


def _entity_projection(entity: Mapping[str, Any], fields: Sequence[str]) -> dict[str, Any]:
    return {field: entity.get(field) for field in fields}


def _keyed(items: Sequence[Mapping[str, Any]], prefix: str) -> dict[str, Mapping[str, Any]]:
    result: dict[str, Mapping[str, Any]] = {}
    for index, item in enumerate(items):
        raw_id = item.get("id")
        key = f"id:{raw_id}" if raw_id is not None else f"new:{prefix}:{index}"
        result[key] = item
    return result


def _diff_entity_collection(
    entity: str,
    before: Sequence[Mapping[str, Any]],
    after: Sequence[Mapping[str, Any]],
    *,
    parent_field: str | None = None,
) -> list[dict[str, Any]]:
    fields = _ENTITY_KEYS[entity]
    before_by_key = _keyed(before, entity)
    after_by_key = _keyed(after, entity)
    changes: list[dict[str, Any]] = []
    for key in sorted(before_by_key.keys() | after_by_key.keys()):
        old = before_by_key.get(key)
        new = after_by_key.get(key)
        entity_id = (old or new or {}).get("id")
        before_parent = old.get(parent_field) if old is not None and parent_field else None
        after_parent = new.get(parent_field) if new is not None and parent_field else None
        parent = after_parent if after_parent is not None else before_parent
        if old is None and new is not None:
            changes.append(
                {
                    "entity": entity,
                    "action": "insert",
                    "id": entity_id,
                    "parent_id": parent,
                    "before_parent_id": before_parent,
                    "after_parent_id": after_parent,
                    "before": None,
                    "after": _entity_projection(new, fields),
                }
            )
            continue
        if old is not None and new is None:
            changes.append(
                {
                    "entity": entity,
                    "action": "delete",
                    "id": entity_id,
                    "parent_id": parent,
                    "before_parent_id": before_parent,
                    "after_parent_id": after_parent,
                    "before": _entity_projection(old, fields),
                    "after": None,
                }
            )
            continue
        assert old is not None and new is not None
        old_projection = _entity_projection(old, fields)
        new_projection = _entity_projection(new, fields)
        if old_projection == new_projection:
            continue
        changed_fields = {
            field for field in fields if old_projection.get(field) != new_projection.get(field)
        }
        if entity == "workout" and changed_fields <= {"scheduled_date", "week_id"}:
            action = "reschedule"
        elif entity == "workout" and changed_fields <= {"status"}:
            action = "status_change"
        elif entity == "workout" and changed_fields & {
            "activity_source",
            "external_activity_id",
            "link_method",
            "linked_at",
            "completion_method",
        }:
            action = (
                "activity_unlink"
                if old_projection.get("external_activity_id")
                and not new_projection.get("external_activity_id")
                else "activity_link"
            )
        else:
            action = "update"
        changes.append(
            {
                "entity": entity,
                "action": action,
                "id": entity_id,
                "parent_id": parent,
                "before_parent_id": before_parent,
                "after_parent_id": after_parent,
                "fields": sorted(changed_fields),
                "before": {field: old_projection.get(field) for field in changed_fields},
                "after": {field: new_projection.get(field) for field in changed_fields},
            }
        )
    return changes


def plan_diff(
    before_snapshot: Mapping[str, Any],
    after_snapshot: Mapping[str, Any],
    *,
    operations: object | None = None,
) -> dict[str, Any]:
    """Build a deterministic before/after diff between two plan snapshots."""
    changes: list[dict[str, Any]] = []
    plan_fields = ("title", "description", "goal_ids", "status")
    before_plan = {field: before_snapshot.get(field) for field in plan_fields}
    after_plan = {field: after_snapshot.get(field) for field in plan_fields}
    if before_plan != after_plan:
        changed_fields = {field for field in plan_fields if before_plan[field] != after_plan[field]}
        changes.append(
            {
                "entity": "plan",
                "action": "update",
                "id": after_snapshot.get("id", before_snapshot.get("id")),
                "parent_id": None,
                "fields": sorted(changed_fields),
                "before": {field: before_plan[field] for field in changed_fields},
                "after": {field: after_plan[field] for field in changed_fields},
            }
        )

    changes.extend(
        _diff_entity_collection(
            "block",
            before_snapshot.get("blocks", []),
            after_snapshot.get("blocks", []),
        )
    )
    changes.extend(
        _diff_entity_collection(
            "week",
            before_snapshot.get("weeks", []),
            after_snapshot.get("weeks", []),
        )
    )
    before_targets = [
        target for week in before_snapshot.get("weeks", []) for target in week.get("targets", [])
    ]
    after_targets = [
        target for week in after_snapshot.get("weeks", []) for target in week.get("targets", [])
    ]
    changes.extend(
        _diff_entity_collection(
            "target",
            before_targets,
            after_targets,
            parent_field="week_id",
        )
    )
    before_workouts = [
        workout for week in before_snapshot.get("weeks", []) for workout in week.get("workouts", [])
    ]
    after_workouts = [
        workout for week in after_snapshot.get("weeks", []) for workout in week.get("workouts", [])
    ]
    changes.extend(
        _diff_entity_collection(
            "workout",
            before_workouts,
            after_workouts,
            parent_field="week_id",
        )
    )

    summary: dict[str, dict[str, int]] = {}
    for change in changes:
        entity = str(change["entity"])
        action = str(change["action"])
        entity_summary = summary.setdefault(entity, {})
        entity_summary[action] = entity_summary.get(action, 0) + 1

    return {
        "base_version": before_snapshot.get("version"),
        "version": after_snapshot.get("version"),
        "operations": operations,
        "summary": summary,
        "changes": changes,
    }


def plan_creation_diff(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    """Build the initial audit diff for a newly created audited plan."""
    changes: list[dict[str, Any]] = [
        {
            "entity": "plan",
            "action": "create",
            "id": snapshot.get("id"),
            "parent_id": None,
            "before_parent_id": None,
            "after_parent_id": None,
            "before": None,
            "after": {
                "title": snapshot.get("title"),
                "description": snapshot.get("description"),
                "goal_ids": snapshot.get("goal_ids"),
                "status": snapshot.get("status"),
            },
        }
    ]
    changes.extend(
        _diff_entity_collection("block", [], snapshot.get("blocks", []), parent_field="plan_id")
    )
    changes.extend(
        _diff_entity_collection("week", [], snapshot.get("weeks", []), parent_field=None)
    )
    targets = [target for week in snapshot.get("weeks", []) for target in week.get("targets", [])]
    changes.extend(_diff_entity_collection("target", [], targets, parent_field="week_id"))
    workouts = [
        workout for week in snapshot.get("weeks", []) for workout in week.get("workouts", [])
    ]
    changes.extend(_diff_entity_collection("workout", [], workouts, parent_field="week_id"))
    summary: dict[str, dict[str, int]] = {}
    for change in changes:
        entity = str(change["entity"])
        action = str(change["action"])
        entity_summary = summary.setdefault(entity, {})
        entity_summary[action] = entity_summary.get(action, 0) + 1
    return {
        "base_version": None,
        "version": snapshot.get("version"),
        "operations": [{"op": "create_plan"}],
        "summary": summary,
        "changes": changes,
    }
