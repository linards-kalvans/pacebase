"""Application service — deterministic plan adherence read model.

Composes the existing plan revision store and query service. It never writes,
never changes a workout status or link, and never duplicates matching logic:
recorded activities use the stable provider identity and the explicit links
stored by the workout matching service. Original-plan comparisons use the
earliest available immutable revision, while the current comparison uses either
the live plan (preferring its stored current-revision snapshot), a caller-
selected revision, or the unaudited live rows of a legacy plan.
"""

from __future__ import annotations

import inspect
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta, tzinfo
from typing import Any, Protocol

from pacebase.analytics.plan_adherence import (
    MAX_ADHERENCE_WINDOW_DAYS,
    build_plan_adherence,
)
from pacebase.domain.entities import Activity, TrainingPlan
from pacebase.domain.errors import NotFoundError
from pacebase.domain.plan_revisions import plan_from_snapshot


class _AdherencePlanner(Protocol):
    async def get_training_plan_v2(self, plan_id: int) -> TrainingPlan: ...

    async def get_plan_revision(self, plan_id: int, revision: int) -> Any: ...

    async def list_plan_revisions(
        self,
        plan_id: int,
        *,
        limit: int = 50,
        offset: int = 0,
    ) -> list[Any]: ...

    def local_today(self) -> date: ...


class _AdherenceActivitySource(Protocol):
    async def period_activities(
        self, *, start: date, end: date, tz: Any = None
    ) -> Sequence[Activity]: ...

    async def period_training_summary(self, *, start: date, end: date, tz: Any = None) -> Any: ...

    async def get_activity_by_source(self, source: str, external_id: str) -> Activity | None: ...


def _accepts_tz_kwarg(method: Any) -> bool:
    """Return whether ``method`` can take an optional ``tz`` keyword.

    Legacy query/adherence implementations that predate the timezone override
    keep working; they simply cannot align their boundaries with a different
    caller timezone.
    """
    try:
        parameters = inspect.signature(method).parameters
    except TypeError, ValueError:
        # Uninspectable callables are treated conservatively: never pass a
        # keyword their signature cannot be shown to accept.
        return False
    return "tz" in parameters or any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in parameters.values()
    )


@dataclass(frozen=True, kw_only=True)
class PlanAdherenceResult:
    """A fully materialized JSON-safe adherence payload."""

    payload: dict[str, Any] = field(default_factory=dict)


