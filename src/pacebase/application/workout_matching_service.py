"""Application service — deterministic workout matching and explicit links.

This service composes read evidence and delegates every write to the audited
plan revision path. It never changes a workout state on its own: callers must
explicitly link an activity, unlink one, or update a status with an expected
plan version. Candidate output contains objective evidence only.
"""

from __future__ import annotations

import heapq
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from pacebase.domain.entities import Activity, PlannedWorkout, PlanRevision, TrainingPlan
from pacebase.domain.errors import ConflictError, NotFoundError
from pacebase.domain.workout_matching import (
    WorkoutActivityCandidate,
    candidate_sort_key,
    evaluate_activity_match,
)

_MAX_WINDOW_DAYS = 366
_MAX_WORKOUTS = 1000
_MAX_CANDIDATES = 500
_MAX_ACTIVITY_ROWS = 1000
_LINK_LOOKUP_BATCH = 400


class _MatchingRepository(Protocol):
    async def list_range(self, start: datetime, end: datetime) -> Sequence[Activity]: ...

    async def list_range_bounded(
        self, start: datetime, end: datetime, *, limit: int
    ) -> tuple[Sequence[Activity], bool]: ...

    async def get_planned_workout(self, workout_id: int) -> PlannedWorkout | None: ...

    async def find_workout_for_activity(
        self, activity_source: str, external_activity_id: str
    ) -> PlannedWorkout | None: ...

    async def find_workouts_for_activities(
        self, identities: Sequence[tuple[str, str]]
    ) -> dict[tuple[str, str], PlannedWorkout]: ...

    async def get_activity_by_source(self, source: str, external_id: str) -> Activity | None: ...

    async def list_planned_workouts(
        self,
        *,
        start: date,
        end: date,
        plan_id: int | None = None,
        status: str | None = None,
        limit: int = 500,
    ) -> Sequence[PlannedWorkout]: ...


class _RevisionPlanner(Protocol):
    async def get_planned_workouts(
        self,
        *,
        start: date,
        end: date,
        plan_id: int | None = None,
        status: str | None = None,
        limit: int = 500,
    ) -> list[PlannedWorkout]: ...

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
    ) -> Any: ...


@dataclass(frozen=True, kw_only=True)
class WorkoutActivityMatchResult:
    """Bounded candidate list with deterministic evidence."""

    start: date
    end: date
    candidates: list[WorkoutActivityCandidate]
    truncated: bool
    activity_truncated: bool = False
    workout_input_truncated: bool = False
    warnings: list[str] = field(default_factory=list)


@dataclass(frozen=True, kw_only=True)
class WorkoutTransitionResult:
    """Result of an explicit link, unlink or status revision."""

    plan: TrainingPlan
    workout: PlannedWorkout
    revision: PlanRevision
    warnings: list[str]
    idempotent_replay: bool = False


