"""PlanningService forwarding coverage for date-ordered upcoming race goals."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from pacebase.adapters.sqlite.repositories import SQLiteRepository  # type: ignore[import-untyped]
from pacebase.application.planning_service import PlanningService  # type: ignore[import-untyped]
from pacebase.domain.entities import Goal  # type: ignore[import-untyped]

AS_OF = date(2026, 12, 1)
BASE_TIME = datetime(2026, 8, 1, tzinfo=UTC)
UTC_ZONE = ZoneInfo("UTC")


class _NoGpxParser:
    def parse(self, raw_xml: str) -> object:
        raise AssertionError("GPX parsing is not used by upcoming-goal tests")


@pytest.mark.asyncio
async def test_planning_service_forwards_upcoming_race_goals(
    migrated_db: SQLiteRepository,
) -> None:
    service = PlanningService(repository=migrated_db, gpx_parser=_NoGpxParser(), tz=UTC_ZONE)

    for event, target_date in (
        ("race-b", date(2027, 2, 20)),
        ("race-a", date(2027, 1, 10)),
        ("race-c", date(2027, 2, 20)),
    ):
        await migrated_db.save_goal(
            Goal(event=event, target_date=target_date, created_at=BASE_TIME, updated_at=BASE_TIME)
        )
    await migrated_db.save_goal(
        Goal(
            event="past",
            target_date=AS_OF - timedelta(days=1),
            created_at=BASE_TIME,
            updated_at=BASE_TIME,
        )
    )
    await migrated_db.save_goal(
        Goal(
            event="draft",
            target_date=date(2027, 1, 1),
            status="draft",
            created_at=BASE_TIME,
            updated_at=BASE_TIME,
        )
    )
    await migrated_db.save_goal(
        Goal(
            event="volume",
            goal_type="volume",
            metric="run_distance",
            unit="m",
            period="calendar_week",
            target_min=1.0,
            created_at=BASE_TIME,
            updated_at=BASE_TIME,
        )
    )
    deleted = await migrated_db.save_goal(
        Goal(event="deleted", target_date=date(2027, 1, 2), created_at=BASE_TIME)
    )
    await migrated_db.soft_delete_goal(deleted.id)

    page = await service.list_upcoming_race_goals(as_of=AS_OF, limit=3)
    assert [goal.event for goal in page] == ["race-a", "race-b", "race-c"]

    first_two = await service.list_upcoming_race_goals(as_of=AS_OF, limit=2)
    assert [goal.event for goal in first_two] == ["race-a", "race-b"]

    offset_page = await service.list_upcoming_race_goals(as_of=AS_OF, limit=2, offset=1)
    assert [goal.event for goal in offset_page] == ["race-b", "race-c"]

    with pytest.raises(ValueError, match="limit"):
        await service.list_upcoming_race_goals(as_of=AS_OF, limit=0)
    with pytest.raises(ValueError, match="offset"):
        await service.list_upcoming_race_goals(as_of=AS_OF, limit=1, offset=-1)