class PlanAdherenceService:
    """Read-only deterministic plan adherence over stored plans and activities."""

    def __init__(
        self,
        *,
        planning_service: _AdherencePlanner,
        query_service: _AdherenceActivitySource,
        tz: tzinfo | None = None,
        activity_aliases: dict[tuple[str, str], tuple[str, str]] | None = None,
    ) -> None:
        self._activity_aliases = dict(activity_aliases or {})
        self._planning_service = planning_service
        self._query_service = query_service
        self._tz = tz or UTC
        # Track whether the timezone was explicitly configured. A default UTC
        # fallback must not silently override a query reader that has its own
        # configured timezone.
        self._tz_explicit = tz is not None

    def _translate_plan(self, plan: TrainingPlan) -> TrainingPlan:
        """Resolve legacy activity identities only in this analysis copy."""
        if not self._activity_aliases:
            return plan
        weeks = []
        for week in plan.weeks:
            workouts = []
            for workout in week.workouts:
                if workout.activity_source is None or workout.external_activity_id is None:
                    workouts.append(workout)
                    continue
                mapped = self._activity_aliases.get(
                    (workout.activity_source, workout.external_activity_id)
                )
                workouts.append(
                    replace(workout, activity_source=mapped[0], external_activity_id=mapped[1])
                    if mapped
                    else workout
                )
            weeks.append(replace(week, workouts=workouts))
        return replace(plan, weeks=weeks)

    async def get_plan_adherence(
        self,
        plan_id: int,
        *,
        start: date,
        end: date,
        revision: int | None = None,
        as_of: date | None = None,
        tz: tzinfo | None = None,
    ) -> PlanAdherenceResult:
        """Return bounded adherence evidence for one plan and local-date window.

        ``tz`` optionally overrides the reader's configured athlete timezone for
        this read. Callers composing adherence with other local-date analytics
        (for example the performance progress report) pass their own timezone so
        activity bucketing and revision date selection cannot silently differ.
        An explicit override also defines the default ``as_of`` when omitted. A
        constructor timezone that was not explicitly configured is never
        forwarded to the query reader, so the reader's own boundaries survive.
        """
        if isinstance(plan_id, bool) or not isinstance(plan_id, int) or plan_id <= 0:
            raise ValueError(f"plan_id must be a positive integer, got {plan_id!r}")
        if type(start) is not date or type(end) is not date:
            raise ValueError("start and end must be dates")
        if start > end:
            raise ValueError("start must be on or before end")
        if (end - start).days + 1 > MAX_ADHERENCE_WINDOW_DAYS:
            raise ValueError(f"adherence window must be at most {MAX_ADHERENCE_WINDOW_DAYS} days")
        if revision is not None and (
            isinstance(revision, bool) or not isinstance(revision, int) or revision <= 0
        ):
            raise ValueError(f"revision must be a positive integer or None, got {revision!r}")
        if as_of is not None and type(as_of) is not date:
            raise ValueError("as_of must be a date or None")
        if tz is not None and not isinstance(tz, tzinfo):
            raise ValueError("tz must be a tzinfo instance or None")

        read_tz = tz if tz is not None else self._tz
        tz_overridden = tz is not None or self._tz_explicit
        if as_of is not None:
            resolved_as_of = as_of
        elif tz_overridden:
            # An explicit read timezone also defines "today"; the planning
            # service's local clock may use a different timezone.
            resolved_as_of = datetime.now(tz=read_tz).date()
        else:
            resolved_as_of = self._planning_service.local_today()
        # Only forward an explicitly configured timezone to the query reader.
        # Passing the default UTC fallback would silently override a reader
        # configured with the athlete's real timezone.
        query_tz = read_tz if tz_overridden else None
        warnings: list[str] = []
        current_snapshot_available = True

        if revision is None:
            live_plan = await self._planning_service.get_training_plan_v2(plan_id)
            current_basis = "live_plan"
            current_revision = live_plan.current_revision
            current_plan = live_plan
            if current_revision > 0:
                # Prefer the stored immutable snapshot over mutable live rows so
                # the reported plan and comparison cannot drift mid-read.
                current_snapshot_available = False
                try:
                    live_record = await self._planning_service.get_plan_revision(
                        plan_id, current_revision
                    )
                except NotFoundError:
                    live_record = None
                    warnings.append("current_revision_snapshot_unavailable")
                if live_record is not None:
                    snapshot = live_record.snapshot
                    if snapshot is None:
                        warnings.append("current_revision_snapshot_unavailable")
                    else:
                        current_plan = self._translate_plan(plan_from_snapshot(snapshot))
                        current_snapshot_available = True
            else:
                # Legacy, unaudited plans have no immutable revision snapshot.
                current_snapshot_available = False
                warnings.append("current_plan_snapshot_unavailable")
        else:
            current_revision_record = await self._planning_service.get_plan_revision(
                plan_id, revision
            )
            snapshot = current_revision_record.snapshot
            if snapshot is None:
                raise ValueError(f"plan id={plan_id} revision {revision} has no snapshot")
            current_plan = self._translate_plan(plan_from_snapshot(snapshot))
            current_basis = "revision"
            current_revision = revision

        original_plan: TrainingPlan | None = None
        original_revision: int | None = None
        if revision == 1:
            original_plan = current_plan
            original_revision = 1
        else:
            try:
                original_record = await self._planning_service.get_plan_revision(plan_id, 1)
            except NotFoundError:
                original_record = None
            if original_record is not None and original_record.snapshot is not None:
                original_plan = self._translate_plan(plan_from_snapshot(original_record.snapshot))
                original_revision = 1
            else:
                warnings.append("original_plan_revision_unavailable")

        period_activities = self._query_service.period_activities
        if _accepts_tz_kwarg(period_activities):
            activities = list(await period_activities(start=start, end=end, tz=query_tz))
        else:
            activities = list(await period_activities(start=start, end=end))
        returned_identities = {activity.identity for activity in activities}
        linked_identities = {
            (workout.activity_source, workout.external_activity_id)
            for week in current_plan.weeks
            for workout in week.workouts
            if workout.activity_source is not None and workout.external_activity_id is not None
        }
        absent_activity_identities: set[tuple[str, str]] = set()
        for identity in sorted(linked_identities - returned_identities):
            stored = await self._query_service.get_activity_by_source(*identity)
            if stored is None:
                absent_activity_identities.add(identity)
            else:
                activities.append(stored)

        (
            proven_manual_untracked_ids,
            manual_untracked_uncertain,
            manual_untracked_history_differs,
            manual_untracked_affected_weeks,
        ) = await self._manual_untracked_as_of(
            plan_id,
            current_plan,
            as_of=resolved_as_of,
            tz=read_tz,
            max_revision=revision,
        )
        provider_coverage = await self._coverage_payload(
            start=start,
            end=min(end, resolved_as_of),
            as_of=resolved_as_of,
            tz=query_tz,
        )
        week_starts = {
            week.week_start
            for plan_for_weeks in (current_plan, original_plan)
            if plan_for_weeks is not None
            for week in plan_for_weeks.weeks
            if week.week_start is not None
        }
        week_coverage: dict[date, dict[str, Any]] = {}
        for week_start in sorted(week_starts):
            week_end = week_start + timedelta(days=6)
            if week_end < start or week_start > end:
                continue
            week_coverage[week_start] = await self._week_coverage_payload(
                week_start=week_start,
                week_end=week_end,
                requested_start=start,
                requested_end=end,
                as_of=resolved_as_of,
                tz=query_tz,
            )
        payload = build_plan_adherence(
            plan=current_plan,
            original_plan=original_plan,
            activities=activities,
            start=start,
            end=end,
            as_of=resolved_as_of,
            tz=read_tz,
            current_basis=current_basis,
            current_revision=current_revision,
            original_revision=original_revision,
            current_snapshot_available=current_snapshot_available,
            provider_coverage=provider_coverage,
            week_coverage=week_coverage,
            proven_manual_untracked_ids=proven_manual_untracked_ids,
            manual_untracked_uncertain=manual_untracked_uncertain,
            manual_untracked_history_differs=manual_untracked_history_differs,
            manual_untracked_affected_weeks=manual_untracked_affected_weeks,
            absent_activity_identities=absent_activity_identities,
            warnings=warnings,
        )
        return PlanAdherenceResult(payload=payload)

    async def _manual_untracked_as_of(
        self,
        plan_id: int,
        current_plan: TrainingPlan,
        *,
        as_of: date,
        tz: tzinfo,
        max_revision: int | None = None,
    ) -> tuple[set[int], bool, bool, set[date]]:
        current_by_week = _manual_untracked_by_week(current_plan)
        current_manual_ids = {workout_id for ids in current_by_week.values() for workout_id in ids}
        if not current_manual_ids and current_plan.current_revision == 0:
            return set(), False, False, set()
        as_of_revision = await self._latest_revision_on_or_before(plan_id, as_of, tz=tz)
        if (
            max_revision is not None
            and as_of_revision is not None
            and int(as_of_revision.revision) > max_revision
        ):
            # An explicitly selected revision is the historical plan under
            # review. Do not borrow a newer revision (for example one created on
            # race day) to reconstruct manual completion state.
            try:
                as_of_revision = await self._planning_service.get_plan_revision(
                    plan_id, max_revision
                )
            except NotFoundError:
                return set(), bool(current_manual_ids), False, set(current_by_week)
        if as_of_revision is None:
            return set(), bool(current_manual_ids), False, set(current_by_week)
        try:
            record = await self._planning_service.get_plan_revision(
                plan_id, as_of_revision.revision
            )
        except NotFoundError:
            return set(), bool(current_manual_ids), False, set(current_by_week)
        snapshot = record.snapshot
        if snapshot is None:
            return set(), bool(current_manual_ids), False, set(current_by_week)
        plan_as_of = self._translate_plan(plan_from_snapshot(snapshot))
        as_of_by_week = _manual_untracked_by_week(plan_as_of)
        as_of_manual_ids = {workout_id for ids in as_of_by_week.values() for workout_id in ids}
        proven = current_manual_ids & as_of_manual_ids
        uncertain = bool(current_manual_ids - as_of_manual_ids)
        history_differs = as_of_manual_ids != current_manual_ids
        affected_weeks = {
            week_start
            for week_start in set(current_by_week) | set(as_of_by_week)
            if current_by_week.get(week_start, set()) != as_of_by_week.get(week_start, set())
        }
        return proven, uncertain, history_differs, affected_weeks

    async def _latest_revision_on_or_before(
        self,
        plan_id: int,
        as_of: date,
        *,
        tz: tzinfo,
    ) -> Any | None:
        offset = 0
        while True:
            page = await self._planning_service.list_plan_revisions(
                plan_id, limit=100, offset=offset
            )
            if not page:
                return None
            for revision in page:
                created_at = revision.created_at
                if created_at is None:
                    continue
                if created_at.astimezone(tz).date() <= as_of:
                    return revision
            if len(page) < 100:
                return None
            offset += len(page)

    async def _coverage_payload(
        self, *, start: date, end: date, as_of: date, tz: tzinfo | None
    ) -> dict[str, Any]:
        if start > end:
            return _coverage_payload(None, start=start, end=end, as_of=as_of)
        method = self._query_service.period_training_summary
        if _accepts_tz_kwarg(method):
            result = await method(start=start, end=end, tz=tz)
        else:
            result = await method(start=start, end=end)
        return _coverage_payload(
            getattr(result, "summary", None),
            start=start,
            end=end,
            as_of=as_of,
        )

    async def _week_coverage_payload(
        self,
        *,
        week_start: date,
        week_end: date,
        requested_start: date,
        requested_end: date,
        as_of: date,
        tz: tzinfo | None,
    ) -> dict[str, Any]:
        observed_end = min(week_end, requested_end, as_of)
        if observed_end < week_start or as_of < week_start:
            return _coverage_payload(
                None,
                start=max(week_start, requested_start),
                end=observed_end,
                as_of=as_of,
            )
        payload = await self._coverage_payload(
            start=max(week_start, requested_start),
            end=observed_end,
            as_of=as_of,
            tz=tz,
        )
        required_observed_end = min(week_end, as_of)
        request_covers_full_observed_week = (
            requested_start <= week_start
            and requested_end >= required_observed_end
            and as_of > week_start
        )
        if not request_covers_full_observed_week and payload["status"] in {
            "complete",
            "partial",
        }:
            payload["status"] = "partial"
            payload["is_partial"] = True
            payload["is_complete"] = False
        return payload


