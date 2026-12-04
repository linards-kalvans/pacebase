"""Application service — deterministic aggregated coaching context.

Composes existing read services into one bounded snapshot. It is a
composition layer, not a second analytics engine: recovery, period summaries,
goal progress and plan adherence all come from their existing services. It
never calls MCP tools, never writes, and never returns advice, diagnosis,
injury risk or a training prescription.

Scope-specific payloads are documented in
``docs/coaching-v2-phase-2c-contracts.md``. Historical ``target_date`` values
are accepted but the active-plan structure and activation history are not
reconstructed; limitation codes make that explicit.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta, tzinfo
from typing import Any, Protocol

from pacebase.analytics.coaching_context import (
    FEEDBACK_BASIS_ACTIVITY_MISSING,
    FEEDBACK_BASIS_ACTIVITY_OUTSIDE_RECENT_WINDOW,
    FEEDBACK_BASIS_FLEXIBLE_UNDATED_WORKOUT,
    FEEDBACK_BASIS_PLANNED_WORKOUT_MISSING,
    FEEDBACK_BASIS_PLANNED_WORKOUT_OUTSIDE_ACTIVE_PLAN,
    FEEDBACK_BASIS_PLANNED_WORKOUT_SCHEDULED,
    FEEDBACK_BASIS_RECORDED_ACTIVITY,
    MAX_ACTIVE_GOALS,
    MAX_CONSTRAINTS,
    MAX_GOAL_PROGRESS,
    MAX_PLAN_WEEKS,
    MAX_RECENT_FEELINGS,
    MAX_UPCOMING_RACES,
    SCOPES,
    ActivityFeedbackContextEntry,
    CoachingContextSections,
    GoalProgressEntry,
    build_coaching_context,
    goal_applicability,
)
from pacebase.analytics.trail_readiness import RACE_METHOD
from pacebase.domain.entities import (
    Activity,
    AthleteProfile,
    Goal,
    PlannedWorkout,
    PlanWeek,
    SubjectiveFeeling,
    TrainingConstraint,
    TrainingPlan,
)
from pacebase.domain.errors import NotFoundError

RACE_READINESS_HORIZON_DAYS = 62
RECENT_ACTIVITY_WINDOW_DAYS = 28
WEEKLY_HISTORY_WINDOW_DAYS = 84
UPCOMING_KEY_SESSION_WINDOW_DAYS = 21
MAX_TARGET_DATE_OFFSET_DAYS = 3650
SEASON_LOOKBEHIND_WEEKS = 4
_MEASURABLE_GOAL_PAGE_SIZE = 100
_MAX_MEASURABLE_GOAL_SCAN = 300
_FEEDBACK_PAGE_SIZE = 50
_MAX_FEEDBACK_SCAN = 200
_KEY_WORKOUT_TYPES = frozenset({"intervals", "threshold", "hills", "trail", "race", "long"})
_TODAY_WORKOUT_STATUSES = frozenset({"planned", "completed", "modified", "skipped"})
# Trail readiness is a trail-running heuristic. These explicit surface tokens
# mark a competition where the method does not apply; any other/unknown
# terrain remains applicable but is qualified in the response.
_NON_TRAIL_TERRAIN_TOKENS = frozenset(
    {"road", "track", "pavement", "asphalt", "treadmill", "indoor"}
)
_TRAIL_TERRAIN_TOKENS = frozenset(
    {"trail", "mountain", "fell", "ultra", "vertical", "hilly", "hill"}
)


class _CoachingContextPlanner(Protocol):
    def local_today(self) -> date: ...

    async def get_athlete_profile(self) -> AthleteProfile: ...

    async def list_training_constraints(
        self, *, as_of: date, limit: int = 50
    ) -> Sequence[TrainingConstraint]: ...

    async def list_subjective_feelings(
        self,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> Sequence[SubjectiveFeeling]: ...

    async def list_goals(
        self,
        *,
        status: str | None = None,
        goal_type: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> Sequence[Goal]: ...

    async def list_upcoming_race_goals(
        self,
        *,
        as_of: date,
        limit: int,
        offset: int = 0,
    ) -> Sequence[Goal]: ...

    async def get_goal(self, goal_id: int, *, include_route: bool = False) -> Goal: ...

    async def get_goal_progress(self, goal_id: int, *, as_of: date | None = None) -> Any: ...

    async def get_active_training_plan(self) -> TrainingPlan | None: ...

    async def get_planned_workout(self, workout_id: int) -> PlannedWorkout | None: ...


class _CoachingContextQuery(Protocol):
    async def rolling_training_summary(
        self, *, as_of: date | None = None, windows: Sequence[int] | None = None
    ) -> Any: ...

    async def period_training_summary(self, *, start: date, end: date) -> Any: ...

    async def period_activities(self, *, start: date, end: date) -> Sequence[Activity]: ...

    async def training_history(
        self, *, start: date, end: date, group_by: str = "calendar_week"
    ) -> Any: ...

    async def athlete_summary(
        self, *, as_of: date | None = None, lookback_days: int = 365
    ) -> Any: ...

    async def recovery_status(self, *, day: date | None = None) -> Any: ...

    async def recovery_quality(self, *, day: date | None = None) -> Any: ...

    async def data_quality(self, *, as_of: date | None = None) -> Any: ...

    async def trail_race_readiness(
        self, *, race_date: date, distance_m: float, elevation_gain_m: float
    ) -> Any: ...


class _CoachingContextAdherence(Protocol):
    async def get_plan_adherence(
        self,
        plan_id: int,
        *,
        start: date,
        end: date,
        revision: int | None = None,
        as_of: date | None = None,
    ) -> Any: ...


class _CoachingContextFeedback(Protocol):
    async def list_activity_feedback(
        self,
        *,
        activity_source: str | None = None,
        external_activity_id: str | None = None,
        planned_workout_id: int | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> Sequence[Any]: ...


@dataclass(frozen=True, kw_only=True)
class CoachingContextResult:
    """A fully materialized JSON-safe coaching-context payload."""

    payload: dict[str, Any] = field(default_factory=dict)


def _local_week_start(day: date) -> date:
    return day - timedelta(days=day.weekday())


def _workout_in_week(workout: PlannedWorkout, week_start: date) -> bool:
    """Return True when the workout belongs to the supplied parent week.

    Dated workouts match by date. Undated flexible workouts belong to their
    actual parent week in the plan; a possibly stale ``workout.week_start``
    is not used as evidence of the assignment.
    """
    week_end = week_start + timedelta(days=6)
    if workout.scheduled_date is not None:
        return week_start <= workout.scheduled_date <= week_end
    return workout.flexible


def _today_assignment(
    workout: PlannedWorkout,
    *,
    parent_week_start: date,
    as_of: date,
    as_of_week_start: date,
) -> bool:
    """Return True only for sessions assigned to the as-of local week.

    An undated flexible session is not "today" merely because it is flexible:
    its actual parent week must be the as-of week. Cancelled sessions are not
    today's session; completed, modified, skipped and planned ones stay visible.
    """
    if parent_week_start != as_of_week_start:
        return False
    if workout.status not in _TODAY_WORKOUT_STATUSES:
        return False
    if workout.scheduled_date is not None:
        return workout.scheduled_date == as_of
    return _workout_in_week(workout, parent_week_start)


def _rebind_week(week: PlanWeek) -> PlanWeek:
    """Use the plan's actual parent week start for every workout snapshot."""
    return replace(
        week,
        workouts=[replace(workout, week_start=week.week_start) for workout in week.workouts],
    )


