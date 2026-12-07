"""End-to-end race measurement provenance through the SQLite repository.

Verifies that caller-supplied official distance/ascent are persisted
independently from GPX-derived effective values, that legacy effective
precedence still holds, and that partial updates never erase the other
independent field.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from pacebase.adapters.gpx.parser import SafeGpxParser  # type: ignore[import-untyped]
from pacebase.adapters.sqlite.repositories import SQLiteRepository  # type: ignore[import-untyped]
from pacebase.application.planning_service import PlanningService  # type: ignore[import-untyped]
from pacebase.domain.entities import Goal  # type: ignore[import-untyped]

TZ = ZoneInfo("UTC")
GPX_FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "gpx" / "valid-trail.gpx"

# Two distinct points without <ele>: the parser returns a positive distance and
# ascent_m=None because no elevation data exists.
ELEVATIONLESS_GPX = """<?xml version="1.0" encoding="UTF-8"?>
<gpx version="1.1" creator="pacebase-test"
     xmlns="http://www.topografix.com/GPX/1/1">
  <trk>
    <trkseg>
      <trkpt lat="47.000000" lon="11.000000"/>
      <trkpt lat="47.001000" lon="11.001000"/>
    </trkseg>
  </trk>
</gpx>
"""

# Two identical points without <ele>: zero length and no elevation data.
ZERO_LENGTH_GPX = """<?xml version="1.0" encoding="UTF-8"?>
<gpx version="1.1" creator="pacebase-test"
     xmlns="http://www.topografix.com/GPX/1/1">
  <trk>
    <trkseg>
      <trkpt lat="47.000000" lon="11.000000"/>
      <trkpt lat="47.000000" lon="11.000000"/>
    </trkseg>
  </trk>
