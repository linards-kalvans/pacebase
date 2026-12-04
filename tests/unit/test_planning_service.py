"""PlanningService application-layer tests.

Uses in-test fakes for repository and GPX parser (not mocks).

Approved model:
- Goal: event (identity, e.g. 'UTMB'), target_date, distance_m, ascent_m,
  status, optional gpx_xml. Soft delete hides from standard list.
- TrainingPlan: title, optional description, weeks, goal_ids. Hard delete.
- SubjectiveFeeling: timestamp, scores 1..5, optional note. Hard delete.

Covers:
- Goal GPX parsed distance/ascent override caller-supplied values
- Goal soft delete hides from standard list; historic plan links preserved
- New link to soft-deleted goal is rejected
- TrainingPlan update replaces nested weeks/targets/links (successful full replacement)
- SubjectiveFeeling with omitted timestamp uses athlete configured IANA timezone now
- Multiple SubjectiveFeeling records per day are allowed
- Feeling score out of range surfaces ValueError
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from pacebase.application.planning_service import (  # type: ignore[import-not-found]
    PlanningService,
)
from pacebase.domain.entities import (  # type: ignore[import-not-found]
    Goal,
    PlanTarget,
    PlanWeek,
    SubjectiveFeeling,
    TrainingPlan,
)
from pacebase.domain.errors import NotFoundError  # type: ignore[import-not-found]

# ---------------------------------------------------------------------------
# GPX result and fake parser
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _FakeGpxResult:
    distance_m: float
    ascent_m: float | None
    route_geojson: dict[str, Any] | None


class FakeGpxParser:
    """Returns a pre-configured result or raises for specific inputs."""

    def __init__(self, result: _FakeGpxResult | None = None) -> None:
        self._result = result

    def parse(self, xml: str) -> _FakeGpxResult:
        if self._result is None:
            raise AssertionError("FakeGpxParser has no configured result")
        return self._result


# ---------------------------------------------------------------------------
# Fake planning repository
# ---------------------------------------------------------------------------


class FakePlanningRepository:
    """Minimal in-memory repository for PlanningService behaviour tests.

    Goals: soft delete sets deleted_at; list_goals hides soft-deleted.
    Plans: hard delete.
    Feelings: hard delete.
    """

    def __init__(self) -> None:
        self._goals: dict[int, Goal] = {}
        self._plans: dict[int, TrainingPlan] = {}
        self._feelings: dict[int, SubjectiveFeeling] = {}
        self._plan_goal_links: dict[int, list[int]] = {}
        self._next_id = 1

    def _new_id(self) -> int:
        nid = self._next_id
        self._next_id += 1
        return nid

    # -- Goals --
    async def save_goal(self, goal: Goal) -> Goal:
        if goal.id is None:
            goal = Goal(**{**vars(goal), "id": self._new_id()})
        self._goals[goal.id] = goal
        return goal

    async def get_goal(self, goal_id: int) -> Goal | None:
        return self._goals.get(goal_id)

    async def update_goal_atomic(self, goal_id: int, apply: Any) -> Goal:
        goal = self._goals.get(goal_id)
        if goal is None or goal.deleted_at is not None:
            raise NotFoundError(f"goal id={goal_id} not found")
        updated = apply(goal)
        self._goals[goal_id] = updated
        return updated

    async def list_goals(self, status: str | None = None) -> list[Goal]:
        items = [g for g in self._goals.values() if g.deleted_at is None]
        if status is not None:
            items = [g for g in items if g.status == status]
        return items

    async def soft_delete_goal(self, goal_id: int) -> None:
        goal = self._goals.get(goal_id)
        if goal is None:
            return
        self._goals[goal_id] = Goal(**{**vars(goal), "deleted_at": datetime.now(UTC)})

    async def goal_is_deleted(self, goal_id: int) -> bool:
        goal = self._goals.get(goal_id)
        if goal is None:
            return False
        return goal.deleted_at is not None

    # -- Plan <-> Goal links --
    async def set_plan_goal_links(self, plan_id: int, goal_ids: Sequence[int]) -> None:
        self._plan_goal_links[plan_id] = list(goal_ids)

    async def get_plan_goal_links(self, plan_id: int) -> list[int]:
        return list(self._plan_goal_links.get(plan_id, []))

    # -- Plans --
    async def save_plan(self, plan: TrainingPlan) -> TrainingPlan:
        if plan.id is None:
            plan = TrainingPlan(**{**vars(plan), "id": self._new_id()})
        self._plans[plan.id] = plan
        return plan

    async def get_plan(self, plan_id: int) -> TrainingPlan | None:
        return self._plans.get(plan_id)

    async def list_plans(self) -> list[TrainingPlan]:
        return list(self._plans.values())

    async def delete_plan(self, plan_id: int) -> None:
        self._plans.pop(plan_id, None)
        self._plan_goal_links.pop(plan_id, None)

    # -- Feelings --
    async def save_feeling(self, feeling: SubjectiveFeeling) -> SubjectiveFeeling:
        if feeling.id is None:
            feeling = SubjectiveFeeling(**{**vars(feeling), "id": self._new_id()})
        self._feelings[feeling.id] = feeling
        return feeling

    async def get_feeling(self, feeling_id: int) -> SubjectiveFeeling | None:
        return self._feelings.get(feeling_id)

    async def update_feeling_atomic(self, feeling_id: int, apply: Any) -> SubjectiveFeeling:
        feeling = self._feelings.get(feeling_id)
        if feeling is None:
            raise NotFoundError(f"feeling id={feeling_id} not found")
        updated = apply(feeling)
        self._feelings[feeling_id] = updated
        return updated

    async def list_feelings(
        self, *, start: datetime | None = None, end: datetime | None = None
    ) -> list[SubjectiveFeeling]:
        items = list(self._feelings.values())
        if start is not None:
            items = [f for f in items if f.timestamp >= start]
        if end is not None:
            items = [f for f in items if f.timestamp <= end]
        return items

    async def delete_feeling(self, feeling_id: int) -> None:
        self._feelings.pop(feeling_id, None)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_parser(*, distance_m: float = 42000.0, ascent_m: float = 1800.0) -> FakeGpxParser:
    return FakeGpxParser(
        result=_FakeGpxResult(
            distance_m=distance_m,
            ascent_m=ascent_m,
            route_geojson={"type": "LineString", "coordinates": [[11.0, 47.0, 600.0]]},
        )
    )


VIENNA = ZoneInfo("Europe/Vienna")


def _make_service(
    repo: FakePlanningRepository | None = None,
    parser: FakeGpxParser | None = None,
) -> PlanningService:
    return PlanningService(
        repository=repo or FakePlanningRepository(),
        gpx_parser=parser or _make_parser(),
        tz=VIENNA,
    )


# ---------------------------------------------------------------------------
# Goal GPX overrides caller values
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_goal_create_with_gpx_overrides_caller_values() -> None:
    """Parsed GPX distance/ascent override caller-supplied values.

    event is the identity (e.g. 'UTMB'), not a sport type.
    """
    repo = FakePlanningRepository()
    parser = _make_parser(distance_m=42195.0, ascent_m=450.0)
    service = _make_service(repo, parser)

    goal = await service.create_goal(
        event="UTMB",
        target_date=date(2027, 8, 1),
        distance_m=40000.0,
        ascent_m=200.0,
        status="active",
        gpx_xml="<gpx>valid</gpx>",
    )

    assert goal.distance_m == 42195.0
    assert goal.ascent_m == 450.0
    assert goal.event == "UTMB"


# ---------------------------------------------------------------------------
# Goal soft delete: hides from list, preserves plan links, rejects new links
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_soft_delete_goal_hides_from_list_but_preserves_plan_links() -> None:
    """Soft-deleting a goal hides it from list_goals but preserves plan links."""
    repo = FakePlanningRepository()
    service = _make_service(repo)

    goal = await service.create_goal(
        event="UTMB",
        target_date=date(2027, 8, 1),
        distance_m=170000.0,
        ascent_m=10000.0,
        status="active",
        gpx_xml=None,
    )
    plan = await service.create_training_plan(
        title="UTMB plan",
        weeks=[],
        goal_ids=[goal.id],
    )
    assert await repo.get_plan_goal_links(plan.id) == [goal.id]

    await service.delete_goal(goal.id)

    # Hidden from standard list
    listed = await service.list_goals()
    assert all(g.id != goal.id for g in listed)

    # Link preserved
    assert await repo.get_plan_goal_links(plan.id) == [goal.id]


@pytest.mark.asyncio
async def test_new_link_to_soft_deleted_goal_rejected() -> None:
    """Linking a plan to a soft-deleted goal raises ValueError."""
    repo = FakePlanningRepository()
    service = _make_service(repo)

    goal = await service.create_goal(
        event="UTMB",
        target_date=date(2027, 8, 1),
        distance_m=170000.0,
        ascent_m=10000.0,
        status="active",
        gpx_xml=None,
    )
    await service.delete_goal(goal.id)

    with pytest.raises(ValueError):
        await service.create_training_plan(
            title="UTMB plan",
            weeks=[],
            goal_ids=[goal.id],
        )


# ---------------------------------------------------------------------------
# TrainingPlan update replaces full nested structure (successful full replacement)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_plan_update_replaces_full_nested_structure() -> None:
    """update_training_plan replaces weeks, targets, and goal links in full."""
    repo = FakePlanningRepository()
    service = _make_service(repo)

    goal_a = await service.create_goal(
        event="Zegama",
        target_date=date(2027, 1, 1),
        distance_m=10000.0,
        ascent_m=100.0,
        status="active",
        gpx_xml=None,
    )
    plan = await service.create_training_plan(
        title="Original",
        weeks=[
            PlanWeek(
                week_start=date(2026, 8, 10),
                outline=None,
                targets=[
                    PlanTarget(
                        kind="long_run",
                        distance_m=20000.0,
                        duration_s=None,
                        ascent_m=None,
                        description=None,
                    )
                ],
            ),
        ],
        goal_ids=[goal_a.id],
    )

    monday2 = date(2026, 8, 17)
    updated = await service.update_training_plan(
        plan_id=plan.id,
        title="Revised",
        description="Updated description",
        weeks=[
            PlanWeek(
                week_start=monday2,
                outline="Build",
                targets=[
                    PlanTarget(
                        kind="speed",
                        distance_m=5000.0,
                        duration_s=1200,
                        ascent_m=None,
                        description=None,
                    ),
                    PlanTarget(
                        kind="strength",
                        distance_m=None,
                        duration_s=1800,
                        ascent_m=300.0,
                        description=None,
                    ),
                ],
            ),
        ],
        goal_ids=[],
    )

    assert updated.title == "Revised"
    assert updated.description == "Updated description"
    assert len(updated.weeks) == 1
    assert updated.weeks[0].week_start == monday2
    assert len(updated.weeks[0].targets) == 2
    assert await repo.get_plan_goal_links(plan.id) == []


# ---------------------------------------------------------------------------
# Feeling default timestamp uses athlete configured IANA timezone
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_feeling_default_timestamp_uses_athlete_timezone() -> None:
    """Omitted timestamp uses athlete configured IANA timezone current time."""
    repo = FakePlanningRepository()
    fixed_now = datetime(2026, 8, 11, 20, 0, 0, tzinfo=VIENNA)

    class _FixedClock:
        def now(self, tz: ZoneInfo | None = None) -> datetime:
            return fixed_now

    service = PlanningService(
        repository=repo, gpx_parser=_make_parser(), tz=VIENNA, clock=_FixedClock()
    )

    feeling = await service.record_subjective_feeling(
        energy=3,
        sleep_quality=4,
        soreness=2,
        stress=3,
        motivation=4,
        note=None,
    )

    assert feeling.timestamp is not None
    assert feeling.timestamp.tzinfo is not None
    # Timestamp must reflect Vienna local now, not UTC
    assert feeling.timestamp.astimezone(VIENNA).hour == 20


# ---------------------------------------------------------------------------
# Multiple feelings per day allowed
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_multiple_feelings_per_day_allowed() -> None:
    """Multiple feeling records on the same calendar day are allowed."""
    repo = FakePlanningRepository()
    service = _make_service(repo)

    morning = datetime(2026, 8, 11, 7, 0, tzinfo=VIENNA)
    evening = datetime(2026, 8, 11, 21, 0, tzinfo=VIENNA)

    f1 = await service.record_subjective_feeling(
        energy=2,
        sleep_quality=3,
        soreness=4,
        stress=3,
        motivation=2,
        note=None,
        timestamp=morning,
    )
    f2 = await service.record_subjective_feeling(
        energy=4,
        sleep_quality=3,
        soreness=2,
        stress=2,
        motivation=5,
        note=None,
        timestamp=evening,
    )

    assert f1.id != f2.id
    listed = await service.list_subjective_feelings(
        start=datetime(2026, 8, 11, 0, 0, tzinfo=VIENNA),
        end=datetime(2026, 8, 11, 23, 59, 59, tzinfo=VIENNA),
    )
    assert len(listed) == 2


# ---------------------------------------------------------------------------
# Feeling score out of range surfaces ValueError
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_feeling_score_out_of_range_raises() -> None:
    """Out-of-range feeling score raises ValueError from service."""
    service = _make_service()

    with pytest.raises(ValueError):
        await service.record_subjective_feeling(
            energy=6,
            sleep_quality=3,
            soreness=2,
            stress=3,
            motivation=4,
            note=None,
        )


# ---------------------------------------------------------------------------
# Partial feedback and explicit clear patches
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_record_partial_feeling_keeps_unknowns_none() -> None:
    """Single-rating and note-only observations are accepted."""
    service = _make_service()

    single = await service.record_subjective_feeling(energy=4)
    assert single.energy == 4
    assert single.sleep_quality is None
    assert single.soreness is None

    note_only = await service.record_subjective_feeling(note="felt flat")
    assert note_only.note == "felt flat"
    assert note_only.energy is None


@pytest.mark.asyncio
async def test_record_all_empty_feeling_rejected() -> None:
    """No ratings and no note is rejected before persistence."""
    service = _make_service()
    with pytest.raises(ValueError, match="at least one"):
        await service.record_subjective_feeling()


@pytest.mark.asyncio
async def test_update_patch_clears_explicit_null() -> None:
    """A present null clears a rating; omitted fields stay unchanged."""
    service = _make_service()
    created = await service.record_subjective_feeling(energy=4, soreness=2)

    updated = await service.update_subjective_feeling_patch(created.id, patch={"energy": None})
    assert updated.energy is None
    assert updated.soreness == 2


@pytest.mark.asyncio
async def test_update_patch_rejects_clearing_last_observation() -> None:
    """Clearing the final rating without a note is rejected."""
    service = _make_service()
    created = await service.record_subjective_feeling(energy=4)

    with pytest.raises(ValueError, match="at least one"):
        await service.update_subjective_feeling_patch(created.id, patch={"energy": None})


@pytest.mark.asyncio
async def test_update_patch_validates_keys_note_and_ratings() -> None:
    """Unknown keys, blank notes and invalid ratings are rejected."""
    service = _make_service()
    created = await service.record_subjective_feeling(energy=4)

    with pytest.raises(ValueError, match="unknown field"):
        await service.update_subjective_feeling_patch(created.id, patch={"bogus": 1})
    with pytest.raises(ValueError, match="non-blank"):
        await service.update_subjective_feeling_patch(created.id, patch={"note": "  "})
    with pytest.raises(ValueError, match="1..5"):
        await service.update_subjective_feeling_patch(created.id, patch={"energy": 6})
    with pytest.raises(ValueError, match="cannot be cleared"):
        await service.update_subjective_feeling_patch(created.id, patch={"timestamp": None})


# ---------------------------------------------------------------------------
# Pagination — limit/offset forwarded to repository, never sliced in memory
# ---------------------------------------------------------------------------


class _RecordingPlanningRepository:
    """Repository spy that records every list_* call's kwargs.

    The service must forward ``limit``/``offset`` to the repository SQL
    methods (which already paginate) rather than fetching the repository
    default and slicing in memory. Any call that reaches the spy with the
    repository defaults (50/0) instead of the requested values proves the
    service is not forwarding pagination.
    """

    def __init__(self) -> None:
        self.goals_calls: list[dict[str, Any]] = []
        self.plans_calls: list[dict[str, Any]] = []
        self.feelings_calls: list[dict[str, Any]] = []

    async def list_goals(
        self, *, status: str | None = None, limit: int = 50, offset: int = 0
    ) -> list[Any]:
        self.goals_calls.append({"status": status, "limit": limit, "offset": offset})
        return []

    async def list_plans(self, *, limit: int = 50, offset: int = 0) -> list[Any]:
        self.plans_calls.append({"limit": limit, "offset": offset})
        return []

    async def list_feelings(
        self,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[Any]:
        self.feelings_calls.append({"start": start, "end": end, "limit": limit, "offset": offset})
        return []


@pytest.mark.asyncio
async def test_list_methods_forward_limit_and_offset_to_repository() -> None:
    """All three list methods forward limit=100/offset=50 to the repository.

    They must not retrieve only the repository default (50 rows) and then
    slice in memory — the repository itself already paginates via SQL
    LIMIT/OFFSET, and the spy records exactly what the service passed.
    """
    spy = _RecordingPlanningRepository()
    service = PlanningService(repository=spy, gpx_parser=_make_parser(), tz=VIENNA)

    await service.list_goals(status="active", limit=100, offset=50)
    await service.list_training_plans(limit=100, offset=50)
    await service.list_subjective_feelings(limit=100, offset=50)

    assert spy.goals_calls == [{"status": "active", "limit": 100, "offset": 50}]
    assert spy.plans_calls == [{"limit": 100, "offset": 50}]
    assert spy.feelings_calls == [{"start": None, "end": None, "limit": 100, "offset": 50}]


# ---------------------------------------------------------------------------
# GPX missing elevation — caller manual ascent preserved
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_goal_create_with_gpx_missing_ascent_preserves_caller_ascent() -> None:
    """GPX with no elevation must not replace caller's manual ascent with zero.

    The parser returns ``ascent_m=None`` to mean "no elevation data". The
    service must fall back to the caller-supplied ``ascent_m`` (500.0) rather
    than overwriting it with a defaulted zero. GPX distance still overrides.

    NOTE: the production ``GpxRoute.ascent_m`` is currently typed ``float``
    (default 0.0) and cannot represent absent ascent; the desired API is
    ``ascent_m: float | None`` where ``None`` means missing. This test encodes
    that desired contract and fails until the type can express absence.
    """
    parser = FakeGpxParser(
        result=_FakeGpxResult(distance_m=42195.0, ascent_m=None, route_geojson=None)
    )
    repo = FakePlanningRepository()
    service = _make_service(repo, parser)

    goal = await service.create_goal(
        event="UTMB",
        target_date=date(2027, 8, 1),
        distance_m=40000.0,
        ascent_m=500.0,
        status="active",
        gpx_xml="<gpx>no-elevation</gpx>",
    )

    assert goal.ascent_m == 500.0
    assert goal.distance_m == 42195.0


# ---------------------------------------------------------------------------
# Typed goals — additive detail on the existing goal identity
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_typed_volume_goal_without_target_date() -> None:
    """A non-race measurable goal stores typed detail without a race date."""
    repo = FakePlanningRepository()
    service = _make_service(repo)

    goal = await service.create_goal(
        event="Weekly volume",
        target_date=None,
        distance_m=None,
        ascent_m=None,
        status="active",
        gpx_xml=None,
        goal_type="volume",
        priority="B",
        effective_start=date(2026, 8, 1),
        notes="Build back gradually",
        category="running",
        metric="run_distance",
        unit="m",
        period="calendar_week",
        target_min=35000.0,
        target_max=45000.0,
    )

    assert goal.goal_type == "volume"
    assert goal.target_date is None
    assert goal.metric == "run_distance"
    assert goal.period == "calendar_week"
    assert goal.target_min == 35000.0
    assert goal.target_max == 45000.0


@pytest.mark.asyncio
async def test_legacy_race_update_preserves_typed_goal_detail() -> None:
    """A legacy race-only patch cannot erase typed metric/period/targets."""
    repo = FakePlanningRepository()
    service = _make_service(repo)
    typed = await service.create_goal(
        event="Strength consistency",
        target_date=None,
        distance_m=None,
        ascent_m=None,
        status="active",
        gpx_xml=None,
        goal_type="consistency",
        category="strength",
        metric="strength_session_count",
        unit="count",
        period="calendar_week",
        target_min=3.0,
    )

    updated = await service.update_goal(typed.id, status="completed")

    assert updated.status == "completed"
    assert updated.goal_type == "consistency"
    assert updated.metric == "strength_session_count"
    assert updated.period == "calendar_week"
    assert updated.target_min == 3.0
    assert updated.category == "strength"


@pytest.mark.asyncio
async def test_typed_goal_patch_keeps_omitted_fields_and_clears_with_null() -> None:
    """Patch semantics distinguish omission from an explicit null clear."""
    repo = FakePlanningRepository()
    service = _make_service(repo)
    typed = await service.create_goal(
        event="Weekly volume",
        target_date=None,
        distance_m=None,
        ascent_m=None,
        status="active",
        gpx_xml=None,
        goal_type="volume",
        notes="Keep this",
        metric="run_distance",
        unit="m",
        period="calendar_week",
        target_min=35000.0,
        target_max=45000.0,
    )

    updated = await service.update_goal_typed(
        typed.id,
        patch={"notes": None, "target_max": 40000.0, "priority": "A"},
    )

    assert updated.notes is None
    assert updated.target_max == 40000.0
    assert updated.priority == "A"
    assert updated.metric == "run_distance"
    assert updated.period == "calendar_week"
    assert updated.target_min == 35000.0


@pytest.mark.asyncio
async def test_invalid_typed_goal_range_and_unit_are_rejected() -> None:
    """Target range and metric/unit compatibility are validated before save."""
    service = _make_service()

    with pytest.raises(ValueError):
        await service.create_goal(
            event="Bad range",
            target_date=None,
            distance_m=None,
            ascent_m=None,
            status="active",
            gpx_xml=None,
            goal_type="volume",
            metric="run_distance",
            unit="m",
            period="calendar_week",
            target_min=45000.0,
            target_max=35000.0,
        )

    with pytest.raises(ValueError):
        await service.create_goal(
            event="Bad unit",
            target_date=None,
            distance_m=None,
            ascent_m=None,
            status="active",
            gpx_xml=None,
            goal_type="volume",
            metric="run_distance",
            unit="count",
            period="calendar_week",
            target_min=35000.0,
        )


@pytest.mark.asyncio
async def test_performance_goal_requires_explicit_benchmark_fields() -> None:
    """Performance goals need distance, category, time and a period."""
    service = _make_service()

    with pytest.raises(ValueError, match="positive distance_m"):
        await service.create_goal(
            event="10k benchmark",
            target_date=None,
            distance_m=None,
            ascent_m=None,
            status="active",
            gpx_xml=None,
            goal_type="performance",
            category="running",
            target_time_s=2700,
            period="once",
            effective_start=date(2026, 8, 1),
        )

    with pytest.raises(ValueError, match="explicit category"):
        await service.create_goal(
            event="10k benchmark",
            target_date=None,
            distance_m=10000.0,
            ascent_m=None,
            status="active",
            gpx_xml=None,
            goal_type="performance",
            target_time_s=2700,
            period="once",
            effective_start=date(2026, 8, 1),
        )


@pytest.mark.asyncio
async def test_performance_goal_accepts_complete_benchmark() -> None:
    service = _make_service()

    goal = await service.create_goal(
        event="10k benchmark",
        target_date=None,
        distance_m=10000.0,
        ascent_m=None,
        status="active",
        gpx_xml=None,
        goal_type="performance",
        category="running",
        target_time_s=2700,
        period="once",
        effective_start=date(2026, 8, 1),
    )

    assert goal.goal_type == "performance"
    assert goal.distance_m == 10000.0
    assert goal.target_time_s == 2700


@pytest.mark.asyncio
async def test_zero_length_gpx_preserves_typed_distance_but_not_legacy_race() -> None:
    """Typed non-race goals keep a real distance when GPX has zero length."""
    parser = _make_parser(distance_m=0.0, ascent_m=0.0)
    service = _make_service(parser=parser)

    typed = await service.create_goal(
        event="Weekly volume",
        target_date=None,
        distance_m=35000.0,
        ascent_m=None,
        status="active",
        gpx_xml="<gpx>zero-length</gpx>",
        goal_type="volume",
        category="running",
        metric="run_distance",
        unit="m",
        period="calendar_week",
        target_min=35000.0,
    )
    assert typed.distance_m == 35000.0

    legacy = await service.create_goal(
        event="Legacy race",
        target_date=date(2027, 8, 1),
        distance_m=40000.0,
        ascent_m=None,
        status="active",
        gpx_xml="<gpx>zero-length</gpx>",
        goal_type="race",
    )
    assert legacy.distance_m == 0.0

    patched = await service.update_goal_typed(
        typed.id,
        patch={"gpx_xml": "<gpx>zero-length-again</gpx>"},
    )
    assert patched.distance_m == 35000.0