def _manual_untracked_by_week(plan: TrainingPlan) -> dict[date, set[int]]:
    by_week: dict[date, set[int]] = {}
    for week in plan.weeks:
        if week.week_start is None:
            continue
        ids = {
            workout.id
            for workout in week.workouts
            if workout.id is not None
            and workout.status in {"completed", "modified"}
            and workout.completion_method == "manual_untracked"
            and workout.workout_type != "rest"
        }
        if ids:
            by_week[week.week_start] = ids
    return by_week


def _coverage_payload(summary: Any, *, start: date, end: date, as_of: date) -> dict[str, Any]:
    total_days = max((end - start).days + 1, 0)
    if summary is None:
        return {
            "dataset": "activities",
            "start": start.isoformat(),
            "end": end.isoformat(),
            "as_of": as_of.isoformat(),
            "status": "unknown",
            "covered_days": None,
            "total_days": total_days,
            "is_partial": False,
            "is_complete": False,
        }
    status = summary.coverage_status
    return {
        "dataset": "activities",
        "start": start.isoformat(),
        "end": end.isoformat(),
        "as_of": as_of.isoformat(),
        "status": status,
        "covered_days": summary.covered_days,
        "total_days": summary.total_days,
        "is_partial": status == "partial",
        "is_complete": status == "complete",
    }
