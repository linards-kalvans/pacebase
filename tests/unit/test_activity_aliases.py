from datetime import UTC, date, datetime

import aiosqlite

from pacebase.adapters.sqlite.activity_aliases import load_activity_aliases
from pacebase.application.plan_adherence_service import PlanAdherenceService
from pacebase.domain.entities import PlannedWorkout, PlanWeek, TrainingPlan


async def test_aliases_are_optional_and_translate_only_analysis_copy():
    async with aiosqlite.connect(":memory:") as db:
        assert await load_activity_aliases(db) == {}
        await db.execute(
            "CREATE TABLE activity_aliases (old_source TEXT, old_external_id TEXT, new_source TEXT, new_external_id TEXT)"
        )
        await db.execute(
            "INSERT INTO activity_aliases VALUES ('intervals', 'old', 'garmin', 'new')"
        )
        aliases = await load_activity_aliases(db)
    service = PlanAdherenceService(
        planning_service=None, query_service=None, activity_aliases=aliases
    )
    workout = PlannedWorkout(
        activity_source="intervals",
        external_activity_id="old",
        scheduled_date=date(2026, 1, 5),
        sport="running",
        workout_type="easy",
        link_method="manual",
        linked_at=datetime(2026, 1, 5, tzinfo=UTC),
        completion_method="linked_activity",
        status="completed",
    )
    plan = TrainingPlan(weeks=[PlanWeek(week_start=date(2026, 1, 5), workouts=[workout])])
    translated = service._translate_plan(plan)
    assert translated.weeks[0].workouts[0].external_activity_id == "new"
    assert translated.weeks[0].workouts[0].activity_source == "garmin"
    assert plan.weeks[0].workouts[0].external_activity_id == "old"