</gpx>
"""


def _service(repository: SQLiteRepository) -> PlanningService:
    return PlanningService(repository=repository, gpx_parser=SafeGpxParser(), tz=TZ)


async def _create_race(
    service: PlanningService,
    *,
    distance_m: float | None,
    ascent_m: float | None,
    gpx_xml: str | None = None,
) -> int:
    goal = await service.create_goal(
        event="UTMB",
        target_date=date(2026, 8, 28),
        distance_m=distance_m,
        ascent_m=ascent_m,
        status="active",
        gpx_xml=gpx_xml,
        goal_type="race",
        category="running",
        terrain="trail",
    )
    assert goal.id is not None
    return goal.id


async def _create_volume(
    service: PlanningService,
    *,
    distance_m: float | None,
    gpx_xml: str | None = None,
) -> int:
    goal = await service.create_goal(
        event="weekly volume",
        target_date=None,
        distance_m=distance_m,
        ascent_m=None,
        status="active",
        gpx_xml=gpx_xml,
        goal_type="volume",
        category="running",
        metric="run_distance",
        unit="m",
        period="calendar_week",
        target_min=1.0,
    )
    assert goal.id is not None
    return goal.id


@pytest.mark.asyncio
async def test_create_persists_official_and_gpx_effective_independently(
    migrated_db: SQLiteRepository,
) -> None:
    gpx = GPX_FIXTURE.read_text(encoding="utf-8")
    service = _service(migrated_db)

    goal_id = await _create_race(service, distance_m=42195.0, ascent_m=450.0, gpx_xml=gpx)

    goal = await migrated_db.get_goal(goal_id)
    assert goal is not None
    # Effective values keep the legacy GPX override.
    assert goal.distance_m == pytest.approx(409.3720606500476)
    assert goal.ascent_m == pytest.approx(40.0)
    assert goal.distance_source == "gpx"
    assert goal.ascent_source == "gpx"
    # Official caller-supplied values are retained, not overwritten.
    assert goal.official_distance_m == 42195.0
    assert goal.official_ascent_m == 450.0
    assert goal.gpx_xml == gpx


@pytest.mark.asyncio
async def test_create_without_gpx_records_official_round_trip(
    migrated_db: SQLiteRepository,
) -> None:
    service = _service(migrated_db)

    goal_id = await _create_race(service, distance_m=10000.0, ascent_m=100.0)

    goal = await migrated_db.get_goal(goal_id)
    assert goal is not None
    assert goal.distance_m == 10000.0
    assert goal.ascent_m == 100.0
    assert goal.official_distance_m == 10000.0
    assert goal.official_ascent_m == 100.0
    assert goal.distance_source == "official"
    assert goal.ascent_source == "official"


@pytest.mark.asyncio
async def test_typed_official_only_update_preserves_gpx_effective_values(
    migrated_db: SQLiteRepository,
) -> None:
    gpx = GPX_FIXTURE.read_text(encoding="utf-8")
    service = _service(migrated_db)
    goal_id = await _create_race(service, distance_m=42195.0, ascent_m=450.0, gpx_xml=gpx)
    before = await migrated_db.get_goal(goal_id)
    assert before is not None

    await service.update_goal_typed(
        goal_id,
        patch={"official_distance_m": 43000.0, "official_ascent_m": 460.0},
    )

    after = await migrated_db.get_goal(goal_id)
    assert after is not None
    assert after.distance_m == before.distance_m
    assert after.ascent_m == before.ascent_m
    assert after.distance_source == "gpx"
    assert after.ascent_source == "gpx"
    assert after.official_distance_m == 43000.0
    assert after.official_ascent_m == 460.0


@pytest.mark.asyncio
async def test_legacy_update_preserves_independent_official_field(
    migrated_db: SQLiteRepository,
) -> None:
    gpx = GPX_FIXTURE.read_text(encoding="utf-8")
    service = _service(migrated_db)
    goal_id = await _create_race(service, distance_m=42195.0, ascent_m=450.0, gpx_xml=gpx)

    await service.update_goal(goal_id, distance_m=42000.0)

    goal = await migrated_db.get_goal(goal_id)
    assert goal is not None
    assert goal.distance_m == 42000.0
    assert goal.official_distance_m == 42000.0
    assert goal.distance_source == "official"
    # Official ascent and its GPX-derived effective value are untouched.
    assert goal.ascent_m == pytest.approx(40.0)
    assert goal.official_ascent_m == 450.0
    assert goal.ascent_source == "gpx"


@pytest.mark.asyncio
async def test_typed_ascent_update_preserves_distance_measurements(
    migrated_db: SQLiteRepository,
) -> None:
    service = _service(migrated_db)
    goal_id = await _create_race(service, distance_m=10000.0, ascent_m=100.0)

    await service.update_goal_typed(goal_id, patch={"ascent_m": 150.0})

    goal = await migrated_db.get_goal(goal_id)
    assert goal is not None
    assert goal.ascent_m == 150.0
    assert goal.official_ascent_m == 150.0
    assert goal.ascent_source == "official"
    assert goal.distance_m == 10000.0
    assert goal.official_distance_m == 10000.0
    assert goal.distance_source == "official"


@pytest.mark.asyncio
async def test_clearing_gpx_keeps_effective_and_official_values(
    migrated_db: SQLiteRepository,
) -> None:
    gpx = GPX_FIXTURE.read_text(encoding="utf-8")
    service = _service(migrated_db)
    goal_id = await _create_race(service, distance_m=42195.0, ascent_m=450.0, gpx_xml=gpx)
    before = await migrated_db.get_goal(goal_id)
    assert before is not None

    await service.update_goal_typed(goal_id, patch={"gpx_xml": None})

    after = await migrated_db.get_goal(goal_id)
    assert after is not None
    assert after.gpx_xml is None
    assert after.route is None
    # Legacy behavior keeps the effective values even after the route is gone.
    assert after.distance_m == before.distance_m
    assert after.ascent_m == before.ascent_m
    assert after.distance_source == "gpx"
    assert after.ascent_source == "gpx"
    assert after.official_distance_m == 42195.0
    assert after.official_ascent_m == 450.0


@pytest.mark.asyncio
async def test_create_elevationless_gpx_persists_caller_ascent_as_effective(
    migrated_db: SQLiteRepository,
) -> None:
    service = _service(migrated_db)

    goal_id = await _create_race(
        service,
        distance_m=10_000.0,
        ascent_m=300.0,
        gpx_xml=ELEVATIONLESS_GPX,
    )

    goal = await migrated_db.get_goal(goal_id)
    assert goal is not None
    # The GPX provides distance but no elevation, so the caller ascent is used
    # as the effective value instead of being erased.
    assert goal.distance_m is not None and goal.distance_m > 0
    assert goal.distance_source == "gpx"
    assert goal.ascent_m == 300.0
    assert goal.ascent_source == "official"
    assert goal.official_ascent_m == 300.0


@pytest.mark.parametrize("path", ["legacy", "typed"])
@pytest.mark.asyncio
async def test_replacing_with_elevationless_gpx_retains_previous_gpx_ascent(
    migrated_db: SQLiteRepository,
    path: str,
) -> None:
    gpx = GPX_FIXTURE.read_text(encoding="utf-8")
    service = _service(migrated_db)
    goal_id = await _create_race(service, distance_m=42195.0, ascent_m=450.0, gpx_xml=gpx)
    before = await migrated_db.get_goal(goal_id)
    assert before is not None
    assert before.ascent_m == pytest.approx(40.0)
    assert before.ascent_source == "gpx"

    if path == "legacy":
        await service.update_goal(goal_id, gpx_xml=ELEVATIONLESS_GPX)
    else:
        await service.update_goal_typed(goal_id, patch={"gpx_xml": ELEVATIONLESS_GPX})

    after = await migrated_db.get_goal(goal_id)
    assert after is not None
    # Distance comes from the new GPX, but the effective ascent is retained
    # from the previous GPX because the replacement has no elevation data.
    assert after.distance_m != before.distance_m
    assert after.distance_source == "gpx"
    assert after.ascent_m == pytest.approx(40.0)
    assert after.ascent_source == "gpx"
    # The official record is independent and unchanged.
    assert after.official_ascent_m == 450.0


@pytest.mark.asyncio
async def test_zero_length_gpx_create_and_update_asymmetry_is_preserved(
    migrated_db: SQLiteRepository,
) -> None:
    service = _service(migrated_db)

    race_id = await _create_race(service, distance_m=5000.0, ascent_m=50.0, gpx_xml=ZERO_LENGTH_GPX)
    race = await migrated_db.get_goal(race_id)
    assert race is not None
    # Creation keeps the historical race override for a zero-length GPX.
    assert race.distance_m == 0.0
    assert race.distance_source == "gpx"
    assert race.official_distance_m == 5000.0

    volume_id = await _create_volume(service, distance_m=5000.0, gpx_xml=ZERO_LENGTH_GPX)
    volume = await migrated_db.get_goal(volume_id)
    assert volume is not None
    # Creation ignores a zero-length GPX for a typed non-race benchmark.
    assert volume.distance_m == 5000.0
    assert volume.distance_source == "official"

    # The legacy update path still applies a zero-length GPX unconditionally.
    await service.update_goal(volume_id, gpx_xml=ZERO_LENGTH_GPX)
    updated_volume = await migrated_db.get_goal(volume_id)
    assert updated_volume is not None
    assert updated_volume.distance_m == 0.0
    assert updated_volume.distance_source == "gpx"

    # The typed update path ignores a zero-length GPX and keeps the effective
    # distance, matching its positive-distance guard.
    typed_race_id = await _create_race(service, distance_m=5000.0, ascent_m=None)
    await service.update_goal_typed(typed_race_id, patch={"gpx_xml": ZERO_LENGTH_GPX})
    typed_race = await migrated_db.get_goal(typed_race_id)
    assert typed_race is not None
    assert typed_race.distance_m == 5000.0
    assert typed_race.distance_source == "official"
    assert typed_race.gpx_xml == ZERO_LENGTH_GPX


@pytest.mark.asyncio
async def test_explicit_official_write_on_legacy_unknown_row_remains_official(
    migrated_db: SQLiteRepository,
) -> None:
    service = _service(migrated_db)
    legacy = await migrated_db.save_goal(
        Goal(
            event="migrated race",
            target_date=date(2026, 9, 1),
            goal_type="race",
            status="active",
            distance_m=10_000.0,
            distance_source="legacy_unknown",
        )
    )
    assert legacy.id is not None

    await service.update_goal_typed(legacy.id, patch={"official_distance_m": 10_100.0})

    goal = await migrated_db.get_goal(legacy.id)
    assert goal is not None
    # The effective value keeps its honest legacy provenance.
    assert goal.distance_m == 10_000.0
    assert goal.distance_source == "legacy_unknown"
    # The explicitly recorded official value is official regardless of that
    # source; it is not demoted to legacy_unknown.
    assert goal.official_distance_m == 10_100.0
