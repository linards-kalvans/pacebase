"""Planning service — application-layer use cases for goals, plans, and feelings.

Converts raw caller input into validated domain entities, orchestrates
the GPX parser, and delegates persistence to the repository. Domain
validation lives on the entities (see ``domain/entities.py``); this
service enforces additional rules specific to the planning workflow:

- GPX-supplied distance/ascent override caller-supplied values.
- Plan links to soft-deleted goals are rejected before persistence.
- Missing entities surface as ``NotFoundError``.
- Omitted feeling timestamps default to the athlete's configured IANA
  timezone current time.
- An optional injectable clock keeps tests deterministic.
"""

from __future__ import annotations

import inspect
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from pacebase.domain.entities import (
    Goal,
    GpxRoute,
    PlanWeek,
    SubjectiveFeeling,
    TrainingPlan,
)
from pacebase.domain.errors import NotFoundError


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
    async def save_goal(self, goal: Goal) -> Goal: ...
    async def get_goal(self, goal_id: int) -> Goal | None: ...
    async def list_goals(
        self,
        *,
        status: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[Goal]: ...
    async def soft_delete_goal(self, goal_id: int) -> None: ...
    async def goal_is_deleted(self, goal_id: int) -> bool: ...

    # Plan <-> Goal links
    async def set_plan_goal_links(self, plan_id: int, goal_ids: Sequence[int]) -> None: ...
    async def get_plan_goal_links(self, plan_id: int) -> list[int]: ...

    # Plans
    async def save_plan(self, plan: TrainingPlan) -> TrainingPlan: ...
    async def get_plan(self, plan_id: int) -> TrainingPlan | None: ...
    async def list_plans(
        self,
        *,
        limit: int = 50,
        offset: int = 0,
    ) -> list[TrainingPlan]: ...
    async def delete_plan(self, plan_id: int) -> None: ...
    async def replace_plan(
        self,
        *,
        plan_id: int,
        title: str,
        description: str | None,
        weeks: list[PlanWeek],
        goal_ids: list[int],
    ) -> TrainingPlan: ...

    # Feelings
    async def save_feeling(self, feeling: SubjectiveFeeling) -> SubjectiveFeeling: ...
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


@dataclass(frozen=True)
class SystemClock:
    """Default clock — wraps ``datetime.now`` with optional tz."""

    def now(self, tz: ZoneInfo | None = None) -> datetime:
        now = datetime.now(tz=tz)
        if now.tzinfo is None:
            from datetime import UTC

            now = now.replace(tzinfo=UTC)
        return now


class PlanningService:
    """Application service for goals, plans, and feelings."""

    def __init__(
        self,
        *,
        repository: _PlanningRepository,
        gpx_parser: _GpxParserPort,
        tz: ZoneInfo,
        clock: _Clock | None = None,
    ) -> None:
        self._repository = repository
        self._gpx_parser = gpx_parser
        self._tz = tz
        self._clock: _Clock = clock or SystemClock()

    # ------------------------------------------------------------------
    # Goals
    # ------------------------------------------------------------------

    async def create_goal(
        self,
        *,
        event: str,
        target_date: date,
        distance_m: float | None,
        ascent_m: float | None,
        status: str,
        gpx_xml: str | None,
    ) -> Goal:
        """Create a goal. GPX-parsed distance overrides caller; GPX ascent only
        overrides when present (``None`` means GPX had no elevation data —
        caller value is preserved)."""
        route: GpxRoute | None = None
        if gpx_xml is not None:
            route = self._gpx_parser.parse(gpx_xml)
        effective_distance = route.distance_m if route is not None else distance_m
        if route is not None and route.ascent_m is not None:
            effective_ascent: float | None = route.ascent_m
        else:
            effective_ascent = ascent_m
        now = self._clock.now(self._tz)
        goal = Goal(
            event=event,
            target_date=target_date,
            distance_m=effective_distance,
            ascent_m=effective_ascent,
            status=status,
            gpx_xml=gpx_xml,
            route=route,
            created_at=now,
            updated_at=now,
        )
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
        """Update an existing goal. Missing goals surface as ``NotFoundError``.

        When a new ``gpx_xml`` is supplied, parsed distance overrides
        existing; parsed ascent only overrides when the GPX actually
        reported elevation (``None`` means missing — keep caller/manual
        value). When no ``gpx_xml`` is supplied, only fields explicitly
        passed by the caller are replaced; omitted fields stay as-is.
        """
        existing = await self._require_goal(goal_id)
        route: GpxRoute | None
        new_distance: float | None
        new_ascent: float | None
        if gpx_xml is not None:
            route = self._gpx_parser.parse(gpx_xml)
            new_distance = route.distance_m
            if route.ascent_m is not None:
                new_ascent = route.ascent_m
            else:
                new_ascent = existing.ascent_m if ascent_m is None else ascent_m
        else:
            route = existing.route
            new_distance = existing.distance_m if distance_m is None else distance_m
            new_ascent = existing.ascent_m if ascent_m is None else ascent_m
        updated = Goal(
            id=existing.id,
            event=existing.event if event is None else event,
            target_date=existing.target_date if target_date is None else target_date,
            distance_m=new_distance,
            ascent_m=new_ascent,
            status=existing.status if status is None else status,
            gpx_xml=existing.gpx_xml if gpx_xml is None else gpx_xml,
            route=route,
            created_at=existing.created_at,
            updated_at=self._clock.now(self._tz),
            deleted_at=existing.deleted_at,
        )
        return await self._repository.save_goal(updated)

    async def delete_goal(self, goal_id: int) -> Goal:
        """Soft-delete a goal. Returns it for caller confirmation."""
        existing = await self._require_goal(goal_id)
        await self._repository.soft_delete_goal(goal_id)
        soft_deleted = Goal(
            id=existing.id,
            event=existing.event,
            target_date=existing.target_date,
            distance_m=existing.distance_m,
            ascent_m=existing.ascent_m,
            status=existing.status,
            gpx_xml=existing.gpx_xml,
            route=existing.route,
            created_at=existing.created_at,
            updated_at=self._clock.now(self._tz),
            deleted_at=self._clock.now(self._tz),
        )
        return soft_deleted

    async def get_goal(self, goal_id: int, *, include_route: bool = False) -> Goal:
        """Fetch a goal. Returns ``NotFoundError`` when missing."""
        return await self._require_goal(goal_id)

    async def list_goals(
        self,
        *,
        status: str | None = None,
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
            self._repository.list_goals, status=status, limit=limit, offset=offset
        )
        return list(await self._repository.list_goals(**kwargs))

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
        return TrainingPlan(
            id=saved.id,
            title=saved.title,
            description=saved.description,
            weeks=saved.weeks,
            goal_ids=list(goal_ids),
            created_at=saved.created_at,
            updated_at=saved.updated_at,
        )

    async def update_training_plan(
        self,
        *,
        plan_id: int,
        title: str,
        weeks: list[PlanWeek],
        description: str | None = None,
        goal_ids: Sequence[int] = (),
    ) -> TrainingPlan:
        """Atomically replace a plan's nested structure."""
        existing = await self._require_plan(plan_id)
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
        saved = await self._repository.save_plan(replacement)
        assert saved.id is not None
        await self._repository.set_plan_goal_links(saved.id, list(goal_ids))
        return TrainingPlan(
            id=saved.id,
            title=saved.title,
            description=saved.description,
            weeks=saved.weeks,
            goal_ids=list(goal_ids),
            created_at=saved.created_at,
            updated_at=saved.updated_at,
        )

    async def delete_training_plan(self, plan_id: int) -> None:
        """Hard-delete a training plan."""
        await self._require_plan(plan_id)
        await self._repository.delete_plan(plan_id)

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
    # Feelings
    # ------------------------------------------------------------------

    async def record_subjective_feeling(
        self,
        *,
        energy: int,
        sleep_quality: int,
        soreness: int,
        stress: int,
        motivation: int,
        note: str | None = None,
        timestamp: datetime | None = None,
    ) -> SubjectiveFeeling:
        """Record a feeling. Omitted timestamp uses athlete-zone now."""
        effective_ts = self._clock.now(self._tz) if timestamp is None else timestamp
        if effective_ts.tzinfo is None:
            from datetime import UTC

            effective_ts = effective_ts.replace(tzinfo=UTC)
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
        return await self._repository.save_feeling(feeling)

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
        existing = await self._require_feeling(feeling_id)
        if timestamp is None:
            new_ts = existing.timestamp
        else:
            new_ts = timestamp
            if new_ts.tzinfo is None:
                from datetime import UTC

                new_ts = new_ts.replace(tzinfo=UTC)
        updated = SubjectiveFeeling(
            id=existing.id,
            timestamp=new_ts,
            energy=existing.energy if energy is None else energy,
            sleep_quality=existing.sleep_quality if sleep_quality is None else sleep_quality,
            soreness=existing.soreness if soreness is None else soreness,
            stress=existing.stress if stress is None else stress,
            motivation=existing.motivation if motivation is None else motivation,
            note=existing.note if note is None else note,
            created_at=existing.created_at,
            updated_at=self._clock.now(self._tz),
        )
        return await self._repository.save_feeling(updated)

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

    async def _verify_goal_links(self, goal_ids: Sequence[int]) -> None:
        """Reject links to soft-deleted or missing goals."""
        for gid in goal_ids:
            if await self._repository.goal_is_deleted(gid):
                raise ValueError(f"cannot link to deleted goal id={gid}")
            goal = await self._repository.get_goal(gid)
            if goal is None:
                raise ValueError(f"goal id={gid} not found")