def _week_start_of(week: PlanWeek) -> date:
    week_start = week.week_start
    assert week_start is not None
    return week_start


def _session_sort_key(activity: Activity) -> datetime:
    start_time = activity.start_time
    assert start_time is not None
    return start_time


class CoachingContextService:
    """Read-only deterministic composition of existing coaching services."""

    def __init__(
        self,
        *,
        planning_service: _CoachingContextPlanner,
        query_service: _CoachingContextQuery,
        plan_adherence_service: _CoachingContextAdherence,
        activity_feedback_service: _CoachingContextFeedback | None = None,
        tz: tzinfo,
    ) -> None:
        self._planning = planning_service
        self._query = query_service
        self._adherence = plan_adherence_service
        self._feedback = activity_feedback_service
        self._tz = tz

    async def get_coaching_context(
        self,
        *,
        target_date: date | None = None,
        scope: str = "daily",
        goal_id: int | None = None,
    ) -> CoachingContextResult:
        """Return one bounded, scope-specific coaching context snapshot."""
        if not isinstance(scope, str) or scope not in SCOPES:
            raise ValueError(f"scope must be one of {sorted(SCOPES)}, got {scope!r}")
        if target_date is not None and type(target_date) is not date:
            raise ValueError("target_date must be a date or None")
        if goal_id is not None and (
            isinstance(goal_id, bool) or not isinstance(goal_id, int) or goal_id <= 0
        ):
            raise ValueError(f"goal_id must be a positive integer or None, got {goal_id!r}")

        today = self._planning.local_today()
        if (
            target_date is not None
            and abs((target_date - today).days) > MAX_TARGET_DATE_OFFSET_DAYS
        ):
            raise ValueError(
                "target_date must be within "
                f"{MAX_TARGET_DATE_OFFSET_DAYS} days of today, got {target_date}"
            )
        as_of = target_date if target_date is not None else today
        historical_as_of = as_of != today
        warnings: set[str] = set()
        limitations: set[str] = set()
        missing: set[str] = set()
        if historical_as_of:
            limitations.add("historical_as_of_limitations")
            limitations.add("historical_plan_state_unavailable")
            if as_of > today:
                limitations.add("future_target_date")

        athlete = await self._athlete_profile(missing)
        constraints = list(
            await self._planning.list_training_constraints(as_of=as_of, limit=MAX_CONSTRAINTS + 1)
        )
        recovery = await self._query.recovery_status(day=as_of)
        recovery_quality = await self._recovery_quality_or_none(
            as_of, missing=missing, warnings=warnings
        )
        data_quality = await self._data_quality_or_none(as_of, missing=missing, warnings=warnings)
        feelings = list(
            await self._planning.list_subjective_feelings(
                end=datetime.combine(as_of, time.max, tzinfo=self._tz),
                limit=MAX_RECENT_FEELINGS + 1,
            )
        )
        # Recent sessions and the active plan are needed to resolve which day
        # each feedback record is about before feedback selection happens.
        recent_sessions = await self._recent_sessions(as_of)
        plan = await self._planning.get_active_training_plan()
        activity_feedback = await self._recent_activity_feedback(
            as_of=as_of,
            recent_sessions=recent_sessions,
            plan=plan,
            missing=missing,
            warnings=warnings,
        )
        goals = list(await self._planning.list_goals(status="active", limit=MAX_ACTIVE_GOALS + 1))
        upcoming_races = await self._upcoming_races(as_of=as_of)
        goal_progress, goal_progress_truncated = await self._measurable_goal_progress(
            scope=scope, as_of=as_of, missing=missing, warnings=warnings
        )
        selected_goal, selected_goal_progress, selected_missing = await self._selected_goal(
            goal_id=goal_id,
            scope=scope,
            as_of=as_of,
            upcoming_races=upcoming_races,
            limitations=limitations,
        )
        missing.update(selected_missing)

        rolling = await self._query.rolling_training_summary(as_of=as_of, windows=(7, 28))
        week_start = _local_week_start(as_of)
        calendar_week = (
            await self._query.period_training_summary(start=week_start, end=as_of)
        ).summary
        history_periods: Sequence[Any] = ()
        if scope in {"weekly", "season"}:
            history_start = as_of - timedelta(days=WEEKLY_HISTORY_WINDOW_DAYS - 1)
            history_periods = list(
                (
                    await self._query.training_history(
                        start=history_start, end=as_of, group_by="calendar_week"
                    )
                ).periods
            )
        athlete_summary = None
        if scope == "season":
            athlete_summary = await self._query.athlete_summary(as_of=as_of, lookback_days=365)

        current_week, next_week = self._plan_weeks(plan, week_start)
        scope_weeks = self._plan_weeks_for_scope(
            plan=plan,
            scope=scope,
            week_start=week_start,
            goal=selected_goal,
        )
        todays_workouts = self._todays_workouts(plan, as_of)
        upcoming_key_sessions = self._upcoming_key_sessions(plan, as_of)
        adherence_payload = await self._adherence_payload(
            plan=plan,
            scope=scope,
            as_of=as_of,
            week_start=week_start,
            missing=missing,
            warnings=warnings,
        )
        readiness = await self._race_readiness(
            scope=scope,
            goal=selected_goal,
            as_of=as_of,
            limitations=limitations,
        )

        sections = CoachingContextSections(
            athlete=athlete,
            constraints=constraints,
            recovery=recovery,
            recovery_quality=recovery_quality,
            data_quality=data_quality,
            feelings=feelings,
            activity_feedback=activity_feedback,
            rolling_windows=rolling.windows,
            calendar_week=calendar_week,
            recent_sessions=recent_sessions,
            history_periods=history_periods,
            athlete_summary=athlete_summary,
            active_goals=goals,
            upcoming_races=upcoming_races,
            goal_progress=goal_progress,
            goal_progress_truncated=goal_progress_truncated,
            selected_goal=selected_goal,
            selected_goal_progress=selected_goal_progress,
            plan=plan,
            plan_weeks=scope_weeks,
            plan_blocks=list(plan.blocks) if plan is not None else (),
            historical_as_of=historical_as_of,
            todays_workouts=todays_workouts,
            upcoming_key_sessions=upcoming_key_sessions,
            current_week=current_week,
            next_week=next_week,
            adherence_payload=adherence_payload,
            readiness=readiness,
            warnings=warnings,
            limitations=limitations,
            missing=missing,
        )
        payload = build_coaching_context(
            scope=scope,
            as_of=as_of,
            timezone_name=self._timezone_name(),
            tz=self._tz,
            sections=sections,
        )
        return CoachingContextResult(payload=payload)

    # ------------------------------------------------------------------
    # Composition helpers
    # ------------------------------------------------------------------

    def _timezone_name(self) -> str:
        key = getattr(self._tz, "key", None)
        return key if isinstance(key, str) else str(self._tz)

    async def _athlete_profile(self, missing: set[str]) -> AthleteProfile | None:
        try:
            return await self._planning.get_athlete_profile()
        except NotFoundError:
            missing.add("athlete_profile")
            return None

    async def _recovery_quality_or_none(
        self,
        as_of: date,
        *,
        missing: set[str],
        warnings: set[str],
    ) -> Any:
        """Compose recovery quality, degrading to null on expected data errors.

        Only data-contract errors become a missing section; programming errors
        still propagate so defects are not silently hidden.
        """
        try:
            return await self._query.recovery_quality(day=as_of)
        except TypeError, ValueError, NotFoundError:
            missing.add("recovery_quality")
            warnings.add("recovery_quality_unavailable")
            return None

    async def _data_quality_or_none(
        self,
        as_of: date,
        *,
        missing: set[str],
        warnings: set[str],
    ) -> Any:
        """Compose as-of data quality, degrading to null on expected data errors."""
        try:
            return await self._query.data_quality(as_of=as_of)
        except TypeError, ValueError, NotFoundError:
            missing.add("data_quality")
            warnings.add("data_quality_unavailable")
            return None

    async def _upcoming_races(self, *, as_of: date) -> list[Goal]:
        """Return active upcoming race goals in date then ID order.

        The repository query already filters active upcoming races and orders
        by ``(target_date, id)``, so the first row is the earliest race
        regardless of insertion order. One extra row is requested so the
        serializer can report truncation truthfully without a scan cap.
        """
        return list(
            await self._planning.list_upcoming_race_goals(
                as_of=as_of,
                limit=MAX_UPCOMING_RACES + 1,
            )
        )

    async def _measurable_goal_progress(
        self,
        *,
        scope: str,
        as_of: date,
        missing: set[str],
        warnings: set[str],
    ) -> tuple[list[GoalProgressEntry], bool]:
        """Fetch bounded progress for active volume and consistency goals.

        Goals are scanned across both types, then ranked current-first so a
        bounded daily/weekly view does not drop an applicable current goal in
        favour of future or expired ones. Missing data errors degrade to codes.
        """
        if scope not in {"daily", "weekly"}:
            return [], False
        candidates: list[Goal] = []
        scan_incomplete = False
        for goal_type in ("volume", "consistency"):
            offset = 0
            scanned = 0
            exhausted = False
            while scanned < _MAX_MEASURABLE_GOAL_SCAN:
                page = list(
                    await self._planning.list_goals(
                        status="active",
                        goal_type=goal_type,
                        limit=_MEASURABLE_GOAL_PAGE_SIZE,
                        offset=offset,
                    )
                )
                if not page:
                    exhausted = True
                    break
                scanned += len(page)
                offset += len(page)
                candidates.extend(page)
                if len(page) < _MEASURABLE_GOAL_PAGE_SIZE:
                    exhausted = True
                    break
            if not exhausted:
                remainder = list(
                    await self._planning.list_goals(
                        status="active",
                        goal_type=goal_type,
                        limit=1,
                        offset=offset,
                    )
                )
                if remainder:
                    scan_incomplete = True

        unique: list[Goal] = []
        seen: set[int] = set()
        for goal in candidates:
            if goal.id is None or goal.id in seen:
                continue
            seen.add(goal.id)
            unique.append(goal)

        rank = {"current": 0, "future": 1, "expired": 2}
        unique.sort(
            key=lambda goal: (
                rank[goal_applicability(goal, as_of=as_of)],
                goal.effective_start or as_of,
                goal.id or 0,
            )
        )
        truncated = scan_incomplete or len(unique) > MAX_GOAL_PROGRESS
        unique = unique[:MAX_GOAL_PROGRESS]

        entries: list[GoalProgressEntry] = []
        for goal in unique:
            assert goal.id is not None
            try:
                progress = await self._planning.get_goal_progress(goal.id, as_of=as_of)
            except TypeError, ValueError, NotFoundError:
                missing.add("goal_progress")
                warnings.add("goal_progress_unavailable")
                continue
            entries.append(GoalProgressEntry(goal=goal, progress=progress))
        return entries, truncated

    async def _recent_activity_feedback(
        self,
        *,
        as_of: date,
        recent_sessions: Sequence[Activity],
        plan: TrainingPlan | None,
        missing: set[str],
        warnings: set[str],
    ) -> list[ActivityFeedbackContextEntry]:
        """Return bounded feedback at or before ``as_of`` with occurrence evidence.

        Every record is attached to the day it describes: the local start day
        of its recorded activity when that activity is inside the recent
        activity window, otherwise the linked planned workout's scheduled date,
        otherwise an explicit undated/missing code. The repository is ordered by
        creation and has no date predicate, so pages are filtered by the as-of
        end instant and bounded by a scan cap. Records created after the as-of
        day are never included: historical context must not see later notes.

        Prioritization is only guaranteed inside the scanned window: at most
        ``_MAX_FEEDBACK_SCAN`` newest-by-creation records are examined, and
        ``activity_feedback_scan_truncated`` reports that older records exist
        but were not inspected. Only provider-call contract errors degrade to
        the unavailable code; composition errors propagate.
        """
        if self._feedback is None:
            missing.add("activity_feedback")
            warnings.add("activity_feedback_unavailable")
            return []
        cutoff = datetime.combine(as_of, time.max, tzinfo=self._tz)
        activities: dict[tuple[str | None, str | None], Activity] = {
            (activity.source, activity.external_id): activity
            for activity in recent_sessions
            if activity.source is not None and activity.external_id is not None
        }
        workouts = {
            workout.id: workout
            for week in (plan.weeks if plan is not None else ())
            for workout in week.workouts
            if workout.id is not None
        }
        collected: list[ActivityFeedbackContextEntry] = []
        offset = 0
        scanned = 0
        exhausted = False
        while scanned < _MAX_FEEDBACK_SCAN:
            try:
                page = await self._feedback.list_activity_feedback(
                    limit=_FEEDBACK_PAGE_SIZE,
                    offset=offset,
                )
            except TypeError, ValueError, NotFoundError:
                missing.add("activity_feedback")
                warnings.add("activity_feedback_unavailable")
                return []
            page = list(page)
            if not page:
                exhausted = True
                break
            scanned += len(page)
            offset += len(page)
            for view in page:
                created = view.feedback.created_at
                if created is not None and created > cutoff:
                    continue
                collected.append(
                    await self._feedback_occurrence(view, activities=activities, workouts=workouts)
                )
            if len(page) < _FEEDBACK_PAGE_SIZE:
                exhausted = True
                break
        if not exhausted:
            # The row count may be exactly the scan cap; probe one extra row so
            # the truncation warning reflects reality rather than the page shape.
            try:
                exhausted = not await self._feedback.list_activity_feedback(limit=1, offset=offset)
            except TypeError, ValueError, NotFoundError:
                exhausted = False
        if not exhausted:
            warnings.add("activity_feedback_scan_truncated")
        return collected

    async def _feedback_occurrence(
        self,
        view: Any,
        *,
        activities: dict[tuple[str | None, str | None], Activity],
        workouts: dict[int, PlannedWorkout],
    ) -> ActivityFeedbackContextEntry:
        """Attach occurrence evidence to one feedback record.

        A recorded activity is authoritative for tracked feedback. Untracked
        feedback uses its planned workout, including a workout from a historical
        or archived plan read by id, so a known scheduled date is still used; a
        flexible workout stays explicitly undated and a deleted workout stays an
        explicit missing link.
        """
        feedback = view.feedback
        if feedback.is_untracked:
            return await self._planned_workout_occurrence(view, workouts=workouts)
        activity = activities.get((feedback.activity_source, feedback.external_activity_id))
        if activity is not None and activity.start_time is not None:
            return ActivityFeedbackContextEntry(
                view=view,
                occurrence_basis=FEEDBACK_BASIS_RECORDED_ACTIVITY,
                occurrence_date=activity.start_time.astimezone(self._tz).date(),
            )
        if not view.recorded_activity_found:
            return ActivityFeedbackContextEntry(
                view=view,
                occurrence_basis=FEEDBACK_BASIS_ACTIVITY_MISSING,
            )
        return ActivityFeedbackContextEntry(
            view=view,
            occurrence_basis=FEEDBACK_BASIS_ACTIVITY_OUTSIDE_RECENT_WINDOW,
        )

    async def _planned_workout_occurrence(
        self,
        view: Any,
        *,
        workouts: dict[int, PlannedWorkout],
    ) -> ActivityFeedbackContextEntry:
        """Resolve an untracked record's planned workout to its scheduled date.

        The active-plan snapshot is used first. A workout outside it (for
        example from a historical or archived plan) is read directly by id so
        its scheduled date is still used; an undated flexible workout remains
        explicitly undated. These are current stored values, so a historical
        ``as_of`` context keeps its existing plan-state limitations.
        """
        planned_workout_id = view.feedback.planned_workout_id
        workout = workouts.get(planned_workout_id) if planned_workout_id is not None else None
        if workout is None and planned_workout_id is not None:
            try:
                workout = await self._planning.get_planned_workout(planned_workout_id)
            except TypeError, ValueError, NotFoundError:
                workout = None
        if workout is not None:
            if workout.scheduled_date is not None:
                return ActivityFeedbackContextEntry(
                    view=view,
                    occurrence_basis=FEEDBACK_BASIS_PLANNED_WORKOUT_SCHEDULED,
                    occurrence_date=workout.scheduled_date,
                )
            return ActivityFeedbackContextEntry(
                view=view,
                occurrence_basis=FEEDBACK_BASIS_FLEXIBLE_UNDATED_WORKOUT,
            )
        if view.planned_workout_found:
            # The link existed when the read view was built but the workout
            # could not be read now; do not invent a date.
            return ActivityFeedbackContextEntry(
                view=view,
                occurrence_basis=FEEDBACK_BASIS_PLANNED_WORKOUT_OUTSIDE_ACTIVE_PLAN,
            )
        return ActivityFeedbackContextEntry(
            view=view,
            occurrence_basis=FEEDBACK_BASIS_PLANNED_WORKOUT_MISSING,
        )

    async def _selected_goal(
        self,
        *,
        goal_id: int | None,
        scope: str,
        as_of: date,
        upcoming_races: Sequence[Goal],
        limitations: set[str],
    ) -> tuple[Goal | None, Any | None, set[str]]:
        missing: set[str] = set()
        goal: Goal | None
        if goal_id is not None:
            goal = await self._planning.get_goal(goal_id)
        elif scope == "race" and upcoming_races:
            goal = upcoming_races[0]
        else:
            return None, None, missing
        if goal is None:
            return None, None, missing
        if goal.goal_type != "race":
            limitations.add("selected_goal_not_race")
        if scope != "race":
            return goal, None, missing
        if goal.id is None:
            missing.add("selected_goal_progress")
            return goal, None, missing
        try:
            progress = await self._planning.get_goal_progress(goal.id, as_of=as_of)
        except NotFoundError, ValueError:
            progress = None
            missing.add("selected_goal_progress")
        return goal, progress, missing

    def _plan_weeks(
        self, plan: TrainingPlan | None, week_start: date
    ) -> tuple[PlanWeek | None, PlanWeek | None]:
        if plan is None:
            return None, None
        current = next((week for week in plan.weeks if week.week_start == week_start), None)
        next_start = week_start + timedelta(days=7)
        following = next((week for week in plan.weeks if week.week_start == next_start), None)
        return (
            _rebind_week(current) if current is not None else None,
            _rebind_week(following) if following is not None else None,
        )

    def _plan_weeks_for_scope(
        self,
        *,
        plan: TrainingPlan | None,
        scope: str,
        week_start: date,
        goal: Goal | None,
    ) -> list[PlanWeek]:
        """Select a bounded plan-week window anchored to the requested scope."""
        if plan is None:
            return []
        weeks = sorted(plan.weeks, key=_week_start_of)
        if scope == "season":
            anchor_start = week_start - timedelta(days=SEASON_LOOKBEHIND_WEEKS * 7)
            anchor_end = week_start + timedelta(days=MAX_PLAN_WEEKS * 7)
            selected = [
                week for week in weeks if anchor_start <= _week_start_of(week) <= anchor_end
            ]
            if not selected:
                future = [week for week in weeks if _week_start_of(week) > week_start]
                selected = future[:MAX_PLAN_WEEKS] if future else weeks[-MAX_PLAN_WEEKS:]
            return [_rebind_week(week) for week in selected[:MAX_PLAN_WEEKS]]
        if scope == "race":
            target_date = (
                goal.target_date if goal is not None and goal.goal_type == "race" else None
            )
            if target_date is None:
                return self._plan_weeks_for_scope(
                    plan=plan,
                    scope="season",
                    week_start=week_start,
                    goal=None,
                )
            event_week = _local_week_start(target_date)
            eligible = [week for week in weeks if _week_start_of(week) <= event_week]
            if not eligible:
                return self._plan_weeks_for_scope(
                    plan=plan,
                    scope="season",
                    week_start=week_start,
                    goal=None,
                )
            return [_rebind_week(week) for week in eligible[-MAX_PLAN_WEEKS:]]
        return []

    def _todays_workouts(self, plan: TrainingPlan | None, as_of: date) -> list[PlannedWorkout]:
        if plan is None:
            return []
        as_of_week_start = _local_week_start(as_of)
        workouts = [
            replace(workout, week_start=week.week_start)
            for week in plan.weeks
            if week.week_start is not None
            for workout in week.workouts
            if _today_assignment(
                workout,
                parent_week_start=week.week_start,
                as_of=as_of,
                as_of_week_start=as_of_week_start,
            )
        ]
        workouts.sort(
            key=lambda workout: (
                workout.scheduled_date is None,
                workout.scheduled_date or as_of,
                workout.id or 0,
            )
        )
        return workouts

    def _upcoming_key_sessions(
        self, plan: TrainingPlan | None, as_of: date
    ) -> list[PlannedWorkout]:
        if plan is None:
            return []
        window_end = as_of + timedelta(days=UPCOMING_KEY_SESSION_WINDOW_DAYS)
        sessions = [
            replace(workout, week_start=week.week_start)
            for week in plan.weeks
            if week.week_start is not None
            for workout in week.workouts
            if workout.scheduled_date is not None
            and as_of < workout.scheduled_date <= window_end
            and workout.status == "planned"
            and (workout.priority == "high" or workout.workout_type in _KEY_WORKOUT_TYPES)
        ]
        sessions.sort(key=lambda workout: (workout.scheduled_date, workout.id or 0))
        return sessions

    async def _recent_sessions(self, as_of: date) -> list[Activity]:
        start = as_of - timedelta(days=RECENT_ACTIVITY_WINDOW_DAYS - 1)
        activities = list(await self._query.period_activities(start=start, end=as_of))
        sessions = [activity for activity in activities if activity.start_time is not None]
        sessions.sort(key=_session_sort_key, reverse=True)
        return sessions

    async def _adherence_payload(
        self,
        *,
        plan: TrainingPlan | None,
        scope: str,
        as_of: date,
        week_start: date,
        missing: set[str],
        warnings: set[str],
    ) -> dict[str, Any] | None:
        if plan is None or plan.id is None or scope not in {"weekly", "race"}:
            return None
        if scope == "weekly":
            start = week_start
            end = week_start + timedelta(days=6)
        else:
            start = as_of - timedelta(days=RECENT_ACTIVITY_WINDOW_DAYS - 1)
            end = as_of
        try:
            result = await self._adherence.get_plan_adherence(
                plan.id, start=start, end=end, as_of=as_of
            )
        except TypeError, ValueError, NotFoundError:
            missing.add("adherence")
            warnings.add("adherence_unavailable")
            return None
        return result.payload

    def _readiness_applicability(self, goal: Goal) -> tuple[bool, tuple[str, ...]]:
        """Return whether the trail-readiness method applies to this race.

        A non-running sport category or a purely non-trail surface makes the
        trail-specific method inapplicable. Unknown sport category, unknown
        terrain, unrecognized terrain and mixed trail/road surfaces stay
        applicable but are qualified rather than silently assumed.
        """
        category = goal.category.strip().lower() if isinstance(goal.category, str) else None
        if category is not None and category != "running":
            return False, ("sport_category_not_running",)

        caveats: list[str] = []
        if category is None:
            caveats.append("sport_category_unspecified")

        tokens = {
            token
            for token in re.split(r"[^a-z0-9]+", (goal.terrain or "").strip().lower())
            if token
        }
        non_trail = tokens & _NON_TRAIL_TERRAIN_TOKENS
        trail = tokens & _TRAIL_TERRAIN_TOKENS
        if non_trail and trail:
            caveats.append("terrain_mixed")
        elif non_trail:
            return False, (*caveats, "terrain_not_trail")
        elif not tokens:
            caveats.append("terrain_unspecified")
        elif not trail:
            caveats.append("terrain_unrecognized")
        return True, tuple(caveats)

    def _readiness_applicability_payload(
        self,
        goal: Goal,
        *,
        applicable: bool,
        caveats: Sequence[str] = (),
    ) -> dict[str, Any]:
        return {
            "method": RACE_METHOD,
            "sport_category": goal.category,
            "terrain": goal.terrain,
            "method_applicable": applicable,
            "caveats": sorted({caveat for caveat in caveats if caveat}),
        }

    async def _race_readiness(
        self,
        *,
        scope: str,
        goal: Goal | None,
        as_of: date,
        limitations: set[str],
    ) -> dict[str, Any] | None:
        if scope != "race":
            return None
        if goal is None:
            return {"available": False, "reason": "no_selected_race"}
        if goal.goal_type != "race":
            return {"available": False, "reason": "selected_goal_not_race"}
        if goal.target_date is None:
            limitations.add("race_without_target_date")
            return {"available": False, "reason": "race_without_target_date"}
        days_until = (goal.target_date - as_of).days
        if days_until < 0:
            limitations.add("race_date_in_past")
            return {"available": False, "reason": "race_date_in_past"}
        if as_of != self._planning.local_today():
            limitations.add("historical_readiness_unavailable")
            return {
                "available": False,
                "reason": "historical_readiness_unavailable",
                "days_until_target": days_until,
            }
        if days_until > RACE_READINESS_HORIZON_DAYS:
            limitations.add("race_beyond_readiness_horizon")
            return {
                "available": False,
                "reason": "race_beyond_readiness_horizon",
                "horizon_days": RACE_READINESS_HORIZON_DAYS,
                "days_until_target": days_until,
            }
        if goal.distance_m is None or goal.distance_m <= 0:
            limitations.add("race_distance_missing")
            return {"available": False, "reason": "race_distance_missing"}

        applicable, applicability_caveats = self._readiness_applicability(goal)
        if not applicable:
            if "sport_category_not_running" in applicability_caveats:
                reason = "race_category_inapplicable"
            else:
                reason = "race_terrain_inapplicable"
            limitations.add(reason)
            return {
                "available": False,
                "reason": reason,
                "applicability": self._readiness_applicability_payload(
                    goal, applicable=False, caveats=applicability_caveats
                ),
            }
        if goal.ascent_m is None:
            # Unknown elevation is not a flat course: withhold the vertical
            # evidence instead of substituting an implicit zero.
            limitations.add("race_elevation_missing")
            return {
                "available": False,
                "reason": "race_elevation_missing",
                "applicability": self._readiness_applicability_payload(
                    goal,
                    applicable=True,
                    caveats=[*applicability_caveats, "elevation_unknown"],
                ),
            }
        for caveat in applicability_caveats:
            limitations.add(f"race_{caveat}")
        try:
            result = await self._query.trail_race_readiness(
                race_date=goal.target_date,
                distance_m=goal.distance_m,
                elevation_gain_m=goal.ascent_m,
            )
        except ValueError:
            limitations.add("readiness_unavailable")
            return {"available": False, "reason": "readiness_unavailable"}
        return {
            "available": True,
            "method": result.method,
            "applicability": self._readiness_applicability_payload(
                goal, applicable=True, caveats=applicability_caveats
            ),
            "score_semantics": "heuristic_evidence_not_probability",
            "suitability": result.suitability,
            "confidence": result.confidence,
            "evidence_score": result.evidence_score,
            "limiter": result.limiter,
            "distance_ratio": result.distance_ratio,
            "elevation_ratio": result.elevation_ratio,
            "recent_distance_ratio": result.recent_distance_ratio,
            "missing_data": list(result.missing_data),
        }
