"""Durable athlete profile and temporary constraint integration tests.

Exercises the real ``PlanningService`` and ``SQLiteRepository`` against a
throwaway migrated database. Profile values are only those supplied by the
caller; the migration seeds an empty version-0 singleton.
"""

from __future__ import annotations

from datetime import date
from zoneinfo import ZoneInfo

import pytest

from pacebase.adapters.gpx.parser import SafeGpxParser  # type: ignore[import-untyped]
from pacebase.adapters.sqlite.database import (  # type: ignore[import-untyped]
    open_database,
    run_migrations,
)
from pacebase.adapters.sqlite.repositories import SQLiteRepository  # type: ignore[import-untyped]
from pacebase.application.planning_service import PlanningService  # type: ignore[import-untyped]
from pacebase.domain.errors import ConflictError, NotFoundError  # type: ignore[import-untyped]

TZ = ZoneInfo("Europe/Riga")


def _service(repository: SQLiteRepository) -> PlanningService:
    return PlanningService(repository=repository, gpx_parser=SafeGpxParser(), tz=TZ)


@pytest.mark.asyncio
async def test_profile_starts_empty_with_version_zero(migrated_db: SQLiteRepository) -> None:
    profile = await _service(migrated_db).get_athlete_profile()

    assert profile.id == 1
    assert profile.version == 0
    assert profile.primary_sport is None
    assert profile.secondary_sports == []
    assert profile.terrain_preferences == []
    assert profile.preferred_long_run_days == []
    assert profile.available_days == []
    assert profile.availability == []
    assert profile.strength_equipment == []
    assert profile.coaching_preferences.conservative_progression is None
    assert profile.coaching_preferences.planning_detail is None
    assert profile.zones == []
    assert profile.hrv_references == []


@pytest.mark.asyncio
async def test_profile_patch_persists_typed_configuration(migrated_db: SQLiteRepository) -> None:
    service = _service(migrated_db)

    updated = await service.update_athlete_profile(
        expected_version=0,
        patch={
            "primary_sport": "running",
            "secondary_sports": ["strength", "cycling"],
            "terrain_preferences": ["trail", "road"],
            "preferred_long_run_days": ["saturday", "sunday"],
            "available_days": ["monday", "wednesday", "friday"],
            "availability": [
                {"day": "monday", "min_duration_s": 1800, "max_duration_s": 3600},
                {"day": "wednesday", "min_duration_s": 2400},
            ],
            "strength_equipment": ["barbell", "kettlebell"],
            "coaching_preferences": {
                "conservative_progression": True,
                "planning_detail": "weekly",
            },
            "zones": [
                {
                    "zone_type": "heart_rate",
                    "method": "manual",
                    "unit": "bpm",
                    "lower_bound": 130,
                    "upper_bound": 150,
                    "source": "manual",
                    "effective_date": "2026-01-01",
                    "description": "Aerobic base",
                }
            ],
            "hrv_references": [
                {
                    "source": "manual",
                    "unit": "ms",
                    "measurement_type": "rmssd",
                    "reference_kind": "nightly",
                    "lower_bound": 40,
                    "upper_bound": 80,
                    "effective_date": "2026-01-01",
                    "description": "Manual band",
                }
            ],
        },
    )

    assert updated.version == 1
    fetched = await service.get_athlete_profile()
    assert fetched.primary_sport == "running"
    assert fetched.secondary_sports == ["strength", "cycling"]
    assert fetched.terrain_preferences == ["trail", "road"]
    assert fetched.preferred_long_run_days == ["saturday", "sunday"]
    assert fetched.available_days == ["monday", "wednesday", "friday"]
    assert [(w.day, w.min_duration_s, w.max_duration_s) for w in fetched.availability] == [
        ("monday", 1800, 3600),
        ("wednesday", 2400, None),
    ]
    assert fetched.strength_equipment == ["barbell", "kettlebell"]
    assert fetched.coaching_preferences.conservative_progression is True
    assert fetched.coaching_preferences.planning_detail == "weekly"
    assert len(fetched.zones) == 1
    assert fetched.zones[0].effective_date == date(2026, 1, 1)
    assert fetched.zones[0].lower_bound == 130.0
    assert len(fetched.hrv_references) == 1
    assert fetched.hrv_references[0].measurement_type == "rmssd"
    assert fetched.hrv_references[0].reference_kind == "nightly"


