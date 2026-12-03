"""Real-SQLite coverage for the date-ordered upcoming race query.

The legacy path paged the ID-ordered mixed goal list, so more than 500
earlier-id irrelevant goals hid upcoming races. This query filters and sorts
inside SQLite instead.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest

from pacebase.adapters.sqlite.repositories import SQLiteRepository  # type: ignore[import-untyped]
from pacebase.domain.entities import Goal  # type: ignore[import-untyped]

AS_OF = date(2026, 12, 1)
BASE_TIME = datetime(2026, 8, 1, tzinfo=UTC)


@pytest.mark.asyncio
async def test_upcoming_race_goals_are_date_ordered_past_legacy_scan(
    migrated_db: SQLiteRepository,
) -> None:
    repo = migrated_db

    # More than 500 irrelevant active goals with lower ids. An ID-ordered
    # 500-row scan would only see these and miss every upcoming race below.
    for index in range(260):
        await repo.save_goal(
            Goal(
                event=f"past-race-{index}",
                target_date=AS_OF - timedelta(days=index + 1),
                created_at=BASE_TIME,
                updated_at=BASE_TIME,
            )
        )
    for index in range(260):
        await repo.save_goal(
            Goal(
                event=f"volume-{index}",
                goal_type="volume",
                metric="run_distance",
                unit="m",
                period="calendar_week",
                target_min=1.0,
                created_at=BASE_TIME,
                updated_at=BASE_TIME,
            )
        )

    # Inserted in reverse date order, so id order does not match date order.
    # race-c and race-b share a date; id breaks the tie.
    for event, target_date in (
        ("race-d", date(2027, 3, 5)),
        ("race-c", date(2027, 2, 20)),
        ("race-b", date(2027, 2, 20)),
        ("race-a", date(2027, 1, 10)),
    ):
        await repo.save_goal(
            Goal(event=event, target_date=target_date, created_at=BASE_TIME, updated_at=BASE_TIME)
        )

    draft = await repo.save_goal(
        Goal(event="draft-race", target_date=date(2027, 1, 1), status="draft")
    )
    deleted = await repo.save_goal(Goal(event="deleted-race", target_date=date(2027, 1, 2)))
    await repo.soft_delete_goal(deleted.id)

    # limit + 1 as used by the caller to detect truncation.
    page = await repo.list_upcoming_race_goals(as_of=AS_OF, limit=5)
    assert [goal.event for goal in page] == ["race-a", "race-c", "race-b", "race-d"]
    assert [goal.target_date for goal in page] == [
        date(2027, 1, 10),
        date(2027, 2, 20),
        date(2027, 2, 20),
        date(2027, 3, 5),
    ]

    first_two = await repo.list_upcoming_race_goals(as_of=AS_OF, limit=2)
    assert [goal.event for goal in first_two] == ["race-a", "race-c"]

    offset_page = await repo.list_upcoming_race_goals(as_of=AS_OF, limit=2, offset=2)
    assert [goal.event for goal in offset_page] == ["race-b", "race-d"]

    assert draft.id not in {goal.id for goal in page}
    assert deleted.id not in {goal.id for goal in page}


@pytest.mark.asyncio
async def test_upcoming_race_goals_boundary_and_validation(
    migrated_db: SQLiteRepository,
) -> None:
    repo = migrated_db
    await repo.save_goal(Goal(event="today", target_date=AS_OF))
    await repo.save_goal(Goal(event="tomorrow", target_date=AS_OF + timedelta(days=1)))
    await repo.save_goal(Goal(event="yesterday", target_date=AS_OF - timedelta(days=1)))

    page = await repo.list_upcoming_race_goals(as_of=AS_OF, limit=10)
    assert [goal.event for goal in page] == ["today", "tomorrow"]

    with pytest.raises(ValueError, match="limit"):
        await repo.list_upcoming_race_goals(as_of=AS_OF, limit=0)
    with pytest.raises(ValueError, match="offset"):
        await repo.list_upcoming_race_goals(as_of=AS_OF, limit=1, offset=-1)
