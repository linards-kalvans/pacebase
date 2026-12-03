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

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, timedelta, tzinfo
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
    async def period_activities(self, *, start: date, end: date) -> Sequence[Activity]: ...

    async def period_training_summary(self, *, start: date, end: date) -> Any: ...

    async def get_activity_by_source(self, source: str, external_id: str) -> Activity | None: ...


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
    ) -> None:
        self._planning_service = planning_service
        self._query_service = query_service
        self._tz = tz or UTC

    async def get_plan_adherence(
        self,
        plan_id: int,
        *,
        start: date,
        end: date,
        revision: int | None = None,
        as_of: date | None = None,
    ) -> PlanAdherenceResult:
        """Return bounded adherence evidence for one plan and local-date window."""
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

        resolved_as_of = as_of if as_of is not None else self._planning_service.local_today()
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
                        current_plan = plan_from_snapshot(snapshot)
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
            current_plan = plan_from_snapshot(snapshot)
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
                original_plan = plan_from_snapshot(original_record.snapshot)
                original_revision = 1
            else:
                warnings.append("original_plan_revision_unavailable")

        activities = list(await self._query_service.period_activities(start=start, end=end))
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
        )
        provider_coverage = await self._coverage_payload(
            start=start,
            end=min(end, resolved_as_of),
            as_of=resolved_as_of,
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
            )
        payload = build_plan_adherence(
            plan=current_plan,
            original_plan=original_plan,
            activities=activities,
            start=start,
            end=end,
            as_of=resolved_as_of,
            tz=self._tz,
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
    ) -> tuple[set[int], bool, bool, set[date]]:
        current_by_week = _manual_untracked_by_week(current_plan)
        current_manual_ids = {workout_id for ids in current_by_week.values() for workout_id in ids}
        if not current_manual_ids and current_plan.current_revision == 0:
            return set(), False, False, set()
        as_of_revision = await self._latest_revision_on_or_before(plan_id, as_of)
        if as_of_revision is None:
            return set(), bool(current_manual_ids), False, set(current_by_week)
        record = await self._planning_service.get_plan_revision(plan_id, as_of_revision.revision)
        snapshot = record.snapshot
        if snapshot is None:
            return set(), bool(current_manual_ids), False, set(current_by_week)
        plan_as_of = plan_from_snapshot(snapshot)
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

    async def _latest_revision_on_or_before(self, plan_id: int, as_of: date) -> Any | None:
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
                if created_at.astimezone(self._tz).date() <= as_of:
                    return revision
            if len(page) < 100:
                return None
            offset += len(page)

    async def _coverage_payload(self, *, start: date, end: date, as_of: date) -> dict[str, Any]:
        if start > end:
            return _coverage_payload(None, start=start, end=end, as_of=as_of)
        result = await self._query_service.period_training_summary(start=start, end=end)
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
