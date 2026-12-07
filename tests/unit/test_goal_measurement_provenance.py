"""Race measurement provenance: official values vs GPX-derived effective values.

Caller-supplied distance/ascent must survive independently of a GPX override so
that an official event measurement is never silently replaced. The legacy
effective ``distance_m``/``ascent_m`` precedence is unchanged and each effective
value records its origin in ``distance_source``/``ascent_source``.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from pacebase.application.planning_service import PlanningService
from pacebase.domain.entities import Goal, GpxRoute
from pacebase.domain.errors import NotFoundError

TZ = ZoneInfo("UTC")


@dataclass(frozen=True)
class _Route:
    distance_m: float | None
    ascent_m: float | None


class FakeGpxParser:
    def __init__(self, route: _Route | None) -> None:
        self._route = route
        self.calls = 0

    def parse(self, raw_xml: str) -> GpxRoute:
        self.calls += 1
        if self._route is None:
            raise AssertionError("no route configured")
        return GpxRoute(
            raw_xml=raw_xml,
            distance_m=self._route.distance_m,
            ascent_m=self._route.ascent_m,
            route_geojson={"type": "LineString", "coordinates": []},
        )


class FakeGoalRepository:
    """In-memory repository exposing only the goal methods used here."""

    def __init__(self) -> None:
        self.goals: dict[int, Goal] = {}
        self._next_id = 1

    async def save_goal(self, goal: Goal) -> Goal:
        assert goal.id is None
        saved = replace(goal, id=self._next_id)
        self.goals[saved.id] = saved  # type: ignore[index]
        self._next_id += 1
        return saved

    async def get_goal(self, goal_id: int) -> Goal | None:
        return self.goals.get(goal_id)

    async def update_goal_atomic(self, goal_id: int, apply: Any) -> Goal:
        current = self.goals.get(goal_id)
        if current is None:
            raise NotFoundError(f"goal id={goal_id} not found")
        updated = apply(current)
        self.goals[goal_id] = updated
        return updated


def _service(route: _Route | None = None) -> tuple[PlanningService, FakeGoalRepository]:
    repository = FakeGoalRepository()
    service = PlanningService(
        repository=repository,  # type: ignore[arg-type]
        gpx_parser=FakeGpxParser(route),  # type: ignore[arg-type]
        tz=TZ,
    )
    return service, repository


async def _create(
    service: PlanningService,
    *,
    distance_m: float | None,
    ascent_m: float | None,
    gpx_xml: str | None = None,
    goal_type: str = "race",
) -> Goal:
    return await service.create_goal(
        event="event",
        target_date=date(2026, 6, 1),
        distance_m=distance_m,
        ascent_m=ascent_m,
        status="active",
        gpx_xml=gpx_xml,
        goal_type=goal_type,
        category="running",
        metric="run_distance" if goal_type != "race" else None,
        unit="m" if goal_type != "race" else None,
        period="calendar_week" if goal_type != "race" else None,
        target_min=1.0 if goal_type != "race" else None,
    )


async def test_create_gpx_preserves_official_values_independently() -> None:
    service, _ = _service(_Route(distance_m=42195.0, ascent_m=450.0))

    goal = await _create(
        service,
        distance_m=40000.0,
        ascent_m=200.0,
        gpx_xml="<gpx/>",
    )

    # Legacy effective values still take the GPX override.
    assert goal.distance_m == 42195.0
    assert goal.ascent_m == 450.0
    # Official caller-supplied values survive the override.
    assert goal.official_distance_m == 40000.0
    assert goal.official_ascent_m == 200.0
    assert goal.distance_source == "gpx"
    assert goal.ascent_source == "gpx"


async def test_create_without_gpx_records_official_source() -> None:
    service, _ = _service(None)

    goal = await _create(service, distance_m=10000.0, ascent_m=120.0)

    assert goal.distance_m == 10000.0
    assert goal.ascent_m == 120.0
    assert goal.official_distance_m == 10000.0
    assert goal.official_ascent_m == 120.0
    assert goal.distance_source == "official"
    assert goal.ascent_source == "official"


async def test_create_gpx_without_elevation_keeps_official_ascent() -> None:
    service, _ = _service(_Route(distance_m=21000.0, ascent_m=None))

    goal = await _create(service, distance_m=20000.0, ascent_m=300.0, gpx_xml="<gpx/>")

    assert goal.distance_m == 21000.0
    assert goal.distance_source == "gpx"
    assert goal.ascent_m == 300.0
    assert goal.official_ascent_m == 300.0
    assert goal.ascent_source == "official"


async def test_create_race_zero_length_gpx_keeps_legacy_override() -> None:
    service, _ = _service(_Route(distance_m=0.0, ascent_m=0.0))

    goal = await _create(service, distance_m=5000.0, ascent_m=50.0, gpx_xml="<gpx/>")

    assert goal.distance_m == 0.0
    assert goal.distance_source == "gpx"
    assert goal.official_distance_m == 5000.0


async def test_create_non_race_zero_length_gpx_does_not_override_distance() -> None:
    service, _ = _service(_Route(distance_m=0.0, ascent_m=0.0))

    goal = await _create(
        service,
        distance_m=5000.0,
        ascent_m=50.0,
        gpx_xml="<gpx/>",
        goal_type="volume",
    )

    assert goal.distance_m == 5000.0
    assert goal.distance_source == "official"
    assert goal.official_distance_m == 5000.0


async def test_legacy_update_distance_only_preserves_independent_ascent() -> None:
    service, _ = _service(_Route(distance_m=42195.0, ascent_m=450.0))
    goal = await _create(service, distance_m=40000.0, ascent_m=200.0, gpx_xml="<gpx/>")

    updated = await service.update_goal(goal.id or 0, distance_m=41000.0)

    assert updated.distance_m == 41000.0
    assert updated.official_distance_m == 41000.0
    assert updated.distance_source == "official"
    # Ascent is untouched, including its official value and GPX origin.
    assert updated.ascent_m == 450.0
    assert updated.official_ascent_m == 200.0
    assert updated.ascent_source == "gpx"


async def test_legacy_update_ascent_only_preserves_official_distance() -> None:
    service, _ = _service(_Route(distance_m=42195.0, ascent_m=450.0))
    goal = await _create(service, distance_m=40000.0, ascent_m=200.0, gpx_xml="<gpx/>")

    updated = await service.update_goal(goal.id or 0, ascent_m=600.0)

    assert updated.ascent_m == 600.0
    assert updated.official_ascent_m == 600.0
    assert updated.ascent_source == "official"
    assert updated.distance_m == 42195.0
    assert updated.official_distance_m == 40000.0
    assert updated.distance_source == "gpx"


async def test_legacy_update_with_new_gpx_keeps_official_values() -> None:
    service, _ = _service(_Route(distance_m=42195.0, ascent_m=450.0))
    goal = await _create(service, distance_m=40000.0, ascent_m=200.0, gpx_xml="<gpx/>")

    updated = await service.update_goal(goal.id or 0, gpx_xml="<gpx/>")

    assert updated.distance_m == 42195.0
    assert updated.distance_source == "gpx"
    assert updated.ascent_m == 450.0
    assert updated.ascent_source == "gpx"
    # Official values are preserved when only the GPX is replaced.
    assert updated.official_distance_m == 40000.0
    assert updated.official_ascent_m == 200.0


async def test_typed_gpx_patch_preserves_official_values() -> None:
    service, _ = _service(_Route(distance_m=21000.0, ascent_m=300.0))
    goal = await _create(service, distance_m=20000.0, ascent_m=250.0)

    updated = await service.update_goal_typed(goal.id or 0, patch={"gpx_xml": "<gpx/>"})

    assert updated.distance_m == 21000.0
    assert updated.distance_source == "gpx"
    assert updated.ascent_m == 300.0
    assert updated.ascent_source == "gpx"
    assert updated.official_distance_m == 20000.0
    assert updated.official_ascent_m == 250.0


async def test_typed_official_only_patch_leaves_effective_and_source() -> None:
    service, _ = _service(_Route(distance_m=42195.0, ascent_m=450.0))
    goal = await _create(service, distance_m=40000.0, ascent_m=200.0, gpx_xml="<gpx/>")

    updated = await service.update_goal_typed(
        goal.id or 0,
        patch={"official_distance_m": 42195.0, "official_ascent_m": 460.0},
    )

    assert updated.distance_m == 42195.0
    assert updated.distance_source == "gpx"
    assert updated.ascent_m == 450.0
    assert updated.ascent_source == "gpx"
    assert updated.official_distance_m == 42195.0
    assert updated.official_ascent_m == 460.0


async def test_typed_distance_patch_updates_effective_and_official() -> None:
    service, _ = _service(None)
    goal = await _create(service, distance_m=10000.0, ascent_m=100.0)

    updated = await service.update_goal_typed(goal.id or 0, patch={"distance_m": 12000.0})

    assert updated.distance_m == 12000.0
    assert updated.official_distance_m == 12000.0
    assert updated.distance_source == "official"
    assert updated.ascent_m == 100.0
    assert updated.official_ascent_m == 100.0
    assert updated.ascent_source == "official"


async def test_typed_explicit_official_with_distance_keeps_both_values() -> None:
    service, _ = _service(_Route(distance_m=42195.0, ascent_m=450.0))
    goal = await _create(service, distance_m=40000.0, ascent_m=200.0)

    updated = await service.update_goal_typed(
        goal.id or 0,
        patch={
            "gpx_xml": "<gpx/>",
            "distance_m": 43000.0,
            "official_distance_m": 42195.0,
        },
    )

    # Effective still follows the GPX override; the official record keeps the
    # explicitly supplied event measurement rather than the legacy patch value.
    assert updated.distance_m == 42195.0
    assert updated.distance_source == "gpx"
    assert updated.official_distance_m == 42195.0


def test_domain_rejects_invalid_provenance_and_negative_official() -> None:
    with pytest.raises(ValueError, match="official_distance_m must be non-negative"):
        Goal(event="x", target_date=date(2026, 1, 1), official_distance_m=-1.0)
    with pytest.raises(ValueError, match="distance_source must be one of"):
        Goal(event="x", target_date=date(2026, 1, 1), distance_source="guessed")
    with pytest.raises(ValueError, match="distance_source='official' requires"):
        Goal(event="x", target_date=date(2026, 1, 1), distance_source="official")
