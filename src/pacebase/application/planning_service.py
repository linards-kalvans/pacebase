"""Planning service — application-layer use cases for goals, plans, and feelings.

Converts raw caller input into validated domain entities, orchestrates
the GPX parser, and delegates persistence to the repository. Domain
validation lives on the entities (see ``domain/entities.py``); this
service enforces additional rules specific to the planning workflow:

- GPX-supplied distance/ascent still override caller-supplied values for the
  legacy effective fields, but caller values are retained as official
  measurements with explicit provenance.
- Plan links to soft-deleted goals are rejected before persistence.
- Missing entities surface as ``NotFoundError``.
- Omitted feeling timestamps default to the athlete's configured IANA
  timezone current time.
- An optional injectable clock keeps tests deterministic.
"""

from __future__ import annotations

import hashlib
import inspect
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, is_dataclass, replace
from datetime import UTC, date, datetime, timedelta
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from pacebase.analytics.goals import (
    GoalProgressResult,
    build_goal_progress,
    plan_goal_progress,
)
from pacebase.domain.activity_categories import CATEGORY_ORDER, category_for_activity_type
from pacebase.domain.entities import (
    AthleteProfile,
    AvailabilityWindow,
    CoachingPreferences,
    Goal,
    GpxRoute,
    HrvReference,
    PlannedWorkout,
    PlanRevision,
    PlanTarget,
    PlanWeek,
    SubjectiveFeeling,
    TrainingBlock,
    TrainingConstraint,
    TrainingPlan,
    TrainingZone,
)
from pacebase.domain.errors import ConflictError, NotFoundError
from pacebase.domain.plan_revisions import (
    plan_diff,
    plan_from_snapshot,
    plan_snapshot,
)


def _repo_kwargs(func: Any, **kwargs: Any) -> dict[str, Any]:
    """Filter ``kwargs`` to only those the repository method accepts.

    Production ``SQLiteRepository`` methods accept ``limit`` / ``offset``
    (plus filters). The in-test ``FakePlanningRepository`` declares the
    narrower signatures the original code relied on. Forwarding the full
    kwargs unconditionally would break the narrow fakes; forwarding only
    what the callee declares keeps both shapes working without forcing
    every test fake to declare unused kwargs.
    """
    try:
        params = inspect.signature(func).parameters
    except TypeError, ValueError:
        return kwargs
    return {key: value for key, value in kwargs.items() if key in params}