class WorkoutMatchingService:
    """Deterministic matching evidence and audited workout activity links."""

    def __init__(
        self,
        *,
        repository: _MatchingRepository,
        planning_service: _RevisionPlanner,
        tz: ZoneInfo | None = None,
    ) -> None:
        self._repository = repository
        self._planning_service = planning_service
        self._tz = tz or UTC

    async def find_workout_activity_matches(
        self,
        *,
        start: date,
        end: date,
        plan_id: int | None = None,
        limit: int = 200,
    ) -> WorkoutActivityMatchResult:
        """Return evidence-only candidates for workouts in an inclusive range."""
        if type(start) is not date or type(end) is not date:
            raise ValueError("start and end must be dates")
        if start > end:
            raise ValueError("start must be on or before end")
        if (end - start).days + 1 > _MAX_WINDOW_DAYS:
            raise ValueError(f"matching window must be at most {_MAX_WINDOW_DAYS} days")
        if not (1 <= limit <= _MAX_CANDIDATES):
            raise ValueError(f"limit must be 1..{_MAX_CANDIDATES}, got {limit}")

        workouts, workout_input_truncated = await self._load_bounded_workouts(
            start=start,
            end=end,
            plan_id=plan_id,
        )
        windows: list[tuple[PlannedWorkout, tuple[date, date]]] = []
        needed_days: set[date] = set()
        for workout in workouts:
            if workout.status == "cancelled" or workout.workout_type == "rest":
                continue
            window = self._workout_window(workout, start=start, end=end)
            if window is None:
                continue
            windows.append((workout, window))
            day = window[0]
            while day <= window[1]:
                needed_days.add(day)
                day += timedelta(days=1)

        # Fetch and bucket only the athlete-local days that can produce a
        # candidate. This keeps CPU and SQLite rows proportional to the
        # matched workout windows instead of the whole requested range.
        activities, activity_truncated = await self._activities_for_days(needed_days)
        by_local_day: dict[date, list[Activity]] = {}
        for activity in activities:
            if activity.start_time is None:
                continue
            local_day = activity.start_time.astimezone(self._tz).date()
            by_local_day.setdefault(local_day, []).append(activity)

        links = await self._links_for_activities([activity.identity for activity in activities])
        candidates, candidates_truncated = self._bounded_candidates(
            windows,
            by_local_day=by_local_day,
            links=links,
            limit=limit,
        )
        warnings: list[str] = []
        if activity_truncated:
            warnings.append("activity_candidate_rows_truncated")
        if candidates_truncated:
            warnings.append("candidate_limit_truncated")
        if workout_input_truncated:
            warnings.append("workout_input_truncated")
        return WorkoutActivityMatchResult(
            start=start,
            end=end,
            candidates=candidates,
            truncated=candidates_truncated,
            activity_truncated=activity_truncated,
            workout_input_truncated=workout_input_truncated,
            warnings=warnings,
        )

    async def link_workout_activity(
        self,
        workout_id: int,
        *,
        activity_source: str,
        external_activity_id: str,
        expected_version: int,
        reason: str | None = None,
        link_method: str = "explicit",
        status: str = "completed",
        actor: str | None = None,
        source: str | None = None,
        idempotency_key: str | None = None,
    ) -> WorkoutTransitionResult:
        """Link a recorded activity and auditedly apply the requested status.

        Explicit and manual links may complete or mark the workout modified.
        A ``suggested`` link is evidence only: it must use ``status='planned'``
        and never declares a completion method.
        """
        workout = await self._require_workout(workout_id)
        activity = await self._repository.get_activity_by_source(
            activity_source, external_activity_id
        )
        if activity is None:
            raise NotFoundError(f"activity {activity_source}:{external_activity_id} not found")
        existing = await self._repository.find_workout_for_activity(
            activity_source, external_activity_id
        )
        if existing is not None and existing.id != workout_id:
            raise ConflictError(
                f"activity {activity_source}:{external_activity_id} is already "
                f"linked to workout id={existing.id}"
            )
        result = await self._planning_service.revise_training_plan(
            self._require_plan_id(workout),
            expected_version=expected_version,
            changes={
                "operations": [
                    {
                        "op": "link_workout_activity",
                        "workout_id": workout_id,
                        "activity_source": activity_source,
                        "external_activity_id": external_activity_id,
                        "link_method": link_method,
                        "status": status,
                    }
                ]
            },
            reason=reason or "workout activity linked explicitly",
            actor=actor,
            source=source,
            idempotency_key=idempotency_key,
        )
        return self._transition(result, workout_id)

    async def unlink_workout_activity(
        self,
        workout_id: int,
        *,
        expected_version: int,
        reason: str | None = None,
        actor: str | None = None,
        source: str | None = None,
        idempotency_key: str | None = None,
    ) -> WorkoutTransitionResult:
        """Clear an activity link and return the workout to ``planned``."""
        workout = await self._require_workout(workout_id)
        result = await self._planning_service.revise_training_plan(
            self._require_plan_id(workout),
            expected_version=expected_version,
            changes={
                "operations": [
                    {
                        "op": "unlink_workout_activity",
                        "workout_id": workout_id,
                    }
                ]
            },
            reason=reason or "workout activity unlinked explicitly",
            actor=actor,
            source=source,
            idempotency_key=idempotency_key,
        )
        return self._transition(result, workout_id)

    async def update_workout_status(
        self,
        workout_id: int,
        *,
        status: str,
        expected_version: int,
        reason: str | None = None,
        untracked: bool = False,
        actor: str | None = None,
        source: str | None = None,
        idempotency_key: str | None = None,
    ) -> WorkoutTransitionResult:
        """Explicitly set a workout status, including manual untracked completion."""
        workout = await self._require_workout(workout_id)
        result = await self._planning_service.revise_training_plan(
            self._require_plan_id(workout),
            expected_version=expected_version,
            changes={
                "operations": [
                    {
                        "op": "update_workout_status",
                        "workout_id": workout_id,
                        "status": status,
                        "untracked": untracked,
                    }
                ]
            },
            reason=reason or "workout status updated explicitly",
            actor=actor,
            source=source,
            idempotency_key=idempotency_key,
        )
        return self._transition(result, workout_id)

    async def _require_workout(self, workout_id: int) -> PlannedWorkout:
        if isinstance(workout_id, bool) or not isinstance(workout_id, int) or workout_id <= 0:
            raise ValueError(f"workout_id must be a positive integer, got {workout_id!r}")
        workout = await self._repository.get_planned_workout(workout_id)
        if workout is None:
            raise NotFoundError(f"planned workout id={workout_id} not found")
        return workout

    @staticmethod
    def _require_plan_id(workout: PlannedWorkout) -> int:
        if workout.plan_id is None:
            raise ValueError(f"workout id={workout.id} has no parent plan")
        return workout.plan_id

    def _transition(self, result: Any, workout_id: int) -> WorkoutTransitionResult:
        for week in result.plan.weeks:
            for workout in week.workouts:
                if workout.id == workout_id:
                    return WorkoutTransitionResult(
                        plan=result.plan,
                        workout=workout,
                        revision=result.revision,
                        warnings=list(result.warnings),
                        idempotent_replay=bool(result.idempotent_replay),
                    )
        raise NotFoundError(f"planned workout id={workout_id} not found after revision")

    async def _load_bounded_workouts(
        self, *, start: date, end: date, plan_id: int | None
    ) -> tuple[list[PlannedWorkout], bool]:
        """Load at most ``_MAX_WORKOUTS`` workouts and report hidden input loss.

        The application query caps a page at ``_MAX_WORKOUTS``, so a full page is
        ambiguous: it may be exactly the cap or the start of a longer list. A
        full page is probed through the same repository query with one extra
        row, preserving the normal single-query path and the workout cap.

        Both the primary and probe results are reordered by workout identity
        after retrieval so equal rows cannot reorder the processed set. The
        repository LIMIT itself still needs an ``id`` tiebreaker when many
        workouts share date, week and position; that ordering belongs in the
        repository query, not this service.
        """
        workouts = await self._planning_service.get_planned_workouts(
            start=start,
            end=end,
            plan_id=plan_id,
            limit=_MAX_WORKOUTS,
        )
        if len(workouts) < _MAX_WORKOUTS:
            return self._ordered_workouts(workouts), False
        probed = list(
            await self._repository.list_planned_workouts(
                start=start,
                end=end,
                plan_id=plan_id,
                limit=_MAX_WORKOUTS + 1,
            )
        )
        ordered = self._ordered_workouts(probed)
        known_more = len(workouts) > _MAX_WORKOUTS
        return ordered[:_MAX_WORKOUTS], known_more or len(probed) > _MAX_WORKOUTS

    @staticmethod
    def _ordered_workouts(workouts: Sequence[PlannedWorkout]) -> list[PlannedWorkout]:
        """Stable service-side order independent of repository tie behaviour."""
        return sorted(
            workouts,
            key=lambda workout: (
                workout.scheduled_date or workout.week_start or date.min,
                workout.week_start or date.min,
                workout.id or 0,
            ),
        )

    async def _activities_for_days(self, days: set[date]) -> tuple[list[Activity], bool]:
        """Load activities once per contiguous local-day span, bounded by rows.

        Overlapping or adjacent candidate days are coalesced so the number of
        queries and returned rows stays bounded by the matching windows, not
        by the width of the caller's requested range. Dense days are capped at
        ``_MAX_ACTIVITY_ROWS`` total rows with an explicit truncation flag.
        """
        if not days:
            return [], False
        ordered = sorted(days)
        spans: list[tuple[date, date]] = []
        span_start = span_end = ordered[0]
        for day in ordered[1:]:
            if day == span_end + timedelta(days=1):
                span_end = day
                continue
            spans.append((span_start, span_end))
            span_start = span_end = day
        spans.append((span_start, span_end))

        activities: list[Activity] = []
        seen: set[tuple[str, str]] = set()
        remaining = _MAX_ACTIVITY_ROWS
        truncated = False
        for low, high in spans:
            if remaining <= 0:
                truncated = True
                break
            page, page_truncated = await self._repository.list_range_bounded(
                self._local_midnight(low),
                self._local_end_of_day(high),
                limit=remaining,
            )
            for activity in page:
                identity = activity.identity
                if identity in seen:
                    continue
                seen.add(identity)
                activities.append(activity)
            remaining = _MAX_ACTIVITY_ROWS - len(activities)
            if page_truncated:
                truncated = True
                break
        return activities, truncated

    async def _links_for_activities(
        self, identities: Sequence[tuple[str, str]]
    ) -> dict[tuple[str, str], PlannedWorkout]:
        """Resolve activity links in bounded batches instead of N queries."""
        unique = list(dict.fromkeys(identities))
        links: dict[tuple[str, str], PlannedWorkout] = {}
        for start in range(0, len(unique), _LINK_LOOKUP_BATCH):
            batch = unique[start : start + _LINK_LOOKUP_BATCH]
            links.update(await self._repository.find_workouts_for_activities(batch))
        return links

    def _bounded_candidates(
        self,
        windows: Sequence[tuple[PlannedWorkout, tuple[date, date]]],
        *,
        by_local_day: dict[date, list[Activity]],
        links: dict[tuple[str, str], PlannedWorkout],
        limit: int,
    ) -> tuple[list[WorkoutActivityCandidate], bool]:
        """Evaluate candidates while retaining only deterministic top-K.

        The heap bounds retained candidates to ``limit`` regardless of how many
        workout/day pairs exist. All rows evaluated come from the bounded
        activity read, so total work is capped by the row budget.
        """
        heap: list[tuple[tuple[Any, ...], int, WorkoutActivityCandidate]] = []
        total = 0
        for workout, window in windows:
            day = window[0]
            while day <= window[1]:
                for activity in by_local_day.get(day, ()):
                    linked = links.get(activity.identity)
                    candidate = evaluate_activity_match(
                        workout,
                        activity,
                        tz=self._tz,
                        linked_workout_id=linked.id if linked is not None else None,
                        linked_plan_id=linked.plan_id if linked is not None else None,
                    )
                    total += 1
                    entry = (candidate_sort_key(candidate), total, candidate)
                    if len(heap) < limit:
                        heapq.heappush(heap, entry)
                    elif entry[:2] < heap[0][:2]:
                        heapq.heapreplace(heap, entry)
                day += timedelta(days=1)
        ordered = sorted(heap, key=lambda entry: (entry[0], entry[1]))
        return [entry[2] for entry in ordered], total > limit

    def _workout_window(
        self, workout: PlannedWorkout, *, start: date, end: date
    ) -> tuple[date, date] | None:
        if workout.scheduled_date is not None:
            low = max(start, workout.scheduled_date - timedelta(days=1))
            high = min(end, workout.scheduled_date + timedelta(days=1))
            return (low, high) if low <= high else None
        assert workout.week_start is not None
        low = max(start, workout.week_start)
        high = min(end, workout.week_start + timedelta(days=6))
        return (low, high) if low <= high else None

    def _local_midnight(self, day: date) -> datetime:
        return datetime.combine(day, datetime.min.time()).replace(tzinfo=self._tz).astimezone(UTC)

    def _local_end_of_day(self, day: date) -> datetime:
        return datetime.combine(day, datetime.max.time()).replace(tzinfo=self._tz).astimezone(UTC)