@pytest.mark.asyncio
async def test_profile_patch_omits_then_explicitly_clears(migrated_db: SQLiteRepository) -> None:
    service = _service(migrated_db)
    await service.update_athlete_profile(
        patch={
            "primary_sport": "running",
            "secondary_sports": ["strength"],
            "coaching_preferences": {"planning_detail": "daily"},
        }
    )

    partial = await service.update_athlete_profile(patch={"terrain_preferences": ["trail"]})
    assert partial.primary_sport == "running"
    assert partial.secondary_sports == ["strength"]
    assert partial.terrain_preferences == ["trail"]
    assert partial.coaching_preferences.planning_detail == "daily"

    cleared = await service.update_athlete_profile(
        patch={
            "primary_sport": None,
            "secondary_sports": None,
            "terrain_preferences": None,
            "coaching_preferences": None,
        }
    )
    assert cleared.primary_sport is None
    assert cleared.secondary_sports == []
    assert cleared.terrain_preferences == []
    assert cleared.coaching_preferences.planning_detail is None


@pytest.mark.asyncio
async def test_profile_rejects_unknown_and_invalid_patch_values(
    migrated_db: SQLiteRepository,
) -> None:
    service = _service(migrated_db)

    with pytest.raises(ValueError, match="unknown field"):
        await service.update_athlete_profile(patch={"invented_field": 1})

    with pytest.raises(ValueError, match="positive"):
        await service.update_athlete_profile(
            patch={"availability": [{"day": "monday", "min_duration_s": 0}]}
        )

    with pytest.raises(ValueError, match="positive"):
        await service.update_athlete_profile(
            patch={"availability": [{"day": "monday", "min_duration_s": -1}]}
        )

    with pytest.raises(ValueError, match="lower_bound"):
        await service.update_athlete_profile(
            patch={
                "zones": [
                    {
                        "zone_type": "pace",
                        "method": "manual",
                        "unit": "s_per_km",
                        "lower_bound": 400,
                        "upper_bound": 300,
                        "source": "manual",
                        "effective_date": "2026-01-01",
                    }
                ]
            }
        )


@pytest.mark.asyncio
async def test_profile_optimistic_concurrency_rejects_stale_write(
    migrated_db: SQLiteRepository,
) -> None:
    service = _service(migrated_db)
    first = await service.update_athlete_profile(patch={"primary_sport": "running"})
    assert first.version == 1

    with pytest.raises(ConflictError, match="version conflict"):
        await service.update_athlete_profile(expected_version=0, patch={"primary_sport": "cycling"})

    still = await service.get_athlete_profile()
    assert still.primary_sport == "running"
    assert still.version == 1


@pytest.mark.asyncio
async def test_profile_persists_across_reopen_and_remigration(
    db_path,
) -> None:
    async with open_database(db_path) as db:
        await run_migrations(db)
        service = _service(SQLiteRepository(db))
        await service.update_athlete_profile(
            patch={
                "primary_sport": "running",
                "hrv_references": [
                    {
                        "source": "provider",
                        "unit": "ms",
                        "measurement_type": "sdnn",
                        "reference_kind": "nightly",
                        "lower_bound": 50,
                        "upper_bound": 90,
                        "effective_date": "2026-02-01",
                    }
                ],
            }
        )

    async with open_database(db_path) as db:
        await run_migrations(db)
        restored = await _service(SQLiteRepository(db)).get_athlete_profile()

    assert restored.version == 1
    assert restored.primary_sport == "running"
    assert len(restored.hrv_references) == 1
    assert restored.hrv_references[0].lower_bound == 50.0


@pytest.mark.asyncio
async def test_constraint_lifecycle_active_as_of_and_version_guard(
    migrated_db: SQLiteRepository,
) -> None:
    service = _service(migrated_db)
    created = await service.create_training_constraint(
        constraint_type="travel",
        start_date=date(2026, 1, 10),
        end_date=date(2026, 1, 20),
        scope="work trip",
        notes="Limited training time",
    )
    assert created.id is not None
    assert created.version == 0

    active = await service.list_training_constraints(as_of=date(2026, 1, 15))
    assert [c.id for c in active] == [created.id]
    assert await service.list_training_constraints(as_of=date(2026, 1, 21)) == []

    updated = await service.update_training_constraint(
        created.id,
        expected_version=0,
        patch={"notes": None, "scope": "conference"},
    )
    assert updated.version == 1
    assert updated.notes is None
    assert updated.scope == "conference"

    with pytest.raises(ConflictError, match="version conflict"):
        await service.update_training_constraint(
            created.id, expected_version=0, patch={"scope": "stale"}
        )

    archived = await service.archive_training_constraint(created.id, expected_version=1)
    assert archived.version == 2
    assert archived.archived_at is not None
    assert await service.list_training_constraints(as_of=date(2026, 1, 15)) == []
    included = await service.list_training_constraints(
        as_of=date(2026, 1, 15), include_archived=True
    )
    assert [c.id for c in included] == [created.id]

    with pytest.raises(ValueError, match="archived"):
        await service.update_training_constraint(created.id, patch={"notes": "late"})

    with pytest.raises(NotFoundError):
        await service.update_training_constraint(9999, patch={"notes": "missing"})
