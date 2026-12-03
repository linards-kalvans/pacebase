"""Deterministic plan-versus-actual adherence evidence.

This module is a pure read model over stored plans, revisions, workout links
and recorded activities. It never changes a workout, status or link and never
infers a diagnosis, an injury risk or a training prescription.

Key semantics:

* Recorded activities are counted exactly once by stable
  ``(source, external_id)`` identity. A workout's planned target is never
  copied into actuals, so an untracked completion adds no fabricated metrics.
* Planned values are point estimates only for aggregation. Each aggregate
  reports ``planned_target_method = "min_max_midpoint"``; per-workout values
  retain the original min/max evidence.
* A session dated after ``as_of`` is pending, not missed. Today's unresolved
  session is pending too. A due workout with status ``planned`` and no
  recording is ``unknown``, explicitly different from an explicit ``skipped``
  status.
* Rest days and cancelled workouts are reported separately and excluded from
  training totals. A modified or recovery-driven session is not a failure.
* Manual untracked completions are counted as completed coverage but remain
  distinguishable from a recorded activity.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, timedelta, tzinfo
from typing import Any

from pacebase.domain.entities import Activity, PlanTarget, PlanWeek, TrainingPlan

MAX_ADHERENCE_WINDOW_DAYS = 366
PLANNED_TARGET_METHOD = "min_max_midpoint"

_METRIC_FIELDS: tuple[tuple[str, str, str], ...] = (
    ("distance_m", "distance_min_m", "distance_max_m"),
    ("duration_s", "duration_min_s", "duration_max_s"),
    ("ascent_m", "ascent_min_m", "ascent_max_m"),
)
_WORKOUT_CHANGE_FIELDS: tuple[str, ...] = (
    "week_id",
    "scheduled_date",
    "sport",
    "workout_type",
    "status",
    "distance_min_m",
    "distance_max_m",
    "duration_min_s",
    "duration_max_s",
    "ascent_min_m",
    "ascent_max_m",
)
_TARGET_CHANGE_FIELDS: tuple[str, ...] = (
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
)


@dataclass(frozen=True, kw_only=True)
class _WorkoutSlot:
    workout: Any
    week_start: date
    week: PlanWeek


class _Metrics:
    """Mutable accumulator for one metric bucket."""

    __slots__ = (
        "ascent_m",
        "distance_m",
        "duration_s",
        "missing_ascent_m",
        "missing_distance_m",
        "missing_duration_s",
        "session_count",
    )

    def __init__(self) -> None:
        self.distance_m: float | None = None
        self.duration_s: float | None = None
        self.ascent_m: float | None = None
        self.session_count: int = 0
        self.missing_distance_m: int = 0
        self.missing_duration_s: int = 0
        self.missing_ascent_m: int = 0

    def add_planned(self, workout: Any) -> None:
        self.session_count += 1
        for metric, low_field, high_field in _METRIC_FIELDS:
            value = _midpoint(
                getattr(workout, low_field),
                getattr(workout, high_field),
            )
            if value is None:
                self._mark_missing(metric)
            else:
                self._add(metric, value)

    def add_activity(self, activity: Activity) -> None:
        self.session_count += 1
        values = (
            ("distance_m", activity.distance),
            ("duration_s", activity.duration),
            ("ascent_m", activity.elevation_gain),
        )
        for metric, value in values:
            if value is None:
                self._mark_missing(metric)
            else:
                self._add(metric, value)

    def merge(self, other: _Metrics) -> None:
        for metric in ("distance_m", "duration_s", "ascent_m"):
            value = getattr(other, metric)
            if value is not None:
                self._add(metric, value)
            missing_name = f"missing_{metric}"
            setattr(
                self,
                missing_name,
                getattr(self, missing_name) + getattr(other, missing_name),
            )
        self.session_count += other.session_count

    def _add(self, metric: str, value: float) -> None:
        current = getattr(self, metric)
        setattr(self, metric, value if current is None else current + value)

    def _mark_missing(self, metric: str) -> None:
        name = f"missing_{metric}"
        setattr(self, name, getattr(self, name) + 1)

    def metrics(self) -> dict[str, float | int | None]:
        return {
            "distance_m": self.distance_m,
            "duration_s": self.duration_s,
            "ascent_m": self.ascent_m,
            "session_count": self.session_count,
        }

    def missing(self) -> dict[str, int]:
        return {
            "distance_m": self.missing_distance_m,
            "duration_s": self.missing_duration_s,
            "ascent_m": self.missing_ascent_m,
        }


@dataclass
class _Coverage:
    workouts_total: int = 0
    completed: int = 0
    modified: int = 0
    skipped: int = 0
    pending: int = 0
    unknown: int = 0
    rest: int = 0
    cancelled: int = 0
    recorded_completed: int = 0
    untracked_completed: int = 0
    recorded_modified: int = 0
    untracked_modified: int = 0
    status_only_completed: int = 0
    status_only_modified: int = 0
    recorded_not_in_window: int = 0
    recorded_not_found_locally: int = 0

    def add(self, classification: str, recording_state: str) -> None:
        self.workouts_total += 1
        if classification in {
            "completed",
            "modified",
            "skipped",
            "pending",
            "unknown",
            "rest",
            "cancelled",
        }:
            setattr(self, classification, getattr(self, classification) + 1)
        if classification == "completed" and recording_state == "recorded":
            self.recorded_completed += 1
        elif classification == "completed" and recording_state == "untracked":
            self.untracked_completed += 1
        elif classification == "completed" and recording_state == "status_only":
            self.status_only_completed += 1
        elif classification == "modified" and recording_state == "recorded":
            self.recorded_modified += 1
        elif classification == "modified" and recording_state == "untracked":
            self.untracked_modified += 1
        elif classification == "modified" and recording_state == "status_only":
            self.status_only_modified += 1
        if recording_state == "recorded_not_in_window":
            self.recorded_not_in_window += 1
        elif recording_state == "recorded_not_found_locally":
            self.recorded_not_found_locally += 1

    def as_dict(self) -> dict[str, int]:
        return {
            "workouts_total": self.workouts_total,
            "completed": self.completed,
            "modified": self.modified,
            "skipped": self.skipped,
            "pending": self.pending,
            "unknown": self.unknown,
            "rest": self.rest,
            "cancelled": self.cancelled,
            "recorded_completed": self.recorded_completed,
            "untracked_completed": self.untracked_completed,
            "recorded_modified": self.recorded_modified,
            "untracked_modified": self.untracked_modified,
            "status_only_completed": self.status_only_completed,
            "status_only_modified": self.status_only_modified,
            "recorded_not_in_window": self.recorded_not_in_window,
            "recorded_not_found_locally": self.recorded_not_found_locally,
        }


def _midpoint(low: Any, high: Any) -> float | None:
    if low is None and high is None:
        return None
    if low is None:
        return float(high)
    if high is None:
        return float(low)
    return (float(low) + float(high)) / 2.0


def _iso(value: date | None) -> str | None:
    return value.isoformat() if value is not None else None


def _week_start(day: date) -> date:
    return day - timedelta(days=day.weekday())


def _week_end(week_start: date) -> date:
    return week_start + timedelta(days=6)


def _flatten_plan(plan: TrainingPlan) -> list[_WorkoutSlot]:
    slots: list[_WorkoutSlot] = []
    for week in plan.weeks:
        if week.week_start is None:
            continue
        for workout in week.workouts:
            slots.append(_WorkoutSlot(workout=workout, week_start=week.week_start, week=week))
    return slots


def _in_window(slot: _WorkoutSlot, start: date, end: date) -> bool:
    workout = slot.workout
    if workout.scheduled_date is not None:
        return start <= workout.scheduled_date <= end
    return slot.week_start <= end and _week_end(slot.week_start) >= start


def _selected(slots: Iterable[_WorkoutSlot], start: date, end: date) -> list[_WorkoutSlot]:
    return [slot for slot in slots if _in_window(slot, start, end)]


def _due_for_totals(slot: _WorkoutSlot, as_of: date) -> bool:
    if slot.workout.scheduled_date is not None:
        return slot.workout.scheduled_date <= as_of
    return _week_end(slot.week_start) <= as_of


def _due_for_recording(slot: _WorkoutSlot, as_of: date) -> bool:
    if slot.workout.scheduled_date is not None:
        return slot.workout.scheduled_date < as_of
    return _week_end(slot.week_start) < as_of


def _is_rest(slot: _WorkoutSlot) -> bool:
    return slot.workout.workout_type == "rest"


def _counts_in_planned_to_date(slot: _WorkoutSlot, as_of: date) -> bool:
    if slot.workout.status == "cancelled" or _is_rest(slot):
        return False
    return _due_for_totals(slot, as_of)


def _counts_in_pending(slot: _WorkoutSlot, as_of: date) -> bool:
    if slot.workout.status == "cancelled" or _is_rest(slot):
        return False
    if slot.workout.status != "planned" or _has_confirmed_link(slot.workout):
        return False
    # Match ``_classify``: today's unresolved session is still pending, while a
    # past unresolved session is unknown rather than pending.
    return not _due_for_recording(slot, as_of)


def _activity_in_observed_window(
    local_day: date | None,
    *,
    start: date,
    end: date,
    as_of: date,
) -> bool:
    """Provider rows count only when dated inside the window and on/before as_of."""
    return local_day is not None and start <= local_day <= end and local_day <= as_of


def _classify(slot: _WorkoutSlot, as_of: date, *, link_declared: bool) -> str:
    workout = slot.workout
    if workout.status == "cancelled":
        return "cancelled"
    if _is_rest(slot):
        return "rest"
    if workout.status == "skipped":
        return "skipped"
    if workout.status == "modified":
        return "modified"
    if workout.status == "completed":
        return "completed"
    if link_declared:
        return "completed"
    if _due_for_recording(slot, as_of):
        return "unknown"
    return "pending"


def _recording_state(
    slot: _WorkoutSlot,
    activity: Activity | None,
    *,
    identity_absent: bool = False,
) -> str:
    if activity is not None:
        return "recorded"
    if slot.workout.completion_method == "manual_untracked":
        return "untracked"
    if slot.workout.external_activity_id is not None:
        return "recorded_not_found_locally" if identity_absent else "recorded_not_in_window"
    if slot.workout.status in {"completed", "modified"}:
        return "status_only"
    return "none"


def _has_confirmed_link(workout: Any) -> bool:
    """Only explicit or manual links may imply completion.

    A suggested link is stored evidence of a possible pairing; it deliberately
    leaves the workout state untouched and must not count as completed.
    """
    return workout.external_activity_id is not None and workout.link_method in {
        "explicit",
        "manual",
    }


def _evidence(
    slot: _WorkoutSlot,
    classification: str,
    recording_state: str,
) -> list[str]:
    codes: list[str] = []
    workout = slot.workout
    if workout.flexible:
        codes.append("flexible_assignment")
    if classification == "cancelled":
        codes.append("explicit_cancelled_status")
    elif classification == "rest":
        codes.append("rest_day")
    elif classification == "skipped":
        codes.append("explicit_skipped_status")
    elif classification == "pending":
        codes.append("not_yet_due_pending")
    elif classification == "unknown":
        codes.append("due_without_recording")
    elif classification == "completed":
        codes.append("completed_status")
    elif classification == "modified":
        codes.append("modified_status")
    if recording_state == "recorded":
        codes.append("recorded_activity_linked")
    elif recording_state == "recorded_not_in_window":
        codes.append("linked_activity_not_in_window")
    elif recording_state == "recorded_not_found_locally":
        codes.append("linked_activity_not_found_locally")
    elif recording_state == "untracked":
        codes.append("manual_untracked_completion")
    elif recording_state == "status_only":
        codes.append("completion_without_recording_evidence")
    if workout.status == "planned" and workout.external_activity_id is not None:
        codes.append("planned_status_with_activity_link")
    return codes


def _workout_planned_values(workout: Any) -> dict[str, float | int | None]:
    return {
        "distance_min_m": workout.distance_min_m,
        "distance_max_m": workout.distance_max_m,
        "duration_min_s": workout.duration_min_s,
        "duration_max_s": workout.duration_max_s,
        "ascent_min_m": workout.ascent_min_m,
        "ascent_max_m": workout.ascent_max_m,
    }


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


def _target_key(target: PlanTarget, index: int) -> str:
    if target.id is not None:
        return f"id:{target.id}"
    return f"index:{index}"


def _target_changes(
    current_week: PlanWeek | None, original_week: PlanWeek | None
) -> dict[str, Any]:
    current_targets = current_week.targets if current_week is not None else []
    original_targets = original_week.targets if original_week is not None else []
    current = {_target_key(t, i): t for i, t in enumerate(current_targets)}
    original = {_target_key(t, i): t for i, t in enumerate(original_targets)}
    added = [_target_payload(current[key]) for key in current if key not in original]
    removed = [_target_payload(original[key]) for key in original if key not in current]
    changed: list[dict[str, Any]] = []
    for key, current_target in current.items():
        if key not in original:
            continue
        before = _target_payload(original[key])
        after = _target_payload(current_target)
        differences = {
            name: {"before": before[name], "after": after[name]}
            for name in _TARGET_CHANGE_FIELDS
            if before[name] != after[name]
        }
        if differences:
            changed.append(
                {
                    "target_id": current_target.id,
                    "changes": differences,
                }
            )
    return {"added": added, "removed": removed, "changed": changed}


def _workout_field_changes(current: Any, original: Any) -> dict[str, dict[str, Any]]:
    changes: dict[str, dict[str, Any]] = {}
    for name in _WORKOUT_CHANGE_FIELDS:
        before = getattr(original, name)
        after = getattr(current, name)
        if before == after:
            continue
        if isinstance(before, date):
            before = before.isoformat()
        if isinstance(after, date):
            after = after.isoformat()
        changes[name] = {"before": before, "after": after}
    return changes


def _changes_payload(
    current_slots: Sequence[_WorkoutSlot],
    original_slots: Sequence[_WorkoutSlot] | None,
    current_weeks: dict[date, PlanWeek],
    original_weeks: dict[date, PlanWeek] | None,
    *,
    start: date,
    end: date,
) -> dict[str, Any]:
    current_by_id = {s.workout.id: s for s in current_slots if s.workout.id is not None}
    original_by_id = (
        {s.workout.id: s for s in original_slots if s.workout.id is not None}
        if original_slots is not None
        else {}
    )
    if original_slots is None:
        return {
            "workouts_added": [],
            "workouts_removed": [],
            "workouts_rescheduled": [],
            "workout_targets_changed": [],
            "workout_status_changed": [],
            "weekly_targets_changed": [],
        }
    current_ids = set(current_by_id)
    original_ids = set(original_by_id)

    added: list[int] = []
    removed: list[int] = []
    rescheduled: list[dict[str, Any]] = []
    target_changes: list[dict[str, Any]] = []
    status_changes: list[dict[str, Any]] = []
    for workout_id in sorted(current_ids & original_ids):
        current_slot = current_by_id[workout_id]
        original_slot = original_by_id[workout_id]
        current = current_slot.workout
        original = original_slot.workout
        changes = _workout_field_changes(current, original)
        week_moved = current_slot.week_start != original_slot.week_start
        if not changes and not week_moved:
            continue
        if "scheduled_date" in changes or week_moved or "week_id" in changes:
            rescheduled_entry: dict[str, Any] = {"workout_id": workout_id}
            if "scheduled_date" in changes:
                rescheduled_entry["before"] = changes["scheduled_date"]["before"]
                rescheduled_entry["after"] = changes["scheduled_date"]["after"]
            if week_moved or "week_id" in changes:
                rescheduled_entry["week_start_before"] = _iso(original_slot.week_start)
                rescheduled_entry["week_start_after"] = _iso(current_slot.week_start)
            rescheduled.append(rescheduled_entry)
        status_difference = {name: value for name, value in changes.items() if name == "status"}
        if status_difference:
            status_changes.append({"workout_id": workout_id, "changes": status_difference})
        metrics_difference = {
            name: value
            for name, value in changes.items()
            if name
            in {
                "sport",
                "workout_type",
                "distance_min_m",
                "distance_max_m",
                "duration_min_s",
                "duration_max_s",
                "ascent_min_m",
                "ascent_max_m",
            }
        }
        if metrics_difference:
            target_changes.append({"workout_id": workout_id, "changes": metrics_difference})
    for workout_id in sorted(current_ids - original_ids):
        slot = current_by_id[workout_id]
        if _in_window(slot, start, end):
            added.append(workout_id)
    for workout_id in sorted(original_ids - current_ids):
        slot = original_by_id[workout_id]
        if _in_window(slot, start, end):
            removed.append(workout_id)

    weekly: list[dict[str, Any]] = []
    for week_start in sorted(set(current_weeks) | set(original_weeks or {})):
        changes = _target_changes(
            current_weeks.get(week_start),
            (original_weeks or {}).get(week_start),
        )
        if any(changes[name] for name in ("added", "removed", "changed")):
            weekly.append({"week_start": _iso(week_start), **changes})

    return {
        "workouts_added": added,
        "workouts_removed": removed,
        "workouts_rescheduled": rescheduled,
        "workout_targets_changed": target_changes,
        "workout_status_changed": status_changes,
        "weekly_targets_changed": weekly,
    }


def _serialize_targets(week: PlanWeek | None) -> list[dict[str, Any]]:
    if week is None:
        return []
    return [_target_payload(target) for target in week.targets]


_STRUCTURED_TARGET_METRICS: dict[str, tuple[str, str]] = {
    "run_distance": ("distance_m", "running"),
    "run_duration": ("duration_s", "running"),
    "run_elevation_gain": ("ascent_m", "running"),
    "run_session_count": ("session_count", "running"),
    "strength_session_count": ("session_count", "strength"),
}


def _target_metric_spec(target: PlanTarget) -> tuple[str, str] | None:
    if target.metric is not None:
        return _STRUCTURED_TARGET_METRICS.get(target.metric)
    category = "strength" if target.kind == "strength" else "running"
    if target.distance_m is not None:
        return "distance_m", category
    if target.duration_s is not None:
        return "duration_s", category
    if target.ascent_m is not None:
        return "ascent_m", category
    return None


def _target_estimate(target: PlanTarget, metric: str) -> float | int | None:
    if target.min_value is not None or target.max_value is not None:
        return _midpoint(target.min_value, target.max_value)
    if target.target_value is not None:
        return target.target_value
    legacy_value = getattr(target, metric, None)
    return legacy_value if isinstance(legacy_value, int | float) else None


def _serialize_weekly_targets(
    week: PlanWeek | None,
    actual_by_category: dict[str, _Metrics],
    manual_untracked_sessions: dict[str, int],
    *,
    exact: bool,
) -> list[dict[str, Any]]:
    if week is None:
        return []
    targets: list[dict[str, Any]] = []
    for target in week.targets:
        payload = _target_payload(target)
        spec = _target_metric_spec(target)
        target_value: float | int | None = None
        recorded_actual_value: float | int | None = None
        manual_untracked_value: float | int | None = None
        observed_actual_value: float | int | None = None
        actual_value: float | int | None = None
        remaining_value: float | int | None = None
        if spec is not None:
            metric, category = spec
            target_value = _target_estimate(target, metric)
            actual = actual_by_category.get(category)
            if metric == "session_count":
                recorded_actual_value = (
                    0 if actual is None else int(actual.metrics()["session_count"] or 0)
                )
                manual_untracked_value = manual_untracked_sessions.get(category, 0)
                observed_actual_value = int(recorded_actual_value) + int(manual_untracked_value)
            elif actual is not None:
                recorded_actual_value = actual.metrics().get(metric)
                observed_actual_value = recorded_actual_value
            if exact and observed_actual_value is not None:
                actual_value = observed_actual_value
                if target_value is not None:
                    remaining = max(float(target_value) - float(observed_actual_value), 0.0)
                    remaining_value = int(remaining) if metric == "session_count" else remaining
            payload.update(
                {
                    "resolved_metric": metric,
                    "resolved_category": category,
                }
            )
        payload.update(
            {
                "target_value": target_value,
                "recorded_actual_value": recorded_actual_value,
                "manual_untracked_value": manual_untracked_value,
                "observed_actual_value": observed_actual_value,
                "actual_value": actual_value,
                "remaining_value": remaining_value,
            }
        )
        targets.append(payload)
    return targets


def build_plan_adherence(
    *,
    plan: TrainingPlan,
    original_plan: TrainingPlan | None,
    activities: Sequence[Activity],
    start: date,
    end: date,
    as_of: date,
    tz: tzinfo,
    current_basis: str,
    current_revision: int | None,
    original_revision: int | None,
    warnings: Iterable[str] = (),
    current_snapshot_available: bool = True,
    provider_coverage: dict[str, Any] | None = None,
    week_coverage: dict[date, dict[str, Any]] | None = None,
    proven_manual_untracked_ids: Iterable[int] = (),
    manual_untracked_uncertain: bool = False,
    manual_untracked_history_differs: bool = False,
    manual_untracked_affected_weeks: Iterable[date] = (),
    absent_activity_identities: Iterable[tuple[str, str]] = (),
) -> dict[str, Any]:
    """Build a deterministic, JSON-safe plan adherence payload."""
    if start > end:
        raise ValueError("start must be on or before end")
    if (end - start).days + 1 > MAX_ADHERENCE_WINDOW_DAYS:
        raise ValueError(f"adherence window must be at most {MAX_ADHERENCE_WINDOW_DAYS} days")

    current_all = _flatten_plan(plan)
    original_all = _flatten_plan(original_plan) if original_plan is not None else None
    current_window = _selected(current_all, start, end)
    original_window = _selected(original_all, start, end) if original_all is not None else []
    current_weeks = {week.week_start: week for week in plan.weeks if week.week_start is not None}
    original_weeks = (
        {week.week_start: week for week in original_plan.weeks if week.week_start is not None}
        if original_plan is not None
        else None
    )

    activities_by_identity: dict[tuple[str, str], Activity] = {}
    for activity in activities:
        activities_by_identity.setdefault(activity.identity, activity)
    unique_activities = list(activities_by_identity.values())

    link_by_identity: dict[tuple[str, str], _WorkoutSlot] = {}
    for slot in current_all:
        workout = slot.workout
        if workout.activity_source is not None and workout.external_activity_id is not None:
            link_by_identity[(workout.activity_source, workout.external_activity_id)] = slot

    absent_identities = set(absent_activity_identities)
    proven_manual_ids = set(proven_manual_untracked_ids)
    manual_affected_weeks = set(manual_untracked_affected_weeks)
    warning_set = set(warnings)
    if original_revision is None:
        warning_set.add("original_plan_revision_unavailable")
    if not current_snapshot_available:
        warning_set.add("current_plan_snapshot_unavailable")
    if manual_untracked_uncertain:
        warning_set.add("manual_untracked_completion_as_of_unknown")
    if manual_untracked_history_differs:
        warning_set.add("manual_untracked_as_of_differs_from_current")
    coverage_status = (provider_coverage or {}).get("status")
    if coverage_status == "partial":
        warning_set.add("provider_coverage_partial")
    elif coverage_status != "complete":
        warning_set.add("provider_coverage_unknown")
    if not plan.weeks:
        warning_set.add("plan_has_no_weeks")
    if not current_window:
        warning_set.add("no_workouts_in_window")

    totals_actual = _Metrics()
    totals_planned = _Metrics()
    totals_original = _Metrics()
    totals_pending = _Metrics()
    totals_coverage = _Coverage()
    workout_type_counts: dict[str, dict[str, int]] = {}
    recorded_type_counts: dict[str, dict[str, int]] = {}

    category_actual: dict[str, _Metrics] = {}
    category_planned: dict[str, _Metrics] = {}
    category_original: dict[str, _Metrics] = {}
    category_pending: dict[str, _Metrics] = {}
    category_coverage: dict[str, _Coverage] = {}

    activity_local_dates: dict[tuple[str, str], date | None] = {}
    activity_week_starts: set[date] = set()
    observed_activities: list[Activity] = []
    observed_identities: set[tuple[str, str]] = set()
    for activity in unique_activities:
        local_day = _activity_local_date(activity, tz)
        activity_local_dates[activity.identity] = local_day
        if local_day is None:
            warning_set.add("recorded_activity_missing_start_time")
        if _activity_in_observed_window(local_day, start=start, end=end, as_of=as_of):
            observed_activities.append(activity)
            observed_identities.add(activity.identity)
            assert local_day is not None
            activity_week_starts.add(_week_start(local_day))

    workout_entries: list[dict[str, Any]] = []
    classification_by_id: dict[int, str] = {}
    for slot in current_window:
        workout = slot.workout
        link_declared = _has_confirmed_link(workout)
        identity = (
            (workout.activity_source, workout.external_activity_id)
            if workout.activity_source is not None and workout.external_activity_id is not None
            else None
        )
        found_activity = activities_by_identity.get(identity) if identity is not None else None
        linked_activity = (
            found_activity
            if found_activity is not None
            and _activity_in_observed_window(
                activity_local_dates.get(found_activity.identity),
                start=start,
                end=end,
                as_of=as_of,
            )
            else None
        )
        identity_absent = identity is not None and identity in absent_identities
        recording_state = _recording_state(slot, linked_activity, identity_absent=identity_absent)
        classification = _classify(slot, as_of, link_declared=link_declared)
        if workout.id is not None:
            classification_by_id[workout.id] = classification
        if workout.external_activity_id is not None and found_activity is None:
            warning_set.add(
                "linked_activity_not_found_locally"
                if identity_absent
                else "linked_activity_not_in_window"
            )
        if found_activity is not None and linked_activity is None:
            warning_set.add("linked_activity_outside_window")
        if workout.status == "planned" and link_declared:
            warning_set.add("planned_workout_has_activity_link")
        if (
            workout.status in {"completed", "modified"}
            and workout.external_activity_id is None
            and workout.completion_method != "manual_untracked"
        ):
            warning_set.add("completion_without_recording_evidence")

        coverage = category_coverage.setdefault(workout.sport, _Coverage())
        coverage.add(classification, recording_state)
        totals_coverage.add(classification, recording_state)

        type_bucket = workout_type_counts.setdefault(
            workout.workout_type,
            {
                "planned_to_date": 0,
                "completed": 0,
                "modified": 0,
                "skipped": 0,
                "pending": 0,
                "unknown": 0,
            },
        )
        if _counts_in_planned_to_date(slot, as_of):
            type_bucket["planned_to_date"] += 1
        if classification in {"completed", "modified", "skipped", "pending", "unknown"}:
            type_bucket[classification] += 1

        if _counts_in_planned_to_date(slot, as_of):
            planned = category_planned.setdefault(workout.sport, _Metrics())
            planned.add_planned(workout)
            totals_planned.add_planned(workout)
        if _counts_in_pending(slot, as_of):
            pending = category_pending.setdefault(workout.sport, _Metrics())
            pending.add_planned(workout)
            totals_pending.add_planned(workout)

        original_slot = None
        if original_all is not None:
            original_slot = next(
                (
                    candidate
                    for candidate in original_all
                    if candidate.workout.id is not None and candidate.workout.id == workout.id
                ),
                None,
            )
        original_values = (
            _workout_planned_values(original_slot.workout) if original_slot is not None else None
        )
        changes = (
            _workout_field_changes(workout, original_slot.workout)
            if original_slot is not None
            else {}
        )
        workout_entries.append(
            {
                "id": workout.id,
                "week_start": _iso(slot.week_start),
                "scheduled_date": _iso(workout.scheduled_date),
                "sport": workout.sport,
                "workout_type": workout.workout_type,
                "status": workout.status,
                "category": workout.sport,
                "due": _due_for_totals(slot, as_of),
                "classification": classification,
                "recording_state": recording_state,
                "evidence": _evidence(slot, classification, recording_state),
                "planned": _workout_planned_values(workout),
                "original_planned": original_values,
                "revision_changed_fields": sorted(changes),
                "activity_source": workout.activity_source,
                "external_activity_id": workout.external_activity_id,
                "link_method": workout.link_method,
                "completion_method": workout.completion_method,
                "recorded_activity_found": found_activity is not None,
                "actual": (
                    _activity_payload(
                        linked_activity,
                        activity_local_dates.get(linked_activity.identity),
                    )
                    if linked_activity is not None
                    else None
                ),
            }
        )

    if original_all is not None:
        for slot in original_window:
            workout = slot.workout
            if _counts_in_planned_to_date(slot, as_of):
                category_original.setdefault(workout.sport, _Metrics()).add_planned(workout)
                totals_original.add_planned(workout)

    for activity in observed_activities:
        category = activity.category
        actual = category_actual.setdefault(category, _Metrics())
        actual.add_activity(activity)
        totals_actual.add_activity(activity)
        type_bucket = recorded_type_counts.setdefault(category, {})
        raw_type = activity.activity_type or "unknown"
        type_bucket[raw_type] = type_bucket.get(raw_type, 0) + 1
        for metric, value in (
            ("distance_m", activity.distance),
            ("duration_s", activity.duration),
            ("ascent_m", activity.elevation_gain),
        ):
            if value is None:
                warning_set.add(f"recorded_activity_missing_{metric}")

    linked_activity_count = 0
    linked_outside_window_count = 0
    unmatched_activities: list[dict[str, Any]] = []
    for activity in observed_activities:
        identity = activity.identity
        linked_slot = link_by_identity.get(identity)
        if linked_slot is not None:
            if linked_slot.workout.id in classification_by_id:
                linked_activity_count += 1
            else:
                linked_outside_window_count += 1
            continue
        local_day = activity_local_dates.get(identity)
        unmatched_activities.append(
            {
                **_activity_payload(activity, local_day),
                "linked_workout_id": None,
                "linked_workout_in_window": False,
            }
        )

    weeks_payload = _build_weeks(
        start=start,
        end=end,
        as_of=as_of,
        current_window=current_window,
        original_window=original_window,
        current_weeks=current_weeks,
        original_weeks=original_weeks,
        week_coverage=week_coverage or {},
        activities_by_identity=activities_by_identity,
        activity_local_dates=activity_local_dates,
        observed_identities=observed_identities,
        absent_identities=absent_identities,
        proven_manual_untracked_ids=proven_manual_ids,
        manual_untracked_affected_weeks=manual_affected_weeks,
        activity_week_starts=activity_week_starts,
    )

    category_payload: dict[str, Any] = {}
    for category_name in sorted(
        set(category_coverage)
        | set(category_actual)
        | set(category_planned)
        | set(category_original)
        | set(category_pending)
    ):
        actual = category_actual.get(category_name, _Metrics())
        planned = category_planned.get(category_name, _Metrics())
        original = category_original.get(category_name, _Metrics())
        pending = category_pending.get(category_name, _Metrics())
        category_payload[category_name] = {
            "actual": actual.metrics(),
            "actual_missing": actual.missing(),
            "planned_to_date": planned.metrics(),
            "planned_to_date_missing": planned.missing(),
            "original_planned_to_date": original.metrics(),
            "original_planned_to_date_missing": original.missing(),
            "pending": pending.metrics(),
            "pending_missing": pending.missing(),
            "coverage": category_coverage.get(category_name, _Coverage()).as_dict(),
            "recorded_activity_types": recorded_type_counts.get(category_name, {}),
        }

    changes_payload = _changes_payload(
        current_all,
        original_all,
        current_weeks,
        original_weeks,
        start=start,
        end=end,
    )

    coverage_payload = totals_coverage.as_dict()
    coverage_payload.update(
        {
            "recorded_activities_total": len(observed_activities),
            "recorded_activities_linked": linked_activity_count,
            "recorded_activities_linked_outside_window": linked_outside_window_count,
            "recorded_activities_unmatched": len(unmatched_activities),
            "recorded_activities_missing_distance_m": totals_actual.missing_distance_m,
            "recorded_activities_missing_duration_s": totals_actual.missing_duration_s,
            "recorded_activities_missing_ascent_m": totals_actual.missing_ascent_m,
        }
    )

    return {
        "plan": {
            "id": plan.id,
            "title": plan.title,
            "status": plan.status,
            "version": plan.version,
            "current_revision": plan.current_revision,
        },
        "window": {
            "start": start.isoformat(),
            "end": end.isoformat(),
            "as_of": as_of.isoformat(),
            "timezone": getattr(tz, "key", str(tz)),
        },
        "comparison": {
            "current_basis": current_basis,
            "current_revision": current_revision,
            "current_snapshot_available": current_snapshot_available,
            "original_basis": "revision" if original_plan is not None else "unavailable",
            "original_revision": original_revision,
            "planned_target_method": PLANNED_TARGET_METHOD,
        },
        "provider_coverage": provider_coverage
        or {
            "dataset": "activities",
            "start": start.isoformat(),
            "end": end.isoformat(),
            "as_of": as_of.isoformat(),
            "status": "unknown",
            "covered_days": None,
            "total_days": (end - start).days + 1,
            "is_partial": False,
            "is_complete": False,
        },
        "units": {
            "distance_m": "m",
            "duration_s": "s",
            "ascent_m": "m",
            "session_count": "count",
        },
        "totals": {
            "actual": totals_actual.metrics(),
            "actual_missing": totals_actual.missing(),
            "planned_to_date": totals_planned.metrics(),
            "planned_to_date_missing": totals_planned.missing(),
            "original_planned_to_date": totals_original.metrics(),
            "original_planned_to_date_missing": totals_original.missing(),
            "pending": totals_pending.metrics(),
            "pending_missing": totals_pending.missing(),
        },
        "coverage": coverage_payload,
        "workout_types": workout_type_counts,
        "recorded_activity_types": recorded_type_counts,
        "by_category": category_payload,
        "weeks": weeks_payload,
        "workouts": workout_entries,
        "unmatched_activities": unmatched_activities,
        "changes": changes_payload,
        "warnings": sorted(warning_set),
    }


def _activity_local_date(activity: Activity, tz: tzinfo) -> date | None:
    start = activity.start_time
    if start is None:
        return None
    if start.tzinfo is None:
        return start.date()
    return start.astimezone(tz).date()


def _activity_payload(activity: Activity, local_day: date | None) -> dict[str, Any]:
    return {
        "activity_source": activity.source,
        "external_activity_id": activity.external_id,
        "activity_type": activity.activity_type,
        "category": activity.category,
        "local_date": _iso(local_day),
        "distance_m": activity.distance,
        "duration_s": activity.duration,
        "ascent_m": activity.elevation_gain,
    }


def _build_weeks(
    *,
    start: date,
    end: date,
    as_of: date,
    current_window: Sequence[_WorkoutSlot],
    original_window: Sequence[_WorkoutSlot],
    current_weeks: dict[date, PlanWeek],
    original_weeks: dict[date, PlanWeek] | None,
    week_coverage: dict[date, dict[str, Any]],
    activities_by_identity: dict[tuple[str, str], Activity],
    activity_local_dates: dict[tuple[str, str], date | None],
    observed_identities: set[tuple[str, str]],
    absent_identities: set[tuple[str, str]],
    proven_manual_untracked_ids: set[int],
    manual_untracked_affected_weeks: set[date],
    activity_week_starts: set[date],
) -> list[dict[str, Any]]:
    week_starts = set(activity_week_starts)
    week_starts.update(current_weeks)
    week_starts.update(original_weeks or {})
    for slot in current_window:
        week_starts.add(slot.week_start)
    for slot in original_window:
        week_starts.add(slot.week_start)

    payload: list[dict[str, Any]] = []
    for week_start in sorted(week_starts):
        week_end = _week_end(week_start)
        if week_end < start or week_start > end:
            continue
        current_slots = [slot for slot in current_window if slot.week_start == week_start]
        original_slots = [slot for slot in original_window if slot.week_start == week_start]
        week_activity_objects = [
            activities_by_identity[identity]
            for identity, local_day in activity_local_dates.items()
            if local_day is not None
            and _week_start(local_day) == week_start
            and identity in observed_identities
        ]
        actual = _Metrics()
        actual_by_category: dict[str, _Metrics] = {}
        for activity in week_activity_objects:
            actual.add_activity(activity)
            actual_by_category.setdefault(activity.category, _Metrics()).add_activity(activity)
        planned = _Metrics()
        pending = _Metrics()
        coverage = _Coverage()
        for slot in current_slots:
            classification = _classify(
                slot,
                as_of,
                link_declared=_has_confirmed_link(slot.workout),
            )
            identity = (
                (slot.workout.activity_source, slot.workout.external_activity_id)
                if slot.workout.activity_source is not None
                and slot.workout.external_activity_id is not None
                else None
            )
            linked_activity = (
                activities_by_identity.get(identity)
                if identity is not None and identity in observed_identities
                else None
            )
            identity_absent = identity is not None and identity in absent_identities
            recording_state = _recording_state(
                slot, linked_activity, identity_absent=identity_absent
            )
            coverage.add(classification, recording_state)
            if _counts_in_planned_to_date(slot, as_of):
                planned.add_planned(slot.workout)
            if _counts_in_pending(slot, as_of):
                pending.add_planned(slot.workout)
        original = _Metrics()
        for slot in original_slots:
            if _counts_in_planned_to_date(slot, as_of):
                original.add_planned(slot.workout)
        manual_untracked_sessions: dict[str, int] = {}
        for slot in current_slots:
            workout = slot.workout
            if (
                workout.id in proven_manual_untracked_ids
                and workout.status in {"completed", "modified"}
                and workout.completion_method == "manual_untracked"
                and workout.external_activity_id is None
                and not _is_rest(slot)
            ):
                manual_untracked_sessions[workout.sport] = (
                    manual_untracked_sessions.get(workout.sport, 0) + 1
                )
        current_week = current_weeks.get(week_start)
        original_week = (original_weeks or {}).get(week_start)
        week_coverage_payload = week_coverage.get(week_start) or {
            "dataset": "activities",
            "start": _iso(week_start),
            "end": _iso(min(week_end, end, as_of)),
            "as_of": _iso(as_of),
            "status": "unknown",
            "covered_days": None,
            "total_days": 0,
            "is_partial": False,
            "is_complete": False,
        }
        manual_untracked_week_uncertain = week_start in manual_untracked_affected_weeks
        exact_week_actual = (
            week_coverage_payload.get("status") == "complete"
            and not manual_untracked_week_uncertain
        )
        target_changes = (
            _target_changes(current_week, original_week)
            if original_weeks is not None
            else {"added": [], "removed": [], "changed": []}
        )
        payload.append(
            {
                "week_start": _iso(week_start),
                "week_end": _iso(week_end),
                "state": (
                    "future" if as_of < week_start else "ongoing" if as_of <= week_end else "past"
                ),
                "recovery_week": (
                    current_week.recovery_week
                    if current_week is not None
                    else original_week.recovery_week
                    if original_week is not None
                    else None
                ),
                "actual": actual.metrics(),
                "actual_missing": actual.missing(),
                "planned_to_date": planned.metrics(),
                "planned_to_date_missing": planned.missing(),
                "original_planned_to_date": original.metrics(),
                "original_planned_to_date_missing": original.missing(),
                "pending": pending.metrics(),
                "pending_missing": pending.missing(),
                "coverage": coverage.as_dict(),
                "targets": _serialize_targets(current_week),
                "original_targets": _serialize_targets(original_week),
                "target_changes": target_changes,
                "weekly_targets": {
                    "available": current_week is not None,
                    "coverage": week_coverage_payload,
                    "targets": _serialize_weekly_targets(
                        current_week,
                        actual_by_category,
                        manual_untracked_sessions,
                        exact=exact_week_actual,
                    ),
                    "original_targets": _serialize_targets(original_week),
                    "target_changes": target_changes,
                    "recorded_actual": actual.metrics(),
                    "manual_untracked_uncertain": manual_untracked_week_uncertain,
                    "exact_actual_available": exact_week_actual,
                    "actual": actual.metrics() if exact_week_actual else None,
                    "pending_workouts": pending.metrics(),
                },
            }
        )
    return payload