class _PlanningRepository(Protocol):
    """Repository surface used by ``PlanningService``.

    Mirrors the methods on the production ``SQLiteRepository`` plus
    the minimal contracts the tests rely on. Anything defined here
    must be implemented by the production adapter.
    """

    # Goals
    # ``update_goal_atomic`` re-reads the latest active goal and writes the
    # merged result in one transaction. Adapters must implement it: silently
    # degrading to a non-atomic read-modify-write would lose concurrent
    # patches, so no fallback is provided.
    async def save_goal(self, goal: Goal) -> Goal: ...
    async def update_goal_atomic(self, goal_id: int, apply: Callable[[Goal], Goal]) -> Goal: ...
    async def get_goal(self, goal_id: int) -> Goal | None: ...
    async def list_goals(
        self,
        *,
        status: str | None = None,
        goal_type: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[Goal]: ...
    async def list_upcoming_race_goals(
        self,
        *,
        as_of: date,
        limit: int,
        offset: int = 0,
    ) -> list[Goal]: ...
    async def soft_delete_goal(self, goal_id: int) -> None: ...
    async def goal_is_deleted(self, goal_id: int) -> bool: ...

    # Plan <-> Goal links
    async def set_plan_goal_links(self, plan_id: int, goal_ids: Sequence[int]) -> None: ...
    async def get_plan_goal_links(self, plan_id: int) -> list[int]: ...

    # Plans
    async def save_plan(
        self, plan: TrainingPlan, *, expected_version: int | None = None
    ) -> TrainingPlan: ...
    async def get_plan(self, plan_id: int) -> TrainingPlan | None: ...
    async def list_plans(
        self,
        *,
        limit: int = 50,
        offset: int = 0,
        status: str | None = None,
    ) -> list[TrainingPlan]: ...
    async def delete_plan(self, plan_id: int, *, expected_version: int | None = None) -> None: ...
    async def create_plan_v2(self, plan: TrainingPlan) -> TrainingPlan: ...
    async def update_plan_v2(
        self, plan: TrainingPlan, *, expected_version: int
    ) -> TrainingPlan: ...
    async def set_plan_status(
        self,
        plan_id: int,
        status: str,
        *,
        expected_version: int,
        replace_active: bool = False,
    ) -> TrainingPlan: ...
    async def get_active_plan(self) -> TrainingPlan | None: ...
    async def list_planned_workouts(
        self,
        *,
        start: date,
        end: date,
        plan_id: int | None = None,
        status: str | None = None,
        limit: int = 500,
    ) -> list[PlannedWorkout]: ...
    async def get_planned_workout(self, workout_id: int) -> PlannedWorkout | None: ...
    async def find_workout_for_activity(
        self, activity_source: str, external_activity_id: str
    ) -> PlannedWorkout | None: ...
    async def get_activity_by_source(self, source: str, external_id: str) -> Any | None: ...
    async def apply_plan_revision(
        self,
        plan: TrainingPlan,
        *,
        expected_version: int,
        reason: str,
        actor: str | None,
        source: str | None,
        idempotency_key: str | None,
        request_fingerprint: str,
        changes: object,
        warnings: Sequence[str] = (),
        allow_completed_correction: bool = False,
        allow_archived_correction: bool = False,
        reassigned_activity_links: frozenset[tuple[str, str]] = frozenset(),
    ) -> PlanRevision: ...
    async def get_plan_revision(self, plan_id: int, revision: int) -> PlanRevision | None: ...
    async def get_plan_revision_by_idempotency_key(
        self, plan_id: int, idempotency_key: str
    ) -> PlanRevision | None: ...
    async def list_plan_revisions(
        self,
        plan_id: int,
        *,
        limit: int = 50,
        offset: int = 0,
    ) -> list[PlanRevision]: ...
    async def replace_plan(
        self,
        *,
        plan_id: int,
        title: str,
        description: str | None,
        weeks: list[PlanWeek],
        goal_ids: list[int],
    ) -> TrainingPlan: ...

    # Athlete profile and temporary constraints
    async def get_athlete_profile(self) -> AthleteProfile | None: ...
    async def save_athlete_profile(
        self,
        profile: AthleteProfile,
        *,
        expected_version: int | None = None,
    ) -> AthleteProfile: ...
    async def get_training_constraint(self, constraint_id: int) -> TrainingConstraint | None: ...
    async def save_training_constraint(
        self,
        constraint: TrainingConstraint,
        *,
        expected_version: int | None = None,
    ) -> TrainingConstraint: ...
    async def archive_training_constraint(
        self,
        constraint_id: int,
        *,
        expected_version: int | None = None,
    ) -> TrainingConstraint: ...
    async def list_training_constraints(
        self,
        *,
        as_of: date,
        include_archived: bool = False,
        limit: int = 50,
        offset: int = 0,
    ) -> list[TrainingConstraint]: ...

    # Feelings
    async def save_feeling(
        self,
        feeling: SubjectiveFeeling,
        *,
        idempotency_key: str | None = None,
        request_fingerprint: str | None = None,
    ) -> SubjectiveFeeling: ...
    async def update_feeling_atomic(
        self, feeling_id: int, apply: Callable[[SubjectiveFeeling], SubjectiveFeeling]
    ) -> SubjectiveFeeling: ...
    async def get_feeling(self, feeling_id: int) -> SubjectiveFeeling | None: ...
    async def list_feelings(
        self,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[SubjectiveFeeling]: ...
    async def delete_feeling(self, feeling_id: int) -> None: ...


class _GpxParserPort(Protocol):
    """The GPX parser port (safe XML → ``GpxRoute``)."""

    def parse(self, raw_xml: str) -> GpxRoute: ...


class _Clock(Protocol):
    """Injectable clock — returns timezone-aware datetimes."""

    def now(self, tz: ZoneInfo | None = None) -> datetime: ...


class _ProgressSummarySource(Protocol):
    """Read-side source for exact athlete-local period summaries."""

    async def period_training_summary(self, *, start: date, end: date) -> Any: ...

    async def period_activities(self, *, start: date, end: date) -> Sequence[Any]: ...


@dataclass(frozen=True)
class SystemClock:
    """Default clock — wraps ``datetime.now`` with optional tz."""

    def now(self, tz: ZoneInfo | None = None) -> datetime:
        now = datetime.now(tz=tz)
        if now.tzinfo is None:
            from datetime import UTC

            now = now.replace(tzinfo=UTC)
        return now


_PROFILE_PATCH_KEYS = frozenset(
    {
        "primary_sport",
        "secondary_sports",
        "terrain_preferences",
        "preferred_long_run_days",
        "available_days",
        "availability",
        "strength_equipment",
        "coaching_preferences",
        "zones",
        "hrv_references",
    }
)
_COACHING_PATCH_KEYS = frozenset({"conservative_progression", "planning_detail"})
_GOAL_PATCH_KEYS = frozenset(
    {
        "event",
        "target_date",
        "distance_m",
        "ascent_m",
        "official_distance_m",
        "official_ascent_m",
        "status",
        "gpx_xml",
        "goal_type",
        "priority",
        "effective_start",
        "notes",
        "category",
        "terrain",
        "target_time_s",
        "completion_objective",
        "event_url",
        "metric",
        "unit",
        "period",
        "target_min",
        "target_max",
    }
)
_AVAILABILITY_KEYS = frozenset({"day", "min_duration_s", "max_duration_s"})
_ZONE_KEYS = frozenset(
    {
        "zone_type",
        "method",
        "unit",
        "lower_bound",
        "upper_bound",
        "source",
        "effective_date",
        "description",
    }
)
_HRV_REFERENCE_KEYS = frozenset(
    {
        "source",
        "unit",
        "measurement_type",
        "reference_kind",
        "lower_bound",
        "upper_bound",
        "effective_date",
        "description",
    }
)
_CONSTRAINT_PATCH_KEYS = frozenset({"constraint_type", "scope", "notes", "start_date", "end_date"})
_FEELING_RATING_FIELDS = ("energy", "sleep_quality", "soreness", "stress", "motivation")
_FEELING_PATCH_KEYS = frozenset({*_FEELING_RATING_FIELDS, "note", "timestamp"})

# Phase 2A v2 plan structure input surface.
_PLAN_V2_PATCH_KEYS = frozenset({"title", "description", "goal_ids", "blocks", "weeks"})
_PLAN_BLOCK_KEYS = frozenset({"id", "title", "phase", "purpose", "start_date", "end_date"})
_PLAN_WEEK_V2_KEYS = frozenset(
    {
        "id",
        "week_start",
        "block_id",
        "block_index",
        "purpose",
        "outline",
        "recovery_week",
        "targets",
        "workouts",
    }
)
_PLAN_TARGET_V2_KEYS = frozenset(
    {
        "id",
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
    }
)
_PLAN_WORKOUT_KEYS = frozenset(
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
        "distance_min_m",
        "distance_max_m",
        "duration_min_s",
        "duration_max_s",
        "ascent_min_m",
        "ascent_max_m",
        "intensity",
    }
)
_PLAN_INTENSITY_KEYS = frozenset({"method", "scale", "unit", "min", "max"})
_ACTIVITY_LINK_KEYS = frozenset(
    {
        "activity_source",
        "external_activity_id",
        "link_method",
        "linked_at",
        "completion_method",
    }
)
_PLAN_WORKOUT_STATE_KEYS = _PLAN_WORKOUT_KEYS | _ACTIVITY_LINK_KEYS
_LINK_METHODS = frozenset({"manual", "explicit", "suggested"})
_COMPLETION_METHODS = frozenset({"linked_activity", "manual_untracked"})
_PLAN_STATUSES = frozenset({"draft", "active", "completed", "archived"})
_PLAN_STATUS_TRANSITIONS: dict[str | None, frozenset[str]] = {
    None: frozenset({"draft", "active", "archived"}),
    "draft": frozenset({"active", "archived"}),
    "active": frozenset({"completed", "archived"}),
    "completed": frozenset({"archived"}),
    "archived": frozenset(),
}
_WORKOUT_STATUSES = frozenset({"planned", "completed", "modified", "skipped", "cancelled"})

_MAX_PLAN_TITLE_LENGTH = 200
_MAX_PLAN_TEXT_LENGTH = 4000
_MAX_PLAN_WEEKS = 104
_MAX_PLAN_BLOCKS = 52
_MAX_WEEK_TARGETS = 50
_MAX_WEEK_WORKOUTS = 50
_MAX_PLANNED_WORKOUT_WINDOW_DAYS = 366
_MAX_PLANNED_WORKOUTS = 1000
_MAX_PLAN_REVISION_PAGE = 100

_REVISION_OP_ALIASES = {
    "update_plan": "update_plan",
    "replace_structure": "replace_structure",
    "reschedule_workout": "reschedule_workout",
    "reschedule": "reschedule_workout",
    "move_workout": "reschedule_workout",
    "replace_workout": "replace_workout",
    "update_workout": "update_workout",
    "patch_workout": "update_workout",
    "correct_completed_workout": "correct_completed_workout",
    "correct_workout": "correct_completed_workout",
    "insert_workout": "insert_workout",
    "add_workout": "insert_workout",
    "cancel_workout": "cancel_workout",
    "delete_workout": "delete_workout",
    "remove_workout": "delete_workout",
    "update_week": "update_week",
    "patch_week": "update_week",
    "insert_week": "insert_week",
    "delete_week": "delete_week",
    "update_target": "update_target",
    "patch_target": "update_target",
    "insert_target": "insert_target",
    "delete_target": "delete_target",
    "link_workout_activity": "link_workout_activity",
    "link_activity": "link_workout_activity",
    "unlink_workout_activity": "unlink_workout_activity",
    "unlink_activity": "unlink_workout_activity",
    "update_workout_status": "update_workout_status",
    "set_workout_status": "update_workout_status",
}
_REVISION_DIRECT_PLAN_KEYS = frozenset({"title", "description", "goal_ids", "blocks", "weeks"})
_REVISION_OP_KEYS: dict[str, frozenset[str]] = {
    "update_plan": frozenset({"op", "title", "description", "goal_ids"}),
    "replace_structure": frozenset({"op", "blocks", "weeks"}),
    "reschedule_workout": frozenset({"op", "workout_id", "id", "scheduled_date", "week_id"}),
    "replace_workout": frozenset({"op", "workout_id", "workout"}) | _PLAN_WORKOUT_KEYS,
    "update_workout": frozenset({"op", "workout_id", "patch"}) | _PLAN_WORKOUT_KEYS,
    "correct_completed_workout": frozenset({"op", "workout_id", "patch"}) | _PLAN_WORKOUT_KEYS,
    "insert_workout": frozenset({"op", "week_id", "position", "workout"}) | _PLAN_WORKOUT_KEYS,
    "cancel_workout": frozenset({"op", "workout_id", "id"}),
    "delete_workout": frozenset({"op", "workout_id", "id"}),
    "update_week": frozenset({"op", "week_id", "patch"}) | _PLAN_WEEK_V2_KEYS,
    "insert_week": frozenset({"op", "week"}) | _PLAN_WEEK_V2_KEYS,
    "delete_week": frozenset({"op", "week_id", "id"}),
    "update_target": frozenset({"op", "target_id", "patch"}) | _PLAN_TARGET_V2_KEYS,
    "insert_target": frozenset({"op", "week_id", "target"}) | _PLAN_TARGET_V2_KEYS,
    "delete_target": frozenset({"op", "target_id", "id"}),
    "link_workout_activity": frozenset(
        {
            "op",
            "workout_id",
            "id",
            "activity_source",
            "external_activity_id",
            "link_method",
            "status",
        }
    ),
    "unlink_workout_activity": frozenset({"op", "workout_id", "id"}),
    "update_workout_status": frozenset({"op", "workout_id", "id", "status", "untracked"}),
}

# The only operations permitted by the explicit completed-plan correction path.
# Structural edits (blocks/weeks/targets/workout fields), lifecycle changes and
# rescheduling stay forbidden on a completed plan.
_COMPLETED_CORRECTION_OPS = frozenset(
    {
        "link_workout_activity",
        "unlink_workout_activity",
        "update_workout_status",
    }
)

# Archived plans are immutable except for freeing a mistaken global activity
# link. No link, status or structural operation is accepted there.
_ARCHIVED_CORRECTION_OPS = frozenset({"unlink_workout_activity"})


def _bounded_text(
    value: object, field_name: str, *, max_length: int = _MAX_PLAN_TEXT_LENGTH
) -> str:
    text = _patch_text(value, field_name)
    if len(text) > max_length:
        raise ValueError(f"{field_name} must be at most {max_length} characters")
    return text


def _bounded_optional_text(
    value: object, field_name: str, *, max_length: int = _MAX_PLAN_TEXT_LENGTH
) -> str | None:
    if value is None:
        return None
    return _bounded_text(value, field_name, max_length=max_length)


def _optional_output_text(value: object, field_name: str) -> str | None:
    if value is None:
        return None
    return _bounded_text(value, field_name, max_length=200)


def _optional_positive_int(value: object, field_name: str) -> int | None:
    if value is None:
        return None
    return _patch_positive_int(value, field_name)


def _optional_non_negative_int(value: object, field_name: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{field_name} must be a non-negative integer, got {value!r}")
    return value


def _optional_number(value: object, field_name: str) -> float | None:
    if value is None:
        return None
    return _patch_number(value, field_name)


def _optional_positive_duration(value: object, field_name: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{field_name} must be a positive integer, got {value!r}")
    return value


def _normalise_sport(value: object) -> str:
    sport = _patch_text(value, "workout sport")
    if sport in CATEGORY_ORDER:
        return sport
    category = category_for_activity_type(sport)
    if category == "other" and sport.strip().lower() != "other":
        raise ValueError(
            f"workout sport must be one of {sorted(CATEGORY_ORDER)} or a recognised "
            f"activity type, got {sport!r}"
        )
    return category


def _coerce_intensity(value: object) -> dict[str, Any]:
    if value is None:
        return {}
    item = _patch_mapping(value, "intensity", _PLAN_INTENSITY_KEYS)
    return {
        "intensity_method": _bounded_optional_text(item.get("method"), "intensity method"),
        "intensity_scale": _bounded_optional_text(item.get("scale"), "intensity scale"),
        "intensity_unit": _bounded_optional_text(item.get("unit"), "intensity unit"),
        "intensity_min": _optional_number(item.get("min"), "intensity min"),
        "intensity_max": _optional_number(item.get("max"), "intensity max"),
    }


def _coerce_plan_target_v2(value: object) -> PlanTarget:
    item = _patch_mapping(value, "plan target", _PLAN_TARGET_V2_KEYS)
    kind = _bounded_optional_text(item.get("kind"), "plan target kind")
    metric = _bounded_optional_text(item.get("metric"), "plan target metric")
    unit = _bounded_optional_text(item.get("unit"), "plan target unit")
    return PlanTarget(
        id=_optional_positive_int(item.get("id"), "plan target id"),
        kind=kind,
        distance_m=_optional_number(item.get("distance_m"), "distance_m"),
        duration_s=_optional_positive_duration(item.get("duration_s"), "duration_s"),
        ascent_m=_optional_number(item.get("ascent_m"), "ascent_m"),
        description=_bounded_optional_text(item.get("description"), "target description"),
        metric=metric,
        unit=unit,
        min_value=_optional_number(item.get("min"), "target min"),
        max_value=_optional_number(item.get("max"), "target max"),
        target_value=_optional_number(item.get("target"), "target value"),
    )


def _coerce_planned_workout_v2(value: object) -> PlannedWorkout:
    item = _patch_mapping(value, "planned workout", _PLAN_WORKOUT_STATE_KEYS)
    intensity = _coerce_intensity(item.get("intensity"))
    priority = item.get("priority")
    status = item.get("status")
    flexible = item.get("flexible", False)
    if not isinstance(flexible, bool):
        raise TypeError("flexible must be a boolean")
    return PlannedWorkout(
        id=_optional_positive_int(item.get("id"), "planned workout id"),
        scheduled_date=(
            None
            if item.get("scheduled_date") is None
            else _patch_date(item["scheduled_date"], "scheduled_date")
        ),
        sport=_normalise_sport(item.get("sport")),
        workout_type=_bounded_text(item.get("workout_type"), "workout_type"),
        purpose=_bounded_optional_text(item.get("purpose"), "workout purpose"),
        description=_bounded_optional_text(item.get("description"), "workout description"),
        priority="normal" if priority is None else _bounded_text(priority, "workout priority"),
        flexible=flexible,
        status="planned" if status is None else _bounded_text(status, "workout status"),
        activity_source=_bounded_optional_text(
            item.get("activity_source"), "activity_source", max_length=200
        ),
        external_activity_id=_bounded_optional_text(
            item.get("external_activity_id"), "external_activity_id", max_length=200
        ),
        link_method=_bounded_optional_text(item.get("link_method"), "link_method"),
        linked_at=_optional_datetime(item.get("linked_at"), "linked_at"),
        completion_method=_bounded_optional_text(
            item.get("completion_method"), "completion_method"
        ),
        distance_min_m=_optional_number(item.get("distance_min_m"), "distance_min_m"),
        distance_max_m=_optional_number(item.get("distance_max_m"), "distance_max_m"),
        duration_min_s=_optional_positive_duration(item.get("duration_min_s"), "duration_min_s"),
        duration_max_s=_optional_positive_duration(item.get("duration_max_s"), "duration_max_s"),
        ascent_min_m=_optional_number(item.get("ascent_min_m"), "ascent_min_m"),
        ascent_max_m=_optional_number(item.get("ascent_max_m"), "ascent_max_m"),
        **intensity,
    )


def _coerce_plan_week_v2(value: object) -> PlanWeek:
    item = _patch_mapping(value, "plan week", _PLAN_WEEK_V2_KEYS)
    raw_targets = item.get("targets", [])
    raw_workouts = item.get("workouts", [])
    if not isinstance(raw_targets, list):
        raise TypeError("plan week targets must be a list")
    if not isinstance(raw_workouts, list):
        raise TypeError("plan week workouts must be a list")
    if len(raw_targets) > _MAX_WEEK_TARGETS:
        raise ValueError(f"plan week may contain at most {_MAX_WEEK_TARGETS} targets")
    if len(raw_workouts) > _MAX_WEEK_WORKOUTS:
        raise ValueError(f"plan week may contain at most {_MAX_WEEK_WORKOUTS} workouts")
    recovery = item.get("recovery_week")
    if recovery is not None and not isinstance(recovery, bool):
        raise TypeError("recovery_week must be a boolean or None")
    return PlanWeek(
        id=_optional_positive_int(item.get("id"), "plan week id"),
        week_start=_patch_date(item.get("week_start"), "week_start"),
        block_id=_optional_positive_int(item.get("block_id"), "block_id"),
        block_index=_optional_non_negative_int(item.get("block_index"), "block_index"),
        purpose=_bounded_optional_text(item.get("purpose"), "week purpose"),
        outline=_bounded_optional_text(item.get("outline"), "week outline"),
        recovery_week=recovery,
        targets=[_coerce_plan_target_v2(target) for target in raw_targets],
        workouts=[_coerce_planned_workout_v2(workout) for workout in raw_workouts],
    )


def _coerce_training_block_v2(value: object) -> TrainingBlock:
    item = _patch_mapping(value, "training block", _PLAN_BLOCK_KEYS)
    return TrainingBlock(
        id=_optional_positive_int(item.get("id"), "training block id"),
        title=_bounded_text(item.get("title"), "training block title", max_length=200),
        phase=_bounded_optional_text(item.get("phase"), "training block phase"),
        purpose=_bounded_optional_text(item.get("purpose"), "training block purpose"),
        start_date=_patch_date(item.get("start_date"), "start_date"),
        end_date=_patch_date(item.get("end_date"), "end_date"),
    )


def _reject_create_activity_links(weeks: Sequence[object]) -> None:
    """Creation may not pre-seed activity links; use the explicit link API.

    Link state is audited transition data, not initial plan structure. Reject
    every supplied link field, including null values, so a caller cannot bypass
    activity existence and global-uniqueness validation through creation.
    """
    for week in weeks:
        if not isinstance(week, Mapping):
            continue
        raw_workouts = week.get("workouts", [])
        if not isinstance(raw_workouts, list):
            continue
        for workout in raw_workouts:
            if not isinstance(workout, Mapping):
                continue
            supplied = sorted(_ACTIVITY_LINK_KEYS.intersection(workout))
            if supplied:
                raise ValueError(
                    "create_training_plan_v2 cannot set activity link field(s) "
                    f"{supplied}; create the workout first and use "
                    "link_workout_activity"
                )


def _validate_complete_structure_payload(
    existing: TrainingPlan,
    blocks: Sequence[TrainingBlock],
    weeks: Sequence[PlanWeek],
) -> None:
    """Require a complete structural payload when replacing blocks/weeks.

    The v2 update surface is an explicit full replacement. To prevent a partial
    payload from silently deleting stable block, week, target or workout rows,
    every existing id must be supplied again. New items may omit ids.
    """
    existing_block_ids = {block.id for block in existing.blocks if block.id is not None}
    provided_block_ids = {block.id for block in blocks if block.id is not None}
    missing_blocks = existing_block_ids - provided_block_ids
    if missing_blocks:
        raise ValueError(
            "blocks replacement requires every existing block id; missing "
            f"{sorted(missing_blocks)}. Omit 'blocks'/'weeks' to keep the current structure."
        )

    existing_weeks = {week.id: week for week in existing.weeks if week.id is not None}
    provided_weeks = {week.id: week for week in weeks if week.id is not None}
    missing_weeks = set(existing_weeks) - set(provided_weeks)
    if missing_weeks:
        raise ValueError(
            "weeks replacement requires every existing week id; missing "
            f"{sorted(missing_weeks)}. Omit 'blocks'/'weeks' to keep the current structure."
        )
    existing_target_ids = {
        target.id for week in existing.weeks for target in week.targets if target.id is not None
    }
    provided_target_ids = {
        target.id for week in weeks for target in week.targets if target.id is not None
    }
    missing_targets = existing_target_ids - provided_target_ids
    if missing_targets:
        raise ValueError(
            "weeks replacement requires every existing target id; "
            f"missing {sorted(missing_targets)}"
        )
    existing_workout_ids = {
        workout.id for week in existing.weeks for workout in week.workouts if workout.id is not None
    }
    provided_workout_ids = {
        workout.id for week in weeks for workout in week.workouts if workout.id is not None
    }
    missing_workouts = existing_workout_ids - provided_workout_ids
    if missing_workouts:
        raise ValueError(
            "weeks replacement requires every existing workout id; "
            f"missing {sorted(missing_workouts)}"
        )


def _duplicate_stable_id_errors(plan: TrainingPlan) -> list[str]:
    errors: list[str] = []

    def check(label: str, ids: list[int | None]) -> None:
        seen: set[int] = set()
        duplicates: set[int] = set()
        for item_id in ids:
            if item_id is None:
                continue
            if item_id in seen:
                duplicates.add(item_id)
            seen.add(item_id)
        for item_id in sorted(duplicates):
            errors.append(f"duplicate {label} id={item_id}")

    check("training block", [block.id for block in plan.blocks])
    check("plan week", [week.id for week in plan.weeks])
    check(
        "plan target",
        [target.id for week in plan.weeks for target in week.targets],
    )
    check(
        "planned workout",
        [workout.id for week in plan.weeks for workout in week.workouts],
    )
    return errors


def _validate_plan_v2_limits(plan: TrainingPlan) -> None:
    if len(plan.weeks) > _MAX_PLAN_WEEKS:
        raise ValueError(f"plan may contain at most {_MAX_PLAN_WEEKS} weeks")
    if len(plan.blocks) > _MAX_PLAN_BLOCKS:
        raise ValueError(f"plan may contain at most {_MAX_PLAN_BLOCKS} blocks")
    duplicate_errors = _duplicate_stable_id_errors(plan)
    if duplicate_errors:
        raise ValueError("; ".join(duplicate_errors))
    for week in plan.weeks:
        assert week.week_start is not None
        for workout in week.workouts:
            if workout.scheduled_date is None:
                continue
            week_end = week.week_start + timedelta(days=6)
            if not (week.week_start <= workout.scheduled_date <= week_end):
                raise ValueError(
                    f"workout scheduled_date {workout.scheduled_date} must fall within "
                    f"its week {week.week_start}..{week_end}"
                )


@dataclass(frozen=True)
class PlanRevisionValidation:
    """Result of a non-persistent revision dry run."""

    plan_id: int
    expected_version: int
    current_version: int
    valid: bool
    errors: list[str]
    warnings: list[str]
    operations: list[dict[str, Any]]
    diff: dict[str, object]
    proposed_plan: TrainingPlan | None
    reassigned_activity_links: frozenset[tuple[str, str]] = frozenset()


@dataclass(frozen=True)
class PlanRevisionResult:
    """Result of an applied or idempotently replayed revision."""

    plan: TrainingPlan
    revision: PlanRevision
    warnings: list[str]
    idempotent_replay: bool = False


def _jsonable(value: object) -> object:
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_jsonable(item) for item in value]
    if isinstance(value, date | datetime):
        return value.isoformat()
    if is_dataclass(value) and not isinstance(value, type):
        return _jsonable(asdict(value))
    return value


def _revision_fingerprint(
    *,
    plan_id: int,
    expected_version: int,
    changes: object,
    reason: str,
    actor: str | None,
    source: str | None,
) -> str:
    canonical = json.dumps(
        _jsonable(
            {
                "plan_id": plan_id,
                "expected_version": expected_version,
                "changes": changes,
                "reason": reason,
                "actor": actor,
                "source": source,
            }
        ),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _target_input_payload(target: PlanTarget) -> dict[str, Any]:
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


def _workout_input_payload(workout: PlannedWorkout) -> dict[str, Any]:
    intensity: dict[str, Any] | None = None
    if workout.intensity_method is not None:
        intensity = {
            "method": workout.intensity_method,
            "scale": workout.intensity_scale,
            "unit": workout.intensity_unit,
            "min": workout.intensity_min,
            "max": workout.intensity_max,
        }
    return {
        "id": workout.id,
        "scheduled_date": (workout.scheduled_date.isoformat() if workout.scheduled_date else None),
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
        "linked_at": workout.linked_at.isoformat() if workout.linked_at else None,
        "completion_method": workout.completion_method,
        "distance_min_m": workout.distance_min_m,
        "distance_max_m": workout.distance_max_m,
        "duration_min_s": workout.duration_min_s,
        "duration_max_s": workout.duration_max_s,
        "ascent_min_m": workout.ascent_min_m,
        "ascent_max_m": workout.ascent_max_m,
        "intensity": intensity,
    }


def _week_input_payload(week: PlanWeek) -> dict[str, Any]:
    return {
        "id": week.id,
        "week_start": week.week_start.isoformat() if week.week_start else None,
        "block_id": week.block_id,
        "block_index": week.block_index,
        "purpose": week.purpose,
        "outline": week.outline,
        "recovery_week": week.recovery_week,
        "targets": [_target_input_payload(target) for target in week.targets],
        "workouts": [_workout_input_payload(workout) for workout in week.workouts],
    }


def _block_input_payload(block: TrainingBlock) -> dict[str, Any]:
    return {
        "id": block.id,
        "title": block.title,
        "phase": block.phase,
        "purpose": block.purpose,
        "start_date": block.start_date.isoformat() if block.start_date else None,
        "end_date": block.end_date.isoformat() if block.end_date else None,
    }


def _normalise_revision_operations(
    changes: object,
    existing: TrainingPlan,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Normalise accepted change shapes into a deterministic operation list."""
    errors: list[str] = []
    raw_operations: list[object]
    if isinstance(changes, Mapping):
        if "operations" in changes:
            siblings = set(changes) - {"operations"}
            if siblings:
                return [], [
                    f"changes cannot mix operations with sibling field(s): {sorted(siblings)}"
                ]
            raw_value = changes["operations"]
            if not isinstance(raw_value, list):
                return [], ["changes.operations must be a list"]
            raw_operations = list(raw_value)
        elif "op" in changes:
            raw_operations = [changes]
        else:
            raw_operations = []
            plan_patch = {
                key: changes[key] for key in ("title", "description", "goal_ids") if key in changes
            }
            if plan_patch:
                raw_operations.append({"op": "update_plan", **plan_patch})
            if "blocks" in changes or "weeks" in changes:
                raw_operations.append(
                    {
                        "op": "replace_structure",
                        "blocks": changes.get(
                            "blocks",
                            [_block_input_payload(block) for block in existing.blocks],
                        ),
                        "weeks": changes.get(
                            "weeks",
                            [_week_input_payload(week) for week in existing.weeks],
                        ),
                    }
                )
            unknown = set(changes) - _REVISION_DIRECT_PLAN_KEYS
            if unknown:
                errors.append(f"changes contains unknown field(s): {sorted(unknown)}")
    elif isinstance(changes, list | tuple):
        raw_operations = list(changes)
    else:
        return [], ["changes must be an object or a list of operations"]

    if not raw_operations and not errors:
        errors.append("changes must contain at least one operation")

    operations: list[dict[str, Any]] = []
    for index, raw in enumerate(raw_operations):
        if not isinstance(raw, Mapping):
            errors.append(f"operation[{index}] must be an object")
            continue
        operation = dict(raw)
        raw_name = operation.get("op")
        if not isinstance(raw_name, str) or not raw_name.strip():
            errors.append(f"operation[{index}] requires a non-blank op")
            continue
        canonical = _REVISION_OP_ALIASES.get(raw_name)
        if canonical is None:
            errors.append(f"operation[{index}] has unknown op {raw_name!r}")
            continue
        allowed = _REVISION_OP_KEYS[canonical]
        unknown = set(operation) - allowed
        if unknown:
            errors.append(
                f"operation[{index}] ({canonical}) contains unknown field(s): {sorted(unknown)}"
            )
            continue
        operation["op"] = canonical
        operations.append(operation)
    return operations, errors


def _operation_entity_id(operation: Mapping[str, Any], field: str) -> object:
    if field in operation:
        return operation[field]
    return operation.get("id")


def _find_week_index(plan: TrainingPlan, week_id: object) -> tuple[int, PlanWeek]:
    parsed_id = _patch_positive_int(week_id, "week_id")
    for index, week in enumerate(plan.weeks):
        if week.id == parsed_id:
            return index, week
    raise ValueError(f"week id={parsed_id} not found in plan id={plan.id}")


def _find_workout(
    plan: TrainingPlan, workout_id: object
) -> tuple[int, int, PlanWeek, PlannedWorkout]:
    parsed_id = _patch_positive_int(workout_id, "workout_id")
    for week_index, week in enumerate(plan.weeks):
        for workout_index, workout in enumerate(week.workouts):
            if workout.id == parsed_id:
                return week_index, workout_index, week, workout
    raise ValueError(f"workout id={parsed_id} not found in plan id={plan.id}")


def _find_target(plan: TrainingPlan, target_id: object) -> tuple[int, int, PlanWeek, PlanTarget]:
    parsed_id = _patch_positive_int(target_id, "target_id")
    for week_index, week in enumerate(plan.weeks):
        for target_index, target in enumerate(week.targets):
            if target.id == parsed_id:
                return week_index, target_index, week, target
    raise ValueError(f"target id={parsed_id} not found in plan id={plan.id}")


def _bind_week_workouts(plan: TrainingPlan, week: PlanWeek) -> PlanWeek:
    """Rebind coerced workout inputs to their proposed parent week."""
    return replace(
        week,
        workouts=[_workout_in_week(plan, workout, week) for workout in week.workouts],
    )


def _validate_week_ownership(plan: TrainingPlan, week: PlanWeek) -> None:
    block_ids = {block.id for block in plan.blocks if block.id is not None}
    if week.block_id is not None and week.block_id not in block_ids:
        raise ValueError(
            f"plan week references block id={week.block_id} that does not belong "
            f"to plan id={plan.id}"
        )
    if week.block_index is not None and week.block_index >= len(plan.blocks):
        raise ValueError(f"plan week block_index={week.block_index} is outside the plan block list")


def _replace_week(plan: TrainingPlan, index: int, week: PlanWeek) -> TrainingPlan:
    weeks = list(plan.weeks)
    weeks[index] = week
    return replace(plan, weeks=weeks)


def _workout_in_week(plan: TrainingPlan, workout: PlannedWorkout, week: PlanWeek) -> PlannedWorkout:
    return replace(
        workout,
        week_id=week.id,
        plan_id=plan.id,
        week_start=week.week_start,
    )


def _operation_payload(
    operation: Mapping[str, Any],
    key: str,
    *,
    excluded: frozenset[str],
) -> dict[str, Any]:
    nested = operation.get(key)
    if nested is not None:
        if not isinstance(nested, Mapping):
            raise TypeError(f"{key} must be an object")
        return dict(nested)
    return {field: value for field, value in operation.items() if field not in excluded}


def _guard_completed_workout(
    workout: PlannedWorkout, *, operation: str, allow_correction: bool
) -> None:
    if allow_correction:
        return
    if workout.status == "completed":
        raise ValueError(
            f"completed workout id={workout.id} cannot be changed by {operation}; "
            "use correct_completed_workout for an explicit audited correction"
        )
    if workout.activity_source is not None:
        raise ValueError(
            f"activity-linked workout id={workout.id} cannot be changed by "
            f"{operation}; unlink it first or use correct_completed_workout for "
            "an explicit audited correction"
        )


def _apply_revision_op(
    plan: TrainingPlan, operation: Mapping[str, Any], *, now: datetime
) -> tuple[TrainingPlan, int | None]:
    name = str(operation["op"])

    if name == "update_plan":
        updates: dict[str, Any] = {}
        if "title" in operation:
            updates["title"] = _bounded_text(
                operation["title"], "title", max_length=_MAX_PLAN_TITLE_LENGTH
            )
        if "description" in operation:
            updates["description"] = _bounded_optional_text(operation["description"], "description")
        if "goal_ids" in operation:
            raw_goals = operation["goal_ids"]
            if not isinstance(raw_goals, list):
                raise TypeError("goal_ids must be a list of integers")
            updates["goal_ids"] = [_patch_positive_int(goal_id, "goal id") for goal_id in raw_goals]
        if not updates:
            raise ValueError("update_plan requires at least one plan field")
        return replace(plan, **updates), None

    if name == "replace_structure":
        if "blocks" not in operation or "weeks" not in operation:
            raise ValueError("replace_structure requires blocks and weeks")
        raw_blocks = operation["blocks"]
        raw_weeks = operation["weeks"]
        if not isinstance(raw_blocks, list) or not isinstance(raw_weeks, list):
            raise TypeError("replace_structure blocks and weeks must be lists")
        blocks = [_coerce_training_block_v2(block) for block in raw_blocks]
        weeks = [_coerce_plan_week_v2(week) for week in raw_weeks]
        existing_block_ids = {block.id for block in plan.blocks if block.id is not None}
        existing_week_ids = {week.id for week in plan.weeks if week.id is not None}
        existing_target_week: dict[int, int | None] = {
            target.id: week.id
            for week in plan.weeks
            for target in week.targets
            if target.id is not None
        }
        existing_workout_ids = {
            workout.id for week in plan.weeks for workout in week.workouts if workout.id is not None
        }
        for block in blocks:
            if block.id is not None and block.id not in existing_block_ids:
                raise ValueError(
                    f"training block id={block.id} does not belong to plan id={plan.id}"
                )
        supplied_block_ids = {block.id for block in blocks if block.id is not None}
        for week in weeks:
            if week.id is not None and week.id not in existing_week_ids:
                raise ValueError(f"plan week id={week.id} does not belong to plan id={plan.id}")
            if week.block_id is not None and week.block_id not in supplied_block_ids:
                raise ValueError(
                    f"plan week references block id={week.block_id} that is not "
                    "part of the replacement"
                )
            if week.block_index is not None and week.block_index >= len(blocks):
                raise ValueError("plan week block_index is outside the block list")
            for target in week.targets:
                if target.id is not None:
                    if target.id not in existing_target_week:
                        raise ValueError(
                            f"plan target id={target.id} does not belong to plan id={plan.id}"
                        )
                    if existing_target_week[target.id] != week.id:
                        raise ValueError(
                            f"plan target id={target.id} does not belong to week id={week.id}"
                        )
            for workout in week.workouts:
                if workout.id is not None and workout.id not in existing_workout_ids:
                    raise ValueError(
                        f"planned workout id={workout.id} does not belong to plan id={plan.id}"
                    )
        bound_weeks = [_bind_week_workouts(plan, week) for week in weeks]
        return replace(plan, blocks=blocks, weeks=bound_weeks, structure_version=2), None

    if name == "reschedule_workout":
        week_index, _, week, workout = _find_workout(
            plan, _operation_entity_id(operation, "workout_id")
        )
        _guard_completed_workout(workout, operation=name, allow_correction=False)
        date_provided = "scheduled_date" in operation
        if date_provided:
            raw_date = operation.get("scheduled_date")
            scheduled_date = None if raw_date is None else _patch_date(raw_date, "scheduled_date")
        else:
            scheduled_date = workout.scheduled_date
        target_index = week_index
        target_week = week
        if operation.get("week_id") is not None:
            target_index, target_week = _find_week_index(plan, operation["week_id"])
        elif date_provided and scheduled_date is not None:
            for candidate_index, candidate in enumerate(plan.weeks):
                assert candidate.week_start is not None
                if (
                    candidate.week_start
                    <= scheduled_date
                    <= (candidate.week_start + timedelta(days=6))
                ):
                    target_index = candidate_index
                    target_week = candidate
                    break
            else:
                raise ValueError(f"no plan week contains scheduled_date {scheduled_date}")
        if scheduled_date is None and not workout.flexible:
            raise ValueError("undated reschedule requires a flexible workout")
        rescheduled = _workout_in_week(
            plan, replace(workout, scheduled_date=scheduled_date), target_week
        )
        weeks = list(plan.weeks)
        if target_index == week_index:
            workouts = list(week.workouts)
            workouts[_find_workout_position(week, workout.id)] = rescheduled
            weeks[week_index] = replace(week, workouts=workouts)
        else:
            source_workouts = [item for item in week.workouts if item.id != workout.id]
            target_workouts = list(target_week.workouts) + [rescheduled]
            weeks[week_index] = replace(week, workouts=source_workouts)
            weeks[target_index] = replace(target_week, workouts=target_workouts)
        return replace(plan, weeks=weeks), None

    if name in {"replace_workout", "update_workout", "correct_completed_workout"}:
        week_index, workout_index, week, workout = _find_workout(plan, operation.get("workout_id"))
        allow_correction = name == "correct_completed_workout"
        _guard_completed_workout(workout, operation=name, allow_correction=allow_correction)
        excluded = frozenset({"op", "workout_id", "workout", "patch"})
        if name == "replace_workout":
            payload = _operation_payload(operation, "workout", excluded=excluded)
            if not payload:
                raise ValueError("replace_workout requires a workout payload")
        else:
            payload = _workout_input_payload(workout)
            if "patch" in operation:
                patch = operation["patch"]
                if not isinstance(patch, Mapping):
                    raise TypeError("workout patch must be an object")
                patch_fields = dict(patch)
            else:
                patch_fields = {
                    key: value
                    for key, value in operation.items()
                    if key not in {"op", "workout_id", "patch"}
                }
            unknown = set(patch_fields) - _PLAN_WORKOUT_KEYS
            if unknown:
                raise ValueError(f"workout patch contains unknown field(s): {sorted(unknown)}")
            payload.update(patch_fields)
        payload["id"] = workout.id
        replacement = _workout_in_week(plan, _coerce_planned_workout_v2(payload), week)
        workouts = list(week.workouts)
        workouts[workout_index] = replacement
        updated_week = replace(week, workouts=workouts)
        return _replace_week(plan, week_index, updated_week), (
            workout.id if allow_correction and workout.id is not None else None
        )

    if name == "insert_workout":
        week_index, week = _find_week_index(plan, _operation_entity_id(operation, "week_id"))
        payload = _operation_payload(
            operation, "workout", excluded=frozenset({"op", "week_id", "workout", "position"})
        )
        if not payload:
            raise ValueError("insert_workout requires a workout payload")
        if payload.get("id") is not None:
            raise ValueError("insert_workout must not supply an id")
        inserted = _workout_in_week(plan, _coerce_planned_workout_v2(payload), week)
        workouts = list(week.workouts)
        position = operation.get("position")
        if position is None:
            workouts.append(inserted)
        else:
            parsed_position = _optional_non_negative_int(position, "position")
            assert parsed_position is not None
            workouts.insert(min(parsed_position, len(workouts)), inserted)
        return _replace_week(plan, week_index, replace(week, workouts=workouts)), None

    if name in {"cancel_workout", "delete_workout"}:
        week_index, workout_index, week, workout = _find_workout(plan, operation.get("workout_id"))
        _guard_completed_workout(workout, operation=name, allow_correction=False)
        workouts = list(week.workouts)
        if name == "cancel_workout":
            workouts[workout_index] = replace(workout, status="cancelled")
        else:
            workouts.pop(workout_index)
        return _replace_week(plan, week_index, replace(week, workouts=workouts)), None

    if name == "update_week":
        week_index, week = _find_week_index(plan, _operation_entity_id(operation, "week_id"))
        payload = _week_input_payload(week)
        if "patch" in operation:
            patch = operation["patch"]
            if not isinstance(patch, Mapping):
                raise TypeError("week patch must be an object")
            patch_fields = dict(patch)
        else:
            patch_fields = {
                key: value
                for key, value in operation.items()
                if key not in {"op", "week_id", "patch"}
            }
        unknown = set(patch_fields) - _PLAN_WEEK_V2_KEYS
        if unknown:
            raise ValueError(f"week patch contains unknown field(s): {sorted(unknown)}")
        if patch_fields.get("id") not in (None, week.id):
            raise ValueError("week patch cannot change the stable week id")
        payload.update(patch_fields)
        payload["id"] = week.id
        updated_week = _bind_week_workouts(plan, _coerce_plan_week_v2(payload))
        _validate_week_ownership(plan, updated_week)
        return _replace_week(plan, week_index, updated_week), None

    if name == "insert_week":
        payload = _operation_payload(operation, "week", excluded=frozenset({"op", "week"}))
        if not payload:
            raise ValueError("insert_week requires a week payload")
        if payload.get("id") is not None:
            raise ValueError("insert_week must not supply an id")
        inserted_week = _bind_week_workouts(plan, _coerce_plan_week_v2(payload))
        _validate_week_ownership(plan, inserted_week)
        return replace(plan, weeks=[*plan.weeks, inserted_week]), None

    if name == "delete_week":
        week_index, week = _find_week_index(plan, _operation_entity_id(operation, "week_id"))
        if any(
            workout.status == "completed" or workout.activity_source is not None
            for workout in week.workouts
        ):
            raise ValueError(
                f"week id={week.id} contains a completed or activity-linked workout "
                "and cannot be deleted"
            )
        weeks = list(plan.weeks)
        weeks.pop(week_index)
        return replace(plan, weeks=weeks), None

    if name in {"update_target", "delete_target"}:
        week_index, target_index, week, target = _find_target(
            plan, _operation_entity_id(operation, "target_id")
        )
        targets = list(week.targets)
        if name == "delete_target":
            targets.pop(target_index)
        else:
            payload = _target_input_payload(target)
            if "patch" in operation:
                patch = operation["patch"]
                if not isinstance(patch, Mapping):
                    raise TypeError("target patch must be an object")
                patch_fields = dict(patch)
            else:
                patch_fields = {
                    key: value
                    for key, value in operation.items()
                    if key not in {"op", "target_id", "patch"}
                }
            unknown = set(patch_fields) - _PLAN_TARGET_V2_KEYS
            if unknown:
                raise ValueError(f"target patch contains unknown field(s): {sorted(unknown)}")
            if patch_fields.get("id") not in (None, target.id):
                raise ValueError("target patch cannot change the stable target id")
            payload.update(patch_fields)
            payload["id"] = target.id
            targets[target_index] = _coerce_plan_target_v2(payload)
        return _replace_week(plan, week_index, replace(week, targets=targets)), None

    if name == "insert_target":
        week_index, week = _find_week_index(plan, _operation_entity_id(operation, "week_id"))
        payload = _operation_payload(
            operation, "target", excluded=frozenset({"op", "week_id", "target"})
        )
        if not payload:
            raise ValueError("insert_target requires a target payload")
        if payload.get("id") is not None:
            raise ValueError("insert_target must not supply an id")
        targets = [*week.targets, _coerce_plan_target_v2(payload)]
        return _replace_week(plan, week_index, replace(week, targets=targets)), None

    if name == "link_workout_activity":
        week_index, workout_index, week, workout = _find_workout(
            plan, _operation_entity_id(operation, "workout_id")
        )
        source = _bounded_text(operation.get("activity_source"), "activity_source")
        external_id = _bounded_text(operation.get("external_activity_id"), "external_activity_id")
        link_method = _bounded_text(operation.get("link_method", "explicit"), "link_method")
        if link_method not in _LINK_METHODS:
            raise ValueError(
                f"link_method must be one of {sorted(_LINK_METHODS)}, got {link_method!r}"
            )
        target_status = _bounded_text(operation.get("status", "completed"), "status")
        if link_method == "suggested":
            # Ambiguous suggestions must not change workout state.
            if target_status != "planned":
                raise ValueError(
                    "link_workout_activity with link_method='suggested' must use "
                    "status='planned'; only explicit or manual links may complete "
                    "a workout"
                )
            completion_method = None
        elif target_status not in {"completed", "modified"}:
            raise ValueError(
                "link_workout_activity status must be 'completed' or 'modified' "
                "unless link_method is 'suggested'"
            )
        else:
            completion_method = "linked_activity"
        if (
            workout.activity_source is not None
            and workout.external_activity_id is not None
            and (workout.activity_source != source or workout.external_activity_id != external_id)
        ):
            raise ValueError(
                f"workout id={workout.id} is already linked to activity "
                f"{workout.activity_source}:{workout.external_activity_id}; unlink it first"
            )
        if workout.activity_source == source and workout.external_activity_id == external_id:
            raise ValueError(
                f"workout id={workout.id} is already linked to activity {source}:{external_id}"
            )
        linked = replace(
            workout,
            status=target_status,
            activity_source=source,
            external_activity_id=external_id,
            link_method=link_method,
            linked_at=now,
            completion_method=completion_method,
        )
        workouts = list(week.workouts)
        workouts[workout_index] = linked
        return _replace_week(plan, week_index, replace(week, workouts=workouts)), workout.id

    if name == "unlink_workout_activity":
        week_index, workout_index, week, workout = _find_workout(
            plan, _operation_entity_id(operation, "workout_id")
        )
        if workout.activity_source is None:
            raise ValueError(f"workout id={workout.id} has no linked activity")
        unlinked = replace(
            workout,
            status="planned",
            activity_source=None,
            external_activity_id=None,
            link_method=None,
            linked_at=None,
            completion_method=None,
        )
        workouts = list(week.workouts)
        workouts[workout_index] = unlinked
        return _replace_week(plan, week_index, replace(week, workouts=workouts)), workout.id

    if name == "update_workout_status":
        week_index, workout_index, week, workout = _find_workout(
            plan, _operation_entity_id(operation, "workout_id")
        )
        target_status = _bounded_text(operation.get("status"), "status")
        if target_status not in _WORKOUT_STATUSES:
            raise ValueError(
                f"workout status must be one of {sorted(_WORKOUT_STATUSES)}, got {target_status!r}"
            )
        untracked = operation.get("untracked", False)
        if not isinstance(untracked, bool):
            raise TypeError("untracked must be a boolean")
        if target_status in {"completed", "modified"}:
            if workout.activity_source is not None:
                if untracked:
                    raise ValueError("a linked workout cannot be marked as an untracked completion")
                completion_method = "linked_activity"
            elif workout.completion_method == "manual_untracked" or untracked:
                completion_method = "manual_untracked"
            else:
                raise ValueError(
                    f"workout id={workout.id} has no linked activity; setting "
                    f"status={target_status!r} requires untracked=True for an "
                    "explicit manual completion"
                )
        else:
            if workout.activity_source is not None:
                raise ValueError(
                    f"workout id={workout.id} is linked to an activity; unlink it "
                    f"before changing status to {target_status!r}"
                )
            if untracked:
                raise ValueError("untracked is only valid for completed or modified status")
            completion_method = None
        updated = replace(
            workout,
            status=target_status,
            completion_method=completion_method,
        )
        workouts = list(week.workouts)
        workouts[workout_index] = updated
        return _replace_week(plan, week_index, replace(week, workouts=workouts)), workout.id

    raise ValueError(f"unsupported operation {name!r}")


def _find_workout_position(week: PlanWeek, workout_id: int | None) -> int:
    for index, workout in enumerate(week.workouts):
        if workout.id == workout_id:
            return index
    raise ValueError(f"workout id={workout_id} not found in week id={week.id}")


def _apply_revision_operations(
    plan: TrainingPlan,
    operations: Sequence[Mapping[str, Any]],
    *,
    now: datetime,
) -> tuple[
    TrainingPlan,
    list[str],
    dict[int, tuple[int | None, date | None, dict[str, Any]]],
    frozenset[int],
]:
    current = plan
    errors: list[str] = []
    corrected_states: dict[int, tuple[int | None, date | None, dict[str, Any]]] = {}
    protected_ids = set(_protected_workout_state(plan))
    protected_states: dict[int, tuple[int | None, date | None, dict[str, Any]] | None] = {
        workout_id: state for workout_id, state in _workout_state_by_id(plan).items()
    }
    tainted_ids: set[int] = set()
    for index, operation in enumerate(operations):
        try:
            current, corrected_id = _apply_revision_op(current, operation, now=now)
        except (TypeError, ValueError) as exc:
            errors.append(f"operation[{index}] ({operation['op']}): {exc}")
            continue
        states = (
            _workout_state_by_id(current) if (corrected_id is not None or protected_ids) else {}
        )
        if corrected_id is not None:
            state = states.get(corrected_id)
            if state is not None:
                corrected_states[corrected_id] = state
        # A later explicit correction must not launder an earlier structural
        # edit to the same protected workout: every protected-state change has
        # to come from an operation that explicitly targets that workout.
        for workout_id in protected_ids:
            previous_state = protected_states.get(workout_id)
            updated_state = states.get(workout_id)
            if updated_state == previous_state:
                continue
            protected_states[workout_id] = updated_state
            if corrected_id != workout_id:
                tainted_ids.add(workout_id)
    return current, errors, corrected_states, frozenset(tainted_ids)


def _activity_link_owners(plan: TrainingPlan) -> dict[tuple[str, str], int | None]:
    """Map each linked activity identity to its owning workout id."""
    owners: dict[tuple[str, str], int | None] = {}
    for week in plan.weeks:
        for workout in week.workouts:
            if workout.activity_source is None or workout.external_activity_id is None:
                continue
            owners[(workout.activity_source, workout.external_activity_id)] = workout.id
    return owners


def _reassigned_activity_links(
    before: TrainingPlan, after: TrainingPlan
) -> frozenset[tuple[str, str]]:
    """Identities whose owning workout changed (or was removed) in a revision.

    Used so a single audited revision can unlink a mistaken activity from one
    workout and link it to the correct workout without tripping the transient
    database-level uniqueness check against the still-linked old row.
    """
    before_owners = _activity_link_owners(before)
    after_owners = _activity_link_owners(after)
    return frozenset(
        identity for identity, owner in before_owners.items() if after_owners.get(identity) != owner
    )


def _workout_state_by_id(
    plan: TrainingPlan,
) -> dict[int, tuple[int | None, date | None, dict[str, Any]]]:
    states: dict[int, tuple[int | None, date | None, dict[str, Any]]] = {}
    for week in plan.weeks:
        for workout in week.workouts:
            if workout.id is None:
                continue
            states[workout.id] = (
                week.id,
                week.week_start,
                _workout_input_payload(workout),
            )
    return states


def _protected_workout_state(
    plan: TrainingPlan,
) -> dict[int, tuple[int | None, date | None, dict[str, Any]]]:
    """Snapshot workouts that revisions must not silently mutate or remove.

    Completed workouts are protected so an audited correction stays explicit.
    Activity-linked workouts are protected regardless of status so a linked
    ``modified`` session cannot be deleted, moved or rewritten by a destructive
    structural revision. Explicit link, unlink, status and correction
    operations supply their own expected state.
    """
    states: dict[int, tuple[int | None, date | None, dict[str, Any]]] = {}
    for week in plan.weeks:
        for workout in week.workouts:
            if workout.id is None:
                continue
            if workout.status != "completed" and workout.activity_source is None:
                continue
            states[workout.id] = (
                week.id,
                week.week_start,
                _workout_input_payload(workout),
            )
    return states


def _protected_workout_errors(
    before: TrainingPlan,
    after: TrainingPlan,
    *,
    corrected_states: Mapping[int, tuple[int | None, date | None, dict[str, Any]]],
    tainted_ids: frozenset[int] = frozenset(),
) -> list[str]:
    before_workouts = _protected_workout_state(before)
    before_by_id = {
        workout.id: workout
        for week in before.weeks
        for workout in week.workouts
        if workout.id is not None
    }
    after_workouts = _workout_state_by_id(after)
    errors: list[str] = []
    for workout_id, before_state in before_workouts.items():
        label = "completed" if before_by_id[workout_id].status == "completed" else "activity-linked"
        after_state = after_workouts.get(workout_id)
        expected_state = corrected_states.get(workout_id)
        error: str | None = None
        if expected_state is not None:
            if after_state != expected_state:
                error = (
                    f"{label} workout id={workout_id} can only be changed by its "
                    "explicit correction operation"
                )
        elif after_state is None:
            error = (
                f"{label} workout id={workout_id} cannot be removed; use "
                "correct_completed_workout for an explicit audited correction"
            )
        else:
            before_week_id, before_week_start, before_payload = before_state
            after_week_id, after_week_start, after_payload = after_state
            if before_week_id != after_week_id or before_week_start != after_week_start:
                error = (
                    f"{label} workout id={workout_id} cannot be moved to another "
                    "week or have its parent week rescheduled; use "
                    "correct_completed_workout for an explicit audited correction"
                )
            elif before_payload != after_payload:
                error = (
                    f"{label} workout id={workout_id} cannot be silently modified; "
                    "use correct_completed_workout for an explicit audited correction"
                )
        if error is not None:
            errors.append(error)
        elif workout_id in tainted_ids:
            # The final state matched an explicit correction, but an earlier
            # non-correction operation changed this protected workout.
            errors.append(
                f"{label} workout id={workout_id} can only be changed by its "
                "explicit correction operation"
            )
    return errors


def _normalise_feeling_timestamp(timestamp: datetime) -> datetime:
    if timestamp.tzinfo is None:
        return timestamp.replace(tzinfo=UTC)
    return timestamp


def _canonical_feeling_timestamp(timestamp: datetime | None) -> str | None:
    if timestamp is None:
        return None
    return _normalise_feeling_timestamp(timestamp).astimezone(UTC).isoformat()


def _feeling_request_fingerprint(
    *,
    energy: int | None,
    sleep_quality: int | None,
    soreness: int | None,
    stress: int | None,
    motivation: int | None,
    note: str | None,
    timestamp: datetime | None,
) -> str:
    """Hash the request shape, not the resolved clock time.

    An omitted timestamp stays ``None`` in the fingerprint so retrying the
    same request after a timeout matches even though the effective
    timestamp would otherwise differ.
    """
    payload = {
        "energy": energy,
        "sleep_quality": sleep_quality,
        "soreness": soreness,
        "stress": stress,
        "motivation": motivation,
        "note": note,
        "timestamp": _canonical_feeling_timestamp(timestamp),
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _feeling_rating(value: object, field_name: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{field_name} must be an integer in 1..5, got {value!r}")
    if not (1 <= value <= 5):
        raise ValueError(f"{field_name} must be in 1..5, got {value}")
    return value


def _feeling_patch_note(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError(f"note must be a string, got {value!r}")
    if not value.strip():
        raise ValueError("note must be non-blank; use null to clear it")
    return value


def _feeling_patch_timestamp(value: object) -> datetime:
    if isinstance(value, datetime):
        return _normalise_feeling_timestamp(value)
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError as exc:
            raise ValueError(f"invalid timestamp: {value!r}") from exc
        return _normalise_feeling_timestamp(parsed)
    raise ValueError(f"timestamp must be an ISO-8601 datetime, got {value!r}")


def _patch_mapping(value: object, field_name: str, allowed: frozenset[str]) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise TypeError(f"{field_name} must be an object, got {value!r}")
    unknown = set(value) - allowed
    if unknown:
        raise ValueError(
            f"{field_name} contains unknown field(s): {sorted(unknown)}; allowed: {sorted(allowed)}"
        )
    return value


def _patch_text(value: object, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string, got {value!r}")
    return value


def _patch_optional_text(value: object, field_name: str) -> str | None:
    if value is None:
        return None
    return _patch_text(value, field_name)


def _patch_text_list(value: object, field_name: str) -> list[str]:
    if not isinstance(value, list):
        raise TypeError(f"{field_name} must be a list of strings, got {value!r}")
    return [_patch_text(item, f"{field_name} item") for item in value]


def _patch_weekday_list(value: object, field_name: str) -> list[str]:
    items = _patch_text_list(value, field_name)
    weekdays = {
        "monday",
        "tuesday",
        "wednesday",
        "thursday",
        "friday",
        "saturday",
        "sunday",
    }
    for item in items:
        if item not in weekdays:
            raise ValueError(f"{field_name} item must be one of {sorted(weekdays)}, got {item!r}")
    if len(items) != len(set(items)):
        raise ValueError(f"{field_name} must not contain duplicates")
    return items


def _patch_date(value: object, field_name: str) -> date:
    if type(value) is date:
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value)
        except ValueError as exc:
            raise ValueError(f"invalid {field_name}: {value!r}") from exc
    raise ValueError(f"{field_name} must be a YYYY-MM-DD date, got {value!r}")


def _optional_datetime(value: object, field_name: str) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError as exc:
            raise ValueError(f"invalid {field_name}: {value!r}") from exc
    else:
        raise TypeError(f"{field_name} must be an ISO datetime or None, got {value!r}")
    if parsed.tzinfo is None:
        raise ValueError(f"{field_name} must be timezone-aware")
    return parsed


def _patch_number(value: object, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise TypeError(f"{field_name} must be a number, got {value!r}")
    return float(value)


def _patch_positive_int(value: object, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{field_name} must be a positive integer, got {value!r}")
    return value


def _created_distance_measurement(
    caller_distance_m: float | None,
    route: GpxRoute | None,
    *,
    goal_type: str,
) -> tuple[float | None, str | None]:
    """Resolve the effective distance and its origin for a new goal.

    Matches the legacy precedence exactly: a GPX distance wins, including a
    zero-length route for race goals, and the caller value is the fallback.
    The caller value is retained separately as the official measurement.
    """
    if (
        route is not None
        and route.distance_m is not None
        and (route.distance_m > 0 or goal_type == "race")
    ):
        return route.distance_m, "gpx"
    if caller_distance_m is not None:
        return caller_distance_m, "official"
    return None, None


def _created_ascent_measurement(
    caller_ascent_m: float | None,
    route: GpxRoute | None,
) -> tuple[float | None, str | None]:
    """Resolve the effective ascent and its origin for a new goal.

    ``route.ascent_m is None`` means the GPX carried no elevation data, so the
    caller value is preserved. A present parsed ascent always wins.
    """
    if route is not None and route.ascent_m is not None:
        return route.ascent_m, "gpx"
    if caller_ascent_m is not None:
        return caller_ascent_m, "official"
    return None, None


def _validate_performance_goal(goal: Goal) -> None:
    """Validate the explicit whole-activity benchmark on a new write.

    Kept out of ``Goal.__post_init__`` so legacy performance rows that were
    saved before the benchmark contract remain readable; only new writes and
    benchmark-field patches are required to supply the complete definition.
    """
    if goal.goal_type != "performance":
        return
    if goal.distance_m is None or goal.distance_m <= 0:
        raise ValueError("performance goals require a positive distance_m benchmark")
    if goal.category is None:
        raise ValueError("performance goals require an explicit category")
    if goal.target_time_s is None:
        raise ValueError("performance goals require target_time_s")
    if goal.period is None:
        raise ValueError("performance goals require a period")
    if goal.period == "once" and goal.effective_start is None:
        raise ValueError("one-off performance goals require effective_start")


def _coerce_availability(value: object) -> AvailabilityWindow:
    item = _patch_mapping(value, "availability item", _AVAILABILITY_KEYS)
    if "day" not in item:
        raise ValueError("availability item requires day")
    min_duration = item.get("min_duration_s")
    max_duration = item.get("max_duration_s")
    return AvailabilityWindow(
        day=_patch_text(item["day"], "availability day"),
        min_duration_s=(
            None if min_duration is None else _patch_positive_int(min_duration, "min_duration_s")
        ),
        max_duration_s=(
            None if max_duration is None else _patch_positive_int(max_duration, "max_duration_s")
        ),
    )


def _coerce_zone(value: object) -> TrainingZone:
    if isinstance(value, TrainingZone):
        return value
    item = _patch_mapping(value, "zone", _ZONE_KEYS)
    missing = {
        "zone_type",
        "method",
        "unit",
        "lower_bound",
        "upper_bound",
        "source",
        "effective_date",
    } - set(item)
    if missing:
        raise ValueError(f"zone requires field(s): {sorted(missing)}")
    return TrainingZone(
        zone_type=_patch_text(item["zone_type"], "zone_type"),
        method=_patch_text(item["method"], "zone method"),
        unit=_patch_text(item["unit"], "zone unit"),
        lower_bound=_patch_number(item["lower_bound"], "lower_bound"),
        upper_bound=_patch_number(item["upper_bound"], "upper_bound"),
        source=_patch_text(item["source"], "zone source"),
        effective_date=_patch_date(item["effective_date"], "zone effective_date"),
        description=_patch_optional_text(item.get("description"), "zone description"),
    )


def _coerce_hrv_reference(value: object) -> HrvReference:
    if isinstance(value, HrvReference):
        return value
    item = _patch_mapping(value, "hrv reference", _HRV_REFERENCE_KEYS)
    missing = {
        "source",
        "unit",
        "measurement_type",
        "reference_kind",
        "lower_bound",
        "upper_bound",
        "effective_date",
    } - set(item)
    if missing:
        raise ValueError(f"hrv reference requires field(s): {sorted(missing)}")
    return HrvReference(
        source=_patch_text(item["source"], "hrv reference source"),
        unit=_patch_text(item["unit"], "hrv reference unit"),
        measurement_type=_patch_text(item["measurement_type"], "hrv reference measurement_type"),
        reference_kind=_patch_text(item["reference_kind"], "hrv reference reference_kind"),
        lower_bound=_patch_number(item["lower_bound"], "lower_bound"),
        upper_bound=_patch_number(item["upper_bound"], "upper_bound"),
        effective_date=_patch_date(item["effective_date"], "hrv reference effective_date"),
        description=_patch_optional_text(item.get("description"), "hrv reference description"),
    )


def _coerce_coaching_preferences(
    value: object, current: CoachingPreferences
) -> CoachingPreferences:
    if value is None:
        return CoachingPreferences()
    item = _patch_mapping(value, "coaching_preferences", _COACHING_PATCH_KEYS)
    conservative = current.conservative_progression
    planning_detail = current.planning_detail
    if "conservative_progression" in item:
        raw = item["conservative_progression"]
        if raw is None:
            conservative = None
        elif isinstance(raw, bool):
            conservative = raw
        else:
            raise ValueError("conservative_progression must be a boolean or None")
    if "planning_detail" in item:
        raw_detail = item["planning_detail"]
        planning_detail = None if raw_detail is None else _patch_text(raw_detail, "planning_detail")
    return CoachingPreferences(
        conservative_progression=conservative,
        planning_detail=planning_detail,
    )


def _apply_profile_patch(current: AthleteProfile, patch: Mapping[str, Any]) -> AthleteProfile:
    item = _patch_mapping(patch, "patch", _PROFILE_PATCH_KEYS)
    if not item:
        raise ValueError("patch must contain at least one field")

    primary_sport = current.primary_sport
    if "primary_sport" in item:
        primary_sport = _patch_optional_text(item["primary_sport"], "primary_sport")

    def _list_field(key: str, current_value: list[str]) -> list[str]:
        if key not in item:
            return current_value
        if item[key] is None:
            return []
        return _patch_text_list(item[key], key)

    def _weekday_field(key: str, current_value: list[str]) -> list[str]:
        if key not in item:
            return current_value
        if item[key] is None:
            return []
        return _patch_weekday_list(item[key], key)

    availability = current.availability
    if "availability" in item:
        raw_availability = item["availability"]
        if raw_availability is None:
            availability = []
        elif isinstance(raw_availability, list):
            availability = [_coerce_availability(entry) for entry in raw_availability]
        else:
            raise ValueError("availability must be a list or null")

    coaching = current.coaching_preferences
    if "coaching_preferences" in item:
        coaching = _coerce_coaching_preferences(item["coaching_preferences"], coaching)

    zones = current.zones
    if "zones" in item:
        raw_zones = item["zones"]
        if raw_zones is None:
            zones = []
        elif isinstance(raw_zones, list):
            zones = [_coerce_zone(entry) for entry in raw_zones]
        else:
            raise ValueError("zones must be a list or null")

    hrv_references = current.hrv_references
    if "hrv_references" in item:
        raw_refs = item["hrv_references"]
        if raw_refs is None:
            hrv_references = []
        elif isinstance(raw_refs, list):
            hrv_references = [_coerce_hrv_reference(entry) for entry in raw_refs]
        else:
            raise ValueError("hrv_references must be a list or null")

    return AthleteProfile(
        id=current.id,
        version=current.version,
        primary_sport=primary_sport,
        secondary_sports=_list_field("secondary_sports", current.secondary_sports),
        terrain_preferences=_list_field("terrain_preferences", current.terrain_preferences),
        preferred_long_run_days=_weekday_field(
            "preferred_long_run_days", current.preferred_long_run_days
        ),
        available_days=_weekday_field("available_days", current.available_days),
        availability=availability,
        strength_equipment=_list_field("strength_equipment", current.strength_equipment),
        coaching_preferences=coaching,
        zones=zones,
        hrv_references=hrv_references,
        created_at=current.created_at,
        updated_at=current.updated_at,
    )


def _apply_constraint_patch(
    current: TrainingConstraint, patch: Mapping[str, Any]
) -> TrainingConstraint:
    item = _patch_mapping(patch, "patch", _CONSTRAINT_PATCH_KEYS)
    if not item:
        raise ValueError("patch must contain at least one field")

    constraint_type = current.constraint_type
    if "constraint_type" in item:
        constraint_type = _patch_text(item["constraint_type"], "constraint_type")
    scope = current.scope
    if "scope" in item:
        scope = _patch_optional_text(item["scope"], "scope")
    notes = current.notes
    if "notes" in item:
        notes = _patch_optional_text(item["notes"], "notes")
    start_date = current.start_date
    if "start_date" in item:
        start_date = _patch_date(item["start_date"], "start_date")
    end_date = current.end_date
    if "end_date" in item:
        end_date = _patch_date(item["end_date"], "end_date")

    return TrainingConstraint(
        id=current.id,
        constraint_type=constraint_type,
        scope=scope,
        notes=notes,
        start_date=start_date,
        end_date=end_date,
        archived_at=current.archived_at,
        version=current.version,
        created_at=current.created_at,
        updated_at=current.updated_at,
    )


class PlanningService:
    """Application service for goals, plans, and feelings."""

    def __init__(
        self,
        *,
        repository: _PlanningRepository,
        gpx_parser: _GpxParserPort,
        tz: ZoneInfo,
        clock: _Clock | None = None,
        progress_source: _ProgressSummarySource | None = None,
    ) -> None:
        self._repository = repository
        self._gpx_parser = gpx_parser
        self._tz = tz
        self._clock: _Clock = clock or SystemClock()
        self._progress_source = progress_source

    # ------------------------------------------------------------------
    # Goals
    # ------------------------------------------------------------------

    async def create_goal(
        self,
        *,
        event: str,
        target_date: date | None,
        distance_m: float | None,
        ascent_m: float | None,
        status: str,
        gpx_xml: str | None,
        goal_type: str = "race",
        priority: str | None = None,
        effective_start: date | None = None,
        notes: str | None = None,
        category: str | None = None,
        terrain: str | None = None,
        target_time_s: int | None = None,
        completion_objective: str | None = None,
        event_url: str | None = None,
        metric: str | None = None,
        unit: str | None = None,
        period: str | None = None,
        target_min: float | None = None,
        target_max: float | None = None,
    ) -> Goal:
        """Create a goal, legacy race-only or typed.

        Legacy race callers keep the original keyword surface and default
        ``goal_type='race'``. Caller-supplied distance/ascent are preserved as
        ``official_distance_m``/``official_ascent_m`` while the effective
        ``distance_m``/``ascent_m`` keep the historical precedence: a GPX
        distance overrides the caller (a zero-length GPX does so only for race
        goals), and a parsed ascent overrides only when present. The origins of
        the effective values are recorded in ``distance_source``/``ascent_source``.
        """
        route: GpxRoute | None = None
        if gpx_xml is not None:
            route = self._gpx_parser.parse(gpx_xml)
        effective_distance, distance_source = _created_distance_measurement(
            distance_m, route, goal_type=goal_type
        )
        effective_ascent, ascent_source = _created_ascent_measurement(ascent_m, route)
        now = self._clock.now(self._tz)
        goal = Goal(
            event=event,
            target_date=target_date,
            distance_m=effective_distance,
            ascent_m=effective_ascent,
            official_distance_m=distance_m,
            official_ascent_m=ascent_m,
            distance_source=distance_source,
            ascent_source=ascent_source,
            status=status,
            gpx_xml=gpx_xml,
            route=route,
            created_at=now,
            updated_at=now,
            goal_type=goal_type,
            priority=priority,
            effective_start=effective_start,
            notes=_patch_optional_text(notes, "notes"),
            category=category,
            terrain=_patch_optional_text(terrain, "terrain"),
            target_time_s=target_time_s,
            completion_objective=_patch_optional_text(completion_objective, "completion_objective"),
            event_url=_patch_optional_text(event_url, "event_url"),
            metric=metric,
            unit=unit,
            period=period,
            target_min=target_min,
            target_max=target_max,
        )
        _validate_performance_goal(goal)
        return await self._repository.save_goal(goal)

    async def update_goal(
        self,
        goal_id: int,
        *,
        event: str | None = None,
        target_date: date | None = None,
        distance_m: float | None = None,
        ascent_m: float | None = None,
        status: str | None = None,
        gpx_xml: str | None = None,
    ) -> Goal:
        """Update legacy race fields on an existing goal.

        Missing goals surface as ``NotFoundError``. Typed goal fields are
        copied unchanged, so a race-only patch can never erase a typed
        volume/consistency goal's metric, period or target range. The merge is
        re-applied to the latest active row inside one transaction when the
        repository supports it, so concurrent patches do not lose fields.
        """
        await self._require_goal(goal_id)
        parsed_route = self._gpx_parser.parse(gpx_xml) if gpx_xml is not None else None

        def apply(current: Goal) -> Goal:
            route: GpxRoute | None
            new_distance: float | None
            new_ascent: float | None
            official_distance: float | None
            official_ascent: float | None
            distance_source: str | None
            ascent_source: str | None
            if parsed_route is not None:
                route = parsed_route
                new_distance = route.distance_m
                distance_source = None if new_distance is None else "gpx"
                if route.ascent_m is not None:
                    new_ascent = route.ascent_m
                    ascent_source = "gpx"
                else:
                    new_ascent = current.ascent_m if ascent_m is None else ascent_m
                    ascent_source = current.ascent_source if ascent_m is None else "official"
                official_distance = (
                    current.official_distance_m if distance_m is None else distance_m
                )
                official_ascent = current.official_ascent_m if ascent_m is None else ascent_m
            else:
                route = current.route
                new_distance = current.distance_m if distance_m is None else distance_m
                official_distance = (
                    current.official_distance_m if distance_m is None else distance_m
                )
                distance_source = current.distance_source if distance_m is None else "official"
                new_ascent = current.ascent_m if ascent_m is None else ascent_m
                official_ascent = current.official_ascent_m if ascent_m is None else ascent_m
                ascent_source = current.ascent_source if ascent_m is None else "official"
            return replace(
                current,
                event=current.event if event is None else event,
                target_date=current.target_date if target_date is None else target_date,
                distance_m=new_distance,
                ascent_m=new_ascent,
                official_distance_m=official_distance,
                official_ascent_m=official_ascent,
                distance_source=distance_source,
                ascent_source=ascent_source,
                status=current.status if status is None else status,
                gpx_xml=current.gpx_xml if gpx_xml is None else gpx_xml,
                route=route,
                updated_at=self._clock.now(self._tz),
            )

        return await self._repository.update_goal_atomic(goal_id, apply)

    async def update_goal_typed(
        self,
        goal_id: int,
        *,
        patch: Mapping[str, Any],
    ) -> Goal:
        """Apply a typed goal patch with explicit null clears.

        Omitted keys keep their value; a present ``None`` clears an
        optional field. ``distance_m``/``ascent_m`` keep the legacy meaning:
        they set the effective measurement and, unless ``official_distance_m``/
        ``official_ascent_m`` is supplied in the same patch, its official record.
        The explicit official keys change only the caller-supplied official
        measurement and leave the effective value and its source untouched, so a
        GPX-derived effective value is never silently relabeled. Unknown keys,
        invalid metrics/units and target ranges are rejected before
        persistence. The patch is re-applied to
        the latest active row inside one transaction when the repository
        supports it, so concurrent patches to disjoint fields are preserved
        and a concurrently deleted goal is never resurrected.
        """
        await self._require_goal(goal_id)
        item = _patch_mapping(patch, "patch", _GOAL_PATCH_KEYS)
        if not item:
            raise ValueError("patch must contain at least one field")

        changes: dict[str, Any] = {}
        for key in (
            "goal_type",
            "status",
            "event",
            "priority",
            "notes",
            "category",
            "terrain",
            "completion_objective",
            "event_url",
            "metric",
            "unit",
            "period",
        ):
            if key not in item:
                continue
            raw = item[key]
            if key in {"event", "goal_type", "status"}:
                changes[key] = _patch_text(raw, key)
            else:
                changes[key] = _patch_optional_text(raw, key)

        if "target_date" in item:
            raw_date = item["target_date"]
            changes["target_date"] = (
                None if raw_date is None else _patch_date(raw_date, "target_date")
            )
        if "effective_start" in item:
            raw_start = item["effective_start"]
            changes["effective_start"] = (
                None if raw_start is None else _patch_date(raw_start, "effective_start")
            )
        for key in (
            "distance_m",
            "ascent_m",
            "official_distance_m",
            "official_ascent_m",
            "target_min",
            "target_max",
        ):
            if key in item:
                raw_number = item[key]
                changes[key] = None if raw_number is None else _patch_number(raw_number, key)
        if "target_time_s" in item:
            raw_duration = item["target_time_s"]
            changes["target_time_s"] = (
                None if raw_duration is None else _patch_positive_int(raw_duration, "target_time_s")
            )

        distance_patched = "distance_m" in item
        ascent_patched = "ascent_m" in item
        if distance_patched:
            # A caller-supplied distance is the official measurement unless the
            # patch labels a different official value explicitly.
            if "official_distance_m" not in item:
                changes["official_distance_m"] = changes["distance_m"]
            changes["distance_source"] = None if changes["distance_m"] is None else "official"
        if ascent_patched:
            if "official_ascent_m" not in item:
                changes["official_ascent_m"] = changes["ascent_m"]
            changes["ascent_source"] = None if changes["ascent_m"] is None else "official"

        if "gpx_xml" in item:
            raw_gpx = item["gpx_xml"]
            if raw_gpx is None:
                changes["gpx_xml"] = None
                changes["route"] = None
            else:
                parsed = self._gpx_parser.parse(_patch_text(raw_gpx, "gpx_xml"))
                changes["gpx_xml"] = raw_gpx
                changes["route"] = parsed
                # Zero-length GPX is not a usable typed distance; preserve the
                # existing distance instead of erasing a real benchmark.
                if parsed.distance_m is not None and parsed.distance_m > 0:
                    changes["distance_m"] = parsed.distance_m
                    changes["distance_source"] = "gpx"
                if parsed.ascent_m is not None:
                    changes["ascent_m"] = parsed.ascent_m
                    changes["ascent_source"] = "gpx"

        validate = "goal_type" in item or any(
            key in item
            for key in (
                "distance_m",
                "category",
                "target_time_s",
                "period",
                "effective_start",
            )
        )
        now = self._clock.now(self._tz)

        def apply(current: Goal) -> Goal:
            updated = replace(current, **changes, updated_at=now)
            if validate:
                _validate_performance_goal(updated)
            return updated

        return await self._repository.update_goal_atomic(goal_id, apply)

    async def delete_goal(self, goal_id: int) -> Goal:
        """Soft-delete a goal. Returns it for caller confirmation."""
        existing = await self._require_goal(goal_id)
        await self._repository.soft_delete_goal(goal_id)
        now = self._clock.now(self._tz)
        return replace(existing, deleted_at=now, updated_at=now)

    async def get_goal(self, goal_id: int, *, include_route: bool = False) -> Goal:
        """Fetch a goal. Returns ``NotFoundError`` when missing."""
        return await self._require_goal(goal_id)

    async def list_goals(
        self,
        *,
        status: str | None = None,
        goal_type: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[Goal]:
        """List active (non-soft-deleted) goals with bounded pagination.

        ``limit`` and ``offset`` are forwarded to the repository SQL so
        pagination happens at the database layer; no in-memory slice.
        ``offset`` must be non-negative; ``limit`` must be positive and
        within the repository-defined bounded range.
        """
        if offset < 0:
            raise ValueError(f"offset must be non-negative, got {offset}")
        kwargs = _repo_kwargs(
            self._repository.list_goals,
            status=status,
            goal_type=goal_type,
            limit=limit,
            offset=offset,
        )
        return list(await self._repository.list_goals(**kwargs))

    async def list_upcoming_race_goals(
        self,
        *,
        as_of: date,
        limit: int,
        offset: int = 0,
    ) -> list[Goal]:
        """Return active race goals on or after ``as_of`` in date then ID order.

        ``limit`` and ``offset`` are forwarded unchanged so callers can request
        ``limit + 1`` when they need a truncation indicator.
        """
        return list(
            await self._repository.list_upcoming_race_goals(
                as_of=as_of,
                limit=limit,
                offset=offset,
            )
        )

    async def get_goal_progress(
        self,
        goal_id: int,
        *,
        as_of: date | None = None,
        period_start: date | None = None,
    ) -> GoalProgressResult:
        """Return deterministic progress for one athlete-local period.

        Recurring goals use Monday–Sunday weeks or calendar months. Open
        one-off periods report elapsed days and unknown remaining days;
        they are never marked failed. Unknown or partial source coverage
        stays visible and suppresses a target verdict.
        """
        goal = await self._require_goal(goal_id)
        effective_as_of = as_of or self._clock.now(self._tz).date()
        plan = plan_goal_progress(
            goal,
            as_of=effective_as_of,
            period_start=period_start,
        )
        summary = None
        activities = None
        window = plan.window
        if window is not None and window.data_end is not None and self._progress_source is not None:
            result = await self._progress_source.period_training_summary(
                start=window.start,
                end=window.data_end,
            )
            summary = getattr(result, "summary", None)
            if goal.goal_type == "performance":
                activities = await self._progress_source.period_activities(
                    start=window.start,
                    end=window.data_end,
                )
        return build_goal_progress(
            goal,
            as_of=effective_as_of,
            plan=plan,
            summary=summary,
            timezone_name=self._timezone_name(),
            activities=activities,
        )

    # ------------------------------------------------------------------
    # Plans
    # ------------------------------------------------------------------

    async def create_training_plan(
        self,
        *,
        title: str,
        weeks: list[PlanWeek],
        description: str | None = None,
        goal_ids: Sequence[int] = (),
    ) -> TrainingPlan:
        """Create a training plan. Links to soft-deleted goals are rejected."""
        await self._verify_goal_links(goal_ids)
        now = self._clock.now(self._tz)
        plan = TrainingPlan(
            title=title,
            description=description,
            weeks=list(weeks),
            goal_ids=list(goal_ids),
            created_at=now,
            updated_at=now,
        )
        saved = await self._repository.save_plan(plan)
        assert saved.id is not None
        await self._repository.set_plan_goal_links(saved.id, list(goal_ids))
        return saved

    async def update_training_plan(
        self,
        *,
        plan_id: int,
        title: str,
        weeks: list[PlanWeek],
        description: str | None = None,
        goal_ids: Sequence[int] = (),
        expected_version: int | None = None,
    ) -> TrainingPlan:
        """Atomically replace a legacy plan's nested structure.

        ``expected_version`` is optional so existing legacy callers keep working;
        when supplied it guards against concurrent writes.
        """
        existing = await self._require_plan(plan_id)
        if existing.structure_version >= 2:
            raise ValueError(
                f"plan id={plan_id} uses the v2 structure; use update_training_plan_v2 "
                "or archive_training_plan instead of the legacy full replacement"
            )
        if existing.status in {"completed", "archived"}:
            raise ValueError(
                f"plan id={plan_id} is {existing.status}; completed or archived plans "
                "cannot be edited"
            )
        await self._verify_goal_links(goal_ids)
        replacement = TrainingPlan(
            id=existing.id,
            title=title,
            description=description,
            weeks=list(weeks),
            goal_ids=list(goal_ids),
            created_at=existing.created_at,
            updated_at=self._clock.now(self._tz),
        )
        kwargs = _repo_kwargs(self._repository.save_plan, expected_version=expected_version)
        saved = await self._repository.save_plan(replacement, **kwargs)
        assert saved.id is not None
        await self._repository.set_plan_goal_links(saved.id, list(goal_ids))
        return saved

    async def delete_training_plan(
        self,
        plan_id: int,
        *,
        expected_version: int | None = None,
    ) -> None:
        """Hard-delete a legacy training plan.

        Plans written through the v2 structure are rejected; archive them
        instead so future revisions and history remain intact. When supplied,
        ``expected_version`` guards the delete transactionally.
        """
        existing = await self._require_plan(plan_id)
        if existing.structure_version >= 2:
            raise ValueError(
                f"plan id={plan_id} uses the v2 structure; archive it instead of deleting"
            )
        if existing.status in {"completed", "archived"}:
            raise ValueError(
                f"plan id={plan_id} is {existing.status}; completed or archived plans "
                "cannot be deleted"
            )
        kwargs = _repo_kwargs(self._repository.delete_plan, expected_version=expected_version)
        await self._repository.delete_plan(plan_id, **kwargs)

    async def get_training_plan(self, plan_id: int) -> TrainingPlan:
        """Fetch a training plan. Returns ``NotFoundError`` when missing."""
        return await self._require_plan(plan_id)

    async def list_training_plans(self, *, limit: int = 50, offset: int = 0) -> list[TrainingPlan]:
        """List all training plans with bounded pagination.

        ``limit`` and ``offset`` are forwarded to the repository SQL so
        pagination happens at the database layer; no in-memory slice.
        ``offset`` must be non-negative.
        """
        if offset < 0:
            raise ValueError(f"offset must be non-negative, got {offset}")
        kwargs = _repo_kwargs(self._repository.list_plans, limit=limit, offset=offset)
        return list(await self._repository.list_plans(**kwargs))

    # ------------------------------------------------------------------
    # Versioned v2 plan structure and lifecycle
    # ------------------------------------------------------------------

    async def create_training_plan_v2(
        self,
        *,
        title: str,
        description: str | None = None,
        goal_ids: Sequence[int] = (),
        blocks: Sequence[Mapping[str, Any]] = (),
        weeks: Sequence[Mapping[str, Any]] = (),
    ) -> TrainingPlan:
        """Create a draft plan with the v2 structure.

        Creation never activates a plan. The caller must call
        ``activate_training_plan`` explicitly after reviewing it.
        """
        await self._verify_goal_links(goal_ids)
        _reject_create_activity_links(weeks)
        now = self._clock.now(self._tz)
        plan = TrainingPlan(
            title=_bounded_text(title, "title", max_length=_MAX_PLAN_TITLE_LENGTH),
            description=_bounded_optional_text(description, "description"),
            blocks=[_coerce_training_block_v2(block) for block in blocks],
            weeks=[_coerce_plan_week_v2(week) for week in weeks],
            goal_ids=[int(goal_id) for goal_id in goal_ids],
            status="draft",
            version=0,
            structure_version=2,
            created_at=now,
            updated_at=now,
        )
        _validate_plan_v2_limits(plan)
        return await self._repository.create_plan_v2(plan)

    async def update_training_plan_v2(
        self,
        plan_id: int,
        *,
        expected_version: int,
        patch: Mapping[str, Any],
    ) -> TrainingPlan:
        """Replace selected v2 plan fields with optimistic concurrency.

        Omitted keys keep their current value; an explicit ``null`` clears an
        optional field. Existing stable ids on blocks/weeks/targets/workouts
        are preserved. Lifecycle status is changed only through
        ``activate_training_plan`` / ``complete_training_plan`` /
        ``archive_training_plan``.
        """
        existing = await self._require_plan(plan_id)
        if existing.status in {"completed", "archived"}:
            raise ValueError(
                f"plan id={plan_id} is {existing.status}; completed or archived plans "
                "cannot be edited"
            )
        item = _patch_mapping(patch, "patch", _PLAN_V2_PATCH_KEYS)
        if not item:
            raise ValueError("patch must contain at least one field")
        structural_keys = {"blocks", "weeks"} & set(item)
        if structural_keys and structural_keys != {"blocks", "weeks"}:
            raise ValueError(
                "blocks and weeks must be supplied together for an explicit full "
                "structural replacement; omit both to keep the current structure"
            )

        title = existing.title
        if "title" in item:
            title = _bounded_text(item["title"], "title", max_length=_MAX_PLAN_TITLE_LENGTH)
        description = existing.description
        if "description" in item:
            description = _bounded_optional_text(item["description"], "description")

        goal_ids = list(existing.goal_ids)
        if "goal_ids" in item:
            raw_goal_ids = item["goal_ids"]
            if not isinstance(raw_goal_ids, list):
                raise TypeError("goal_ids must be a list of integers")
            goal_ids = [_patch_positive_int(gid, "goal id") for gid in raw_goal_ids]
            await self._verify_goal_links(goal_ids)

        blocks = list(existing.blocks)
        if "blocks" in item:
            raw_blocks = item["blocks"]
            if not isinstance(raw_blocks, list):
                raise TypeError("blocks must be a list")
            blocks = [_coerce_training_block_v2(block) for block in raw_blocks]

        weeks = list(existing.weeks)
        if "weeks" in item:
            raw_weeks = item["weeks"]
            if not isinstance(raw_weeks, list):
                raise TypeError("weeks must be a list")
            weeks = [_coerce_plan_week_v2(week) for week in raw_weeks]

        if structural_keys:
            _validate_complete_structure_payload(existing, blocks, weeks)

        replacement = TrainingPlan(
            id=existing.id,
            title=title,
            description=description,
            blocks=blocks,
            weeks=weeks,
            goal_ids=goal_ids,
            status=existing.status,
            version=existing.version,
            structure_version=2,
            created_at=existing.created_at,
            updated_at=self._clock.now(self._tz),
        )
        _validate_plan_v2_limits(replacement)
        operations: list[dict[str, Any]] = [
            {
                "op": "update_plan",
                "title": title,
                "description": description,
                "goal_ids": goal_ids,
            }
        ]
        if structural_keys:
            operations.append(
                {
                    "op": "replace_structure",
                    "blocks": [_block_input_payload(block) for block in blocks],
                    "weeks": [_week_input_payload(week) for week in weeks],
                }
            )
        result = await self.revise_training_plan(
            plan_id,
            expected_version=expected_version,
            changes={"operations": operations},
            reason="v2 plan update",
            actor="system:update_training_plan_v2",
            source="planning_service",
        )
        return result.plan

    async def get_training_plan_v2(self, plan_id: int) -> TrainingPlan:
        """Fetch a plan, including legacy rows, for the v2 read surface."""
        return await self._require_plan(plan_id)

    async def list_training_plans_v2(
        self,
        *,
        status: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[TrainingPlan]:
        """List plans with an optional lifecycle filter and bounded pagination."""
        if status is not None and status not in _PLAN_STATUSES:
            raise ValueError(f"plan status must be one of {sorted(_PLAN_STATUSES)}, got {status!r}")
        if limit <= 0:
            raise ValueError(f"limit must be positive, got {limit}")
        if offset < 0:
            raise ValueError(f"offset must be non-negative, got {offset}")
        kwargs = _repo_kwargs(
            self._repository.list_plans,
            status=status,
            limit=limit,
            offset=offset,
        )
        return list(await self._repository.list_plans(**kwargs))

    async def activate_training_plan(
        self,
        plan_id: int,
        *,
        expected_version: int,
        replace_active: bool = False,
    ) -> TrainingPlan:
        """Activate a plan atomically.

        A second active plan is rejected unless ``replace_active`` is explicit;
        then the existing active plan is archived in the same transaction.
        """
        existing = await self._require_plan(plan_id)
        self._ensure_plan_transition(existing.status, "active")
        return await self._repository.set_plan_status(
            plan_id,
            "active",
            expected_version=expected_version,
            replace_active=replace_active,
        )

    async def archive_training_plan(
        self,
        plan_id: int,
        *,
        expected_version: int,
    ) -> TrainingPlan:
        """Archive a plan without deleting its structure or history."""
        existing = await self._require_plan(plan_id)
        self._ensure_plan_transition(existing.status, "archived")
        return await self._repository.set_plan_status(
            plan_id, "archived", expected_version=expected_version
        )

    async def complete_training_plan(
        self,
        plan_id: int,
        *,
        expected_version: int,
    ) -> TrainingPlan:
        """Complete an active plan without archiving or superseding it.

        Completion is a distinct one-way lifecycle transition. It requires the
        caller's expected version and an audited plan; unaudited legacy plans
        are rejected rather than completed without an audit revision. A stale or
        repeated completion fails without mutating the plan.
        """
        existing = await self._require_plan(plan_id)
        self._ensure_plan_transition(existing.status, "completed")
        if not existing.audited:
            raise ValueError(
                f"plan id={plan_id} is unaudited; completion requires an audited plan so "
                "the lifecycle change is recorded in revision history. Archive this plan "
                "or complete an audited plan instead."
            )
        return await self._repository.set_plan_status(
            plan_id, "completed", expected_version=expected_version
        )

    async def get_active_training_plan(
        self,
        *,
        as_of: date | None = None,
        include_weeks: bool = False,
    ) -> TrainingPlan | None:
        """Return the single active primary plan, or ``None`` when absent.

        ``as_of`` defines the athlete-local reference date supplied by the
        caller. ``include_weeks`` is handled by the MCP serializer; the service
        always returns the stored plan so callers can decide on detail.
        """
        if as_of is not None and type(as_of) is not date:
            raise ValueError("as_of must be a date or None")
        today = self.local_today()
        if as_of is not None and as_of != today:
            # Activation history is not stored in Phase 2A. Returning today's
            # active plan for another date would misrepresent history.
            raise ValueError(
                "historical as_of is not supported: active-plan activation history "
                f"is not stored (requested {as_of}, today {today})"
            )
        return await self._repository.get_active_plan()

    async def get_planned_workouts(
        self,
        *,
        start: date,
        end: date,
        plan_id: int | None = None,
        status: str | None = None,
        limit: int = 500,
    ) -> list[PlannedWorkout]:
        """Return dated and flexibly assigned workouts in a bounded window."""
        if type(start) is not date or type(end) is not date:
            raise ValueError("start and end must be dates")
        if start > end:
            raise ValueError("start must be on or before end")
        if (end - start).days + 1 > _MAX_PLANNED_WORKOUT_WINDOW_DAYS:
            raise ValueError(
                f"planned workout window must be at most {_MAX_PLANNED_WORKOUT_WINDOW_DAYS} days"
            )
        if status is not None and status not in _WORKOUT_STATUSES:
            raise ValueError(
                f"workout status must be one of {sorted(_WORKOUT_STATUSES)}, got {status!r}"
            )
        if not (1 <= limit <= _MAX_PLANNED_WORKOUTS):
            raise ValueError(f"limit must be 1..{_MAX_PLANNED_WORKOUTS}, got {limit}")
        if plan_id is not None:
            await self._require_plan(plan_id)
        return list(
            await self._repository.list_planned_workouts(
                start=start,
                end=end,
                plan_id=plan_id,
                status=status,
                limit=limit,
            )
        )

    async def get_planned_workout(self, workout_id: int) -> PlannedWorkout | None:
        """Return one planned workout by id, including archived-plan rows.

        Used for targeted reads (for example resolving a feedback link) where a
        date-window query would be indirect. Returns ``None`` for unknown ids.
        """
        if isinstance(workout_id, bool) or not isinstance(workout_id, int) or workout_id <= 0:
            raise ValueError(f"workout_id must be a positive integer, got {workout_id!r}")
        return await self._repository.get_planned_workout(workout_id)

    async def validate_plan_revision(
        self,
        plan_id: int,
        *,
        expected_version: int,
        changes: object,
    ) -> PlanRevisionValidation:
        """Dry-run a revision without persisting anything.

        Structural and version errors are returned in ``errors`` rather than
        raised, so a client can show the proposed diff before asking for
        confirmation. A missing plan still surfaces as ``NotFoundError``.
        """
        existing = await self._require_plan(plan_id)
        return await self._validate_revision_changes(
            existing,
            expected_version=expected_version,
            changes=changes,
        )

    async def _validate_revision_changes(
        self,
        existing: TrainingPlan,
        *,
        expected_version: int,
        changes: object,
        allow_completed_correction: bool = False,
        allow_archived_correction: bool = False,
        allowed_operations: frozenset[str] | None = None,
    ) -> PlanRevisionValidation:
        """Shared revision validation, optionally narrowed to corrections.

        ``allow_completed_correction`` lifts only the completed-status block;
        ``allow_archived_correction`` lifts only the archived-status block.
        Ordinary revisions leave both false. ``allowed_operations`` restricts
        the accepted operation names so a correction cannot perform structural
        edits.
        """
        if existing.id is None:
            raise ValueError("plan has no id")
        plan_id = int(existing.id)
        correction_label = "archived-plan" if existing.status == "archived" else "completed-plan"
        blocking_errors: list[str] = []
        if (existing.status == "archived" and not allow_archived_correction) or (
            existing.status == "completed" and not allow_completed_correction
        ):
            blocking_errors.append(
                f"plan id={plan_id} is {existing.status}; completed or archived plans "
                "cannot be revised"
            )
        operations, errors = _normalise_revision_operations(changes, existing)
        if allowed_operations is not None:
            for operation in operations:
                name = str(operation["op"])
                if name not in allowed_operations:
                    errors.append(
                        f"operation {name!r} is not permitted in a {correction_label} "
                        f"correction; allowed operations: {sorted(allowed_operations)}"
                    )
                elif name == "link_workout_activity":
                    link_method = operation.get("link_method", "explicit")
                    target_status = operation.get("status", "completed")
                    if link_method == "suggested":
                        errors.append(
                            "completed-plan corrections require an explicit or manual "
                            "link, not link_method='suggested'"
                        )
                    if target_status not in {"completed", "modified"}:
                        errors.append(
                            "completed-plan link corrections must set status to "
                            "'completed' or 'modified'"
                        )
        errors = blocking_errors + errors
        warnings: list[str] = []
        proposed: TrainingPlan | None = None
        reassigned_links: frozenset[tuple[str, str]] = frozenset()
        corrected_states: dict[int, tuple[int | None, date | None, dict[str, Any]]] = {}
        tainted_protected_ids: frozenset[int] = frozenset()
        if not errors:
            (
                proposed,
                apply_errors,
                corrected_states,
                tainted_protected_ids,
            ) = _apply_revision_operations(existing, operations, now=self._clock.now(self._tz))
            errors.extend(apply_errors)
            if not errors:
                try:
                    _validate_plan_v2_limits(proposed)
                except (TypeError, ValueError) as exc:
                    errors.append(str(exc))
                errors.extend(
                    _protected_workout_errors(
                        existing,
                        proposed,
                        corrected_states=corrected_states,
                        tainted_ids=tainted_protected_ids,
                    )
                )
                reassigned_links = _reassigned_activity_links(existing, proposed)
                errors.extend(
                    await self._workout_link_validation_errors(
                        existing,
                        proposed,
                        reassigned_links=reassigned_links,
                    )
                )
                if proposed.goal_ids != existing.goal_ids:
                    try:
                        await self._verify_goal_links(proposed.goal_ids)
                    except (TypeError, ValueError) as exc:
                        errors.append(str(exc))
                warnings.extend(await self._revision_availability_warnings(proposed))

        if expected_version != existing.version:
            errors.insert(
                0,
                f"stale_expected_version: expected {expected_version}, current {existing.version}",
            )

        diff: dict[str, object] = {}
        if proposed is not None and not errors:
            diff = plan_diff(
                plan_snapshot(existing),
                plan_snapshot(proposed),
                operations=operations,
            )
        return PlanRevisionValidation(
            plan_id=plan_id,
            expected_version=expected_version,
            current_version=existing.version,
            valid=not errors,
            errors=errors,
            warnings=warnings,
            operations=operations,
            diff=diff,
            proposed_plan=proposed if not errors else None,
            reassigned_activity_links=reassigned_links,
        )

    async def revise_training_plan(
        self,
        plan_id: int,
        *,
        expected_version: int,
        changes: object,
        reason: str,
        actor: str | None = None,
        source: str | None = None,
        idempotency_key: str | None = None,
    ) -> PlanRevisionResult:
        """Atomically apply an audited plan revision.

        The dry-run validation runs first. A stale version or invalid change
        never touches storage. Reusing an idempotency key with the same payload
        returns the original revision; mismatched reuse raises ``ConflictError``.
        """
        reason_text = _patch_text(reason, "reason")
        actor_text = _optional_output_text(actor, "actor")
        source_text = _optional_output_text(source, "source")
        key_text = _optional_output_text(idempotency_key, "idempotency_key")
        fingerprint = _revision_fingerprint(
            plan_id=plan_id,
            expected_version=expected_version,
            changes=changes,
            reason=reason_text,
            actor=actor_text,
            source=source_text,
        )
        if key_text is not None:
            existing_revision = await self._repository.get_plan_revision_by_idempotency_key(
                plan_id, key_text
            )
            if existing_revision is not None:
                if existing_revision.request_fingerprint != fingerprint:
                    raise ConflictError(
                        f"idempotency key {key_text!r} was already used for plan "
                        f"id={plan_id} with a different payload"
                    )
                assert existing_revision.snapshot is not None
                return PlanRevisionResult(
                    plan=plan_from_snapshot(existing_revision.snapshot),
                    revision=existing_revision,
                    warnings=list(existing_revision.warnings),
                    idempotent_replay=True,
                )

        validation = await self.validate_plan_revision(
            plan_id, expected_version=expected_version, changes=changes
        )
        if validation.current_version != expected_version:
            raise ConflictError(
                f"plan id={plan_id} version {expected_version} is stale; "
                f"current version is {validation.current_version}"
            )
        if not validation.valid:
            raise ValueError("; ".join(validation.errors))
        assert validation.proposed_plan is not None
        revision = await self._repository.apply_plan_revision(
            validation.proposed_plan,
            expected_version=expected_version,
            reason=reason_text,
            actor=actor_text,
            source=source_text,
            idempotency_key=key_text,
            request_fingerprint=fingerprint,
            changes=validation.operations,
            warnings=validation.warnings,
            reassigned_activity_links=validation.reassigned_activity_links,
        )
        assert revision.snapshot is not None
        return PlanRevisionResult(
            plan=plan_from_snapshot(revision.snapshot),
            revision=revision,
            warnings=list(revision.warnings),
            idempotent_replay=revision.idempotent_replay,
        )

    async def correct_completed_plan_workout(
        self,
        plan_id: int,
        *,
        expected_version: int,
        operations: object,
        reason: str,
        actor: str | None = None,
        source: str | None = None,
        idempotency_key: str | None = None,
    ) -> PlanRevisionResult:
        """Apply an explicit audited history correction to a completed plan.

        This is the only mutation path for a completed plan. It accepts only
        activity link, activity unlink and workout status corrections, so a
        late-imported activity can be linked retrospectively without silently
        reopening the plan or allowing structural edits. The plan status stays
        ``completed`` and every earlier revision snapshot remains immutable.

        ``expected_version`` and ``idempotency_key`` follow the ordinary
        revision contract: a stale version never mutates storage and replaying
        the same key with the same payload returns the original revision even
        if the plan has since been archived. Draft/active plans are rejected;
        use ``revise_training_plan`` for them. An archived plan can only free a
        mistaken link through ``correct_archived_plan_workout``.
        """
        return await self._apply_plan_correction(
            plan_id,
            expected_version=expected_version,
            operations=operations,
            reason=reason,
            actor=actor,
            source=source,
            idempotency_key=idempotency_key,
            expected_status="completed",
            allowed_operations=_COMPLETED_CORRECTION_OPS,
            allow_completed_correction=True,
            allow_archived_correction=False,
        )

    async def correct_archived_plan_workout(
        self,
        plan_id: int,
        *,
        workout_id: int,
        expected_version: int,
        reason: str,
        actor: str | None = None,
        source: str | None = None,
        idempotency_key: str | None = None,
    ) -> PlanRevisionResult:
        """Free a mistaken activity link on an archived plan, audited.

        The only accepted change is removing the workout's activity link. The
        plan stays ``archived``; no link, status, structure or lifecycle
        mutation is possible through this path. Existing unlink semantics apply:
        the workout returns to ``planned`` with no completion method, because a
        completed workout must not keep a link it does not own.
        """
        parsed_id = _patch_positive_int(workout_id, "workout_id")
        return await self._apply_plan_correction(
            plan_id,
            expected_version=expected_version,
            operations=[{"op": "unlink_workout_activity", "workout_id": parsed_id}],
            reason=reason,
            actor=actor,
            source=source,
            idempotency_key=idempotency_key,
            expected_status="archived",
            allowed_operations=_ARCHIVED_CORRECTION_OPS,
            allow_completed_correction=False,
            allow_archived_correction=True,
        )

    async def _apply_plan_correction(
        self,
        plan_id: int,
        *,
        expected_version: int,
        operations: object,
        reason: str,
        actor: str | None,
        source: str | None,
        idempotency_key: str | None,
        expected_status: str,
        allowed_operations: frozenset[str],
        allow_completed_correction: bool,
        allow_archived_correction: bool,
    ) -> PlanRevisionResult:
        """Shared narrow correction gate, replay handling and audited write."""
        existing = await self._require_plan(plan_id)
        reason_text = _patch_text(reason, "reason")
        actor_text = _optional_output_text(actor, "actor")
        source_text = _optional_output_text(source, "source")
        key_text = _optional_output_text(idempotency_key, "idempotency_key")
        correction_changes = {"operations": operations}
        fingerprint = _revision_fingerprint(
            plan_id=plan_id,
            expected_version=expected_version,
            changes=correction_changes,
            reason=reason_text,
            actor=actor_text,
            source=source_text,
        )
        # Replay is resolved before the lifecycle gate so a correction that was
        # applied while the plan was completed still replays after archiving.
        if key_text is not None:
            existing_revision = await self._repository.get_plan_revision_by_idempotency_key(
                plan_id, key_text
            )
            if existing_revision is not None:
                if existing_revision.request_fingerprint != fingerprint:
                    raise ConflictError(
                        f"idempotency key {key_text!r} was already used for plan "
                        f"id={plan_id} with a different payload"
                    )
                assert existing_revision.snapshot is not None
                return PlanRevisionResult(
                    plan=plan_from_snapshot(existing_revision.snapshot),
                    revision=existing_revision,
                    warnings=list(existing_revision.warnings),
                    idempotent_replay=True,
                )

        if existing.status != expected_status:
            if expected_status == "completed":
                raise ValueError(
                    f"plan id={plan_id} is {existing.status}; completed-plan correction "
                    "requires a completed plan; use revise_training_plan for draft or "
                    "active plans"
                )
            raise ValueError(
                f"plan id={plan_id} is {existing.status}; archived-plan link correction "
                "requires an archived plan"
            )

        validation = await self._validate_revision_changes(
            existing,
            expected_version=expected_version,
            changes=correction_changes,
            allow_completed_correction=allow_completed_correction,
            allow_archived_correction=allow_archived_correction,
            allowed_operations=allowed_operations,
        )
        if validation.current_version != expected_version:
            raise ConflictError(
                f"plan id={plan_id} version {expected_version} is stale; "
                f"current version is {validation.current_version}"
            )
        if not validation.valid:
            raise ValueError("; ".join(validation.errors))
        assert validation.proposed_plan is not None
        revision = await self._repository.apply_plan_revision(
            validation.proposed_plan,
            expected_version=expected_version,
            reason=reason_text,
            actor=actor_text,
            source=source_text,
            idempotency_key=key_text,
            request_fingerprint=fingerprint,
            changes=validation.operations,
            warnings=validation.warnings,
            allow_completed_correction=allow_completed_correction,
            allow_archived_correction=allow_archived_correction,
        )
        assert revision.snapshot is not None
        return PlanRevisionResult(
            plan=plan_from_snapshot(revision.snapshot),
            revision=revision,
            warnings=list(revision.warnings),
            idempotent_replay=revision.idempotent_replay,
        )

    async def list_plan_revisions(
        self,
        plan_id: int,
        *,
        limit: int = 50,
        offset: int = 0,
    ) -> list[PlanRevision]:
        """List revision metadata, newest first, without full snapshots."""
        await self._require_plan(plan_id)
        if not (1 <= limit <= _MAX_PLAN_REVISION_PAGE):
            raise ValueError(f"limit must be 1..{_MAX_PLAN_REVISION_PAGE}, got {limit}")
        if offset < 0:
            raise ValueError(f"offset must be non-negative, got {offset}")
        return list(await self._repository.list_plan_revisions(plan_id, limit=limit, offset=offset))

    async def get_plan_revision(self, plan_id: int, revision: int) -> PlanRevision:
        """Return one historical revision including its complete snapshot."""
        await self._require_plan(plan_id)
        parsed_revision = _patch_positive_int(revision, "revision")
        result = await self._repository.get_plan_revision(plan_id, parsed_revision)
        if result is None:
            raise NotFoundError(f"plan id={plan_id} revision {parsed_revision} not found")
        return result

    async def _workout_link_validation_errors(
        self,
        before: TrainingPlan,
        after: TrainingPlan,
        *,
        reassigned_links: frozenset[tuple[str, str]] = frozenset(),
    ) -> list[str]:
        """Check changed activity links against stored activities and uniqueness.

        Only identities that differ from the pre-revision state are checked, so
        an unrelated edit cannot fail merely because a provider activity was
        removed later. ``reassigned_links`` lists identities this revision
        moves away from their stored owner, letting a single atomic revision
        unlink a mistaken activity and link it to the correct workout. The
        partial unique index remains the final guard.
        """
        before_by_id = {
            workout.id: workout
            for week in before.weeks
            for workout in week.workouts
            if workout.id is not None
        }
        errors: list[str] = []
        seen: dict[tuple[str, str], int | None] = {}
        activity_getter = getattr(self._repository, "get_activity_by_source", None)
        link_finder = getattr(self._repository, "find_workout_for_activity", None)
        checked: set[tuple[str, str]] = set()
        for week in after.weeks:
            for workout in week.workouts:
                identity = (
                    workout.activity_source,
                    workout.external_activity_id,
                )
                if identity[0] is None or identity[1] is None:
                    continue
                link: tuple[str, str] = (identity[0], identity[1])
                if link in seen:
                    errors.append(
                        f"activity {link[0]}:{link[1]} is linked to more than one "
                        "workout in plan id="
                        f"{after.id}"
                    )
                    continue
                seen[link] = workout.id
                previous = before_by_id.get(workout.id) if workout.id is not None else None
                unchanged = (
                    previous is not None
                    and previous.activity_source == workout.activity_source
                    and previous.external_activity_id == workout.external_activity_id
                )
                if unchanged or link in checked:
                    continue
                checked.add(link)
                if activity_getter is not None:
                    activity = await activity_getter(link[0], link[1])
                    if activity is None:
                        errors.append(
                            f"activity {link[0]}:{link[1]} not found; cannot link "
                            f"workout id={workout.id}"
                        )
                        continue
                if link_finder is not None:
                    linked_workout = await link_finder(link[0], link[1])
                    if (
                        linked_workout is not None
                        and linked_workout.id != workout.id
                        and link not in reassigned_links
                    ):
                        errors.append(
                            f"activity {link[0]}:{link[1]} is already linked to "
                            f"workout id={linked_workout.id}"
                        )
        return errors

    async def _revision_availability_warnings(self, plan: TrainingPlan) -> list[str]:
        getter = getattr(self._repository, "get_athlete_profile", None)
        if getter is None:
            return []
        profile = await getter()
        if profile is None:
            return []
        available_days = set(profile.available_days)
        windows: dict[str, list[Any]] = {}
        for window in profile.availability:
            windows.setdefault(window.day, []).append(window)
        warnings: list[str] = []
        for week in plan.weeks:
            for workout in week.workouts:
                if workout.scheduled_date is None:
                    continue
                weekday = workout.scheduled_date.strftime("%A").lower()
                if available_days and weekday not in available_days:
                    warnings.append(
                        f"workout id={workout.id} scheduled on {weekday} outside "
                        "declared available_days"
                    )
                if workout.duration_min_s is None or weekday not in windows:
                    continue
                limits = [
                    window.max_duration_s
                    for window in windows[weekday]
                    if window.max_duration_s is not None
                ]
                if limits and workout.duration_min_s > max(limits):
                    warnings.append(
                        f"workout id={workout.id} duration_min_s="
                        f"{workout.duration_min_s} exceeds declared availability "
                        f"max_duration_s={max(limits)} on {weekday}"
                    )
        return warnings

    def _ensure_plan_transition(self, current: str | None, target: str) -> None:
        allowed = _PLAN_STATUS_TRANSITIONS.get(current, frozenset())
        if target not in allowed:
            raise ValueError(
                f"invalid plan status transition {current!r} -> {target!r}; "
                f"allowed from {current!r}: {sorted(allowed)}"
            )

    # ------------------------------------------------------------------
    # Feelings
    # ------------------------------------------------------------------

    async def record_subjective_feeling(
        self,
        *,
        energy: int | None = None,
        sleep_quality: int | None = None,
        soreness: int | None = None,
        stress: int | None = None,
        motivation: int | None = None,
        note: str | None = None,
        timestamp: datetime | None = None,
        idempotency_key: str | None = None,
    ) -> SubjectiveFeeling:
        """Record full or partial feedback.

        Omitted timestamp uses athlete-zone now. Omitted ratings stay
        unknown. At least one rating or a non-blank note is required.
        Supplying ``idempotency_key`` makes retries return the original
        row (and timestamp) instead of inserting a duplicate.
        """
        if idempotency_key is not None and (
            not isinstance(idempotency_key, str) or not idempotency_key.strip()
        ):
            raise ValueError("idempotency_key must be a non-blank string")
        fingerprint = _feeling_request_fingerprint(
            energy=energy,
            sleep_quality=sleep_quality,
            soreness=soreness,
            stress=stress,
            motivation=motivation,
            note=note,
            timestamp=timestamp,
        )
        effective_ts = self._clock.now(self._tz) if timestamp is None else timestamp
        effective_ts = _normalise_feeling_timestamp(effective_ts)
        now = self._clock.now(self._tz)
        feeling = SubjectiveFeeling(
            timestamp=effective_ts,
            energy=energy,
            sleep_quality=sleep_quality,
            soreness=soreness,
            stress=stress,
            motivation=motivation,
            note=note,
            created_at=now,
            updated_at=now,
        )
        if idempotency_key is None:
            return await self._repository.save_feeling(feeling)
        kwargs = _repo_kwargs(
            self._repository.save_feeling,
            idempotency_key=idempotency_key,
            request_fingerprint=fingerprint,
        )
        return await self._repository.save_feeling(feeling, **kwargs)

    async def update_subjective_feeling(
        self,
        feeling_id: int,
        *,
        energy: int | None = None,
        sleep_quality: int | None = None,
        soreness: int | None = None,
        stress: int | None = None,
        motivation: int | None = None,
        note: str | None = None,
        timestamp: datetime | None = None,
    ) -> SubjectiveFeeling:
        """Update an existing feeling. Missing -> ``NotFoundError``."""
        await self._require_feeling(feeling_id)
        if timestamp is not None and timestamp.tzinfo is None:
            from datetime import UTC

            timestamp = timestamp.replace(tzinfo=UTC)

        def apply(current: SubjectiveFeeling) -> SubjectiveFeeling:
            return SubjectiveFeeling(
                id=current.id,
                timestamp=current.timestamp if timestamp is None else timestamp,
                energy=current.energy if energy is None else energy,
                sleep_quality=current.sleep_quality if sleep_quality is None else sleep_quality,
                soreness=current.soreness if soreness is None else soreness,
                stress=current.stress if stress is None else stress,
                motivation=current.motivation if motivation is None else motivation,
                note=current.note if note is None else note,
                created_at=current.created_at,
                updated_at=self._clock.now(self._tz),
            )

        return await self._repository.update_feeling_atomic(feeling_id, apply)

    async def update_subjective_feeling_patch(
        self,
        feeling_id: int,
        *,
        patch: Mapping[str, Any],
    ) -> SubjectiveFeeling:
        """Patch a feeling with explicit null clears.

        Omitted keys keep their current value. A present ``None`` clears a
        rating or note; the timestamp cannot be cleared. The result must
        still contain at least one rating or non-blank note. The patch is
        re-applied to the latest row in one transaction, so concurrent edits
        to other ratings are preserved.
        """
        await self._require_feeling(feeling_id)
        fields = _patch_mapping(patch, "patch", _FEELING_PATCH_KEYS)
        parsed: dict[str, Any] = {}
        for name, value in fields.items():
            if name in _FEELING_RATING_FIELDS:
                parsed[name] = _feeling_rating(value, name)
            elif name == "note":
                parsed["note"] = _feeling_patch_note(value)
            else:
                if value is None:
                    raise ValueError("timestamp cannot be cleared")
                parsed["timestamp"] = _feeling_patch_timestamp(value)

        def apply(current: SubjectiveFeeling) -> SubjectiveFeeling:
            return SubjectiveFeeling(
                id=current.id,
                timestamp=parsed.get("timestamp", current.timestamp),
                energy=parsed.get("energy", current.energy),
                sleep_quality=parsed.get("sleep_quality", current.sleep_quality),
                soreness=parsed.get("soreness", current.soreness),
                stress=parsed.get("stress", current.stress),
                motivation=parsed.get("motivation", current.motivation),
                note=parsed.get("note", current.note),
                created_at=current.created_at,
                updated_at=self._clock.now(self._tz),
            )

        return await self._repository.update_feeling_atomic(feeling_id, apply)

    async def delete_subjective_feeling(self, feeling_id: int) -> None:
        """Hard-delete a feeling."""
        await self._require_feeling(feeling_id)
        await self._repository.delete_feeling(feeling_id)

    async def get_subjective_feeling(self, feeling_id: int) -> SubjectiveFeeling:
        """Fetch a feeling. Returns ``NotFoundError`` when missing."""
        return await self._require_feeling(feeling_id)

    async def list_subjective_feelings(
        self,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[SubjectiveFeeling]:
        """List feelings within an optional time window with bounded pagination.

        ``limit`` and ``offset`` are forwarded to the repository SQL so
        pagination happens at the database layer; no in-memory slice.
        ``offset`` must be non-negative.
        """
        if offset < 0:
            raise ValueError(f"offset must be non-negative, got {offset}")
        kwargs = _repo_kwargs(
            self._repository.list_feelings,
            start=start,
            end=end,
            limit=limit,
            offset=offset,
        )
        return list(await self._repository.list_feelings(**kwargs))

    # ------------------------------------------------------------------
    # Athlete profile and temporary constraints
    # ------------------------------------------------------------------

    async def get_athlete_profile(self) -> AthleteProfile:
        """Return the singleton athlete profile, which starts empty."""
        profile = await self._repository.get_athlete_profile()
        if profile is None:
            raise NotFoundError("athlete profile not found")
        return profile

    async def update_athlete_profile(
        self,
        *,
        patch: Mapping[str, Any],
        expected_version: int | None = None,
    ) -> AthleteProfile:
        """Apply a typed partial patch with explicit null clears.

        Omitted keys keep their current value. A present ``None`` clears
        an optional field (or empties a list/object). Unknown keys and
        incompatible types are rejected before persistence. When the caller
        omits ``expected_version`` the version read here becomes the expected
        one, so a concurrent profile update raises ``ConflictError`` instead
        of silently overwriting it.
        """
        current = await self.get_athlete_profile()
        updated = _apply_profile_patch(current, patch)
        effective_version = expected_version if expected_version is not None else current.version
        return await self._repository.save_athlete_profile(
            updated, expected_version=effective_version
        )

    async def create_training_constraint(
        self,
        *,
        constraint_type: str,
        start_date: date,
        end_date: date,
        scope: str | None = None,
        notes: str | None = None,
    ) -> TrainingConstraint:
        """Create an explicit temporary constraint with athlete-local dates."""
        now = self._clock.now(self._tz)
        constraint = TrainingConstraint(
            constraint_type=constraint_type,
            scope=scope,
            notes=notes,
            start_date=start_date,
            end_date=end_date,
            version=0,
            created_at=now,
            updated_at=now,
        )
        return await self._repository.save_training_constraint(constraint)

    async def list_training_constraints(
        self,
        *,
        as_of: date | None = None,
        include_archived: bool = False,
        limit: int = 50,
        offset: int = 0,
    ) -> list[TrainingConstraint]:
        """List constraints covering an athlete-local day.

        ``as_of`` defaults to the current date in the configured IANA
        timezone. Archived constraints are hidden unless requested.
        """
        if offset < 0:
            raise ValueError(f"offset must be non-negative, got {offset}")
        if limit <= 0:
            raise ValueError(f"limit must be positive, got {limit}")
        effective_day = as_of or self._clock.now(self._tz).date()
        return list(
            await self._repository.list_training_constraints(
                as_of=effective_day,
                include_archived=include_archived,
                limit=limit,
                offset=offset,
            )
        )

    async def update_training_constraint(
        self,
        constraint_id: int,
        *,
        patch: Mapping[str, Any],
        expected_version: int | None = None,
    ) -> TrainingConstraint:
        """Apply a typed constraint patch. Archived constraints are immutable.

        When the caller omits ``expected_version`` the version read here is
        used as the expected one, so a concurrent archive or edit raises
        ``ConflictError`` instead of overwriting it; the repository also
        re-checks ``archived_at`` inside its transaction.
        """
        existing = await self._repository.get_training_constraint(constraint_id)
        if existing is None:
            raise NotFoundError(f"training constraint id={constraint_id} not found")
        if existing.archived_at is not None:
            raise ValueError(f"training constraint id={constraint_id} is archived")
        updated = _apply_constraint_patch(existing, patch)
        effective_version = expected_version if expected_version is not None else existing.version
        return await self._repository.save_training_constraint(
            updated, expected_version=effective_version
        )

    async def archive_training_constraint(
        self,
        constraint_id: int,
        *,
        expected_version: int | None = None,
    ) -> TrainingConstraint:
        """Archive a constraint without deleting it."""
        existing = await self._repository.get_training_constraint(constraint_id)
        if existing is None:
            raise NotFoundError(f"training constraint id={constraint_id} not found")
        return await self._repository.archive_training_constraint(
            constraint_id, expected_version=expected_version
        )

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    async def _require_goal(self, goal_id: int) -> Goal:
        goal = await self._repository.get_goal(goal_id)
        if goal is None:
            raise NotFoundError(f"goal id={goal_id} not found")
        return goal

    async def _require_plan(self, plan_id: int) -> TrainingPlan:
        plan = await self._repository.get_plan(plan_id)
        if plan is None:
            raise NotFoundError(f"plan id={plan_id} not found")
        return plan

    async def _require_feeling(self, feeling_id: int) -> SubjectiveFeeling:
        feeling = await self._repository.get_feeling(feeling_id)
        if feeling is None:
            raise NotFoundError(f"feeling id={feeling_id} not found")
        return feeling

    def local_today(self) -> date:
        """Return the athlete-local current calendar date."""
        return self._clock.now(self._tz).date()

    def _timezone_name(self) -> str:
        key = getattr(self._tz, "key", None)
        return key if isinstance(key, str) else str(self._tz)

    async def _verify_goal_links(self, goal_ids: Sequence[int]) -> None:
        """Reject duplicate, soft-deleted or missing goal links."""
        ids = list(goal_ids)
        if len(ids) != len(set(ids)):
            raise ValueError("goal_ids must not contain duplicates")
        for gid in ids:
            if await self._repository.goal_is_deleted(gid):
                raise ValueError(f"cannot link to deleted goal id={gid}")
            goal = await self._repository.get_goal(gid)
            if goal is None:
                raise ValueError(f"goal id={gid} not found")
